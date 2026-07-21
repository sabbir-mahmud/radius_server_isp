"""An in-memory RouterOS stand-in.

There is no MikroTik hardware in CI, and there will not be one on most
contributors' desks. Everything in phases 4-7 therefore has to be testable
against a double, or it will not be tested at all.

This mimics the shape of librouteros' Api/Path objects closely enough that
RouterAdapter cannot tell the difference: the same `.path(*parts)` call, the
same iteration yielding dicts with `.id` keys, the same add/update/remove, and
the same TrapError for refusals.

It is a test double, not a RouterOS emulator. It does not validate rate-limit
syntax, enforce referential integrity between secrets and profiles, or model
session behaviour. Anything depending on real RouterOS semantics still needs
verification against hardware — see notes/phase-4-router-readonly.md.
"""

import itertools

from librouteros.exceptions import ConnectionClosed, FatalError, TrapError

DEFAULT_RESOURCE = {
    'uptime': '6d04:12:33',
    'version': '7.15.2 (stable)',
    'board-name': 'CCR2004-1G-12S+2XS',
    'cpu-load': '34',
    'free-memory': '858993459',
    'total-memory': '1073741824',
    'architecture-name': 'arm64',
}


class FakePath:
    def __init__(self, api, key):
        self._api = api
        self._key = key

    # --- read ---------------------------------------------------------
    def __iter__(self):
        self._api._record('read', self._key)
        self._api._maybe_fail()
        return iter(list(self._api.store.get(self._key, [])))

    # --- write --------------------------------------------------------
    def add(self, **kwargs):
        self._api._record('add', self._key, kwargs)
        self._api._maybe_fail()

        rows = self._api.store.setdefault(self._key, [])

        # RouterOS rejects a duplicate PPP secret name
        if self._key == '/ppp/secret':
            name = kwargs.get('name')
            if any(r.get('name') == name for r in rows):
                raise TrapError(message=f'entry with name "{name}" already exists')

        row = dict(kwargs)
        row['.id'] = f'*{next(self._api._ids):X}'
        rows.append(row)
        return row['.id']

    def update(self, **kwargs):
        self._api._record('update', self._key, kwargs)
        self._api._maybe_fail()

        target = kwargs.get('.id')
        for row in self._api.store.get(self._key, []):
            if row.get('.id') == target:
                row.update({k: v for k, v in kwargs.items() if k != '.id'})
                return
        raise TrapError(message='no such item')

    def remove(self, *ids):
        self._api._record('remove', self._key, {'ids': list(ids)})
        self._api._maybe_fail()

        rows = self._api.store.get(self._key, [])
        remaining = [r for r in rows if r.get('.id') not in ids]
        if len(remaining) == len(rows) and ids:
            raise TrapError(message='no such item')
        self._api.store[self._key] = remaining


class FakeRouterOS:
    """Stands in for librouteros' Api.

    fail_with lets a test simulate a router that accepts the connection and
    then dies mid-call, which is the case that leaves DB and router out of
    sync and is the whole reason the reconciler exists.
    """

    def __init__(self, store=None, resource=None, fail_with=None):
        self.store = store if store is not None else {}
        self.resource = {**DEFAULT_RESOURCE, **(resource or {})}
        self.store.setdefault('/system/resource', [self.resource])
        self.store.setdefault('/system/identity', [{'name': 'MikroTik'}])
        self.fail_with = fail_with
        self.calls = []
        self.closed = False
        self._ids = itertools.count(1)

    def path(self, *parts):
        return FakePath(self, '/' + '/'.join(parts))

    def close(self):
        self.closed = True

    # --- test helpers -------------------------------------------------
    def _record(self, op, key, payload=None):
        self.calls.append({'op': op, 'path': key, 'payload': payload})

    def _maybe_fail(self):
        if self.fail_with is not None:
            raise self.fail_with

    def rows(self, key):
        return self.store.get(key, [])

    def writes(self):
        return [c for c in self.calls if c['op'] in ('add', 'update', 'remove')]

    def seed(self, key, rows):
        target = self.store.setdefault(key, [])
        for row in rows:
            row = dict(row)
            row.setdefault('.id', f'*{next(self._ids):X}')
            target.append(row)
        return self

    def connect_session(self, name, address, **extra):
        """Put a live PPPoE session in /ppp/active.

        Suspension is only real once the session is gone, so testing it at
        all requires a session to exist first. Note the limit: this models
        the session *table*, not session behaviour — the fake will never
        tell us whether RouterOS actually tears down the connection.
        """
        self.seed('/ppp/active', [{
            'name': name, 'address': address, 'service': 'pppoe',
            'uptime': '1h20m', **extra,
        }])
        return self


def fake_connector(api):
    """Build a connector callable RouterAdapter can be handed in tests."""

    def _connect(**kwargs):
        if isinstance(api, Exception):
            raise api
        return api

    return _connect


__all__ = [
    'FakeRouterOS', 'FakePath', 'fake_connector',
    'TrapError', 'FatalError', 'ConnectionClosed',
]
