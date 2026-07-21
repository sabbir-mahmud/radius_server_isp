"""Reconciliation.

Direct API means we push config and the router keeps it indefinitely. The two
drift: a push fails midway, a technician edits WinBox at 2am, a router is
restored from an old backup.

Left alone, drift means a subscriber who paid stays cut off, or — worse for the
business — one who stopped paying stays online for months.

The policy is asymmetric on purpose. Drift is healed automatically when the
direction is unambiguous, and escalated to a human when it is not:

    should be suspended, is active   -> revenue loss     -> heal, log
    should be active, is suspended   -> customer harm    -> heal, ALERT
    speed does not match package     -> moderate         -> heal
    owned object, no subscriber      -> ambiguous        -> FLAG, never delete
    untagged object                  -> not ours         -> ignore entirely
"""

import logging
from dataclasses import dataclass, field

from django.utils import timezone

from .adapter import P_QUEUE, P_SECRET, is_ours, parse_tag
from .exceptions import RouterError
from .models import record_event
from .provisioning import Writer, ensure_pppoe_secret, ensure_queue

logger = logging.getLogger(__name__)


@dataclass
class ReconcileReport:
    router: str
    checked: int = 0
    healed: list = field(default_factory=list)
    flagged: list = field(default_factory=list)
    ignored_untagged: int = 0
    error: str = ''

    def as_dict(self):
        return {
            'router': self.router,
            'checked': self.checked,
            'healed': self.healed,
            'flagged': self.flagged,
            'ignored_untagged': self.ignored_untagged,
            'error': self.error,
        }

    @property
    def needs_attention(self):
        return bool(self.flagged or self.error)


def reconcile(router, *, heal=True):
    """Diff one router against desired state and converge it."""
    from apps.subscribers.models import Subscriber

    report = ReconcileReport(router=router.name)

    try:
        with router.adapter() as adapter:
            writer = Writer(adapter)

            secrets = adapter.secrets()
            queues = adapter.queues()

            report.ignored_untagged = sum(
                1 for row in secrets + queues if not is_ours(row))

            owned_rows = {}
            for row in secrets:
                tag = parse_tag(row)
                if tag and tag[0] == 'sub':
                    owned_rows.setdefault(tag[1], {})['secret'] = row
            for row in queues:
                tag = parse_tag(row)
                if tag and tag[0] == 'sub':
                    owned_rows.setdefault(tag[1], {})['queue'] = row

            subscribers = {
                s.pk: s for s in Subscriber.objects
                .select_related('package')
                .filter(router=router)
                .exclude(service_state=Subscriber.State.TERMINATED)
            }

            # --- objects on the router with no matching subscriber -------
            for pk, rows in owned_rows.items():
                if pk in subscribers:
                    continue
                # Never auto-delete. An owned object with no subscriber is
                # what a bad migration looks like, and deleting it would
                # destroy a real customer's service to tidy up a mistake.
                report.flagged.append({
                    'kind': 'orphan',
                    'subscriber_id': pk,
                    'objects': sorted(rows.keys()),
                    'note': 'On the router but not in the database. '
                            'Needs a human — never auto-deleted.',
                })

            # --- subscribers whose router state is wrong -----------------
            for pk, subscriber in subscribers.items():
                report.checked += 1
                rows = owned_rows.get(pk, {})
                drift = _detect(subscriber, rows)
                if not drift:
                    continue

                if not heal:
                    report.flagged.append({'kind': drift['kind'],
                                           'subscriber_id': pk,
                                           'note': drift['note']})
                    continue

                try:
                    if subscriber.connection_type == Subscriber.Connection.PPPOE:
                        ensure_pppoe_secret(adapter, writer, subscriber)
                    else:
                        ensure_queue(adapter, writer, subscriber)
                except RouterError as exc:
                    report.flagged.append({
                        'kind': 'heal_failed', 'subscriber_id': pk,
                        'note': str(exc)[:200]})
                    continue

                report.healed.append({
                    'kind': drift['kind'],
                    'subscriber_id': pk,
                    'severity': drift['severity'],
                    'note': drift['note'],
                })

                record_event(
                    subject=subscriber, action='reconcile',
                    reason=drift['note'], succeeded=True,
                    payload={'router': router.name, 'kind': drift['kind'],
                             'severity': drift['severity']},
                )

                if drift['severity'] == 'customer_harm':
                    # a paying customer was offline — this must be loud
                    logger.error(
                        'DRIFT: paying subscriber %s was suspended on %s and '
                        'has been restored', subscriber.account_no, router.name)

    except RouterError as exc:
        report.error = str(exc)[:200]

    if report.needs_attention:
        logger.warning('reconcile %s: %s flagged, %s healed',
                       router.name, len(report.flagged), len(report.healed))

    router.last_reconciled_at = timezone.now()
    router.save(update_fields=['last_reconciled_at'])
    return report


def _detect(subscriber, rows):
    """What is wrong with this subscriber's router state, if anything."""
    from apps.subscribers.models import Subscriber

    is_pppoe = subscriber.connection_type == Subscriber.Connection.PPPOE
    row = rows.get('secret' if is_pppoe else 'queue')

    if row is None:
        return {
            'kind': 'missing',
            'severity': ('customer_harm' if subscriber.is_online_eligible
                         else 'revenue_loss'),
            'note': 'No matching object on the router.',
        }

    if is_pppoe:
        disabled = row.get('disabled') in ('true', True, 'yes')
        should_be_disabled = not subscriber.is_online_eligible

        if disabled and not should_be_disabled:
            return {
                'kind': 'wrongly_suspended',
                'severity': 'customer_harm',
                'note': 'Active subscriber was disabled on the router.',
            }
        if not disabled and should_be_disabled:
            return {
                'kind': 'wrongly_active',
                'severity': 'revenue_loss',
                'note': 'Suspended subscriber was enabled on the router.',
            }
        if row.get('profile') != subscriber.package.profile_name:
            return {
                'kind': 'wrong_package',
                'severity': 'moderate',
                'note': f'Profile is {row.get("profile")!r}, '
                        f'expected {subscriber.package.profile_name!r}.',
            }
    else:
        if row.get('max-limit') != subscriber.package.rate_limit:
            return {
                'kind': 'wrong_speed',
                'severity': 'moderate',
                'note': f'Queue limit is {row.get("max-limit")!r}, '
                        f'expected {subscriber.package.rate_limit!r}.',
            }

    return None
