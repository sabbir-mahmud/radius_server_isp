"""Operational alerts for the enforcement loop (P7.8).

One function answers "is anything wrong right now", and both the dashboard
and the monitoring task read it. Two code paths computing "is the sweep
alive" would eventually disagree, and the one nobody is looking at would be
the correct one.

Each alert names what is wrong, why it matters and what it means for
customers — an alert that says `drift_count=14` teaches an operator to
ignore it, because reading it costs more than the fourteen seem worth.
"""

import logging

from django.utils import timezone

from apps.network.models import ProvisioningJob, ServiceEvent

from .models import (EnforcementPolicy, ShadowDecision, Subscriber,
                     SuspensionBatch, SweepRun)

logger = logging.getLogger(__name__)

SWEEP_STALE_MINUTES = 30
REVERSAL_WINDOW_HOURS = 24

CRITICAL = 'critical'
WARNING = 'warning'


def _alert(level, key, title, detail):
    return {'level': level, 'key': key, 'title': title, 'detail': detail}


def sweep_health():
    """Has the sweep run recently enough to be trusted?"""
    last = SweepRun.objects.first()
    now = timezone.now()

    if last is None:
        return None, _alert(
            CRITICAL, 'sweep_never_ran',
            'The expiry sweep has never run',
            'Celery beat is probably not running. Nobody is being suspended '
            'for non-payment and nobody is being restored automatically '
            'after paying.')

    age = now - last.started_at
    if age > timezone.timedelta(minutes=SWEEP_STALE_MINUTES):
        return last, _alert(
            CRITICAL, 'sweep_stale',
            f'The expiry sweep has not run in {int(age.total_seconds() // 60)} minutes',
            'A silently dead beat is worse than a loud failure: non-payers '
            'simply stay online, and nothing looks wrong until the month\'s '
            'revenue is short.')

    return last, None


def pending_batches():
    """Suspensions the breaker is holding, waiting on a person."""
    now = timezone.now()
    batches = SuspensionBatch.objects.filter(
        state=SuspensionBatch.State.PENDING, expires_at__gt=now)

    count = batches.count()
    if not count:
        return None

    accounts = sum(b.candidate_count for b in batches)
    return _alert(
        CRITICAL, 'breaker_tripped',
        f'The circuit breaker is holding {accounts} suspensions',
        f'{count} batch{"es" if count > 1 else ""} awaiting an owner\'s '
        f'decision. Nobody has been disconnected. A sweep this large is '
        f'usually a billing or clock bug rather than real mass non-payment — '
        f'read the dates before approving.')


def wrong_direction_drift():
    """Paying customers who are suspended on the router. The worst drift.

    The reconciler heals this automatically, but a pattern of it means
    something upstream is suspending people who paid, and that is worth
    waking someone for.
    """
    since = timezone.now() - timezone.timedelta(hours=24)

    # severity rather than kind: 'wrongly_suspended' and a missing secret for
    # an active subscriber are both a paying customer offline, and only one
    # of them is named 'suspended'
    count = ServiceEvent.objects.filter(
        action='reconcile', created_at__gte=since,
        payload__severity='customer_harm').count()

    if not count:
        return None

    return _alert(
        CRITICAL, 'wrong_direction_drift',
        f'{count} paying subscribers were found suspended on their router',
        'These are customers who paid and were offline anyway. The '
        'reconciler put them back, but the cause is upstream and will '
        'recur until it is found.')


def failed_provisioning():
    """Subscribers whose router state does not match the database."""
    count = ProvisioningJob.objects.filter(
        state=ProvisioningJob.State.FAILED).count()

    if not count:
        return None

    unverified = Subscriber.objects.filter(
        service_state=Subscriber.State.SUSPENDED,
        sync_state=Subscriber.Sync.FAILED).count()

    detail = (f'{count} provisioning jobs exhausted their retries. ')
    if unverified:
        detail += (
            f'{unverified} of the affected subscribers are marked suspended '
            f'but their session may still be live — they are not actually '
            f'cut off.')
    else:
        detail += 'Each one is a subscriber whose router does not match the database.'

    return _alert(WARNING, 'failed_jobs',
                  f'{count} failed provisioning jobs', detail)


def quick_reversals(*, hours=REVERSAL_WINDOW_HOURS):
    """Suspensions undone within a day — usually a billing bug.

    A customer suspended on Tuesday and restored on Wednesday was probably
    never supposed to be suspended. One is a story; a pattern is a defect.
    """
    since = timezone.now() - timezone.timedelta(days=7)
    window = timezone.timedelta(hours=hours)

    suspensions = ServiceEvent.objects.filter(
        action='state_change', state_after=Subscriber.State.SUSPENDED,
        created_at__gte=since).order_by('subject_id', 'created_at')

    reversed_count = 0
    for event in suspensions:
        restored = ServiceEvent.objects.filter(
            action='state_change', subject_id=event.subject_id,
            subject_type=event.subject_type,
            state_after=Subscriber.State.ACTIVE,
            created_at__gt=event.created_at,
            created_at__lte=event.created_at + window,
        ).exists()
        if restored:
            reversed_count += 1

    if reversed_count < 3:
        return None

    return _alert(
        WARNING, 'quick_reversals',
        f'{reversed_count} suspensions were reversed within {hours}h this week',
        'Cutting off a customer and reconnecting them the next day usually '
        'means the expiry was wrong, not that they paid late. Check whether '
        'billing periods or grace days are being computed correctly.')


def active_alerts():
    """Everything currently wrong, most severe first."""
    _, sweep_alert = sweep_health()

    candidates = [
        sweep_alert,
        pending_batches(),
        wrong_direction_drift(),
        failed_provisioning(),
        quick_reversals(),
    ]

    alerts = [a for a in candidates if a is not None]
    alerts.sort(key=lambda a: 0 if a['level'] == CRITICAL else 1)
    return alerts


def shadow_accuracy(*, days=7, window_hours=48):
    """Did the sweep predict what staff actually did?

    This is P7's exit criterion, and it is not "did the sweep run" — it is
    whether its judgement matches a human's. Three buckets, and the second
    two are the whole point:

      agreed        predicted a suspension, staff suspended them too
      would_have_cut  predicted a suspension staff did NOT make — going live
                      would have disconnected someone a human left alone
      staff_only    staff suspended someone the sweep never flagged — the
                    sweep would have left a non-payer online

    `would_have_cut` is the dangerous direction and is listed with the
    subscribers named, because the bar is explaining every difference rather
    than eyeballing a percentage.
    """
    since = timezone.now() - timezone.timedelta(days=days)
    window = timezone.timedelta(hours=window_hours)

    predicted = (ShadowDecision.objects
                 .filter(created_at__gte=since,
                         to_state=Subscriber.State.SUSPENDED)
                 .select_related('subscriber'))

    real_suspensions = list(
        ServiceEvent.objects.filter(
            action='state_change',
            state_after=Subscriber.State.SUSPENDED,
            created_at__gte=since)
        .values('subject_id', 'created_at', 'is_automatic'))

    agreed, would_have_cut = [], []
    matched_subject_ids = set()

    for decision in predicted:
        match = next(
            (e for e in real_suspensions
             if e['subject_id'] == decision.subscriber_id
             and decision.created_at <= e['created_at']
             <= decision.created_at + window),
            None,
        )
        if match is None:
            would_have_cut.append(decision)
        else:
            agreed.append(decision)
            matched_subject_ids.add(decision.subscriber_id)

    # suspensions a human made that no shadow run anticipated
    predicted_ids = {d.subscriber_id for d in predicted}
    staff_only_ids = {
        e['subject_id'] for e in real_suspensions
        if not e['is_automatic'] and e['subject_id'] not in predicted_ids
    }
    staff_only = list(
        Subscriber.objects.filter(pk__in=staff_only_ids))

    total = len(agreed) + len(would_have_cut) + len(staff_only)

    return {
        'days': days,
        'agreed': agreed,
        'would_have_cut': would_have_cut,
        'staff_only': staff_only,
        'total': total,
        'differences': len(would_have_cut) + len(staff_only),
        # the exit criterion is exact, not "close" — so this is a boolean,
        # not a percentage anyone can round in their favour
        'clean': total > 0 and not would_have_cut and not staff_only,
    }


def enforcement_kpis():
    """The numbers the enforcement dashboard is built from."""
    from .tasks import grace_elapsed

    now = timezone.now()
    day_start = now - timezone.timedelta(hours=24)

    last_sweep, _ = sweep_health()

    return {
        'suspended_today': ServiceEvent.objects.filter(
            action='state_change', state_after=Subscriber.State.SUSPENDED,
            created_at__gte=day_start).count(),
        'restored_today': ServiceEvent.objects.filter(
            action='state_change', state_after=Subscriber.State.ACTIVE,
            created_at__gte=day_start).count(),
        'in_grace': Subscriber.objects.filter(
            service_state=Subscriber.State.GRACE).count(),
        'cut_within_24h': grace_elapsed(now + timezone.timedelta(days=1)).count(),
        'last_sweep': last_sweep,
        'policy': EnforcementPolicy.load(),
    }
