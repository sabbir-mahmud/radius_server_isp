"""Notification extension point (P7.2).

SMS is out of scope for this phase, but the moment a subscriber enters grace
is the moment a warning would be worth sending, and that moment only exists
inside the sweep. Adding the call site later means editing the sweep under
pressure; adding it now costs nothing and leaves a named seam.

So this ships as a hook that does nothing but log. Point
`SUBSCRIBER_NOTIFIER` at a dotted path when there is a gateway to call:

    SUBSCRIBER_NOTIFIER = 'myisp.sms.send_service_notice'

The handler is called as `handler(subscriber, event, **context)`.

**A failing notifier must never stop enforcement.** A dead SMS gateway is an
inconvenience; a sweep that aborts halfway because of one is an outage with
half the fleet in an inconsistent state. Every exception here is caught and
logged.
"""

import logging

from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

# event names, so a handler can switch on something stable
ENTERED_GRACE = 'entered_grace'
SUSPENDED = 'suspended'
RESTORED = 'restored'


def _handler():
    path = getattr(settings, 'SUBSCRIBER_NOTIFIER', '')
    if not path:
        return None
    try:
        return import_string(path)
    except ImportError:
        logger.exception('SUBSCRIBER_NOTIFIER=%r could not be imported', path)
        return None


def notify(subscriber, event, **context):
    """Tell the subscriber something happened to their service.

    Returns True when a handler ran, False when there was none or it failed.
    Never raises — see the module docstring.
    """
    handler = _handler()

    if handler is None:
        logger.info('notification (no handler configured): %s for %s',
                    event, subscriber.account_no)
        return False

    try:
        handler(subscriber, event, **context)
    except Exception:  # noqa: BLE001 — a bad gateway must not stop the sweep
        logger.exception('notification handler failed for %s (%s)',
                         subscriber.account_no, event)
        return False

    return True
