"""Typed router errors.

librouteros raises TrapError for everything from "bad password" to "that
object does not exist", so the service layer cannot tell a retryable failure
from a permanent one. These translate that into decisions callers can act on:

    RouterUnreachable  -> transient, retry with backoff
    RouterAuthFailed   -> permanent until credentials change, do not retry
    RouterRejected     -> the router said no; retrying will not change its mind
    RouterUnsupported  -> this RouterOS version lacks the capability
"""


class RouterError(Exception):
    """Base for anything that went wrong talking to a router."""

    def __init__(self, message, *, router=None, detail=None):
        self.router = router
        self.detail = detail
        super().__init__(message)


class RouterUnreachable(RouterError):
    """Network-level failure: timeout, refused, DNS, TLS handshake."""


class RouterAuthFailed(RouterError):
    """Credentials rejected, or the API user lacks the needed policy."""


class RouterRejected(RouterError):
    """RouterOS accepted the connection but refused the command."""


class RouterUnsupported(RouterError):
    """The command or field is not available on this RouterOS version."""


class RouterBusy(RouterError):
    """Too much work is already queued against this device right now.

    Transient and self-correcting: the caller waits and tries again. Exists
    because a CCR under a bulk provisioning run will happily accept API
    calls until its CPU is saturated and live customer traffic suffers —
    the device does not protect itself, so we do.
    """


class DryRunBlocked(RouterError):
    """A write was attempted on a router in dry-run mode.

    Not an error condition — raised only when a caller explicitly demands a
    real write. Normal dry-run writes are recorded and skipped silently.
    """
