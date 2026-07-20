"""Poller behaviour.

A router being down is a normal operational state, not an exception. The
poller has to record that fact and back off, without ever raising into the
worker log or letting one dead device stall the others.
"""

import socket
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from librouteros.exceptions import TrapError

from apps.subscribers.models import Subscriber

from .fake import FakeRouterOS
from .models import Router, RouterSnapshot, ServiceEvent
from .tasks import (
    MAX_BACKOFF,
    POLL_INTERVAL,
    poll_all_routers,
    poll_router,
    prune_snapshots,
    should_poll,
)
from .test_provisioning import TEST_KEY, make_package, make_router, patched


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class PollTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.api = FakeRouterOS()
        self._orig = Router.adapter
        Router.adapter = patched(self.api)

    def tearDown(self):
        Router.adapter = self._orig

    def test_successful_poll_records_snapshot(self):
        self.api.seed('/ppp/active', [
            {'name': 'a', 'address': '10.0.0.5'},
            {'name': 'b', 'address': '10.0.0.6'},
        ])
        poll_router(self.router.pk)

        snapshot = RouterSnapshot.objects.get()
        self.assertTrue(snapshot.reachable)
        self.assertEqual(snapshot.active_sessions, 2)
        self.assertEqual(snapshot.cpu_load, 34)
        self.assertGreaterEqual(snapshot.took_ms, 0)

    def test_successful_poll_updates_router(self):
        poll_router(self.router.pk)
        self.router.refresh_from_db()
        self.assertEqual(self.router.status, Router.Status.REACHABLE)
        self.assertEqual(self.router.routeros_version, '7.15.2 (stable)')
        self.assertEqual(self.router.board_name, 'CCR2004-1G-12S+2XS')
        self.assertIsNotNone(self.router.last_seen)

    def test_matched_sessions_counted(self):
        package = make_package()
        Subscriber.objects.create(
            account_no='1', name='A', phone='017', address='x',
            connection_type=Subscriber.Connection.PPPOE, pppoe_username='known',
            router=self.router, package=package)

        self.api.seed('/ppp/active', [
            {'name': 'known', 'address': '10.0.0.5'},
            {'name': 'stranger', 'address': '10.0.0.6'},
        ])
        poll_router(self.router.pk)

        snapshot = RouterSnapshot.objects.get()
        self.assertEqual(snapshot.active_sessions, 2)
        self.assertEqual(snapshot.matched_sessions, 1,
                         'a session with no subscriber must show as unmatched')

    def test_unreachable_router_does_not_raise(self):
        from .adapter import RouterAdapter
        from .fake import fake_connector

        Router.adapter = lambda self, **kw: RouterAdapter(
            self, connector=fake_connector(socket.timeout('down')), **kw)

        poll_router(self.router.pk)  # must not raise

        snapshot = RouterSnapshot.objects.get()
        self.assertFalse(snapshot.reachable)
        self.assertTrue(snapshot.error)

        self.router.refresh_from_db()
        self.assertEqual(self.router.status, Router.Status.UNREACHABLE)

    def test_auth_failure_is_recorded_distinctly(self):
        from .adapter import RouterAdapter
        from .fake import fake_connector

        Router.adapter = lambda self, **kw: RouterAdapter(
            self, connector=fake_connector(TrapError(message='invalid user')), **kw)

        poll_router(self.router.pk)

        self.router.refresh_from_db()
        self.assertEqual(self.router.status, Router.Status.AUTH_FAILED)
        # credentials will not fix themselves, so this is surfaced
        self.assertTrue(ServiceEvent.objects.filter(action='poll_failed').exists())

    def test_disabled_router_is_skipped(self):
        self.router.enabled = False
        self.router.save()
        poll_router(self.router.pk)
        self.assertEqual(RouterSnapshot.objects.count(), 0)

    def test_missing_router_is_a_noop(self):
        poll_router(999999)  # must not raise

    def test_poll_issues_no_writes(self):
        poll_router(self.router.pk)
        self.assertEqual(self.api.writes(), [])


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class BackoffTests(TestCase):
    """A dead router is polled less often, not hammered every 30 seconds."""

    def setUp(self):
        self.router = make_router()

    def test_reachable_router_is_always_due(self):
        self.router.status = Router.Status.REACHABLE
        self.router.last_seen = timezone.now()
        self.assertTrue(should_poll(self.router))

    def test_never_seen_router_is_due(self):
        self.router.status = Router.Status.UNKNOWN
        self.router.last_seen = None
        self.assertTrue(should_poll(self.router))

    def test_disabled_router_is_never_due(self):
        self.router.enabled = False
        self.assertFalse(should_poll(self.router))

    def test_down_router_backs_off(self):
        self.router.status = Router.Status.UNREACHABLE
        self.router.last_seen = timezone.now()
        self.router.save()
        for _ in range(3):
            RouterSnapshot.objects.create(router=self.router, reachable=False)

        # just failed — not due yet
        self.assertFalse(should_poll(self.router))

        # far enough in the future that even max backoff has elapsed
        later = timezone.now() + timedelta(seconds=MAX_BACKOFF + 1)
        self.assertTrue(should_poll(self.router, now=later))

    def test_backoff_grows_with_failures(self):
        self.router.status = Router.Status.UNREACHABLE
        self.router.last_seen = timezone.now()
        self.router.save()

        RouterSnapshot.objects.create(router=self.router, reachable=False)
        one_failure_due = should_poll(
            self.router, now=timezone.now() + timedelta(seconds=POLL_INTERVAL * 3))

        for _ in range(5):
            RouterSnapshot.objects.create(router=self.router, reachable=False)
        six_failures_due = should_poll(
            self.router, now=timezone.now() + timedelta(seconds=POLL_INTERVAL * 3))

        self.assertTrue(one_failure_due)
        self.assertFalse(six_failures_due, 'backoff must widen as failures pile up')


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class FanOutTests(TestCase):
    def test_poll_all_skips_disabled(self):
        make_router(name='on', host='10.0.0.1')
        make_router(name='off', host='10.0.0.2', enabled=False)
        self.assertEqual(poll_all_routers(), 1)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class PruneTests(TestCase):
    def test_old_snapshots_are_pruned(self):
        router = make_router()
        fresh = RouterSnapshot.objects.create(router=router, reachable=True)
        stale = RouterSnapshot.objects.create(router=router, reachable=True)
        RouterSnapshot.objects.filter(pk=stale.pk).update(
            created_at=timezone.now() - timedelta(days=5))

        prune_snapshots()

        self.assertTrue(RouterSnapshot.objects.filter(pk=fresh.pk).exists())
        self.assertFalse(RouterSnapshot.objects.filter(pk=stale.pk).exists())
