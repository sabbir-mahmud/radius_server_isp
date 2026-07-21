"""The live operations panel (P3.2).

The one thing worth guarding here is honesty about staleness. A session
count is only "online now" if the poll behind it is recent; showing a
confidently wrong number from a router that stopped answering an hour ago is
worse than showing nothing, because it stops anyone investigating.
"""

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Package
from apps.subscribers.models import Subscriber
from apps.users.models import User

from .models import Router, RouterSnapshot, record_event

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class OperationsPanelTests(TestCase):

    def setUp(self):
        self.user = User.objects.create_superuser('root@example.com', 'pw')
        self.client.force_login(self.user)

        self.router = Router(name='mirpur-core', host='10.0.0.1',
                             username='api')
        self.router.set_password('pw')
        self.router.save()

        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')

    def make_subscriber(self, account_no, **kw):
        defaults = dict(service_state=Subscriber.State.ACTIVE)
        sub = Subscriber(
            account_no=account_no, name=f'Sub {account_no}', phone='017',
            address='Dhaka', connection_type=Subscriber.Connection.PPPOE,
            pppoe_username=f'u{account_no}', router=self.router,
            package=self.package, **{**defaults, **kw})
        sub.set_pppoe_password('pw')
        sub.save()
        return sub

    def snapshot(self, *, sessions=5, age_minutes=0, reachable=True):
        snap = RouterSnapshot.objects.create(
            router=self.router, reachable=reachable,
            active_sessions=sessions, cpu_load=34)
        if age_minutes:
            RouterSnapshot.objects.filter(pk=snap.pk).update(
                created_at=timezone.now()
                - timezone.timedelta(minutes=age_minutes))
        return snap

    def test_panel_renders(self):
        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.status_code, 200)

    def test_counts_subscribers_by_state(self):
        self.make_subscriber('1001')
        self.make_subscriber('1002', service_state=Subscriber.State.GRACE)
        self.make_subscriber('1003', service_state=Subscriber.State.SUSPENDED)

        response = self.client.get(reverse('network:operations-panel'))

        states = response.context['states']
        self.assertEqual(states['active'], 1)
        self.assertEqual(states['grace'], 1)
        self.assertEqual(states['suspended'], 1)

    def test_a_fresh_snapshot_counts_as_online_now(self):
        self.snapshot(sessions=7)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.context['online_now'], 7)
        self.assertEqual(response.context['online_detail'], 'live')

    def test_a_stale_snapshot_is_not_reported_as_now(self):
        """A count from an hour ago is not 'online now'."""
        self.snapshot(sessions=7, age_minutes=60)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.context['online_now'], 0)
        self.assertEqual(response.context['online_detail'], 'no recent poll')

    def test_no_snapshots_says_so(self):
        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.context['online_detail'], 'no recent poll')

    def test_down_routers_are_named(self):
        """'2 routers down' costs a click; naming them does not."""
        Router.objects.filter(pk=self.router.pk).update(
            status=Router.Status.UNREACHABLE)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(len(response.context['down']), 1)
        self.assertIn('mirpur-core', response.context['down_names'])

    def test_a_healthy_router_is_not_listed_as_down(self):
        Router.objects.filter(pk=self.router.pk).update(
            status=Router.Status.REACHABLE)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.context['down'], [])

    def test_auth_failure_counts_as_down(self):
        Router.objects.filter(pk=self.router.pk).update(
            status=Router.Status.AUTH_FAILED)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(len(response.context['down']), 1)

    def test_disabled_routers_are_excluded(self):
        Router.objects.filter(pk=self.router.pk).update(
            enabled=False, status=Router.Status.UNREACHABLE)

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(response.context['routers'], [])
        self.assertEqual(response.context['down'], [])

    def test_recent_events_are_shown(self):
        sub = self.make_subscriber('1001')
        record_event(subject=sub, action='provision', reason='applied')

        response = self.client.get(reverse('network:operations-panel'))

        self.assertEqual(len(response.context['events']), 1)

    def test_panel_polls_itself(self):
        response = self.client.get(reverse('network:operations-panel'))

        self.assertIn(b'hx-trigger="every 15s"', response.content)

    def test_anonymous_users_are_refused(self):
        self.client.logout()

        response = self.client.get(reverse('network:operations-panel'))

        self.assertNotEqual(response.status_code, 200)
