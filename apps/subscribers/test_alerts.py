"""Operational alerts (P7.8).

An alert that fires on a healthy system is worse than no alert, because
people learn to close it. So these tests care as much about silence on a
healthy system as about noise on a broken one.
"""

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import Package
from apps.network.models import ProvisioningJob, Router, record_event
from apps.users.models import User

from . import alerts
from .models import Subscriber, SuspensionBatch, SweepRun
from .tasks import check_enforcement_health, sweep_expiries

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class AlertTestCase(TestCase):

    def setUp(self):
        self.router = Router(name='r1', host='10.0.0.1', username='api')
        self.router.set_password('pw')
        self.router.save()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000, price='1000')

    def make_subscriber(self, account_no='1001', **kw):
        defaults = dict(service_state=Subscriber.State.ACTIVE)
        sub = Subscriber(
            account_no=account_no, name='Sub', phone='017', address='Dhaka',
            connection_type=Subscriber.Connection.PPPOE,
            pppoe_username=f'u{account_no}', router=self.router,
            package=self.package, **{**defaults, **kw})
        sub.set_pppoe_password('pw')
        sub.save()
        return sub


class SweepHealthTests(AlertTestCase):

    def test_alerts_when_the_sweep_has_never_run(self):
        _, alert = alerts.sweep_health()

        self.assertIsNotNone(alert)
        self.assertEqual(alert['key'], 'sweep_never_ran')
        self.assertEqual(alert['level'], alerts.CRITICAL)

    def test_silent_when_the_sweep_just_ran(self):
        sweep_expiries()

        _, alert = alerts.sweep_health()

        self.assertIsNone(alert)

    def test_alerts_when_the_sweep_goes_quiet(self):
        run = SweepRun.objects.create()
        SweepRun.objects.filter(pk=run.pk).update(
            started_at=timezone.now() - timezone.timedelta(minutes=45))

        _, alert = alerts.sweep_health()

        self.assertEqual(alert['key'], 'sweep_stale')

    def test_a_recent_run_inside_the_window_is_fine(self):
        run = SweepRun.objects.create()
        SweepRun.objects.filter(pk=run.pk).update(
            started_at=timezone.now() - timezone.timedelta(minutes=20))

        _, alert = alerts.sweep_health()

        self.assertIsNone(alert)


class BreakerAlertTests(AlertTestCase):

    def test_alerts_while_a_batch_waits(self):
        SuspensionBatch.objects.create(
            candidate_count=40, active_count=500, threshold=25,
            expires_at=timezone.now() + timezone.timedelta(hours=6))

        alert = alerts.pending_batches()

        self.assertEqual(alert['key'], 'breaker_tripped')
        self.assertIn('40', alert['title'])

    def test_silent_once_the_batch_is_reviewed(self):
        SuspensionBatch.objects.create(
            candidate_count=40, active_count=500, threshold=25,
            state=SuspensionBatch.State.REJECTED,
            expires_at=timezone.now() + timezone.timedelta(hours=6))

        self.assertIsNone(alerts.pending_batches())

    def test_silent_once_the_batch_has_expired(self):
        SuspensionBatch.objects.create(
            candidate_count=40, active_count=500, threshold=25,
            expires_at=timezone.now() - timezone.timedelta(hours=1))

        self.assertIsNone(alerts.pending_batches())


class DriftAlertTests(AlertTestCase):

    def test_alerts_on_a_paying_customer_found_offline(self):
        sub = self.make_subscriber()
        record_event(subject=sub, action='reconcile',
                     reason='Active subscriber was disabled on the router.',
                     payload={'kind': 'wrongly_suspended',
                              'severity': 'customer_harm'})

        alert = alerts.wrong_direction_drift()

        self.assertEqual(alert['key'], 'wrong_direction_drift')
        self.assertEqual(alert['level'], alerts.CRITICAL)

    def test_revenue_loss_drift_does_not_alert(self):
        """Someone online who should not be is not an emergency."""
        sub = self.make_subscriber()
        record_event(subject=sub, action='reconcile', reason='still enabled',
                     payload={'kind': 'wrongly_active',
                              'severity': 'revenue_loss'})

        self.assertIsNone(alerts.wrong_direction_drift())

    def test_old_drift_falls_out_of_the_window(self):
        from apps.network.models import ServiceEvent

        sub = self.make_subscriber()
        event = record_event(subject=sub, action='reconcile', reason='x',
                             payload={'severity': 'customer_harm'})
        ServiceEvent.objects.filter(pk=event.pk).update(
            created_at=timezone.now() - timezone.timedelta(days=3))

        self.assertIsNone(alerts.wrong_direction_drift())


class FailedJobAlertTests(AlertTestCase):

    def test_alerts_on_dead_letters(self):
        sub = self.make_subscriber()
        ProvisioningJob.objects.create(
            subscriber=sub, router=self.router,
            state=ProvisioningJob.State.FAILED)

        alert = alerts.failed_provisioning()

        self.assertEqual(alert['key'], 'failed_jobs')

    def test_calls_out_unverified_suspensions(self):
        """Marked suspended, session possibly still live — worth naming."""
        sub = self.make_subscriber(
            service_state=Subscriber.State.SUSPENDED,
            sync_state=Subscriber.Sync.FAILED)
        ProvisioningJob.objects.create(
            subscriber=sub, router=self.router,
            state=ProvisioningJob.State.FAILED)

        alert = alerts.failed_provisioning()

        self.assertIn('not actually', alert['detail'])

    def test_silent_when_everything_succeeded(self):
        sub = self.make_subscriber()
        ProvisioningJob.objects.create(
            subscriber=sub, router=self.router,
            state=ProvisioningJob.State.SUCCEEDED)

        self.assertIsNone(alerts.failed_provisioning())


class QuickReversalTests(AlertTestCase):

    def _suspend_then_restore(self, sub, gap_hours=2):
        base = timezone.now() - timezone.timedelta(days=1)
        from apps.network.models import ServiceEvent

        suspended = record_event(subject=sub, action='state_change',
                                 state_before='grace', state_after='suspended')
        ServiceEvent.objects.filter(pk=suspended.pk).update(created_at=base)

        restored = record_event(subject=sub, action='state_change',
                                state_before='suspended', state_after='active')
        ServiceEvent.objects.filter(pk=restored.pk).update(
            created_at=base + timezone.timedelta(hours=gap_hours))

    def test_a_pattern_of_reversals_alerts(self):
        for i in range(4):
            self._suspend_then_restore(self.make_subscriber(str(1000 + i)))

        alert = alerts.quick_reversals()

        self.assertEqual(alert['key'], 'quick_reversals')

    def test_one_or_two_reversals_are_not_a_pattern(self):
        for i in range(2):
            self._suspend_then_restore(self.make_subscriber(str(1000 + i)))

        self.assertIsNone(alerts.quick_reversals())

    def test_a_restore_days_later_is_not_a_reversal(self):
        for i in range(4):
            self._suspend_then_restore(self.make_subscriber(str(1000 + i)),
                                       gap_hours=72)

        self.assertIsNone(alerts.quick_reversals())


class ActiveAlertsTests(AlertTestCase):

    def test_a_healthy_system_is_silent(self):
        sweep_expiries()

        self.assertEqual(alerts.active_alerts(), [])

    def test_critical_alerts_come_first(self):
        sub = self.make_subscriber()
        ProvisioningJob.objects.create(
            subscriber=sub, router=self.router,
            state=ProvisioningJob.State.FAILED)
        # sweep has never run -> critical

        result = alerts.active_alerts()

        self.assertEqual(result[0]['level'], alerts.CRITICAL)

    def test_health_task_counts_what_it_logged(self):
        self.assertEqual(check_enforcement_health(), 1)  # sweep never ran


class KpiTests(AlertTestCase):

    def test_counts_todays_suspensions_and_restorations(self):
        sub = self.make_subscriber()
        record_event(subject=sub, action='state_change',
                     state_after=Subscriber.State.SUSPENDED)
        record_event(subject=sub, action='state_change',
                     state_after=Subscriber.State.ACTIVE)

        kpis = alerts.enforcement_kpis()

        self.assertEqual(kpis['suspended_today'], 1)
        self.assertEqual(kpis['restored_today'], 1)

    def test_counts_who_is_in_grace(self):
        self.make_subscriber('1001', service_state=Subscriber.State.GRACE)
        self.make_subscriber('1002', service_state=Subscriber.State.GRACE)

        self.assertEqual(alerts.enforcement_kpis()['in_grace'], 2)

    def test_counts_who_gets_cut_in_the_next_day(self):
        self.make_subscriber(
            '1001', service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=timezone.now() + timezone.timedelta(hours=6))
        self.make_subscriber(
            '1002', service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=timezone.now() + timezone.timedelta(days=10))

        self.assertEqual(alerts.enforcement_kpis()['cut_within_24h'], 1)
