"""Adoption, job serialization and rate limiting (P5.7, P5.5).

Adoption is the only path by which this system starts managing config a
person made by hand, so the tests that matter are the ones proving it stays
narrow: it writes the comment and nothing else, it refuses anything
ambiguous, and it can be undone.
"""

from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.billing.models import Package
from apps.subscribers.models import Subscriber
from apps.users.models import User

from .adapter import RouterAdapter, owned_tag
from .adopt import AdoptionError, adopt, plan_adoption, unadopt
from .exceptions import RouterBusy, RouterRejected
from .fake import FakeRouterOS, fake_connector
from .models import ProvisioningJob, Router, ServiceEvent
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
class AdoptionTests(TestCase):

    def setUp(self):
        self.router = make_router()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.sub = make_subscriber(self.router, self.package)
        self.user = User.objects.create_user('owner@example.com', 'pw')

        # a secret an engineer made by hand, years before this system existed
        self.api = FakeRouterOS()
        self.api.seed('/ppp/secret', [{
            'name': 'rahman.k', 'password': 'old-pw', 'service': 'pppoe',
            'profile': 'default', 'comment': 'installed by Rafiq 2019',
        }])

    def test_plan_writes_nothing(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            plan = plan_adoption(self.router,
                                 [('secret', 'rahman.k', self.sub)])

        self.assertTrue(plan[0]['ok'])
        self.assertEqual(self.api.writes(), [])

    def test_adoption_tags_the_object(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)

        row = self.api.rows('/ppp/secret')[0]
        self.assertEqual(row['comment'], owned_tag('sub', self.sub.pk))

    def test_adoption_changes_nothing_else(self):
        """Not the password, not the profile. Only the comment."""
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)

        row = self.api.rows('/ppp/secret')[0]
        self.assertEqual(row['password'], 'old-pw')
        self.assertEqual(row['profile'], 'default')
        self.assertEqual(row['name'], 'rahman.k')

    def test_adoption_is_recorded_with_the_previous_comment(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)

        event = ServiceEvent.objects.filter(action='adopted').get()
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.payload['previous_comment'],
                         'installed by Rafiq 2019')

    def test_adoption_marks_the_subscriber_for_provisioning(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.sync_state, Subscriber.Sync.PENDING)

    def test_cannot_adopt_for_a_subscriber_on_another_router(self):
        other = make_router(name='lab-2', host='10.0.0.2')
        stranger = make_subscriber(other, self.package, account_no='2002',
                                   pppoe_username='someone.else')

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            with self.assertRaises(AdoptionError):
                adopt(self.router, [('secret', 'rahman.k', stranger)],
                      actor=self.user)

        self.assertEqual(self.api.rows('/ppp/secret')[0]['comment'],
                         'installed by Rafiq 2019')

    def test_cannot_adopt_something_already_ours(self):
        api = FakeRouterOS()
        api.seed('/ppp/secret', [{
            'name': 'rahman.k', 'comment': owned_tag('sub', self.sub.pk)}])

        with mock.patch.object(Router, 'adapter', patched(api)):
            with self.assertRaises(AdoptionError):
                adopt(self.router, [('secret', 'rahman.k', self.sub)],
                      actor=self.user)

    def test_cannot_adopt_a_vanished_object(self):
        with mock.patch.object(Router, 'adapter', patched(FakeRouterOS())):
            with self.assertRaises(AdoptionError):
                adopt(self.router, [('secret', 'gone.away', self.sub)],
                      actor=self.user)

    def test_one_bad_pair_blocks_the_whole_batch(self):
        """All or nothing — a partial adoption is worse than none."""
        self.api.seed('/ppp/secret', [{'name': 'other.user',
                                       'comment': 'hand made'}])
        second = make_subscriber(self.router, self.package,
                                 account_no='1002',
                                 pppoe_username='other.user')

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            with self.assertRaises(AdoptionError):
                adopt(self.router,
                      [('secret', 'other.user', second),
                       ('secret', 'nonexistent', self.sub)],
                      actor=self.user)

        rows = {r['name']: r['comment'] for r in self.api.rows('/ppp/secret')}
        self.assertEqual(rows['other.user'], 'hand made')

    def test_adoption_refuses_on_a_dry_run_router(self):
        router = make_router(name='lab-dry', host='10.0.0.3', dry_run=True)
        sub = make_subscriber(router, self.package, account_no='3003',
                              pppoe_username='dry.user')
        api = FakeRouterOS()
        api.seed('/ppp/secret', [{'name': 'dry.user', 'comment': 'by hand'}])

        with mock.patch.object(Router, 'adapter', patched(api)):
            with self.assertRaises(RouterRejected):
                adopt(router, [('secret', 'dry.user', sub)], actor=self.user)

    def test_unadopt_restores_the_original_comment(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)
            unadopt(self.router, 'secret', 'rahman.k', self.sub,
                    actor=self.user, reason='adopted the wrong one')

        row = self.api.rows('/ppp/secret')[0]
        self.assertEqual(row['comment'], 'installed by Rafiq 2019')

    def test_unadopt_makes_the_object_invisible_again(self):
        from .adapter import is_ours

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            adopt(self.router, [('secret', 'rahman.k', self.sub)],
                  actor=self.user)
            unadopt(self.router, 'secret', 'rahman.k', self.sub,
                    actor=self.user)

        self.assertFalse(is_ours(self.api.rows('/ppp/secret')[0]))

    def test_cannot_unadopt_something_we_never_owned(self):
        with mock.patch.object(Router, 'adapter', patched(self.api)):
            with self.assertRaises(AdoptionError):
                unadopt(self.router, 'secret', 'rahman.k', self.sub,
                        actor=self.user)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class SerializationTests(TestCase):
    """Never two workers provisioning one subscriber."""

    def setUp(self):
        self.router = make_router()
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.sub = make_subscriber(self.router, self.package)
        self.api = FakeRouterOS()

    def test_second_job_is_skipped_while_one_is_in_flight(self):
        ProvisioningJob.objects.create(
            subscriber=self.sub, router=self.router,
            state=ProvisioningJob.State.RUNNING)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            result = provision(self.sub.pk)

        self.assertIsNone(result)
        self.assertEqual(self.api.writes(), [])

    def test_a_stale_running_job_does_not_block_forever(self):
        """A dead worker must not lock a subscriber out permanently."""
        job = ProvisioningJob.objects.create(
            subscriber=self.sub, router=self.router,
            state=ProvisioningJob.State.RUNNING)
        ProvisioningJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - timezone.timedelta(hours=2))

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(self.sub.pk)

        self.assertGreater(len(self.api.writes()), 0)

    def test_a_finished_job_does_not_block(self):
        ProvisioningJob.objects.create(
            subscriber=self.sub, router=self.router,
            state=ProvisioningJob.State.SUCCEEDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(self.sub.pk)

        self.assertGreater(len(self.api.writes()), 0)

    def test_a_job_on_another_subscriber_does_not_block(self):
        other = make_subscriber(self.router, self.package,
                                account_no='1002', pppoe_username='other.k')
        ProvisioningJob.objects.create(
            subscriber=other, router=self.router,
            state=ProvisioningJob.State.RUNNING)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(self.sub.pk)

        self.assertGreater(len(self.api.writes()), 0)


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class RateLimitTests(TestCase):

    def setUp(self):
        self.router = make_router(max_writes_per_minute=3)
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000, price='1000')
        self.sub = make_subscriber(self.router, self.package)
        self.api = FakeRouterOS()

    def test_bulk_work_backs_off_when_the_router_is_busy(self):
        for _ in range(3):
            ProvisioningJob.objects.create(
                subscriber=self.sub, router=self.router,
                state=ProvisioningJob.State.SUCCEEDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            with self.assertRaises(RouterBusy):
                provision(self.sub.pk)

    def test_old_jobs_fall_out_of_the_window(self):
        for _ in range(5):
            job = ProvisioningJob.objects.create(
                subscriber=self.sub, router=self.router,
                state=ProvisioningJob.State.SUCCEEDED)
            ProvisioningJob.objects.filter(pk=job.pk).update(
                created_at=timezone.now() - timezone.timedelta(minutes=5))

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(self.sub.pk)

        self.assertGreater(len(self.api.writes()), 0)

    def test_zero_disables_the_limit(self):
        router = make_router(name='lab-fast', host='10.0.0.8',
                             max_writes_per_minute=0)
        sub = make_subscriber(router, self.package, account_no='9001',
                              pppoe_username='fast.user')
        for _ in range(50):
            ProvisioningJob.objects.create(
                subscriber=sub, router=router,
                state=ProvisioningJob.State.SUCCEEDED)

        with mock.patch.object(Router, 'adapter', patched(self.api)):
            provision(sub.pk)

        self.assertGreater(len(self.api.writes()), 0)
