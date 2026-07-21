"""Shadow accuracy and the notification hook (P7.2, P7.6).

The accuracy report is P7's actual gate. Its job is to be *unflattering* —
a report that rounds differences away would let enforcement go live on a
"close enough", which is how a fleet gets disconnected by a rounding error.
"""

from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import Package
from apps.network.models import Router, ServiceEvent, record_event
from apps.users.models import User

from . import alerts, notifications
from .models import EnforcementPolicy, ShadowDecision, Subscriber, SweepRun
from .notifications import notify
from .tasks import sweep_expiries

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class ShadowAccuracyTests(TestCase):

    def setUp(self):
        self.router = Router(name='r1', host='10.0.0.1', username='api')
        self.router.set_password('pw')
        self.router.save()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')
        self.staff = User.objects.create_user('mgr@example.com', 'pw')
        self.run = SweepRun.objects.create(shadow=True)

    def make_subscriber(self, account_no='1001', **kw):
        defaults = dict(service_state=Subscriber.State.GRACE)
        sub = Subscriber(
            account_no=account_no, name=f'Sub {account_no}', phone='017',
            address='Dhaka', connection_type=Subscriber.Connection.PPPOE,
            pppoe_username=f'u{account_no}', router=self.router,
            package=self.package, **{**defaults, **kw})
        sub.set_pppoe_password('pw')
        sub.save()
        return sub

    def predict(self, subscriber):
        return ShadowDecision.objects.create(
            sweep_run=self.run, subscriber=subscriber,
            from_state=Subscriber.State.GRACE,
            to_state=Subscriber.State.SUSPENDED,
            reason='grace elapsed',
            expires_at_snapshot=subscriber.expires_at)

    def staff_suspends(self, subscriber, *, automatic=False):
        return record_event(
            subject=subscriber, action='state_change',
            actor=None if automatic else self.staff,
            state_before='grace', state_after=Subscriber.State.SUSPENDED)

    def test_prediction_matched_by_staff_counts_as_agreed(self):
        sub = self.make_subscriber()
        self.predict(sub)
        self.staff_suspends(sub)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['agreed']), 1)
        self.assertEqual(result['differences'], 0)
        self.assertTrue(result['clean'])

    def test_a_prediction_staff_did_not_act_on_is_flagged(self):
        """The dangerous direction: going live would have cut this person."""
        sub = self.make_subscriber()
        self.predict(sub)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['would_have_cut']), 1)
        self.assertFalse(result['clean'])

    def test_a_staff_suspension_the_sweep_missed_is_flagged(self):
        sub = self.make_subscriber()
        self.staff_suspends(sub)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['staff_only']), 1)
        self.assertFalse(result['clean'])

    def test_an_automatic_suspension_is_not_counted_as_staff_only(self):
        """Only a human's judgement is the comparison baseline."""
        sub = self.make_subscriber()
        self.staff_suspends(sub, automatic=True)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['staff_only']), 0)

    def test_a_suspension_long_after_the_prediction_does_not_match(self):
        sub = self.make_subscriber()
        decision = self.predict(sub)
        ShadowDecision.objects.filter(pk=decision.pk).update(
            created_at=timezone.now() - timezone.timedelta(days=5))
        self.staff_suspends(sub)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['would_have_cut']), 1)

    def test_a_suspension_before_the_prediction_does_not_match(self):
        """Staff cutting someone off first is not the sweep being right."""
        sub = self.make_subscriber()
        event = self.staff_suspends(sub)
        ServiceEvent.objects.filter(pk=event.pk).update(
            created_at=timezone.now() - timezone.timedelta(hours=6))
        self.predict(sub)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['agreed']), 0)
        self.assertEqual(len(result['would_have_cut']), 1)

    def test_no_activity_is_not_reported_as_clean(self):
        """An empty week must not read as a passed exit criterion."""
        result = alerts.shadow_accuracy()

        self.assertEqual(result['total'], 0)
        self.assertFalse(result['clean'])

    def test_a_mixed_week_is_not_clean(self):
        matched = self.make_subscriber('1001')
        self.predict(matched)
        self.staff_suspends(matched)

        missed = self.make_subscriber('1002')
        self.predict(missed)

        result = alerts.shadow_accuracy()

        self.assertEqual(len(result['agreed']), 1)
        self.assertEqual(result['differences'], 1)
        self.assertFalse(result['clean'])


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class NotificationHookTests(TestCase):

    def setUp(self):
        self.router = Router(name='r1', host='10.0.0.1', username='api',
                             enforcement_enabled=True)
        self.router.set_password('pw')
        self.router.save()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')

    def make_subscriber(self, **kw):
        defaults = dict(service_state=Subscriber.State.ACTIVE)
        sub = Subscriber(
            account_no='1001', name='Sub', phone='017', address='Dhaka',
            connection_type=Subscriber.Connection.PPPOE,
            pppoe_username='u1001', router=self.router,
            package=self.package, **{**defaults, **kw})
        sub.set_pppoe_password('pw')
        sub.save()
        return sub

    def test_no_handler_configured_is_not_an_error(self):
        sub = self.make_subscriber()

        self.assertFalse(notify(sub, notifications.ENTERED_GRACE))

    def test_a_configured_handler_is_called(self):
        sub = self.make_subscriber()
        handler = mock.Mock()

        with mock.patch('apps.subscribers.notifications._handler',
                        return_value=handler):
            result = notify(sub, notifications.ENTERED_GRACE, suspend_at=None)

        self.assertTrue(result)
        handler.assert_called_once_with(sub, notifications.ENTERED_GRACE,
                                        suspend_at=None)

    def test_a_failing_handler_does_not_propagate(self):
        """A dead SMS gateway must never abort the sweep."""
        sub = self.make_subscriber()
        handler = mock.Mock(side_effect=RuntimeError('gateway down'))

        with mock.patch('apps.subscribers.notifications._handler',
                        return_value=handler):
            self.assertFalse(notify(sub, notifications.SUSPENDED))

    def test_a_broken_gateway_does_not_stop_the_sweep(self):
        sub = self.make_subscriber(
            expires_at=timezone.now() - timezone.timedelta(hours=1))
        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = False
        policy.save()
        handler = mock.Mock(side_effect=RuntimeError('gateway down'))

        with mock.patch('apps.subscribers.notifications._handler',
                        return_value=handler):
            sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.GRACE)

    def test_entering_grace_notifies(self):
        sub = self.make_subscriber(
            expires_at=timezone.now() - timezone.timedelta(hours=1))
        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = False
        policy.save()
        handler = mock.Mock()

        with mock.patch('apps.subscribers.notifications._handler',
                        return_value=handler):
            sweep_expiries()

        self.assertEqual(handler.call_args[0][1], notifications.ENTERED_GRACE)

    def test_shadow_mode_does_not_notify(self):
        """Shadow mode must not text customers about things that did not happen."""
        self.make_subscriber(
            expires_at=timezone.now() - timezone.timedelta(hours=1))
        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = True
        policy.save()
        handler = mock.Mock()

        with mock.patch('apps.subscribers.notifications._handler',
                        return_value=handler):
            sweep_expiries()

        handler.assert_not_called()
