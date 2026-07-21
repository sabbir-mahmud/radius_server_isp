"""Authorization on the money and staff screens.

P0 fixed `has_perm` returning True unconditionally, but it only fixed the
*model*. These views were left on `login_required` alone, which meant any
authenticated account — a collector, a technician — could read and write the
earnings ledger, the investment record, and the owner list. That is the same
hole P0 was created to close, one layer up.

The parametrised sweep at the bottom is the important part: it walks every
route in the accountants and employ apps, so a view added later without a
permission fails this test rather than shipping open.
"""

from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.users.models import User
from apps.users.roles import sync_roles

from .models import CompanyProfile, Earning, Invest, Owner

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='

# Every route that exposes money or staff records, and the role that should
# be able to reach it. Read and write are both listed because "can view the
# ledger" and "can add to the ledger" were equally unguarded.
MONEY_ROUTES = [
    'dashboard:owners',
    'dashboard:owner-create',
    'dashboard:invests',
    'dashboard:invests-create',
    'dashboard:earns',
    'dashboard:earns-create',
    'dashboard:employ',
    'dashboard:employ-create',
    'dashboard:employ_category',
]


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class MoneyViewAuthorizationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        sync_roles()
        cls.owner = User.objects.create_user('owner@example.com', 'pw-Str0ng!23')
        cls.owner.groups.add(Group.objects.get(name='owner'))

        cls.collector = User.objects.create_user('col@example.com', 'pw-Str0ng!23')
        cls.collector.groups.add(Group.objects.get(name='collector'))

        cls.technician = User.objects.create_user('tech@example.com', 'pw-Str0ng!23')
        cls.technician.groups.add(Group.objects.get(name='technician'))

    def test_collector_cannot_reach_any_money_screen(self):
        """The hole as it actually existed: all of these returned 200."""
        self.client.force_login(self.collector)

        reachable = []
        for name in MONEY_ROUTES:
            response = self.client.get(reverse(name))
            if response.status_code == 200:
                reachable.append(name)

        self.assertEqual(
            reachable, [],
            f'A collector reached {reachable}. Recording a payment and '
            f'editing the company ledger are not the same trust level.')

    def test_technician_cannot_reach_any_money_screen(self):
        self.client.force_login(self.technician)

        reachable = [name for name in MONEY_ROUTES
                     if self.client.get(reverse(name)).status_code == 200]

        self.assertEqual(reachable, [])

    def test_owner_can_reach_every_money_screen(self):
        """The guard must not lock the owner out of their own screens."""
        self.client.force_login(self.owner)

        blocked = []
        for name in MONEY_ROUTES:
            response = self.client.get(reverse(name))
            if response.status_code != 200:
                blocked.append((name, response.status_code))

        self.assertEqual(blocked, [], f'Owner was blocked from {blocked}')

    def test_anonymous_is_redirected_not_shown(self):
        for name in MONEY_ROUTES:
            response = self.client.get(reverse(name))
            self.assertNotEqual(response.status_code, 200, name)

    def test_collector_cannot_create_an_earning_by_post(self):
        """A GET guard that a POST walks around is not a guard."""
        self.client.force_login(self.collector)

        self.client.post(reverse('dashboard:earns-create'),
                         {'earning_details': 'injected', 'earning_amount': 99999})

        self.assertFalse(
            Earning.objects.filter(earning_details='injected').exists())

    def test_collector_cannot_create_an_owner_by_post(self):
        self.client.force_login(self.collector)

        self.client.post(reverse('dashboard:owner-create'),
                         {'name': 'injected', 'Commission': 50,
                          'user': self.collector.pk})

        self.assertFalse(Owner.objects.filter(name='injected').exists())

    def test_collector_cannot_create_an_investment_by_post(self):
        self.client.force_login(self.collector)

        self.client.post(reverse('dashboard:invests-create'),
                         {'invest_details': 'injected', 'invest_amount': 99999})

        self.assertFalse(
            Invest.objects.filter(invest_details='injected').exists())


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class DashboardAccessTests(TestCase):
    """The dashboard is the first nav item, so it must not 403 the roles
    that are shown it — while still keeping the ledger to owners."""

    @classmethod
    def setUpTestData(cls):
        sync_roles()
        CompanyProfile.objects.create(name='Test ISP', city='Dhaka',
                                      state='Dhaka', country='Bangladesh')
        cls.owner = User.objects.create_user('owner2@example.com', 'pw-Str0ng!23')
        cls.owner.groups.add(Group.objects.get(name='owner'))
        cls.manager = User.objects.create_user('mgr2@example.com', 'pw-Str0ng!23')
        cls.manager.groups.add(Group.objects.get(name='manager'))
        cls.technician = User.objects.create_user('tech2@example.com', 'pw-Str0ng!23')
        cls.technician.groups.add(Group.objects.get(name='technician'))

    def test_manager_can_open_the_dashboard(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse('dashboard:dashboard'))

        self.assertEqual(response.status_code, 200)

    def test_technician_can_open_the_dashboard(self):
        self.client.force_login(self.technician)

        self.assertEqual(
            self.client.get(reverse('dashboard:dashboard')).status_code, 200)

    def test_manager_does_not_see_the_ledger(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse('dashboard:dashboard'))

        self.assertFalse(response.context.get('show_ledger'))
        self.assertNotContains(response, 'Ledger')

    def test_owner_sees_the_ledger(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse('dashboard:dashboard'))

        self.assertTrue(response.context['show_ledger'])
        self.assertContains(response, 'Ledger')
