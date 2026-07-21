"""Billing reports (P6.5, P6.6).

These are the queries an ISP actually runs a business on: who owes money,
where to send a collector tomorrow, how much each collector took, and
whether the ledger agrees with the payments table.

All money arithmetic stays in Decimal and is aggregated in the database.
`Invoice.balance` is a Python property, so sorting or filtering by it in
Python would mean loading every unpaid invoice — fine at fifty subscribers
and useless at five thousand. Every report here annotates the balance in SQL
instead.
"""

from decimal import Decimal

from django.db.models import Count, DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.utils import timezone

from apps.subscribers.models import Subscriber

from .models import Invoice, Payment

ZERO = Value(Decimal('0'), output_field=DecimalField(max_digits=12,
                                                     decimal_places=2))


def with_balance(queryset=None):
    """Invoices annotated with what is actually still owed on them.

    Coalesce because an invoice with no payments aggregates to NULL, and
    `total - NULL` is NULL — which sorts unpredictably and silently drops
    the very invoices nobody has paid anything towards.
    """
    queryset = queryset if queryset is not None else Invoice.objects.all()
    return queryset.annotate(
        paid=Coalesce(Sum('payments__amount'), ZERO),
    ).annotate(
        owed=F('total') - F('paid'),
    )


def arrears(*, min_amount=None):
    """Who owes what, most overdue money first.

    Sorted by amount rather than by age: a collector's day is better spent
    on one large debt than on five small ones, and the list is read top-down
    when planning a round.
    """
    queryset = with_balance(
        Invoice.objects
        .filter(status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIAL])
        .select_related('subscriber', 'subscriber__pop',
                        'subscriber__package')
    ).filter(owed__gt=0).order_by('-owed', 'due_date')

    if min_amount is not None:
        queryset = queryset.filter(owed__gte=Decimal(min_amount))

    return queryset


OPEN_STATUSES = [Invoice.Status.UNPAID, Invoice.Status.PARTIAL]


def _outstanding(invoices):
    """Total still owed across a set of invoices.

    Two queries rather than one, deliberately. Aggregating `Sum('total')`
    across a join to payments counts an invoice once per payment against it,
    so a partially-paid invoice inflates the billed figure. Summing the two
    sides separately is the only form that stays correct.
    """
    billed = invoices.aggregate(s=Coalesce(Sum('total'), ZERO))['s']
    paid = Payment.objects.filter(invoice__in=invoices).aggregate(
        s=Coalesce(Sum('amount'), ZERO))['s']
    return billed - paid


def arrears_summary():
    today = timezone.localdate()
    open_invoices = Invoice.objects.filter(status__in=OPEN_STATUSES)

    return {
        'outstanding': _outstanding(open_invoices),
        'invoices': open_invoices.count(),
        'overdue': _outstanding(open_invoices.filter(due_date__lt=today)),
    }


def _owed_per_subscriber():
    """{subscriber_id: amount still owed}, in two aggregate queries.

    Same reason as _outstanding: billed and paid cannot be summed in one
    query without the join to payments double-counting the invoice total.
    """
    open_invoices = Invoice.objects.filter(status__in=OPEN_STATUSES)

    billed = dict(
        open_invoices.values_list('subscriber_id')
        .annotate(s=Coalesce(Sum('total'), ZERO))
        .values_list('subscriber_id', 's'))

    paid = dict(
        Payment.objects.filter(invoice__in=open_invoices)
        .values_list('invoice__subscriber_id')
        .annotate(s=Coalesce(Sum('amount'), ZERO))
        .values_list('invoice__subscriber_id', 's'))

    return {
        subscriber_id: amount - paid.get(subscriber_id, Decimal('0'))
        for subscriber_id, amount in billed.items()
    }


def collection_sheet(*, days=7):
    """Subscribers to visit in the next N days, grouped by POP.

    Grouped by POP because that is how a round is actually driven — one
    person covers one area, and a list sorted by date sends them back and
    forth across the city.
    """
    horizon = timezone.now() + timezone.timedelta(days=days)

    subscribers = (Subscriber.objects
                   .select_related('pop', 'package', 'router')
                   .filter(expires_at__isnull=False, expires_at__lte=horizon)
                   .exclude(service_state=Subscriber.State.TERMINATED)
                   .order_by('pop__name', 'expires_at', 'account_no'))

    owed_by_subscriber = _owed_per_subscriber()

    groups = {}
    for subscriber in subscribers:
        pop = subscriber.pop.name if subscriber.pop else 'Unassigned'
        groups.setdefault(pop, []).append({
            'subscriber': subscriber,
            'owed': owed_by_subscriber.get(subscriber.pk, Decimal('0')),
        })

    return [
        {'pop': pop,
         'rows': rows,
         'total': sum((r['owed'] for r in rows), Decimal('0'))}
        for pop, rows in sorted(groups.items())
    ]


def collector_summary(*, date=None):
    """What each collector took in on a given day. Cash accountability.

    The number a manager reconciles against the money physically handed
    over at the end of a round.
    """
    date = date or timezone.localdate()
    start = timezone.make_aware(
        timezone.datetime.combine(date, timezone.datetime.min.time()))
    end = start + timezone.timedelta(days=1)

    return (Payment.objects
            .filter(received_at__gte=start, received_at__lt=end)
            .values('received_by__id', 'received_by__email',
                    'received_by__first_name', 'received_by__last_name')
            .annotate(
                total=Coalesce(Sum('amount'), ZERO),
                count=Count('pk'),
                cash=Coalesce(
                    Sum('amount', filter=Q(method=Payment.Method.CASH)), ZERO),
                digital=Coalesce(
                    Sum('amount', filter=Q(method__in=[
                        Payment.Method.BKASH, Payment.Method.NAGAD,
                        Payment.Method.BANK])), ZERO),
            )
            .order_by('-total'))


def revenue_by_month(*, months=12):
    since = timezone.now() - timezone.timedelta(days=31 * months)

    return (Payment.objects
            .filter(received_at__gte=since)
            .annotate(month=TruncMonth('received_at'))
            .values('month')
            .annotate(total=Coalesce(Sum('amount'), ZERO), count=Count('pk'))
            .order_by('-month'))


def revenue_by_package(*, days=30):
    since = timezone.now() - timezone.timedelta(days=days)

    return (Payment.objects
            .filter(received_at__gte=since)
            .values('invoice__subscriber__package__name')
            .annotate(total=Coalesce(Sum('amount'), ZERO), count=Count('pk'))
            .order_by('-total'))


def revenue_by_pop(*, days=30):
    since = timezone.now() - timezone.timedelta(days=days)

    return (Payment.objects
            .filter(received_at__gte=since)
            .values('invoice__subscriber__pop__name')
            .annotate(total=Coalesce(Sum('amount'), ZERO), count=Count('pk'))
            .order_by('-total'))


def ledger_reconciliation(*, days=30):
    """Do the billing screens and the accounting screens agree?

    They are two tables written by two code paths, and when they drift the
    usual cause is a payment recorded while ledger posting failed. Staff
    notice the disagreement long before anyone notices the cause, and then
    stop trusting both screens — so this surfaces the gap directly rather
    than leaving it to be discovered.
    """
    from apps.accountants.models import Earning

    since = timezone.now() - timezone.timedelta(days=days)

    payments_total = Payment.objects.filter(
        received_at__gte=since).aggregate(s=Coalesce(Sum('amount'), ZERO))['s']

    # Earning holds manual entries too, so only the generated ones are
    # comparable — they are the rows post_to_ledger writes.
    generated = Earning.objects.filter(
        created_at__gte=since, earning_details__startswith='Payment ')
    ledger_total = generated.aggregate(
        s=Coalesce(Sum('earning_amount'), Value(0)))['s'] or 0

    ledger_total = Decimal(ledger_total)
    difference = payments_total - ledger_total

    return {
        'days': days,
        'payments_total': payments_total,
        'ledger_total': ledger_total,
        'difference': difference,
        'balanced': abs(difference) < Decimal('1'),
        'payment_count': Payment.objects.filter(received_at__gte=since).count(),
        'ledger_count': generated.count(),
    }
