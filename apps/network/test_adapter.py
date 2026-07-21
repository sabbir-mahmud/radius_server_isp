import socket

from django.test import TestCase, override_settings
from librouteros.exceptions import ConnectionClosed, TrapError

from .adapter import (
    SUSPENDED_LIST,
    RouterAdapter,
    is_ours,
    owned_tag,
    parse_tag,
)
from .exceptions import RouterAuthFailed, RouterRejected, RouterUnreachable
from .fake import FakeRouterOS, fake_connector
from .models import Router

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


def make_router(**kw):
    defaults = dict(name='lab-1', host='10.0.0.1', username='api')
    router = Router(**{**defaults, **kw})
    router.set_password('lab-secret')
    router.save()
    return router


def adapter_for(router, api, **kw):
    return RouterAdapter(router, connector=fake_connector(api), **kw)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class OwnershipTagTests(TestCase):
    """The single convention that stops the reconciler wiping hand-built config."""

    def test_tag_format(self):
        self.assertEqual(owned_tag('sub', 1042), 'ispms:sub:1042')
        self.assertEqual(owned_tag('pkg', 7), 'ispms:pkg:7')

    def test_is_ours(self):
        self.assertTrue(is_ours({'comment': 'ispms:sub:1'}))
        self.assertFalse(is_ours({'comment': 'installed by rafiq 2am'}))
        self.assertFalse(is_ours({'comment': ''}))
        self.assertFalse(is_ours({}))

    def test_lookalike_comment_is_not_ours(self):
        """A comment merely starting with the word must not match."""
        self.assertFalse(is_ours({'comment': 'ispms is our billing system'}))

    def test_parse_tag(self):
        self.assertEqual(parse_tag({'comment': 'ispms:sub:1042'}), ('sub', 1042))
        self.assertIsNone(parse_tag({'comment': 'hand made'}))
        self.assertIsNone(parse_tag({'comment': 'ispms:sub:notanumber'}))
        self.assertIsNone(parse_tag({'comment': 'ispms:sub'}))


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class ConnectionFailureTests(TestCase):
    """Three failure modes must stay distinguishable.

    "Connection failed" is useless to an operator when the causes are
    unreachable host, wrong password, and wrong port.
    """

    def setUp(self):
        self.router = make_router()

    def test_timeout_is_unreachable(self):
        adapter = adapter_for(self.router, socket.timeout('timed out'))
        with self.assertRaises(RouterUnreachable):
            adapter.connect()

    def test_refused_is_unreachable(self):
        adapter = adapter_for(self.router, ConnectionRefusedError('refused'))
        with self.assertRaises(RouterUnreachable):
            adapter.connect()

    def test_trap_on_login_is_auth_failed(self):
        adapter = adapter_for(self.router, TrapError(message='invalid user name or password'))
        with self.assertRaises(RouterAuthFailed):
            adapter.connect()

    def test_protocol_error_is_unreachable(self):
        adapter = adapter_for(self.router, ConnectionClosed('closed'))
        with self.assertRaises(RouterUnreachable):
            adapter.connect()

    def test_probe_reports_auth_failure_distinctly(self):
        adapter = adapter_for(self.router, TrapError(message='invalid user name or password'))
        result = adapter.probe()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], Router.Status.AUTH_FAILED)

    def test_probe_reports_unreachable_distinctly(self):
        adapter = adapter_for(self.router, socket.timeout('timed out'))
        result = adapter.probe()
        self.assertFalse(result['ok'])
        self.assertEqual(result['status'], Router.Status.UNREACHABLE)

    def test_probe_succeeds(self):
        adapter = adapter_for(self.router, FakeRouterOS())
        result = adapter.probe()
        self.assertTrue(result['ok'])
        self.assertEqual(result['status'], Router.Status.REACHABLE)
        self.assertEqual(result['board_name'], 'CCR2004-1G-12S+2XS')


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class CredentialLeakTests(TestCase):
    """A credential must never reach a log line or an error report."""

    def test_error_detail_redacts_password_mentions(self):
        router = make_router()
        adapter = adapter_for(
            router, TrapError(message='cannot log in with password lab-secret'))
        try:
            adapter.connect()
        except RouterAuthFailed as exc:
            self.assertNotIn('lab-secret', str(exc))
            self.assertNotIn('lab-secret', exc.detail or '')
        else:
            self.fail('expected RouterAuthFailed')

    def test_router_repr_has_no_credential(self):
        router = make_router()
        self.assertNotIn('lab-secret', repr(router))


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class ReadOnlyTests(TestCase):
    def setUp(self):
        self.router = make_router()
        self.api = FakeRouterOS()
        self.api.seed('/ppp/active', [
            {'name': 'rahman.k', 'address': '10.44.18.207', 'uptime': '6d04:12:33',
             'bytes-in': '1048576', 'bytes-out': '2097152', 'service': 'pppoe'},
            {'name': 'nasrin.a', 'address': '10.44.18.208', 'uptime': '02:11:04',
             'bytes-in': '512', 'bytes-out': '1024', 'service': 'pppoe'},
        ])
        self.api.seed('/ppp/secret', [
            {'name': 'rahman.k', 'service': 'pppoe', 'comment': 'ispms:sub:1'},
            {'name': 'handmade', 'service': 'pppoe', 'comment': 'added by tech at 2am'},
            {'name': 'notag', 'service': 'pppoe'},
        ])

    def test_identity(self):
        with adapter_for(self.router, self.api) as api:
            self.assertEqual(api.identity(), 'MikroTik')

    def test_resource_parsing(self):
        with adapter_for(self.router, self.api) as api:
            res = api.resource()
        self.assertEqual(res['board_name'], 'CCR2004-1G-12S+2XS')
        self.assertEqual(res['cpu_load'], 34)
        self.assertEqual(res['version'], '7.15.2 (stable)')

    def test_version_tuple(self):
        with adapter_for(self.router, self.api) as api:
            self.assertEqual(api.routeros_version(), (7, 15, 2))

    def test_version_tuple_handles_v6(self):
        api = FakeRouterOS(resource={'version': '6.49.10 (long-term)'})
        with adapter_for(self.router, api) as adapter:
            self.assertEqual(adapter.routeros_version(), (6, 49, 10))

    def test_capability_differs_by_version(self):
        v7 = FakeRouterOS(resource={'version': '7.15.2'})
        v6 = FakeRouterOS(resource={'version': '6.49.10'})
        with adapter_for(self.router, v7) as a:
            self.assertTrue(a.supports('interface_stats_v7'))
        with adapter_for(self.router, v6) as a:
            self.assertFalse(a.supports('interface_stats_v7'))

    def test_active_sessions(self):
        with adapter_for(self.router, self.api) as api:
            sessions = api.active_sessions()
        self.assertEqual(len(sessions), 2)
        self.assertEqual(sessions[0]['name'], 'rahman.k')
        self.assertEqual(sessions[0]['bytes_in'], 1048576)

    def test_list_owned_excludes_untagged(self):
        """The whole safety story depends on this."""
        with adapter_for(self.router, self.api) as api:
            owned = api.list_owned('secret')
        names = [row['name'] for row in owned['secret']]
        self.assertEqual(names, ['rahman.k'])
        self.assertNotIn('handmade', names)
        self.assertNotIn('notag', names)

    def test_no_writes_are_issued(self):
        """Phase 4 is read-only. Nothing may mutate the router."""
        with adapter_for(self.router, self.api) as api:
            api.identity()
            api.resource()
            api.active_sessions()
            api.secrets()
            api.queues()
            api.list_owned()
        self.assertEqual(self.api.writes(), [])

    def test_connection_lost_midway_is_unreachable(self):
        api = FakeRouterOS(fail_with=ConnectionClosed('gone'))
        adapter = adapter_for(self.router, api)
        adapter.connect()
        with self.assertRaises(RouterUnreachable):
            adapter.active_sessions()

    def test_trap_midway_is_rejected_not_unreachable(self):
        """A refusal is permanent — retrying will not change the answer."""
        api = FakeRouterOS(fail_with=TrapError(message='no such command'))
        adapter = adapter_for(self.router, api)
        adapter.connect()
        with self.assertRaises(RouterRejected):
            adapter.secrets()

    def test_context_manager_closes(self):
        with adapter_for(self.router, self.api):
            pass
        self.assertTrue(self.api.closed)


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class SuspendRuleTests(TestCase):
    """Static-IP suspension is only real if a firewall rule enforces the list."""

    def setUp(self):
        self.router = make_router()

    def test_missing_rule_detected(self):
        api = FakeRouterOS()
        with adapter_for(self.router, api) as adapter:
            self.assertFalse(adapter.has_suspend_rule())

    def test_present_rule_detected(self):
        api = FakeRouterOS().seed('/ip/firewall/filter', [
            {'chain': 'forward', 'src-address-list': SUSPENDED_LIST, 'action': 'drop'},
        ])
        with adapter_for(self.router, api) as adapter:
            self.assertTrue(adapter.has_suspend_rule())

    def test_disabled_rule_does_not_count(self):
        api = FakeRouterOS().seed('/ip/firewall/filter', [
            {'chain': 'forward', 'src-address-list': SUSPENDED_LIST,
             'action': 'drop', 'disabled': 'true'},
        ])
        with adapter_for(self.router, api) as adapter:
            self.assertFalse(adapter.has_suspend_rule())
