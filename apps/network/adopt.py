"""Adopting router objects this system did not create (P5.7).

Every ISP that installs this already has routers full of hand-made PPPoE
secrets and queues. Those objects are untagged, so the reconciler is blind to
them by design — that blindness is the safety property the whole write path
rests on. Adoption is the one, deliberate way to cross that line: it attaches
our ownership tag to an existing object so the system starts managing it.

Three rules, all of them consequences of how much damage this can do:

  * **Never automatic.** A heuristic that adopts the wrong secret hands one
    customer's connection to another customer's billing record. A human
    matches each object to a subscriber, having seen both.
  * **Show the change first.** `plan_adoption` computes what would happen and
    changes nothing, so the confirmation screen is showing the real thing
    rather than a description of it.
  * **Reversible.** Un-adopting removes the tag and leaves the object exactly
    as it was. If adoption were one-way nobody would risk using it.

Adoption writes the comment field and nothing else. It never changes a
password, a profile, or a rate limit — the next normal provisioning run does
that, and by then the object is ours and the diff is visible.
"""

import logging

from django.db import transaction

from .adapter import P_QUEUE, P_SECRET, is_ours, owned_tag
from .exceptions import RouterRejected
from .models import record_event
from .provisioning import Writer

logger = logging.getLogger(__name__)


class AdoptionError(Exception):
    """Raised when an object cannot be adopted as asked."""


def _find_row(rows, key, value):
    return next((r for r in rows if (r.get(key) or '').split('/')[0] == value),
                None)


def plan_adoption(router, pairs):
    """Work out what adopting these would do. Writes nothing.

    `pairs` is an iterable of (kind, identifier, subscriber). Returns a list
    of plan entries, each either actionable or carrying the reason it is not.
    """
    plan = []

    with router.adapter() as adapter:
        secrets = adapter.secrets()
        queues = adapter.queues()

        for kind, identifier, subscriber in pairs:
            rows = secrets if kind == 'secret' else queues
            key = 'name' if kind == 'secret' else 'target'
            row = _find_row(rows, key, identifier)

            entry = {
                'kind': kind,
                'identifier': identifier,
                'subscriber': subscriber,
                'tag': owned_tag('sub', subscriber.pk),
                'current_comment': (row or {}).get('comment', ''),
                'ok': False,
                'problem': '',
            }

            if row is None:
                entry['problem'] = (
                    f'No {kind} named "{identifier}" on {router.name} any more. '
                    f'It may have been deleted since the import report was read.')
            elif is_ours(row):
                entry['problem'] = (
                    f'Already managed by this system '
                    f'(tagged {row.get("comment")}). Nothing to adopt.')
            elif subscriber.router_id != router.pk:
                entry['problem'] = (
                    f'{subscriber} is assigned to a different router. Move '
                    f'them to {router.name} first, or adoption would point '
                    f'their billing record at a connection on another device.')
            else:
                entry['ok'] = True

            plan.append(entry)

    return plan


@transaction.atomic
def adopt(router, pairs, *, actor):
    """Tag existing router objects as ours.

    Re-plans immediately before writing rather than trusting a plan computed
    when the confirmation screen was rendered — a router can change between
    a page load and a click, and adopting a secret that has since been
    reassigned is exactly the mistake this module exists to avoid.
    """
    plan = plan_adoption(router, pairs)

    blocked = [e for e in plan if not e['ok']]
    if blocked:
        raise AdoptionError(
            'Nothing was adopted. ' + ' '.join(e['problem'] for e in blocked))

    adopted = []

    with router.adapter() as adapter:
        if adapter.dry_run:
            raise RouterRejected(
                f'{router.name} is in dry-run, so the ownership tag would not '
                f'actually be written. Adoption on a dry-run router would '
                f'report success and change nothing.',
                router=router,
            )

        writer = Writer(adapter)
        secrets = adapter.secrets()
        queues = adapter.queues()

        for entry in plan:
            rows = secrets if entry['kind'] == 'secret' else queues
            key = 'name' if entry['kind'] == 'secret' else 'target'
            row = _find_row(rows, key, entry['identifier'])
            path = P_SECRET if entry['kind'] == 'secret' else P_QUEUE

            writer.update(path, row['.id'], comment=entry['tag'])

            subscriber = entry['subscriber']
            subscriber.sync_state = subscriber.Sync.PENDING
            subscriber.save(update_fields=['sync_state', 'updated'])

            record_event(
                subject=subscriber, action='adopted', actor=actor,
                reason=f'{entry["kind"]} "{entry["identifier"]}" on {router.name}',
                payload={'kind': entry['kind'],
                         'identifier': entry['identifier'],
                         'previous_comment': entry['current_comment'],
                         'tag': entry['tag']},
            )
            adopted.append(entry)

    logger.warning('%s adopted %s objects on %s', actor, len(adopted),
                   router.name)
    return adopted


@transaction.atomic
def unadopt(router, kind, identifier, subscriber, *, actor, reason=''):
    """Release an object: remove our tag, change nothing else.

    Restores the comment we found before adopting when we recorded one, so
    un-adopting really does leave the router as it was rather than leaving
    an empty comment where an engineer's note used to be.
    """
    with router.adapter() as adapter:
        writer = Writer(adapter)
        rows = adapter.secrets() if kind == 'secret' else adapter.queues()
        key = 'name' if kind == 'secret' else 'target'
        row = _find_row(rows, key, identifier)

        if row is None:
            raise AdoptionError(
                f'No {kind} "{identifier}" on {router.name}.')
        if not is_ours(row):
            raise AdoptionError(
                f'{kind} "{identifier}" is not managed by this system, so '
                f'there is nothing to release.')

        previous = _previous_comment(subscriber, kind, identifier)
        path = P_SECRET if kind == 'secret' else P_QUEUE
        writer.update(path, row['.id'], comment=previous)

    subscriber.sync_state = subscriber.Sync.PENDING
    subscriber.save(update_fields=['sync_state', 'updated'])

    record_event(
        subject=subscriber, action='unadopted', actor=actor,
        reason=reason or f'{kind} "{identifier}" on {router.name}',
        payload={'kind': kind, 'identifier': identifier,
                 'restored_comment': previous},
    )
    return previous


def _previous_comment(subscriber, kind, identifier):
    """The comment the object carried before we adopted it, if we know it."""
    from .models import ServiceEvent

    event = (ServiceEvent.objects
             .for_subject(subscriber)
             .filter(action='adopted')
             .order_by('-created_at')
             .first())

    if event is None:
        return ''

    payload = event.payload or {}
    if (payload.get('kind') == kind
            and payload.get('identifier') == identifier):
        return payload.get('previous_comment', '')
    return ''
