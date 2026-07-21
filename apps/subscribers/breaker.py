"""Circuit breaker for the expiry sweep.

The single most important piece of P7. Everything else in this phase makes
suspension happen; this is the part that makes it stop.

The reasoning: a sweep that wants to suspend three thousand people is almost
never describing reality. It is describing a clock skew, a timezone
conversion, a migration that wrote the wrong `billing_cycle_days`, or an
expiry backfill that ran with the wrong sign. Reality does not produce
correlated mass non-payment overnight. So a sweep above the threshold is
treated as evidence of a bug, not as work to do — it stops, records exactly
who it was about to cut and why, and asks a human.

The breaker stays on permanently. It is not a rollout tool that gets removed
once enforcement is trusted; the failure it guards against is most likely
long after rollout, when someone edits a package or backfills a column.
"""

import logging

from django.db import transaction
from django.utils import timezone

from apps.network.models import record_event

from .models import (EnforcementPolicy, Subscriber, SuspensionBatch,
                     SuspensionBatchItem)

logger = logging.getLogger(__name__)


class BatchNotActionable(Exception):
    """Raised when approving a batch that is expired, reviewed, or executed."""


def active_subscriber_count():
    return Subscriber.objects.filter(
        service_state=Subscriber.State.ACTIVE).count()


def would_trip(candidate_count, *, policy=None, active_count=None):
    """Whether this many suspensions in one sweep is too many to do unasked.

    Zero candidates never trips — an empty sweep is the normal case, and a
    threshold of zero on a fleet with no active subscribers would otherwise
    make every quiet sweep look like an emergency.
    """
    if candidate_count == 0:
        return False

    policy = policy or EnforcementPolicy.load()
    if active_count is None:
        active_count = active_subscriber_count()

    return candidate_count > policy.breaker_threshold(active_count)


@transaction.atomic
def hold_batch(subscribers, *, policy=None, active_count=None):
    """Record a batch for approval and suspend nothing.

    Snapshots each subscriber's expiry, because if the breaker tripped
    because of a date bug then the dates are the evidence an approver needs.
    """
    policy = policy or EnforcementPolicy.load()
    subscribers = list(subscribers)
    if active_count is None:
        active_count = active_subscriber_count()

    batch = SuspensionBatch.objects.create(
        candidate_count=len(subscribers),
        active_count=active_count,
        threshold=policy.breaker_threshold(active_count),
        expires_at=timezone.now() + timezone.timedelta(
            hours=policy.batch_ttl_hours),
    )

    SuspensionBatchItem.objects.bulk_create([
        SuspensionBatchItem(
            batch=batch,
            subscriber=sub,
            expires_at_snapshot=sub.expires_at,
            grace_days_snapshot=sub.grace_days,
        )
        for sub in subscribers
    ])

    record_event(
        subject=batch,
        action='breaker_tripped',
        reason=(f'{len(subscribers)} suspensions exceeded the limit of '
                f'{batch.threshold}'),
        payload={
            'candidates': len(subscribers),
            'active': active_count,
            'threshold': batch.threshold,
            'share_percent': batch.share_of_active,
        },
        succeeded=False,
    )

    logger.error(
        'CIRCUIT BREAKER: sweep would have suspended %s subscribers '
        '(%.1f%% of %s active, limit %s). Nothing suspended; batch %s awaits '
        'approval until %s.',
        len(subscribers), batch.share_of_active, active_count,
        batch.threshold, batch.pk, batch.expires_at.isoformat(),
    )

    return batch


@transaction.atomic
def approve_batch(batch, *, actor, note=''):
    """Approve a held batch and execute its suspensions.

    Re-reads each subscriber rather than trusting the snapshot: hours may
    have passed and someone in the batch may have paid in the meantime.
    Suspending a customer who paid after the batch was raised would be the
    exact harm the breaker exists to prevent.
    """
    from .services import transition

    batch = SuspensionBatch.objects.select_for_update().get(pk=batch.pk)

    if not batch.is_actionable:
        raise BatchNotActionable(
            f'Batch {batch.pk} is {batch.get_state_display().lower()} and '
            f'cannot be approved.'
        )

    now = timezone.now()
    executed = skipped = 0

    for item in batch.items.select_related('subscriber', 'subscriber__router'):
        sub = item.subscriber

        if sub.service_state != Subscriber.State.GRACE:
            item.skipped_reason = f'no longer in grace (now {sub.service_state})'
        elif sub.expires_at is None:
            item.skipped_reason = 'expiry cleared since the batch was raised'
        elif sub.suspend_at is not None and sub.suspend_at > now:
            item.skipped_reason = 'paid since the batch was raised'
        else:
            transition(sub, Subscriber.State.SUSPENDED,
                       reason='grace elapsed (batch approved)', actor=actor)
            item.executed = True

        if item.executed:
            executed += 1
        else:
            skipped += 1
        item.save(update_fields=['executed', 'skipped_reason'])

    batch.state = SuspensionBatch.State.EXECUTED
    batch.reviewed_by = actor
    batch.reviewed_at = now
    batch.review_note = note[:500]
    batch.save(update_fields=['state', 'reviewed_by', 'reviewed_at',
                              'review_note'])

    record_event(
        subject=batch, action='batch_approved', actor=actor, reason=note,
        payload={'executed': executed, 'skipped': skipped},
    )

    logger.warning('batch %s approved by %s: %s suspended, %s skipped',
                   batch.pk, actor, executed, skipped)

    return executed, skipped


@transaction.atomic
def reject_batch(batch, *, actor, note=''):
    """Reject a batch. Nothing is suspended and the reason is recorded."""
    batch = SuspensionBatch.objects.select_for_update().get(pk=batch.pk)

    if not batch.is_actionable:
        raise BatchNotActionable(
            f'Batch {batch.pk} is {batch.get_state_display().lower()} and '
            f'cannot be rejected.'
        )

    batch.state = SuspensionBatch.State.REJECTED
    batch.reviewed_by = actor
    batch.reviewed_at = timezone.now()
    batch.review_note = note[:500]
    batch.save(update_fields=['state', 'reviewed_by', 'reviewed_at',
                              'review_note'])

    record_event(subject=batch, action='batch_rejected', actor=actor,
                 reason=note)
    return batch


def expire_stale_batches():
    """Age out batches nobody acted on.

    An unapproved batch must not sit around and then execute against data
    that has moved on. Expiring it forces the next sweep to re-derive the
    candidates from current state.
    """
    stale = SuspensionBatch.objects.filter(
        state=SuspensionBatch.State.PENDING,
        expires_at__lte=timezone.now(),
    )

    expired = 0
    for batch in stale:
        batch.state = SuspensionBatch.State.EXPIRED
        batch.save(update_fields=['state'])
        record_event(subject=batch, action='batch_expired',
                     reason='not approved before the batch TTL elapsed',
                     succeeded=False)
        expired += 1

    if expired:
        logger.warning('expired %s unapproved suspension batches', expired)
    return expired
