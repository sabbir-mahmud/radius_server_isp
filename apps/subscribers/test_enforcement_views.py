"""The enforcement console, and who is allowed to touch it.

The permission assertions here are the point. Approving a mass suspension
and flipping the kill switch are the two actions in this system that can put
a whole fleet offline, so "a manager can see it but cannot do it" is a
behaviour worth a test rather than a convention worth a comment.
"""

from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Package
from apps.network.models import Router, ServiceEvent
from apps.users.models import User
from apps.users.roles import sync_roles

from .models import EnforcementPolicy, Subscriber, SuspensionBatch, SweepRun
from .tasks import sweep_expiries

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class EnforcementConsoleTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        sync_roles()
        cls.owner = User.objects.create_user('owner@example.com', 'pw-Str0ng!23')
        cls.owner.groups.add(Group.objects.get(name='owner'))
        cls.manager = User.objects.create_user('mgr@example.com', 'pw-Str0ng!23')
        cls.manager.groups.add(Group.objects.get(name='manager'))
        cls.collector = User.objects.create_user('col@example.com', 'pw-Str0ng!23')
        cls.collector.groups.add(Group.objects.get(name='collector'))

        cls.router = Router(name='r1', host='10.0.0.1', username='api',
                            enforcement_enabled=True)
        cls.router.set_password('pw')
        cls.router.save()
        cls.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')

    def _make_batch(self, count=40):
        now = timezone.now()
        for i in range(count):
            sub = Subscriber(
                account_no=str(7000 + i), name=f'Sub {i}', phone='017',
                address='Dhaka',
                connection_type=Subscriber.Connection.PPPOE,
                pppoe_username=f'batchuser{i}',
                router=self.router, package=self.package,
                service_state=Subscriber.State.GRACE, grace_days=0,
                expires_at=now - timezone.timedelta(days=1))
            sub.set_pppoe_password('pw')
            sub.save()

        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = False
        policy.save()

        sweep_expiries()
        return SuspensionBatch.objects.get()

    # ---- visibility -------------------------------------------------
    def test_owner_sees_the_console(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse('subscribers:enforcement'))

        self.assertEqual(response.status_code, 200)

    def test_manager_sees_the_console(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse('subscribers:enforcement'))

        self.assertEqual(response.status_code, 200)

    def test_collector_cannot_see_the_console(self):
        self.client.force_login(self.collector)

        response = self.client.get(reverse('subscribers:enforcement'))

        self.assertEqual(response.status_code, 403)

    def test_console_reports_a_dead_sweep(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse('subscribers:enforcement'))

        keys = {a['key'] for a in response.context['alerts']}
        self.assertIn('sweep_never_ran', keys)

    def test_console_stops_warning_once_the_sweep_runs(self):
        sweep_expiries()
        self.client.force_login(self.owner)

        response = self.client.get(reverse('subscribers:enforcement'))

        keys = {a['key'] for a in response.context['alerts']}
        self.assertNotIn('sweep_never_ran', keys)
        self.assertNotIn('sweep_stale', keys)

    # ---- approval ---------------------------------------------------
    def test_owner_can_approve_a_batch(self):
        batch = self._make_batch()
        self.client.force_login(self.owner)

        self.client.post(reverse('subscribers:batch-approve', args=[batch.pk]),
                         {'note': 'checked against the ledger'})

        batch.refresh_from_db()
        self.assertEqual(batch.state, SuspensionBatch.State.EXECUTED)
        self.assertEqual(
            Subscriber.objects.filter(
                service_state=Subscriber.State.SUSPENDED).count(), 40)

    def test_manager_cannot_approve_a_batch(self):
        batch = self._make_batch()
        self.client.force_login(self.manager)

        self.client.post(reverse('subscribers:batch-approve', args=[batch.pk]))

        batch.refresh_from_db()
        self.assertEqual(batch.state, SuspensionBatch.State.PENDING)
        self.assertEqual(
            Subscriber.objects.filter(
                service_state=Subscriber.State.SUSPENDED).count(), 0)

    def test_rejection_requires_a_reason(self):
        batch = self._make_batch()
        self.client.force_login(self.owner)

        self.client.post(reverse('subscribers:batch-reject', args=[batch.pk]),
                         {'note': ''})

        batch.refresh_from_db()
        self.assertEqual(batch.state, SuspensionBatch.State.PENDING)

    def test_batch_detail_shows_every_candidate(self):
        batch = self._make_batch()
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse('subscribers:batch-detail', args=[batch.pk]))

        self.assertEqual(len(response.context['items']), 40)

    # ---- kill switch ------------------------------------------------
    def test_owner_can_engage_the_kill_switch(self):
        self.client.force_login(self.owner)

        self.client.post(reverse('subscribers:enforcement-policy'),
                         {'reason': 'suspected billing bug'})

        policy = EnforcementPolicy.load()
        self.assertFalse(policy.enabled)
        self.assertEqual(policy.updated_by, self.owner)

    def test_manager_cannot_change_policy(self):
        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.save()
        self.client.force_login(self.manager)

        self.client.post(reverse('subscribers:enforcement-policy'),
                         {'enabled': 'on', 'shadow_mode': 'on'})

        policy.refresh_from_db()
        self.assertTrue(policy.enabled)
        self.assertTrue(policy.shadow_mode)

    def test_policy_change_is_audited(self):
        self.client.force_login(self.owner)

        self.client.post(reverse('subscribers:enforcement-policy'),
                         {'enabled': 'on', 'reason': 'going live on POP 1'})

        event = ServiceEvent.objects.filter(
            action='enforcement_policy_changed').get()
        self.assertEqual(event.actor, self.owner)
        self.assertEqual(event.reason, 'going live on POP 1')
        self.assertTrue(event.payload['after']['enabled'])

    def test_going_live_requires_unchecking_shadow(self):
        self.client.force_login(self.owner)

        self.client.post(reverse('subscribers:enforcement-policy'),
                         {'enabled': 'on', 'shadow_mode': 'on'})

        self.assertFalse(EnforcementPolicy.load().is_live)

    # ---- shadow report ----------------------------------------------
    def test_shadow_report_renders(self):
        sweep_expiries()
        self.client.force_login(self.manager)

        response = self.client.get(reverse('subscribers:shadow-report'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['runs'], SweepRun.objects.count())
