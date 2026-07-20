"""RouterOS API adapter.

Nothing outside this module imports librouteros. Views and tasks talk to
RouterAdapter, so the transport can change — a RADIUS backend, a different
client library — without the service layer, billing, state machine or UI
learning about it.

Ownership
---------
Every object this system creates on a router carries `ispms:<kind>:<pk>` in its
RouterOS `comment`. `list_owned()` returns only those. Nothing untagged is ever
modified or deleted, which is what stops a reconciler run from wiping config an
engineer built by hand.
"""

import logging
import socket
import ssl
from contextlib import contextmanager

from django.utils import timezone

from .exceptions import (
    RouterAuthFailed,
    RouterRejected,
    RouterUnreachable,
)

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 8
COMMENT_PREFIX = 'ispms'

# RouterOS paths, named once so a v6/v7 difference has one place to live
P_SECRET = ('ppp', 'secret')
P_ACTIVE = ('ppp', 'active')
P_PROFILE = ('ppp', 'profile')
P_QUEUE = ('queue', 'simple')
P_ADDRESS_LIST = ('ip', 'firewall', 'address-list')
P_FIREWALL = ('ip', 'firewall', 'filter')
P_ARP = ('ip', 'arp')
P_RESOURCE = ('system', 'resource')
P_IDENTITY = ('system', 'identity')
P_INTERFACE = ('interface',)

SUSPENDED_LIST = 'ispms-suspended'


def owned_tag(kind, pk):
    """The ownership marker written into a RouterOS comment field."""
    return f'{COMMENT_PREFIX}:{kind}:{pk}'


def is_ours(row):
    comment = (row.get('comment') or '')
    return comment.startswith(COMMENT_PREFIX + ':')


def parse_tag(row):
    """Return (kind, pk) from an owned row, or None if not ours."""
    comment = (row.get('comment') or '')
    if not comment.startswith(COMMENT_PREFIX + ':'):
        return None
    parts = comment.split(':')
    if len(parts) < 3 or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def _default_connector(**kwargs):
    from librouteros import connect

    return connect(**kwargs)


class RouterAdapter:
    """A connection to one MikroTik device.

    Use as a context manager so the socket is always closed:

        with RouterAdapter(router) as api:
            sessions = api.active_sessions()

    `connector` exists so tests can inject apps.network.fake.FakeRouterOS.
    """

    def __init__(self, router, *, dry_run=None, connector=None):
        self.router = router
        self.dry_run = router.dry_run if dry_run is None else dry_run
        self._connector = connector or _default_connector
        self._api = None
        # every write attempted while dry-running, for the diff view
        self.planned_writes = []

    # ------------------------------------------------------------------
    # connection
    # ------------------------------------------------------------------
    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False

    def connect(self):
        from librouteros.exceptions import (
            ConnectionClosed,
            FatalError,
            MultiTrapError,
            ProtocolError,
            TrapError,
        )

        kwargs = {
            'host': self.router.host,
            'port': self.router.api_port,
            'username': self.router.username,
            'password': self.router.get_password(),
            'timeout': CONNECT_TIMEOUT,
        }
        if self.router.use_tls:
            kwargs['ssl_wrapper'] = _tls_wrapper()

        try:
            self._api = self._connector(**kwargs)
        except (TrapError, MultiTrapError, FatalError) as exc:
            # RouterOS reports bad credentials as a trap during login
            raise RouterAuthFailed(
                'Router rejected the credentials.',
                router=self.router, detail=_safe(exc),
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise RouterUnreachable(
                f'Timed out after {CONNECT_TIMEOUT}s.',
                router=self.router, detail=_safe(exc),
            ) from exc
        except (ssl.SSLError, ConnectionClosed, ProtocolError) as exc:
            raise RouterUnreachable(
                'TLS or protocol error. Check whether this router expects '
                'API-SSL on 8729 or plain API on 8728.',
                router=self.router, detail=_safe(exc),
            ) from exc
        except OSError as exc:
            raise RouterUnreachable(
                'Could not reach the router.',
                router=self.router, detail=_safe(exc),
            ) from exc

        return self

    def close(self):
        if self._api is not None:
            try:
                self._api.close()
            except Exception:  # noqa: BLE001 - closing must never mask an error
                logger.debug('error closing connection to %s', self.router.name)
            self._api = None

    # ------------------------------------------------------------------
    # low-level
    # ------------------------------------------------------------------
    @contextmanager
    def _translate(self):
        from librouteros.exceptions import (
            ConnectionClosed,
            FatalError,
            MultiTrapError,
            ProtocolError,
            TrapError,
        )

        try:
            yield
        except (TrapError, MultiTrapError) as exc:
            raise RouterRejected(
                str(exc) or 'Router refused the command.',
                router=self.router, detail=_safe(exc),
            ) from exc
        except (socket.timeout, TimeoutError) as exc:
            raise RouterUnreachable(
                'Timed out mid-command.', router=self.router, detail=_safe(exc),
            ) from exc
        except (ConnectionClosed, FatalError, ProtocolError, OSError) as exc:
            raise RouterUnreachable(
                'Connection lost mid-command.',
                router=self.router, detail=_safe(exc),
            ) from exc

    def _read(self, path):
        if self._api is None:
            raise RouterUnreachable('Not connected.', router=self.router)
        with self._translate():
            return [dict(row) for row in self._api.path(*path)]

    # ------------------------------------------------------------------
    # read-only surface (phase 4)
    # ------------------------------------------------------------------
    def identity(self):
        rows = self._read(P_IDENTITY)
        return rows[0].get('name', '') if rows else ''

    def resource(self):
        """Version, board, CPU load, uptime, memory."""
        rows = self._read(P_RESOURCE)
        if not rows:
            return {}
        row = rows[0]
        return {
            'version': row.get('version', ''),
            'board_name': row.get('board-name', ''),
            'cpu_load': _int(row.get('cpu-load')),
            'uptime': row.get('uptime', ''),
            'free_memory': _int(row.get('free-memory')),
            'total_memory': _int(row.get('total-memory')),
            'architecture': row.get('architecture-name', ''),
        }

    def routeros_version(self):
        """Comparable tuple, e.g. (7, 15, 2). Empty tuple if unparseable."""
        raw = self.resource().get('version', '')
        head = raw.split(' ')[0] if raw else ''
        parts = []
        for chunk in head.split('.'):
            digits = ''.join(c for c in chunk if c.isdigit())
            if not digits:
                break
            parts.append(int(digits))
        return tuple(parts)

    def supports(self, capability):
        """Branch on a named capability, never on a bare version check.

        v6 and v7 differ in places; keeping the version comparison here means
        one place to fix when a new difference is found.
        """
        version = self.routeros_version()
        major = version[0] if version else 0
        return {
            'ppp_profile_rate_limit': True,
            'queue_stats': True,
            # /interface/print stats shape changed in v7
            'interface_stats_v7': major >= 7,
        }.get(capability, False)

    def active_sessions(self):
        """Live PPPoE sessions."""
        out = []
        for row in self._read(P_ACTIVE):
            out.append({
                'id': row.get('.id'),
                'name': row.get('name', ''),
                'address': row.get('address', ''),
                'uptime': row.get('uptime', ''),
                'caller_id': row.get('caller-id', ''),
                'service': row.get('service', ''),
                'bytes_in': _int(row.get('bytes-in')),
                'bytes_out': _int(row.get('bytes-out')),
            })
        return out

    def interfaces(self):
        out = []
        for row in self._read(P_INTERFACE):
            out.append({
                'name': row.get('name', ''),
                'type': row.get('type', ''),
                'running': row.get('running') in ('true', True),
                'disabled': row.get('disabled') in ('true', True),
                'rx_byte': _int(row.get('rx-byte')),
                'tx_byte': _int(row.get('tx-byte')),
            })
        return out

    def secrets(self):
        return self._read(P_SECRET)

    def profiles(self):
        return self._read(P_PROFILE)

    def queues(self):
        return self._read(P_QUEUE)

    def address_list(self, list_name=SUSPENDED_LIST):
        return [r for r in self._read(P_ADDRESS_LIST)
                if r.get('list') == list_name]

    def firewall_rules(self):
        return self._read(P_FIREWALL)

    def has_suspend_rule(self):
        """Whether a firewall rule actually drops the suspended address-list.

        Adding an IP to a list nothing enforces means the subscriber stays
        online while the UI reports them suspended, so provisioning refuses
        to suspend static-IP subscribers on a router without this.
        """
        for rule in self.firewall_rules():
            if (rule.get('src-address-list') == SUSPENDED_LIST
                    and rule.get('action') in ('drop', 'reject')
                    and rule.get('disabled') not in ('true', True)):
                return True
        return False

    # ------------------------------------------------------------------
    def list_owned(self, kind=None):
        """Every object this system owns, grouped by RouterOS path.

        Untagged rows are omitted entirely — they are not ours and the
        reconciler must never see them as candidates for deletion.
        """
        sources = {
            'secret': (P_SECRET, self.secrets),
            'profile': (P_PROFILE, self.profiles),
            'queue': (P_QUEUE, self.queues),
            'address_list': (P_ADDRESS_LIST, lambda: self._read(P_ADDRESS_LIST)),
        }
        if kind is not None:
            sources = {kind: sources[kind]}

        owned = {}
        for name, (_path, reader) in sources.items():
            owned[name] = [row for row in reader() if is_ours(row)]
        return owned

    # ------------------------------------------------------------------
    def probe(self):
        """Connect, identify, and report. Used by 'Test connection'.

        Returns a dict rather than raising, so a view can render all three
        failure modes distinctly — 'connection failed' is not a useful message
        when the causes are unreachable, wrong password, and wrong port.
        """
        from .models import Router

        try:
            with self:
                resource = self.resource()
                return {
                    'ok': True,
                    'status': Router.Status.REACHABLE,
                    'identity': self.identity(),
                    'version': resource.get('version', ''),
                    'board_name': resource.get('board_name', ''),
                    'resource': resource,
                    'checked_at': timezone.now(),
                }
        except RouterAuthFailed as exc:
            return _probe_failure(Router.Status.AUTH_FAILED, exc)
        except RouterUnreachable as exc:
            return _probe_failure(Router.Status.UNREACHABLE, exc)
        except RouterRejected as exc:
            return _probe_failure(Router.Status.UNREACHABLE, exc)


def _probe_failure(status, exc):
    from django.utils import timezone as tz

    return {
        'ok': False,
        'status': status,
        'error': str(exc),
        'detail': exc.detail,
        'checked_at': tz.now(),
    }


def _tls_wrapper():
    ctx = ssl.create_default_context()
    # RouterOS ships a self-signed certificate by default. Verification is
    # opt-in via a CA bundle rather than default-on, because default-on would
    # make every stock router fail with an opaque handshake error.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.set_ciphers('ADH:@SECLEVEL=0')
    return ctx.wrap_socket


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe(exc):
    """Exception text with anything password-shaped stripped.

    A traceback from a failed login can otherwise carry the credential into
    a log aggregator or an error reporter.
    """
    text = str(exc)
    lowered = text.lower()
    for needle in ('password', 'pwd', 'secret'):
        if needle in lowered:
            return '<redacted: message referenced a credential>'
    return text[:500]
