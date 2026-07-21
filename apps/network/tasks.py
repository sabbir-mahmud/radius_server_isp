"""Network background tasks.

Router work never runs inline in a request or in the expiry sweep — a slow or
dead device must not hold up something a person is waiting on.
"""

import logging
import time

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from .exceptions import (RouterAuthFailed, RouterBusy, RouterError,
                         RouterUnreachable)
from .models import Router, RouterSnapshot, record_event

logger = logging.getLogger(__name__)

# An unreachable router is polled less often rather than hammered every 30s.
POLL_INTERVAL = 30
MAX_BACKOFF = 15 * 60
SNAPSHOT_RETENTION_HOURS = 48

# How long a poll claim is honoured before another worker may take it over.
# Comfortably longer than the adapter's timeouts, so it only ever fires for
# a worker that actually died.
POLL_CLAIM_SECONDS = 120


@shared_task(ignore_result=True)
def heartbeat():
    """Proves beat -> broker -> worker end to end without touching a router."""
    logger.info('celery heartbeat %s', timezone.now().isoformat())
    return 'ok'


def should_poll(router, now=None):
    """Whether a router is due. Backed off exponentially while it is down."""
    if not router.enabled:
        return False
    if router.status == Router.Status.REACHABLE or router.last_seen is None:
        return True

    now = now or timezone.now()
    failures = router.snapshots.filter(reachable=False).count()
    backoff = min(POLL_INTERVAL * (2 ** min(failures, 10)), MAX_BACKOFF)
    return (now - router.last_seen).total_seconds() >= backoff


@shared_task(ignore_result=True)
def poll_all_routers():
    """Beat entry point. Fans out so one dead router cannot stall the rest."""
    queued = 0
    for router in Router.objects.filter(enabled=True):
        if should_poll(router):
            poll_router.delay(router.pk)
            queued += 1
    return queued


def claim_poll(router_pk, now=None):
    """Take the single poll slot for this router.

    A conditional UPDATE rather than a read-then-write: `.update()` returns
    the number of rows it changed, and the database decides the winner, so
    two workers racing cannot both see a free slot. No row locking involved,
    which means it behaves the same on SQLite as on PostgreSQL.

    A claim older than the stale window is taken over — otherwise a worker
    killed mid-poll would stop that router being polled ever again.
    """
    now = now or timezone.now()
    stale = now - timezone.timedelta(seconds=POLL_CLAIM_SECONDS)

    return Router.objects.filter(pk=router_pk).filter(
        Q(poll_started_at__isnull=True) | Q(poll_started_at__lt=stale)
    ).update(poll_started_at=now) == 1


@shared_task(bind=True, ignore_result=True)
def poll_router(self, router_pk):
    """Read one router and record a snapshot.

    Does not raise when a router is unreachable — being down is a normal
    operational state that belongs in a snapshot, not a stack trace.
    """
    from apps.subscribers.models import Subscriber

    router = Router.objects.filter(pk=router_pk).first()
    if router is None or not router.enabled:
        return

    # concurrency limit of 1 per device: a MikroTik under two simultaneous
    # API sessions from us is us wasting its CPU on duplicate reads
    if not claim_poll(router_pk):
        logger.debug('skipping poll of %s: already in flight', router.name)
        return

    started = time.monotonic()
    snapshot = RouterSnapshot(router=router, reachable=False)

    try:
        with router.adapter() as api:
            resource = api.resource()
            sessions = api.active_sessions()

        snapshot.reachable = True
        snapshot.cpu_load = resource.get('cpu_load')
        snapshot.free_memory = resource.get('free_memory')
        snapshot.total_memory = resource.get('total_memory')
        snapshot.uptime = resource.get('uptime', '')
        snapshot.active_sessions = len(sessions)
        snapshot.matched_sessions = count_matched(router, sessions, Subscriber)

        Router.objects.filter(pk=router.pk).update(
            status=Router.Status.REACHABLE,
            last_seen=timezone.now(),
            routeros_version=resource.get('version', ''),
            board_name=resource.get('board_name', ''),
        )

    except RouterAuthFailed as exc:
        snapshot.error = str(exc)[:200]
        Router.objects.filter(pk=router.pk).update(status=Router.Status.AUTH_FAILED)
        # credentials will not fix themselves — surface rather than retry
        record_event(subject=router, action='poll_failed',
                     reason='auth failed', succeeded=False)

    except RouterError as exc:
        snapshot.error = str(exc)[:200]
        Router.objects.filter(pk=router.pk).update(status=Router.Status.UNREACHABLE)

    finally:
        snapshot.took_ms = int((time.monotonic() - started) * 1000)
        snapshot.save()
        # release the slot whatever happened, including on an exception —
        # a failed poll that keeps its claim would lock the router out
        Router.objects.filter(pk=router.pk).update(poll_started_at=None)

    return snapshot.reachable


def count_matched(router, sessions, subscriber_model):
    """How many live sessions correspond to a subscriber we know about.

    A gap between active and matched means either someone is connected who
    should not be, or our records are stale. Either is worth seeing.
    """
    if not sessions:
        return 0

    names = {s['name'] for s in sessions if s.get('name')}
    addresses = {s['address'] for s in sessions if s.get('address')}

    return (subscriber_model.objects
            .filter(router=router)
            .filter(Q(pppoe_username__in=names) | Q(static_ip__in=addresses))
            .count())


@shared_task(ignore_result=True)
def prune_snapshots():
    cutoff = timezone.now() - timezone.timedelta(hours=SNAPSHOT_RETENTION_HOURS)
    deleted, _ = RouterSnapshot.objects.filter(created_at__lt=cutoff).delete()
    if deleted:
        logger.info('pruned %s router snapshots', deleted)
    return deleted


@shared_task(bind=True, ignore_result=True, max_retries=4)
def provision_subscriber(self, subscriber_pk):
    """Bring one subscriber's router state in line with the database."""
    from .provisioning import provision

    try:
        return provision(subscriber_pk)
    except RouterBusy as exc:
        # self-correcting: the device is saturated, so wait out the window
        raise self.retry(exc=exc, countdown=60)
    except RouterUnreachable as exc:
        # transient — the router may come back
        raise self.retry(exc=exc, countdown=min(60 * (2 ** self.request.retries), 900))


@shared_task(bind=True, max_retries=3)
def reconnect_subscriber(self, subscriber_pk):
    """Restore service after a payment. Runs on the priority queue.

    Same work as provision_subscriber, different urgency. A collector is
    standing at the customer's door waiting for the internet to come back,
    so this jumps ahead of bulk reconciliation and retries in seconds rather
    than backing off in minutes — a fifteen-minute backoff is correct for a
    nightly sync and useless to someone waiting on a doorstep.

    Gives up quickly too. If the router is unreachable, saying so plainly
    beats a spinner: "payment recorded, reconnection pending" is something a
    collector can act on, and the reconciler will pick it up regardless.
    """
    from .provisioning import provision

    try:
        return provision(subscriber_pk)
    except (RouterBusy, RouterUnreachable) as exc:
        raise self.retry(exc=exc, countdown=5)


@shared_task(ignore_result=True)
def sync_package_profiles(package_pk=None):
    """Mirror packages onto every enabled router as PPP profiles."""
    from .provisioning import sync_profiles

    return sync_profiles(package_pk)


@shared_task(ignore_result=True)
def reconcile_all_routers():
    for router in Router.objects.filter(enabled=True, status=Router.Status.REACHABLE):
        reconcile_router.delay(router.pk)


@shared_task(ignore_result=True)
def reconcile_router(router_pk):
    from .reconcile import reconcile

    router = Router.objects.filter(pk=router_pk).first()
    if router is None:
        return None
    return reconcile(router).as_dict()
