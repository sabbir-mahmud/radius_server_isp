"""Poller concurrency and the dry-run switch (P4.4, P5.6).

Two devices-level protections. The poll claim stops us spending a
CPU-limited MikroTik's budget on duplicate reads of our own making. The
dry-run switch is the moment this system stops observing and starts changing
customer connections, which is why it is gated and audited rather than being
a checkbox.
"""

from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.users.models import User

from .adapter import RouterAdapter
from .fake import FakeRouterOS, fake_connector
from .models import Router, RouterSnapshot, ServiceEvent
from .tasks import claim_poll, poll_router

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


def patched(api):
    def _adapter(self, **kwargs):
        return RouterAdapter(self, connector=fake_connector(api), **kwargs)
    return _adapter


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class PollClaimTests(TestCase):

    def setUp(self):
        self.router = Router(name='lab-1', host='10.0.0.1', username='api')
        self.router.set_password('pw')
        self.router.save()

    def test_a_free_router_can_be_claimed(self):
        self.assertTrue(claim_poll(self.router.pk))

    def test_a_second_claim_is_refused(self):
        claim_poll(self.router.pk)

        self.assertFalse(claim_poll(self.router.pk))

    def test_a_stale_claim_is_taken_over(self):
        """A worker killed mid-poll must not lock the router out forever."""
        Router.objects.filter(pk=self.router.pk).update(
            poll_started_at=timezone.now() - timezone.timedelta(hours=1))

        self.assertTrue(claim_poll(self.router.pk))

    def test_polling_releases_the_claim(self):
        api = FakeRouterOS()

        with mock.patch.object(Router, 'adapter', patched(api)):
            poll_router(self.router.pk)

        self.router.refresh_from_db()
        self.assertIsNone(self.router.poll_started_at)

    def test_a_second_poll_is_skipped_while_one_is_in_flight(self):
        claim_poll(self.router.pk)
        api = FakeRouterOS()

        with mock.patch.object(Router, 'adapter', patched(api)):
            poll_router(self.router.pk)

        self.assertEqual(RouterSnapshot.objects.count(), 0)

    def test_a_failed_poll_still_releases_the_claim(self):
        from librouteros.exceptions import ConnectionClosed

        with mock.patch.object(Router, 'adapter',
                               patched(ConnectionClosed('boom'))):
            poll_router(self.router.pk)

        self.router.refresh_from_db()
        self.assertIsNone(self.router.poll_started_at)

    def test_claims_are_per_router(self):
        other = Router(name='lab-2', host='10.0.0.2', username='api')
        other.set_password('pw')
        other.save()

        claim_poll(self.router.pk)

        self.assertTrue(claim_poll(other.pk))


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class DryRunSwitchTests(TestCase):

    def setUp(self):
        self.router = Router(name='lab-1', host='10.0.0.1', username='api',
                             dry_run=True)
        self.router.set_password('pw')
        self.router.save()

        self.owner = User.objects.create_superuser('root@example.com', 'pw')
        self.plain = User.objects.create_user('staff@example.com', 'pw')

    def test_enabling_writes_requires_permission(self):
        self.client.force_login(self.plain)

        response = self.client.post(
            reverse('network:router-dry-run', args=[self.router.pk]),
            {'reason': 'trying it on'})

        self.assertEqual(response.status_code, 403)
        self.router.refresh_from_db()
        self.assertTrue(self.router.dry_run)

    def test_enabling_writes_requires_a_reason(self):
        self.client.force_login(self.owner)

        self.client.post(
            reverse('network:router-dry-run', args=[self.router.pk]), {})

        self.router.refresh_from_db()
        self.assertTrue(self.router.dry_run)

    def test_enabling_writes_works_and_is_audited(self):
        self.client.force_login(self.owner)

        self.client.post(
            reverse('network:router-dry-run', args=[self.router.pk]),
            {'reason': 'diff reviewed for a week'})

        self.router.refresh_from_db()
        self.assertFalse(self.router.dry_run)

        event = ServiceEvent.objects.filter(action='dry_run_changed').get()
        self.assertEqual(event.actor, self.owner)
        self.assertEqual(event.reason, 'diff reviewed for a week')
        self.assertTrue(event.payload['dry_run_before'])
        self.assertFalse(event.payload['dry_run_after'])

    def test_returning_to_dry_run_needs_no_reason(self):
        """The safe direction must never be harder than the dangerous one."""
        Router.objects.filter(pk=self.router.pk).update(dry_run=False)
        self.client.force_login(self.owner)

        self.client.post(
            reverse('network:router-dry-run', args=[self.router.pk]),
            {'dry_run': 'on'})

        self.router.refresh_from_db()
        self.assertTrue(self.router.dry_run)
