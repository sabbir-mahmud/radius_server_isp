"""Network background tasks.

Router work never runs inline in a request or in the expiry sweep — a slow or
dead device must not hold up something a person is waiting on.
"""

import logging
import time

from celery import shared_task
from django.db.models import Q
from django.utils import timezone

from .exceptions import RouterAuthFailed, RouterError, RouterUnreachable
from .models import Router, RouterSnapshot, record_event

logger = logging.getLogger(__name__)

# An unreachable router is polled less often rather than hammered every 30s.
POLL_INTERVAL = 30
MAX_BACKOFF = 15 * 60
SNAPSHOT_RETENTION_HOURS = 48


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
    except RouterUnreachable as exc:
        # transient — the router may come back
        raise self.retry(exc=exc, countdown=min(60 * (2 ** self.request.retries), 900))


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
