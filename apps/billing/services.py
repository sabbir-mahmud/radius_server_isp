"""Billing service layer.

Two policy questions were left open in the PRD and are answered here with
settings, so an operator can change them without touching code:

    BILLING_ANCHOR            'rolling' (default) | 'calendar'
    BILLING_PARTIAL_RESTORES  False (default)

**Rolling** extends from the later of now and the current expiry, so a
subscriber who pays early keeps the days they already bought. **Calendar**
bills to a fixed day of the month, which makes collection rounds predictable
but is more work to reason about across month lengths.

**Partial payments do not restore service by default.** Restoring on a part
payment is a business decision with real revenue consequences, and the safer
default is the one that does not silently give away service. Set
BILLING_PARTIAL_RESTORES = True to change it.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from apps.network.models import record_event
from apps.subscribers import notifications
from apps.subscribers.models import Subscriber
from apps.subscribers.notifications import notify
from apps.subscribers.services import transition

from .models import Invoice, Payment, Subscription

logger = logging.getLogger(__name__)

DEFAULT_DUE_DAYS = 7
INVOICE_LEAD_DAYS = 5


def _anchor():
    return getattr(settings, 'BILLING_ANCHOR', 'rolling')


def _partial_restores():
    return getattr(settings, 'BILLING_PARTIAL_RESTORES', False)


# ----------------------------------------------------------------------
# invoice numbering
# ----------------------------------------------------------------------
def next_invoice_number(*, year=None):
    """Sequential per year, gapless. Generated inside the caller's transaction.

    Gaps in invoice numbers are an accounting problem, so this derives the
    next value from the current maximum under a row lock rather than using a
    counter that could drift.
    """
    year = year or timezone.localdate().year
    prefix = f'ISP-{year}-'

    last = (Invoice.objects
            .select_for_update()
            .filter(number__startswith=prefix)
            .aggregate(m=Max('number'))['m'])

    seq = int(last.rsplit('-', 1)[1]) + 1 if last else 1
    return f'{prefix}{seq:06d}'


# ----------------------------------------------------------------------
# periods
# ----------------------------------------------------------------------
def next_period(subscriber, *, start=None):
    """The billing period a new invoice would cover."""
    now = timezone.now()
    cycle = subscriber.package.billing_cycle_days

    if start is None:
        # Extend from the later of now and current expiry. Extending from now
        # would silently steal the days a subscriber who paid early had left.
        start = max(now, subscriber.expires_at or now)

    if _anchor() == 'calendar':
        local = timezone.localtime(start)
        month = local.month + 1
        year = local.year + (month > 12)
        month = month - 12 if month > 12 else month
        end = local.replace(year=year, month=month)
    else:
        end = start + timedelta(days=cycle)

    return start, end


@transaction.atomic
def create_invoice(subscriber, *, actor=None, discount=Decimal('0'), note=''):
    """Raise an invoice for the subscriber's next period."""
    package = subscriber.package
    start, end = next_period(subscriber)

    subscription = Subscription.objects.create(
        subscriber=subscriber,
        package=package,
        period_start=start,
        period_end=end,
        price_charged=package.price,
    )

    subtotal = package.price
    invoice = Invoice.objects.create(
        number=next_invoice_number(),
        subscriber=subscriber,
        subscription=subscription,
        due_date=timezone.localdate() + timedelta(days=DEFAULT_DUE_DAYS),
        subtotal=subtotal,
        discount=discount,
        total=subtotal - discount,
        note=note,
    )

    record_event(subject=subscriber, action='invoice_created', actor=actor,
                 reason=invoice.number,
                 payload={'total': str(invoice.total),
                          'period_end': end.isoformat()})
    return invoice


# ----------------------------------------------------------------------
# payments
# ----------------------------------------------------------------------
@transaction.atomic
def record_payment(invoice, *, amount, method, actor, reference='', note=''):
    """Record money received and, if the invoice is settled, extend service.

    Returns (payment, restored) so the UI can tell the collector whether the
    subscriber is actually back online or just partly paid up.
    """
    amount = Decimal(amount)

    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)

    payment = Payment.objects.create(
        invoice=invoice, amount=amount, method=method,
        reference=reference, received_by=actor, note=note,
    )

    invoice.recalculate_status()
    invoice.save(update_fields=['status'])

    subscriber = invoice.subscriber
    restored = False

    if invoice.is_settled or (_partial_restores() and invoice.paid_amount > 0):
        restored = extend_service(subscriber, invoice.subscription, actor=actor)

    record_event(
        subject=subscriber, action='payment', actor=actor,
        reason=f'{method} {reference}'.strip(),
        payload={'amount': str(amount), 'method': method,
                 'invoice': invoice.number,
                 'invoice_status': invoice.status,
                 'restored': restored},
    )
    return payment, restored


def extend_service(subscriber, subscription=None, *, actor=None):
    """Move expires_at forward and bring the subscriber back if needed."""
    now = timezone.now()

    if subscription is not None:
        subscriber.expires_at = subscription.period_end
    else:
        base = max(now, subscriber.expires_at or now)
        subscriber.expires_at = base + timedelta(
            days=subscriber.package.billing_cycle_days)

    subscriber.save(update_fields=['expires_at', 'updated'])

    if subscriber.service_state in (Subscriber.State.PENDING,
                                    Subscriber.State.GRACE,
                                    Subscriber.State.SUSPENDED):
        # priority=True puts the router work on the priority queue. A
        # collector is standing at the customer's door; this must not sit
        # behind an hour of queued bulk reconciliation.
        transition(subscriber, Subscriber.State.ACTIVE,
                   reason='payment received', actor=actor, priority=True)
        notify(subscriber, notifications.RESTORED,
               expires_at=subscriber.expires_at)
        return True
    return False


@transaction.atomic
def void_invoice(invoice, *, actor, reason):
    if invoice.payments.exists():
        raise ValueError(
            'An invoice with payments against it cannot be voided. '
            'Record a negative adjustment instead.')
    invoice.status = Invoice.Status.VOID
    invoice.note = reason[:255]
    invoice.save(update_fields=['status', 'note'])
    record_event(subject=invoice.subscriber, action='invoice_voided',
                 actor=actor, reason=reason)
    return invoice


# ----------------------------------------------------------------------
# scheduled generation
# ----------------------------------------------------------------------
def subscribers_due_for_invoice(*, lead_days=INVOICE_LEAD_DAYS):
    """Auto-renew subscribers approaching period end with nothing raised yet."""
    horizon = timezone.now() + timedelta(days=lead_days)

    return (Subscriber.objects
            .select_related('package')
            .filter(auto_renew=True, expires_at__isnull=False,
                    expires_at__lte=horizon)
            .exclude(service_state=Subscriber.State.TERMINATED)
            .exclude(
                # idempotence: nothing raised covering the coming period
                Q(invoices__status__in=[Invoice.Status.UNPAID,
                                        Invoice.Status.PARTIAL])
                & Q(invoices__subscription__period_end__gt=F('expires_at'))
            )
            .distinct())


def generate_invoices(*, lead_days=INVOICE_LEAD_DAYS):
    created = []
    for subscriber in subscribers_due_for_invoice(lead_days=lead_days):
        try:
            created.append(create_invoice(subscriber))
        except Exception:  # noqa: BLE001 - one bad row must not stop the run
            logger.exception('invoice generation failed for %s', subscriber.pk)
    return created


# ----------------------------------------------------------------------
# ledger
# ----------------------------------------------------------------------
def post_to_ledger(payment):
    """Mirror a payment into the accountants ledger.

    Without this the billing screens and the accounting screens disagree and
    staff stop trusting both.
    """
    from apps.accountants.models import Earning

    return Earning.objects.create(
        earning_details=(
            f'Payment {payment.invoice.number} — '
            f'{payment.invoice.subscriber.name} '
            f'({payment.get_method_display()})'
        )[:500],
        earning_amount=int(payment.amount),
    )
