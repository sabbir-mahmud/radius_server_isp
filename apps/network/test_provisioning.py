from django.test import TestCase, override_settings

from apps.billing.models import Package
from apps.subscribers.models import Subscriber

from .adapter import RouterAdapter, owned_tag
from .exceptions import RouterRejected
from .fake import FakeRouterOS, fake_connector
from .models import Router
from .provisioning import Writer, ensure_profile, provision
from .reconcile import reconcile

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


def make_router(dry_run=False, **kw):
    router = Router(**{'name': 'lab-1', 'host': '10.0.0.1',
                       'username': 'api', 'dry_run': dry_run, **kw})
    router.set_password('lab-secret')
    router.save()
    return router


def make_package(**kw):
    return Package.objects.create(**{
        'name': 'Home 10M', 'download_kbps': 10000,
        'upload_kbps': 2000, 'price': '1000', **kw})


def make_subscriber(router, package, **kw):
    defaults = dict(
        account_no='1001', name='Kamrul Rahman', phone='017', address='Dhaka',
        connection_type=Subscriber.Connection.PPPOE, pppoe_username='rahman.k',
        router=router, package=package,
        service_state=Subscriber.State.ACTIVE,
    )
    sub = Subscriber(**{**defaults, **kw})
    if sub.connection_type == Subscriber.Connection.PPPOE:
        sub.set_pppoe_password('cust0mer-pw')
    sub.save()
    return sub


def patched(api):
    """Patch Router.adapter so provisioning talks to the fake."""
    def _adapter(self, **kwargs):
        return RouterAdapter(self, connector=fake_connector(api), **kwargs)
    return _adapter


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class OwnershipSafetyTests(TestCase):
    """The rule the entire safety story rests on.

    Without ownership tagging, the first reconciler run on a production router
    deletes every PPPoE secret an engineer ever made by hand.
    """

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.api = FakeRouterOS()
        self.api.seed('/ppp/secret', [
            {'name': 'handmade-uplink', 'service': 'pppoe',
             'comment': 'core uplink - DO NOT TOUCH'},
            {'name': 'no-comment-at-all', 'service': 'pppoe'},
        ])
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_handmade_secrets_survive_provisioning(self):
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)

        names = [r['name'] for r in self.api.rows('/ppp/secret')]
        self.assertIn('handmade-uplink', names)
        self.assertIn('no-comment-at-all', names)
        self.assertIn('rahman.k', names)

    def test_handmade_secrets_survive_reconcile(self):
        make_subscriber(self.router, self.package)
        reconcile(self.router)

        names = [r['name'] for r in self.api.rows('/ppp/secret')]
        self.assertIn('handmade-uplink', names)
        self.assertIn('no-comment-at-all', names)

    def test_reconcile_never_removes_anything_untagged(self):
        make_subscriber(self.router, self.package)
        reconcile(self.router)

        removals = [c for c in self.api.calls if c['op'] == 'remove']
        self.assertEqual(removals, [], 'reconcile must not delete on a normal pass')

    def test_untagged_objects_are_counted_but_ignored(self):
        make_subscriber(self.router, self.package)
        report = reconcile(self.router)
        self.assertEqual(report.ignored_untagged, 2)

    def test_created_objects_are_tagged(self):
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)

        secret = next(r for r in self.api.rows('/ppp/secret') if r['name'] == 'rahman.k')
        self.assertEqual(secret['comment'], owned_tag('sub', sub.pk))

    def test_name_clash_with_handmade_secret_is_refused(self):
        """Never silently take over an object someone else made."""
        sub = make_subscriber(self.router, self.package,
                              pppoe_username='handmade-uplink')
        with self.assertRaises(RouterRejected) as ctx:
            provision(sub.pk)
        self.assertIn('not created by this system', str(ctx.exception))


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class IdempotencyTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_provision_twice_creates_one_object(self):
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        provision(sub.pk)

        secrets = [r for r in self.api.rows('/ppp/secret') if r['name'] == 'rahman.k']
        self.assertEqual(len(secrets), 1)

    def test_second_run_issues_no_writes(self):
        """Converged means converged — a repeat run must be a no-op."""
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        before = len(self.api.writes())
        provision(sub.pk)
        self.assertEqual(len(self.api.writes()), before)

    def test_profile_is_created_once_across_subscribers(self):
        make_subscriber(self.router, self.package, account_no='1', pppoe_username='a')
        make_subscriber(self.router, self.package, account_no='2', pppoe_username='b')
        for sub in Subscriber.objects.all():
            provision(sub.pk)

        profiles = [r for r in self.api.rows('/ppp/profile')
                    if r['name'] == self.package.profile_name]
        self.assertEqual(len(profiles), 1)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class PackageProfileTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_profile_carries_correct_rate_limit_direction(self):
        """RouterOS writes rx/tx from the router's view: rx is subscriber upload."""
        package = make_package(download_kbps=10000, upload_kbps=2000)
        sub = make_subscriber(self.router, package)
        provision(sub.pk)

        profile = next(r for r in self.api.rows('/ppp/profile')
                       if r['name'] == package.profile_name)
        self.assertEqual(profile['rate-limit'], '2000k/10000k')

    def test_secret_points_at_profile_not_own_rate_limit(self):
        """Speed lives on the profile so a repricing is one edit per router."""
        package = make_package()
        sub = make_subscriber(self.router, package)
        provision(sub.pk)

        secret = next(r for r in self.api.rows('/ppp/secret') if r['name'] == 'rahman.k')
        self.assertEqual(secret['profile'], package.profile_name)
        self.assertNotIn('rate-limit', secret)

    def test_speed_change_updates_profile_only(self):
        package = make_package()
        for i in range(3):
            make_subscriber(self.router, package,
                            account_no=str(i), pppoe_username=f'u{i}')
        for sub in Subscriber.objects.all():
            provision(sub.pk)

        package.download_kbps = 20000
        package.save()

        self.api.calls.clear()
        with self.router.adapter() as adapter:
            ensure_profile(adapter, Writer(adapter), package)

        updates = [c for c in self.api.writes() if c['op'] == 'update']
        self.assertEqual(len(updates), 1, 'one profile edit, not one per subscriber')
        self.assertEqual(updates[0]['payload']['rate-limit'], '2000k/20000k')

    def test_refuses_to_hijack_a_handmade_profile(self):
        package = make_package()
        self.api.seed('/ppp/profile', [
            {'name': package.profile_name, 'rate-limit': '1M/1M',
             'comment': 'built by hand'}])
        sub = make_subscriber(self.router, package)
        with self.assertRaises(RouterRejected):
            provision(sub.pk)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class SuspensionTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_suspend_disables_secret(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)
        provision(sub.pk)
        secret = next(r for r in self.api.rows('/ppp/secret') if r['name'] == 'rahman.k')
        self.assertEqual(secret['disabled'], 'yes')

    def test_suspend_also_drops_the_live_session(self):
        """Disabling only blocks the NEXT auth. A connected subscriber stays
        online indefinitely unless the session is removed."""
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)
        self.api.seed('/ppp/active', [
            {'name': 'rahman.k', 'address': '10.44.1.5'}])

        provision(sub.pk)

        self.assertEqual(self.api.rows('/ppp/active'), [],
                         'live session must be removed on suspend')

    def test_active_subscriber_session_is_not_dropped(self):
        sub = make_subscriber(self.router, self.package)
        self.api.seed('/ppp/active', [{'name': 'rahman.k', 'address': '10.44.1.5'}])
        provision(sub.pk)
        self.assertEqual(len(self.api.rows('/ppp/active')), 1)

    def test_static_suspend_refused_without_firewall_rule(self):
        """Adding an IP to a list nothing enforces means the UI lies."""
        sub = make_subscriber(
            self.router, self.package, account_no='2', pppoe_username=None,
            connection_type=Subscriber.Connection.STATIC_IP,
            static_ip='10.50.0.9', service_state=Subscriber.State.SUSPENDED)

        with self.assertRaises(RouterRejected) as ctx:
            provision(sub.pk)
        self.assertIn('would not actually cut them off', str(ctx.exception))

    def test_static_suspend_allowed_with_firewall_rule(self):
        self.api.seed('/ip/firewall/filter', [
            {'chain': 'forward', 'src-address-list': 'ispms-suspended',
             'action': 'drop'}])
        sub = make_subscriber(
            self.router, self.package, account_no='2', pppoe_username=None,
            connection_type=Subscriber.Connection.STATIC_IP,
            static_ip='10.50.0.9', service_state=Subscriber.State.SUSPENDED)

        provision(sub.pk)
        listed = [r for r in self.api.rows('/ip/firewall/address-list')
                  if r.get('address') == '10.50.0.9']
        self.assertEqual(len(listed), 1)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class DryRunTests(TestCase):
    def setUp(self):
        self.router = make_router(dry_run=True)
        self.package = make_package()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_dry_run_writes_nothing(self):
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        self.assertEqual(self.api.writes(), [])
        self.assertEqual(self.api.rows('/ppp/secret'), [])

    def test_dry_run_still_reads(self):
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        self.assertTrue([c for c in self.api.calls if c['op'] == 'read'])

    def test_dry_run_records_the_intended_diff(self):
        sub = make_subscriber(self.router, self.package)
        diff = provision(sub.pk)
        ops = {(d['op'], d['path']) for d in diff}
        self.assertIn(('add', '/ppp/secret'), ops)
        self.assertIn(('add', '/ppp/profile'), ops)

    def test_dry_run_does_not_claim_synced(self):
        """A dry run proves nothing about the router."""
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(sub.sync_state, Subscriber.Sync.PENDING)

    def test_real_run_claims_synced(self):
        self.router.dry_run = False
        self.router.save()
        sub = make_subscriber(self.router, self.package)
        provision(sub.pk)
        sub.refresh_from_db()
        self.assertEqual(sub.sync_state, Subscriber.Sync.SYNCED)
