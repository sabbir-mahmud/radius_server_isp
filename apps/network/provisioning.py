"""The write path.

Two rules make this safe, and they are not optional:

1. **Desired state, not commands.** Nothing here expresses "disable this user".
   It expresses "make the router match what the database says", and every
   operation is `ensure_*` and idempotent. That is what makes retrying free.

2. **We only touch what we own.** Every object created here carries
   `ispms:<kind>:<pk>` in its RouterOS comment. Objects without that marker are
   invisible to this module and to the reconciler. Without it, the first
   reconciler run on a production router deletes every PPPoE secret an engineer
   ever made by hand.
"""

import logging

from django.db import transaction
from django.utils import timezone

from .adapter import (
    P_ADDRESS_LIST,
    P_ARP,
    P_PROFILE,
    P_QUEUE,
    P_SECRET,
    SUSPENDED_LIST,
    is_ours,
    owned_tag,
)
from .exceptions import RouterError, RouterRejected
from .models import ProvisioningJob, Router, record_event

logger = logging.getLogger(__name__)


class Writer:
    """Applies writes, or records them when the router is in dry-run.

    Dry-run performs every read but turns writes into planned entries. You can
    point at production, run a full pass, read what *would* have happened, and
    only then enable writes.
    """

    def __init__(self, adapter):
        self.adapter = adapter
        self.dry_run = adapter.dry_run
        self.planned = []
        self.applied = []

    def _api(self):
        if self.adapter._api is None:
            raise RouterError('Not connected.', router=self.adapter.router)
        return self.adapter._api

    def add(self, path, **fields):
        entry = {'op': 'add', 'path': '/' + '/'.join(path), 'fields': fields}
        if self.dry_run:
            self.planned.append(entry)
            return None
        with self.adapter._translate():
            result = self._api().path(*path).add(**fields)
        self.applied.append(entry)
        return result

    def update(self, path, row_id, **fields):
        entry = {'op': 'update', 'path': '/' + '/'.join(path),
                 'id': row_id, 'fields': fields}
        if self.dry_run:
            self.planned.append(entry)
            return
        with self.adapter._translate():
            self._api().path(*path).update(**{'.id': row_id, **fields})
        self.applied.append(entry)

    def remove(self, path, row_id):
        entry = {'op': 'remove', 'path': '/' + '/'.join(path), 'id': row_id}
        if self.dry_run:
            self.planned.append(entry)
            return
        with self.adapter._translate():
            self._api().path(*path).remove(row_id)
        self.applied.append(entry)

    def diff(self):
        return self.planned if self.dry_run else self.applied


# ----------------------------------------------------------------------
# packages -> PPP profiles
# ----------------------------------------------------------------------
def ensure_profile(adapter, writer, package):
    """Mirror a package as a PPP profile.

    Secrets point at the profile rather than carrying their own rate-limit, so
    changing a plan's speed is one edit per router instead of one per
    subscriber — and there is no partial-failure state where some subscribers
    got the new speed and others did not.
    """
    tag = owned_tag('pkg', package.pk)
    desired = {
        'name': package.profile_name,
        'rate-limit': package.rate_limit,
        'comment': tag,
    }

    existing = next(
        (r for r in adapter.profiles()
         if r.get('comment') == tag or r.get('name') == package.profile_name),
        None,
    )

    if existing is None:
        writer.add(P_PROFILE, **desired)
        return package.profile_name

    if not is_ours(existing):
        # a hand-made profile happens to share the name; do not hijack it
        raise RouterRejected(
            f'A profile named {package.profile_name} exists on '
            f'{adapter.router.name} but is not managed by this system. '
            f'Rename one of them.',
            router=adapter.router,
        )

    changed = {k: v for k, v in desired.items() if existing.get(k) != v}
    if changed:
        writer.update(P_PROFILE, existing['.id'], **changed)
    return package.profile_name


def sync_profiles(package_pk=None):
    """Push package profiles to every enabled router."""
    from apps.billing.models import Package

    packages = Package.objects.filter(is_active=True)
    if package_pk is not None:
        packages = packages.filter(pk=package_pk)

    results = []
    for router in Router.objects.filter(enabled=True):
        try:
            with router.adapter() as adapter:
                writer = Writer(adapter)
                for package in packages:
                    ensure_profile(adapter, writer, package)
                results.append({
                    'router': router.name,
                    'dry_run': writer.dry_run,
                    'changes': len(writer.diff()),
                })
        except RouterError as exc:
            results.append({'router': router.name, 'error': str(exc)})
    return results


# ----------------------------------------------------------------------
# subscribers
# ----------------------------------------------------------------------
def _find_owned(rows, subscriber):
    tag = owned_tag('sub', subscriber.pk)
    return next((r for r in rows if r.get('comment') == tag), None)


def ensure_pppoe_secret(adapter, writer, subscriber):
    profile = ensure_profile(adapter, writer, subscriber.package)
    tag = owned_tag('sub', subscriber.pk)

    desired = {
        'name': subscriber.pppoe_username,
        'password': subscriber.get_pppoe_password(),
        'service': 'pppoe',
        'profile': profile,
        'comment': tag,
        'disabled': 'no' if subscriber.is_online_eligible else 'yes',
    }

    secrets = adapter.secrets()
    existing = _find_owned(secrets, subscriber)

    if existing is None:
        clash = next(
            (r for r in secrets if r.get('name') == subscriber.pppoe_username), None)
        if clash is not None and not is_ours(clash):
            raise RouterRejected(
                f'PPPoE secret "{subscriber.pppoe_username}" already exists on '
                f'{adapter.router.name} and was not created by this system. '
                f'Adopt it from the import report instead of overwriting it.',
                router=adapter.router,
            )
        writer.add(P_SECRET, **desired)
        return

    changed = {k: v for k, v in desired.items() if existing.get(k) != v}
    if changed:
        writer.update(P_SECRET, existing['.id'], **changed)


def ensure_queue(adapter, writer, subscriber):
    tag = owned_tag('sub', subscriber.pk)
    desired = {
        'name': f'ispms-{subscriber.account_no}',
        'target': f'{subscriber.static_ip}/32',
        'max-limit': subscriber.package.rate_limit,
        'comment': tag,
        'disabled': 'no',
    }

    existing = _find_owned(adapter.queues(), subscriber)
    if existing is None:
        writer.add(P_QUEUE, **desired)
        return

    changed = {k: v for k, v in desired.items() if existing.get(k) != v}
    if changed:
        writer.update(P_QUEUE, existing['.id'], **changed)


def ensure_address_list(adapter, writer, subscriber, listed):
    """Put a static-IP subscriber on (or off) the suspended list."""
    tag = owned_tag('sub', subscriber.pk)
    entries = [r for r in adapter._read(P_ADDRESS_LIST)
               if r.get('comment') == tag and r.get('list') == SUSPENDED_LIST]

    if listed and not entries:
        writer.add(P_ADDRESS_LIST, list=SUSPENDED_LIST,
                   address=subscriber.static_ip, comment=tag)
    elif not listed:
        for entry in entries:
            writer.remove(P_ADDRESS_LIST, entry['.id'])


def kick_session(adapter, writer, subscriber):
    """Drop the live PPPoE session.

    Disabling a secret only blocks the *next* authentication. An already
    connected subscriber stays online indefinitely, because PPPoE does not
    re-auth on a timer. Suspension is not real until this runs.
    """
    if subscriber.connection_type != subscriber.Connection.PPPOE:
        return False

    for session in adapter.active_sessions():
        if session['name'] == subscriber.pppoe_username:
            writer.remove(P_ACTIVE_PATH, session['id'])
            return True
    return False


P_ACTIVE_PATH = ('ppp', 'active')


def remove_subscriber(adapter, writer, subscriber):
    tag = owned_tag('sub', subscriber.pk)

    for path, rows in (
        (P_SECRET, adapter.secrets()),
        (P_QUEUE, adapter.queues()),
        (P_ADDRESS_LIST, adapter._read(P_ADDRESS_LIST)),
        (P_ARP, adapter._read(P_ARP)),
    ):
        for row in rows:
            if row.get('comment') == tag:
                writer.remove(path, row['.id'])

    kick_session(adapter, writer, subscriber)


# ----------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------
def provision(subscriber_pk, *, actor=None):
    """Make the router match what the database says about this subscriber."""
    from apps.subscribers.models import Subscriber

    subscriber = (Subscriber.objects
                  .select_related('router', 'package')
                  .filter(pk=subscriber_pk)
                  .first())
    if subscriber is None:
        return None

    router = subscriber.router
    job = ProvisioningJob.objects.create(
        subscriber=subscriber, router=router,
        action='provision', state=ProvisioningJob.State.RUNNING,
    )

    started = timezone.now()
    try:
        with router.adapter() as adapter:
            writer = Writer(adapter)

            if subscriber.service_state == Subscriber.State.TERMINATED:
                remove_subscriber(adapter, writer, subscriber)

            elif subscriber.connection_type == Subscriber.Connection.PPPOE:
                ensure_pppoe_secret(adapter, writer, subscriber)
                if not subscriber.is_online_eligible:
                    kick_session(adapter, writer, subscriber)

            else:
                if not subscriber.is_online_eligible and not adapter.has_suspend_rule():
                    raise RouterRejected(
                        f'{router.name} has no firewall rule dropping the '
                        f'{SUSPENDED_LIST} address-list, so suspending a '
                        f'static-IP subscriber would not actually cut them off. '
                        f'Add the rule before suspending on this router.',
                        router=router,
                    )
                ensure_queue(adapter, writer, subscriber)
                ensure_address_list(
                    adapter, writer, subscriber,
                    listed=not subscriber.is_online_eligible)

            diff = writer.diff()

    except RouterError as exc:
        job.state = ProvisioningJob.State.FAILED
        job.error = str(exc)[:500]
        job.finished_at = timezone.now()
        job.save(update_fields=['state', 'error', 'finished_at'])

        Subscriber.objects.filter(pk=subscriber.pk).update(
            sync_state=Subscriber.Sync.FAILED)

        record_event(subject=subscriber, action='provision', actor=actor,
                     reason=str(exc)[:200], succeeded=False,
                     payload={'router': router.name})
        raise

    took_ms = int((timezone.now() - started).total_seconds() * 1000)

    with transaction.atomic():
        job.state = ProvisioningJob.State.SUCCEEDED
        job.dry_run = writer.dry_run
        job.diff = diff
        job.took_ms = took_ms
        job.finished_at = timezone.now()
        job.save(update_fields=['state', 'dry_run', 'diff', 'took_ms',
                                'finished_at'])

        # A dry-run push proves nothing about the router, so the subscriber
        # stays pending rather than being reported as synced.
        Subscriber.objects.filter(pk=subscriber.pk).update(
            sync_state=(Subscriber.Sync.PENDING if writer.dry_run
                        else Subscriber.Sync.SYNCED),
            last_synced_at=timezone.now(),
        )

    record_event(subject=subscriber, action='provision', actor=actor,
                 reason='dry run' if writer.dry_run else 'applied',
                 payload={'router': router.name, 'changes': len(diff),
                          'took_ms': took_ms, 'diff': diff[:20]})
    return diff
