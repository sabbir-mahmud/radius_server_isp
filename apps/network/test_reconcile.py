"""Drift policy.

The asymmetry is the point: heal what is unambiguous, escalate what is not,
and never delete something a human has not looked at.
"""

from django.test import TestCase, override_settings

from apps.subscribers.models import Subscriber

from .adapter import owned_tag
from .fake import FakeRouterOS
from .models import Router, ServiceEvent
from .reconcile import reconcile
from .test_provisioning import (
    TEST_KEY,
    make_package,
    make_router,
    make_subscriber,
    patched,
)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class DriftPolicyTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def _seed_secret(self, sub, **overrides):
        row = {
            'name': sub.pppoe_username,
            'service': 'pppoe',
            'profile': self.package.profile_name,
            'disabled': 'no',
            'comment': owned_tag('sub', sub.pk),
        }
        row.update(overrides)
        self.api.seed('/ppp/secret', [row])
        self.api.seed('/ppp/profile', [
            {'name': self.package.profile_name,
             'rate-limit': self.package.rate_limit,
             'comment': owned_tag('pkg', self.package.pk)}])

    # --- heal automatically -------------------------------------------
    def test_suspended_in_db_but_active_on_router_is_healed(self):
        """Revenue loss: a non-payer still online."""
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)
        self._seed_secret(sub, disabled='no')

        report = reconcile(self.router)

        self.assertEqual(len(report.healed), 1)
        self.assertEqual(report.healed[0]['kind'], 'wrongly_active')
        self.assertEqual(report.healed[0]['severity'], 'revenue_loss')

        secret = self.api.rows('/ppp/secret')[0]
        self.assertEqual(secret['disabled'], 'yes')

    def test_active_in_db_but_suspended_on_router_is_healed(self):
        """Customer harm: a paying customer offline."""
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.ACTIVE)
        self._seed_secret(sub, disabled='yes')

        with self.assertLogs('apps.network.reconcile', level='ERROR') as logs:
            report = reconcile(self.router)

        self.assertEqual(report.healed[0]['kind'], 'wrongly_suspended')
        self.assertEqual(report.healed[0]['severity'], 'customer_harm')
        self.assertTrue(any('paying subscriber' in m for m in logs.output),
                        'customer harm must alert loudly, not just log quietly')

        self.assertEqual(self.api.rows('/ppp/secret')[0]['disabled'], 'no')

    def test_wrong_package_profile_is_healed(self):
        sub = make_subscriber(self.router, self.package)
        self._seed_secret(sub, profile='ispms-some-other-plan')

        report = reconcile(self.router)

        self.assertEqual(report.healed[0]['kind'], 'wrong_package')
        self.assertEqual(report.healed[0]['severity'], 'moderate')
        self.assertEqual(self.api.rows('/ppp/secret')[0]['profile'],
                         self.package.profile_name)

    def test_missing_object_is_recreated(self):
        make_subscriber(self.router, self.package)
        report = reconcile(self.router)

        self.assertEqual(report.healed[0]['kind'], 'missing')
        self.assertEqual(len(self.api.rows('/ppp/secret')), 1)

    def test_healing_writes_an_audit_event(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)
        self._seed_secret(sub, disabled='no')
        reconcile(self.router)

        event = ServiceEvent.objects.for_subject(sub).filter(action='reconcile').first()
        self.assertIsNotNone(event)
        self.assertEqual(event.payload['kind'], 'wrongly_active')

    # --- flag, never act ----------------------------------------------
    def test_orphan_is_flagged_not_deleted(self):
        """An owned object with no subscriber is what a bad migration looks
        like. Deleting it would destroy a real customer's service."""
        self.api.seed('/ppp/secret', [
            {'name': 'ghost', 'service': 'pppoe', 'disabled': 'no',
             'comment': owned_tag('sub', 999999)}])

        report = reconcile(self.router)

        self.assertEqual(len(report.flagged), 1)
        self.assertEqual(report.flagged[0]['kind'], 'orphan')
        self.assertEqual(report.flagged[0]['subscriber_id'], 999999)

        names = [r['name'] for r in self.api.rows('/ppp/secret')]
        self.assertIn('ghost', names, 'orphans must never be auto-deleted')

    def test_no_removals_ever_issued_by_reconcile(self):
        self.api.seed('/ppp/secret', [
            {'name': 'ghost', 'comment': owned_tag('sub', 999999)},
            {'name': 'handmade', 'comment': 'by an engineer'},
        ])
        make_subscriber(self.router, self.package)
        reconcile(self.router)

        self.assertEqual([c for c in self.api.calls if c['op'] == 'remove'], [])

    def test_heal_false_reports_without_touching_the_router(self):
        sub = make_subscriber(self.router, self.package,
                              service_state=Subscriber.State.SUSPENDED)
        self._seed_secret(sub, disabled='no')

        report = reconcile(self.router, heal=False)

        self.assertEqual(report.healed, [])
        self.assertEqual(len(report.flagged), 1)
        self.assertEqual(self.api.rows('/ppp/secret')[0]['disabled'], 'no')

    # --- clean state ---------------------------------------------------
    def test_converged_router_reports_nothing(self):
        sub = make_subscriber(self.router, self.package)
        self._seed_secret(sub)

        report = reconcile(self.router)

        self.assertEqual(report.healed, [])
        self.assertEqual(report.flagged, [])
        self.assertEqual(report.checked, 1)
        self.assertFalse(report.needs_attention)

    def test_terminated_subscribers_are_not_checked(self):
        make_subscriber(self.router, self.package,
                        service_state=Subscriber.State.TERMINATED)
        report = reconcile(self.router)
        self.assertEqual(report.checked, 0)

    def test_unreachable_router_reports_error_not_crash(self):
        import socket
        from .adapter import RouterAdapter
        from .fake import fake_connector

        Router.adapter = lambda self, **kw: RouterAdapter(
            self, connector=fake_connector(socket.timeout('nope')), **kw)

        report = reconcile(self.router)
        self.assertTrue(report.error)
        self.assertTrue(report.needs_attention)
