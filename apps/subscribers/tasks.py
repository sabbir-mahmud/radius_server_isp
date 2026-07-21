"""The expiry sweep — the loop that makes lapsed service actually stop.

Runs on beat every 15 minutes. Two transitions, in order:

    active -> grace       expiry passed; still fully online, just warned
    grace  -> suspended   grace elapsed; this is the one that cuts someone off

Everything here is written on the assumption that it will one day be wrong.
The kill switch, shadow mode, the per-router rollout flag and the circuit
breaker are four independent ways to stop it, because the failure mode is
thousands of customers offline at 3am with nobody watching.

Three details in the query carry most of the risk:

  * `expires_at__isnull=False` — P1 leaves migrated subscribers with a NULL
    expiry because there is no source data for it. A NULL must never expire.
    Dropping this filter suspends the entire existing customer base on the
    first sweep, which is the single most likely way to end the company.
  * Row locking with `skip_locked` so two overlapping sweeps cannot both
    process the same subscriber. Postgres only — see `_lock_rows`.
  * Router work is enqueued, never called inline. One dead router must not
    stall the sweep for everyone else.
"""

import logging

from celery import shared_task
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from . import breaker, notifications
from .models import (EnforcementPolicy, ShadowDecision, Subscriber,
                     SuspensionBatch, SweepRun)
from .notifications import notify
from .services import transition

logger = logging.getLogger(__name__)

ONE_DAY = timezone.timedelta(days=1)


def _lock_rows(queryset):
    """Lock rows for this sweep, skipping any another sweep already holds.

    SQLite supports neither `select_for_update` nor `skip_locked`, so on the
    dev database this degrades to an unlocked queryset. That is safe there
    because dev runs one worker eagerly, and unsafe anywhere else — which is
    why P7 is documented as requiring PostgreSQL in production. The warning
    exists so nobody discovers that from a double-suspension incident.
    """
    features = connection.features

    if features.has_select_for_update_skip_locked:
        return queryset.select_for_update(skip_locked=True)

    logger.warning(
        'sweep running without row locking on %s — overlapping sweeps could '
        'double-process a subscriber. PostgreSQL is required in production.',
        connection.vendor,
    )
    return queryset


def expired_now(now=None):
    """Active subscribers whose paid period has ended."""
    now = now or timezone.now()
    return (Subscriber.objects
            .filter(service_state=Subscriber.State.ACTIVE,
                    expires_at__isnull=False,
                    expires_at__lt=now)
            .order_by('pk'))


def grace_elapsed(now=None):
    """Subscribers whose grace period has also run out.

    The obvious form of this query — annotating `expires_at + grace_days *
    interval '1 day'` — is not portable: SQLite rejects multiplying an
    integer by a duration outright, so it would work on production and blow
    up in the test suite.

    Instead the comparison is rearranged. `expires_at + grace_days < now` is
    the same as `expires_at < now - grace_days`, and grace_days only ever
    holds a handful of distinct values across a fleet, so one OR-branch per
    value covers everyone. This also keeps the (service_state, expires_at)
    index usable, which the annotated version would not.
    """
    now = now or timezone.now()

    in_grace = Subscriber.objects.filter(
        service_state=Subscriber.State.GRACE, expires_at__isnull=False)

    distinct_days = (in_grace
                     .values_list('grace_days', flat=True)
                     .order_by('grace_days')
                     .distinct())

    condition = Q()
    for days in distinct_days:
        condition |= Q(grace_days=days,
                       expires_at__lt=now - timezone.timedelta(days=days))

    if not condition:
        # An empty Q() matches everything — the one way this function could
        # suspend the entire fleet.
        return Subscriber.objects.none()

    return in_grace.filter(condition).order_by('pk')


def _record_shadow(run, subscribers, to_state, reason):
    ShadowDecision.objects.bulk_create([
        ShadowDecision(
            sweep_run=run,
            subscriber=sub,
            from_state=sub.service_state,
            to_state=to_state,
            reason=reason,
            expires_at_snapshot=sub.expires_at,
        )
        for sub in subscribers
    ])


@shared_task(ignore_result=True)
def sweep_expiries():
    """Beat entry point. Returns a summary dict for the task result log."""
    policy = EnforcementPolicy.load()
    now = timezone.now()

    run = SweepRun.objects.create(shadow=policy.shadow_mode,
                                  live=policy.is_live)

    try:
        breaker.expire_stale_batches()
        _sweep_to_grace(run, policy, now)
        _sweep_to_suspended(run, policy, now)
    except Exception as exc:  # noqa: BLE001 — the run record must survive
        run.error = str(exc)[:500]
        logger.exception('expiry sweep failed')
        raise
    finally:
        run.finished_at = timezone.now()
        run.save()

    return {
        'run': run.pk,
        'live': run.live,
        'to_grace': run.to_grace,
        'to_suspended': run.to_suspended,
        'candidates': run.candidates,
        'breaker_tripped': run.breaker_tripped,
    }


def _sweep_to_grace(run, policy, now):
    """active -> grace.

    Grace is fully online — the subscriber is warned, not cut — so this
    transition never touches a router. It is also not gated on the kill
    switch: marking someone as lapsed is a bookkeeping change that the
    dashboard and the collection sheet need, and it disconnects nobody.
    """
    with transaction.atomic():
        rows = list(_lock_rows(expired_now(now)))

        if policy.shadow_mode:
            _record_shadow(run, rows, Subscriber.State.GRACE, 'expired')
        else:
            for sub in rows:
                transition(sub, Subscriber.State.GRACE,
                           reason='expired', actor=None, provision=False)
                # entering grace is the moment a warning is worth sending —
                # they are still online and can still act on it
                notify(sub, notifications.ENTERED_GRACE,
                       suspend_at=sub.suspend_at)

    run.to_grace = len(rows)
    logger.info('sweep: %s subscribers moved to grace%s',
                len(rows), ' (shadow)' if policy.shadow_mode else '')


def _sweep_to_suspended(run, policy, now):
    """grace -> suspended. The transition that can cause an outage."""
    candidates = list(grace_elapsed(now))
    run.candidates = len(candidates)

    if not candidates:
        return

    # Executable = live mode, and the subscriber's router has been switched
    # on for enforcement. Staged rollout is per-router, so during a rollout
    # most candidates are observed rather than acted on.
    if policy.is_live:
        executable = [s for s in candidates if s.router.enforcement_enabled]
    else:
        executable = []

    executable_pks = {s.pk for s in executable}
    observed = [s for s in candidates if s.pk not in executable_pks]
    if observed:
        _record_shadow(run, observed, Subscriber.State.SUSPENDED,
                       'grace elapsed')

    if not executable:
        logger.info('sweep: %s suspension candidates, none executable '
                    '(%s)', len(candidates),
                    'kill switch off' if not policy.enabled else
                    'shadow mode' if policy.shadow_mode else
                    'no router has enforcement enabled')
        return

    # The breaker is evaluated on the *total* candidate count, not just the
    # executable subset. A bug that expires the whole fleet must trip it even
    # when only one POP is switched on for enforcement — otherwise a staged
    # rollout quietly disables the guard it most needs.
    active_count = breaker.active_subscriber_count()
    if breaker.would_trip(len(candidates), policy=policy,
                          active_count=active_count):
        batch = breaker.hold_batch(executable, policy=policy,
                                   active_count=active_count)
        run.breaker_tripped = True
        run.batch = batch
        return

    suspended = 0
    notified = []
    with transaction.atomic():
        pks = [s.pk for s in executable]
        for sub in _lock_rows(
                Subscriber.objects.filter(pk__in=pks).order_by('pk')):
            transition(sub, Subscriber.State.SUSPENDED,
                       reason='grace elapsed', actor=None)
            notified.append(sub)
            suspended += 1

    # after the transaction, so a slow gateway does not hold row locks
    for sub in notified:
        notify(sub, notifications.SUSPENDED)

    run.to_suspended = suspended
    logger.warning('sweep: suspended %s subscribers', suspended)


@shared_task(ignore_result=True)
def expire_suspension_batches():
    """Beat task. Ages out batches nobody approved."""
    return breaker.expire_stale_batches()


@shared_task(ignore_result=True)
def check_enforcement_health():
    """Beat task. Logs anything currently wrong with the enforcement loop.

    Logging is the delivery mechanism on purpose: this project has no
    alerting stack yet, and inventing one here would mean an untested email
    path nobody has configured. Structured error logs are something an
    operator's existing log aggregation can already alert on, and the
    dashboard reads the same function.

    The one alert this cannot raise is "the sweep is dead", if beat is dead
    too — that has to come from outside, by watching for the absence of
    these lines.
    """
    from .alerts import active_alerts

    alerts = active_alerts()

    for alert in alerts:
        log = logger.error if alert['level'] == 'critical' else logger.warning
        log('ENFORCEMENT ALERT [%s] %s — %s',
            alert['key'], alert['title'], alert['detail'])

    return len(alerts)
