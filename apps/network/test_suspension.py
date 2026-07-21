"""Suspension and reconnection against the fake RouterOS (P7.3, P7.4).

These test the logic, not the hardware. The fake cannot tell us whether
RouterOS really drops a session on `/ppp/active/remove` — that stays on the
pre-production checklist. What it can prove is that we disable before we
kick, that we never report a suspension as done while the session is still
listed, and that a payment routes to the priority queue.
"""

from unittest import mock

from django.test import TestCase, override_settings

from apps.billing.models import Package
from apps.network.models import ProvisioningJob, ServiceEvent
from apps.subscribers.models import Subscriber
from apps.subscribers.services import manual_restore, transition
from apps.users.models import User

from .adapter import RouterAdapter
from .fake import FakePath, FakeRouterOS, fake_connector
from .models import Router
from .provisioning import provision

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


def make_router(**kw):
    router = Router(**{'name': 'lab-1', 'host': '10.0.0.1', 'username': 'api',
                       'dry_run': False, **kw})
    router.set_password('lab-secret')
    router.save()
    return router


def make_subscriber(router, package, **kw):
    defaults = dict(
        account_no='1001', name='Kamrul Rahman', phone='017', address='Dhaka',
        connection_type=Subscriber.Connection.PPPOE, pppoe_username='rahman.k',
        router=router, package=package,
        service_state=Subscriber.State.ACTIVE,
    )
    sub = Subscriber(**{**defaults, **kw})
    sub.set_pppoe_password('cust0mer-pw')
    sub.save()
    return sub


def patched(api):
    def _adapter(self, **kwargs):
        return RouterAdapter(self, connector=fake_connector(api), **kwargs)
    return _adapter


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class SuspensionOrderingTests(TestCase):
    """Disable the secret, then kick. Both, always, in that order."""

    def setUp(self):
        self.router = make_router()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.api = FakeRouterOS()

    def test_secret_is_disabled_and_session_kicked(self):
        sub = make_subscriber(self.router, self.package)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(sub.pk)
            self.api.connect_session('rahman.k', '10.10.0.5')

            sub.service_state = Subscriber.State.SUSPENDED
            sub.save()
            diff = provision(sub.pk)

        secret = next(r for r in self.api.rows('/ppp/secret')
                      if r['name'] == 'rahman.k')
        self.assertEqual(secret['disabled'], 'yes')
        self.assertEqual(
            [s for s in self.api.rows('/ppp/active')
             if s['name'] == 'rahman.k'], [])

        ops = [(e['op'], e['path']) for e in diff]
        disable_at = next(i for i, op in enumerate(ops)
                          if op == ('update', '/ppp/secret'))
        kick_at = next(i for i, op in enumerate(ops)
                       if op == ('remove', '/ppp/active'))
        self.assertLess(
            disable_at, kick_at,
            'the secret must be disabled before the session is dropped, or a '
            'redial races the kick and the subscriber comes straight back up')

    def test_suspension_with_no_live_session_still_succeeds(self):
        sub = make_subscriber(self.router, self.package)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(sub.pk)
            sub.service_state = Subscriber.State.SUSPENDED
            sub.save()
            provision(sub.pk)

        sub.refresh_from_db()
        self.assertEqual(sub.sync_state, Subscriber.Sync.SYNCED)

    def test_surviving_session_marks_failed_not_synced(self):
        """A disabled secret with a live session is not a suspension.

        Reporting it as synced is how a non-payer stays online for a month
        while every screen says they are cut off.
        """
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            # the session refuses to die — the removal is a no-op
            # a session that refuses to die: the remove is accepted and
            # changes nothing, which is exactly the dangerous case
            with mock.patch.object(FakePath, 'remove', lambda *a, **k: None):
                self.api.connect_session('rahman.k', '10.10.0.5')
                provision(sub.pk)

        sub.refresh_from_db()
        self.assertEqual(sub.sync_state, Subscriber.Sync.FAILED)

        job = ProvisioningJob.objects.filter(subscriber=sub).first()
        self.assertEqual(job.state, ProvisioningJob.State.FAILED)
        self.assertIn('still', job.error.lower())

    def test_surviving_session_is_recorded_as_a_failure(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            # a session that refuses to die: the remove is accepted and
            # changes nothing, which is exactly the dangerous case
            with mock.patch.object(FakePath, 'remove', lambda *a, **k: None):
                self.api.connect_session('rahman.k', '10.10.0.5')
                provision(sub.pk)

        event = ServiceEvent.objects.filter(
            action='provision', subject_id=sub.pk).first()
        self.assertFalse(event.succeeded)

    def test_dry_run_does_not_claim_a_suspension(self):
        router = make_router(name='lab-dry', host='10.0.0.9', dry_run=True)
        sub = make_subscriber(router, self.package, account_no='2002',
                              pppoe_username='dry.user',
                              service_state=Subscriber.State.SUSPENDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(sub.pk)

        sub.refresh_from_db()
        self.assertEqual(sub.sync_state, Subscriber.Sync.PENDING)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class ReconnectionTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.user = User.objects.create_user('staff@example.com', 'pw')

    def test_payment_path_uses_the_priority_queue(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)

        # provisioning is enqueued on_commit, so the callbacks have to be
        # drained explicitly — in a TestCase the transaction never commits
        with mock.patch('apps.network.tasks.reconnect_subscriber.delay') as fast:
            with self.captureOnCommitCallbacks(execute=True):
                transition(sub, Subscriber.State.ACTIVE, reason='payment',
                           actor=self.user, priority=True)

        fast.assert_called_once_with(sub.pk)

    def test_sweep_path_uses_the_bulk_queue(self):
        sub = make_subscriber(self.router, self.package)

        with mock.patch('apps.network.tasks.provision_subscriber.delay') as bulk:
            with self.captureOnCommitCallbacks(execute=True):
                transition(sub, Subscriber.State.SUSPENDED,
                           reason='grace elapsed')

        bulk.assert_called_once_with(sub.pk)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True,
                   MANUAL_RESTORE_DAYS=3)
class ManualOverrideTests(TestCase):
    """The override must not fight the sweep in either direction."""

    def setUp(self):
        self.router = make_router()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.user = User.objects.create_user('mgr@example.com', 'pw')

    def test_manual_restore_extends_the_expiry(self):
        from django.utils import timezone

        sub = make_subscriber(
            self.router, self.package,
            service_state=Subscriber.State.SUSPENDED,
            expires_at=timezone.now() - timezone.timedelta(days=10))

        with mock.patch('apps.network.tasks.reconnect_subscriber.delay'):
            manual_restore(sub, actor=self.user, reason='promised payment')

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.ACTIVE)
        self.assertGreater(sub.expires_at, timezone.now())

    def test_the_next_sweep_does_not_undo_a_manual_restore(self):
        from django.utils import timezone

        from apps.subscribers.models import EnforcementPolicy
        from apps.subscribers.tasks import sweep_expiries

        sub = make_subscriber(
            self.router, self.package,
            service_state=Subscriber.State.SUSPENDED,
            expires_at=timezone.now() - timezone.timedelta(days=10))

        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = False
        policy.save()
        self.router.enforcement_enabled = True
        self.router.save()

        with mock.patch('apps.network.tasks.reconnect_subscriber.delay'):
            manual_restore(sub, actor=self.user, reason='promised payment')

        with mock.patch('apps.network.tasks.provision_subscriber.delay'):
            sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.ACTIVE)

    def test_manual_restore_is_recorded_with_the_reason(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)

        with mock.patch('apps.network.tasks.reconnect_subscriber.delay'):
            manual_restore(sub, actor=self.user,
                           reason='disputed disconnection, escalated')

        event = ServiceEvent.objects.filter(action='manual_restore').get()
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.reason, 'disputed disconnection, escalated')
        self.assertEqual(event.payload['extended_days'], 3)

    def test_restore_eventually_lapses_again(self):
        """The extension is a stopgap, not a permanent exemption."""
        from django.utils import timezone

        from apps.subscribers.tasks import grace_elapsed

        sub = make_subscriber(
            self.router, self.package, grace_days=0,
            service_state=Subscriber.State.SUSPENDED,
            expires_at=timezone.now() - timezone.timedelta(days=10))

        with mock.patch('apps.network.tasks.reconnect_subscriber.delay'):
            manual_restore(sub, actor=self.user, reason='promised payment')

        sub.refresh_from_db()
        sub.service_state = Subscriber.State.GRACE
        sub.save()

        later = timezone.now() + timezone.timedelta(days=4)
        self.assertIn(sub, grace_elapsed(later))
