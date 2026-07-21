"""Tests for the P7 enforcement loop.

The assertions that matter most here are the negative ones — what the sweep
must *not* do. A test proving suspension works is easy; the tests proving a
NULL expiry is untouchable and that the breaker actually holds are the ones
standing between a billing bug and a fleet-wide outage.
"""

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Package
from apps.network.models import Router, ServiceEvent
from apps.users.models import User

from . import breaker
from .models import (EnforcementPolicy, ShadowDecision, Subscriber,
                     SuspensionBatch, SweepRun)
from .tasks import expired_now, grace_elapsed, sweep_expiries

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


_host_counter = iter(range(1, 250))


def make_router(name='lab-1', enforcement_enabled=True, **kw):
    router = Router(name=name, host=f'10.0.0.{next(_host_counter)}',
                    username='api',
                    dry_run=True, enforcement_enabled=enforcement_enabled, **kw)
    router.set_password('lab-secret')
    router.save()
    return router


def make_package():
    return Package.objects.create(name='Home 10M', download_kbps=10000,
                                  upload_kbps=2000, price='1000')


def make_subscriber(router, package, account_no, **kw):
    defaults = dict(
        name='Test Subscriber', phone='017', address='Dhaka',
        connection_type=Subscriber.Connection.PPPOE,
        pppoe_username=f'user{account_no}',
        service_state=Subscriber.State.ACTIVE,
    )
    sub = Subscriber(router=router, package=package, account_no=account_no,
                     **{**defaults, **kw})
    sub.set_pppoe_password('pw')
    sub.save()
    return sub


def live_policy(**kw):
    policy = EnforcementPolicy.load()
    policy.enabled = True
    policy.shadow_mode = False
    for key, value in kw.items():
        setattr(policy, key, value)
    policy.save()
    return policy


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class NullExpiryTests(TestCase):
    """The single most likely way to cut off every migrated customer.

    P1 leaves migrated subscribers with expires_at=NULL because the old
    schema had no such column. If the sweep ever treats NULL as "expired in
    1970", every one of them is suspended on the first run.
    """

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        live_policy()

    def test_null_expiry_is_not_expired(self):
        make_subscriber(self.router, self.package, '1001', expires_at=None)

        self.assertEqual(expired_now().count(), 0)

    def test_null_expiry_in_grace_is_never_suspended(self):
        sub = make_subscriber(self.router, self.package, '1001',
                              service_state=Subscriber.State.GRACE,
                              expires_at=None)

        self.assertEqual(grace_elapsed().count(), 0)

        sweep_expiries()
        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.GRACE)

    def test_sweep_leaves_null_expiry_active(self):
        sub = make_subscriber(self.router, self.package, '1001',
                              expires_at=None)

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.ACTIVE)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class SweepTransitionTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        live_policy()
        self.now = timezone.now()

    def test_expired_active_moves_to_grace(self):
        sub = make_subscriber(self.router, self.package, '1001',
                              expires_at=self.now - timezone.timedelta(hours=1))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.GRACE)

    def test_unexpired_active_is_untouched(self):
        sub = make_subscriber(self.router, self.package, '1001',
                              expires_at=self.now + timezone.timedelta(days=5))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.ACTIVE)

    def test_grace_does_not_provision(self):
        """A subscriber in grace is still online — nothing touches the router."""
        make_subscriber(self.router, self.package, '1001',
                        expires_at=self.now - timezone.timedelta(hours=1))

        sweep_expiries()

        self.assertFalse(
            ServiceEvent.objects.filter(action='provision').exists())

    def test_grace_within_period_is_not_suspended(self):
        sub = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=3,
            expires_at=self.now - timezone.timedelta(days=1))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.GRACE)

    def test_grace_elapsed_is_suspended(self):
        sub = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=3,
            expires_at=self.now - timezone.timedelta(days=4))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.SUSPENDED)

    def test_grace_days_is_respected_per_subscriber(self):
        """Same expiry, different grace — only the short one is cut."""
        short = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=1,
            expires_at=self.now - timezone.timedelta(days=2))
        long = make_subscriber(
            self.router, self.package, '1002',
            service_state=Subscriber.State.GRACE, grace_days=10,
            expires_at=self.now - timezone.timedelta(days=2))

        sweep_expiries()

        short.refresh_from_db()
        long.refresh_from_db()
        self.assertEqual(short.service_state, Subscriber.State.SUSPENDED)
        self.assertEqual(long.service_state, Subscriber.State.GRACE)

    def test_sweep_records_a_run(self):
        sweep_expiries()

        run = SweepRun.objects.get()
        self.assertIsNotNone(run.finished_at)
        self.assertTrue(run.live)

    def test_suspension_writes_a_service_event(self):
        sub = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=self.now - timezone.timedelta(days=1))

        sweep_expiries()

        event = ServiceEvent.objects.filter(
            action='state_change', subject_id=sub.pk,
            state_after=Subscriber.State.SUSPENDED).first()
        self.assertIsNotNone(event)
        self.assertTrue(event.is_automatic)
        self.assertIsNone(event.actor)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class KillSwitchTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.now = timezone.now()
        self.sub = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=self.now - timezone.timedelta(days=1))

    def test_kill_switch_off_suspends_nobody(self):
        policy = EnforcementPolicy.load()
        policy.enabled = False
        policy.save()

        sweep_expiries()

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.GRACE)

    def test_default_policy_is_safe(self):
        """A fresh install must not suspend anyone."""
        policy = EnforcementPolicy.load()

        self.assertFalse(policy.enabled)
        self.assertTrue(policy.shadow_mode)
        self.assertFalse(policy.is_live)

    def test_router_without_enforcement_is_not_suspended(self):
        live_policy()
        self.router.enforcement_enabled = False
        self.router.save()

        sweep_expiries()

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.GRACE)

    def test_rollout_is_per_router(self):
        live_policy()
        other = make_router(name='lab-2', enforcement_enabled=False)
        spared = make_subscriber(
            other, self.package, '1002',
            service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=self.now - timezone.timedelta(days=1))

        sweep_expiries()

        self.sub.refresh_from_db()
        spared.refresh_from_db()
        self.assertEqual(self.sub.service_state, Subscriber.State.SUSPENDED)
        self.assertEqual(spared.service_state, Subscriber.State.GRACE)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class ShadowModeTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.now = timezone.now()
        policy = EnforcementPolicy.load()
        policy.enabled = True
        policy.shadow_mode = True
        policy.save()

    def test_shadow_records_but_does_not_execute(self):
        sub = make_subscriber(
            self.router, self.package, '1001',
            service_state=Subscriber.State.GRACE, grace_days=0,
            expires_at=self.now - timezone.timedelta(days=1))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.GRACE)

        decision = ShadowDecision.objects.get(subscriber=sub)
        self.assertEqual(decision.to_state, Subscriber.State.SUSPENDED)

    def test_shadow_records_grace_transitions_too(self):
        sub = make_subscriber(self.router, self.package, '1001',
                              expires_at=self.now - timezone.timedelta(hours=1))

        sweep_expiries()

        sub.refresh_from_db()
        self.assertEqual(sub.service_state, Subscriber.State.ACTIVE)

        decision = ShadowDecision.objects.get(subscriber=sub)
        self.assertEqual(decision.to_state, Subscriber.State.GRACE)

    def test_shadow_run_is_flagged(self):
        sweep_expiries()

        run = SweepRun.objects.get()
        self.assertTrue(run.shadow)
        self.assertFalse(run.live)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class CircuitBreakerTests(TestCase):
    """The guard that turns a company-ending Saturday into a notification."""

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.now = timezone.now()
        live_policy(breaker_percent=5, breaker_absolute=25)

    def _make_expired(self, count, start=1000):
        return [
            make_subscriber(
                self.router, self.package, str(start + i),
                service_state=Subscriber.State.GRACE, grace_days=0,
                expires_at=self.now - timezone.timedelta(days=1))
            for i in range(count)
        ]

    def test_mass_expiry_trips_and_suspends_nothing(self):
        subs = self._make_expired(40)

        sweep_expiries()

        for sub in subs:
            sub.refresh_from_db()
            self.assertEqual(sub.service_state, Subscriber.State.GRACE)

        run = SweepRun.objects.get()
        self.assertTrue(run.breaker_tripped)
        self.assertEqual(run.to_suspended, 0)

    def test_trip_creates_a_pending_batch_listing_everyone(self):
        self._make_expired(40)

        sweep_expiries()

        batch = SuspensionBatch.objects.get()
        self.assertEqual(batch.state, SuspensionBatch.State.PENDING)
        self.assertEqual(batch.candidate_count, 40)
        self.assertEqual(batch.items.count(), 40)

    def test_small_sweep_does_not_trip(self):
        # 3 candidates against a large active population is normal attrition
        for i in range(200):
            make_subscriber(self.router, self.package, f'2{i:03d}',
                            expires_at=self.now + timezone.timedelta(days=30))
        subs = self._make_expired(3)

        sweep_expiries()

        for sub in subs:
            sub.refresh_from_db()
            self.assertEqual(sub.service_state, Subscriber.State.SUSPENDED)
        self.assertFalse(SuspensionBatch.objects.exists())

    def test_empty_sweep_never_trips(self):
        sweep_expiries()

        self.assertFalse(SuspensionBatch.objects.exists())
        self.assertFalse(SweepRun.objects.get().breaker_tripped)

    def test_absolute_ceiling_applies_on_a_large_fleet(self):
        """5% of 2000 is 100, but the absolute ceiling of 25 wins."""
        policy = EnforcementPolicy.load()

        self.assertEqual(policy.breaker_threshold(2000), 25)

    def test_percentage_applies_on_a_small_fleet(self):
        policy = EnforcementPolicy.load()

        self.assertEqual(policy.breaker_threshold(100), 5)

    def test_breaker_trips_on_total_not_executable_subset(self):
        """A fleet-wide bug must trip even mid-rollout.

        Only one router is enabled for enforcement, so few candidates are
        executable — but the breaker judges the whole candidate set, or a
        staged rollout would silently disable the guard.
        """
        off = make_router(name='lab-off', enforcement_enabled=False)
        self._make_expired(40, start=1000)
        for i in range(5):
            make_subscriber(
                off, self.package, str(3000 + i),
                service_state=Subscriber.State.GRACE, grace_days=0,
                expires_at=self.now - timezone.timedelta(days=1))

        sweep_expiries()

        self.assertTrue(SweepRun.objects.get().breaker_tripped)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class BatchApprovalTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = make_package()
        self.now = timezone.now()
        live_policy()
        self.owner = User.objects.create_user(
            email='owner@example.com', password='pw', first_name='Owner')

        self.subs = [
            make_subscriber(
                self.router, self.package, str(1000 + i),
                service_state=Subscriber.State.GRACE, grace_days=0,
                expires_at=self.now - timezone.timedelta(days=1))
            for i in range(40)
        ]
        sweep_expiries()
        self.batch = SuspensionBatch.objects.get()

    def test_approval_executes_the_suspensions(self):
        executed, skipped = breaker.approve_batch(
            self.batch, actor=self.owner, note='verified against ledger')

        self.assertEqual(executed, 40)
        self.assertEqual(skipped, 0)
        for sub in self.subs:
            sub.refresh_from_db()
            self.assertEqual(sub.service_state, Subscriber.State.SUSPENDED)

    def test_approval_skips_anyone_who_paid_since(self):
        """The exact harm the breaker exists to prevent."""
        paid = self.subs[0]
        paid.expires_at = self.now + timezone.timedelta(days=30)
        paid.save()

        executed, skipped = breaker.approve_batch(
            self.batch, actor=self.owner)

        self.assertEqual(skipped, 1)
        paid.refresh_from_db()
        self.assertEqual(paid.service_state, Subscriber.State.GRACE)

    def test_approval_skips_anyone_already_reactivated(self):
        back = self.subs[0]
        back.service_state = Subscriber.State.ACTIVE
        back.save()

        breaker.approve_batch(self.batch, actor=self.owner)

        back.refresh_from_db()
        self.assertEqual(back.service_state, Subscriber.State.ACTIVE)

    def test_rejection_suspends_nobody(self):
        breaker.reject_batch(self.batch, actor=self.owner,
                             note='clock skew on the billing host')

        self.batch.refresh_from_db()
        self.assertEqual(self.batch.state, SuspensionBatch.State.REJECTED)
        for sub in self.subs:
            sub.refresh_from_db()
            self.assertEqual(sub.service_state, Subscriber.State.GRACE)

    def test_expired_batch_cannot_be_approved(self):
        self.batch.expires_at = self.now - timezone.timedelta(hours=1)
        self.batch.save()

        with self.assertRaises(breaker.BatchNotActionable):
            breaker.approve_batch(self.batch, actor=self.owner)

    def test_stale_batches_are_aged_out(self):
        self.batch.expires_at = self.now - timezone.timedelta(hours=1)
        self.batch.save()

        self.assertEqual(breaker.expire_stale_batches(), 1)

        self.batch.refresh_from_db()
        self.assertEqual(self.batch.state, SuspensionBatch.State.EXPIRED)

    def test_batch_cannot_be_approved_twice(self):
        breaker.approve_batch(self.batch, actor=self.owner)

        with self.assertRaises(breaker.BatchNotActionable):
            breaker.approve_batch(self.batch, actor=self.owner)

    def test_approval_is_recorded_with_the_approver(self):
        breaker.approve_batch(self.batch, actor=self.owner, note='checked')

        event = ServiceEvent.objects.filter(action='batch_approved').get()
        self.assertEqual(event.actor, self.owner)
        self.assertFalse(event.is_automatic)
