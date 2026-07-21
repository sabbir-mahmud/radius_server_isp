"""Billing models.

Prepaid periods: a subscriber pays for a period in advance and service runs
until it ends. `Subscriber.expires_at` is therefore derived — recording a
payment extends it, and nothing else moves it except a logged manual
adjustment.

All money is Decimal. The original schema used floats for prices; that was
migrated away deliberately and must not come back.
"""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Sum
from django.utils import timezone
from django.utils.text import slugify


class Package(models.Model):
    """A service plan.

    Replaces apps.packages.Package, whose `speed` was a single integer.
    RouterOS rate limits need upload and download separately, and billing
    needs a cycle length to turn a payment into an expiry date.
    """

    name = models.CharField(max_length=100, unique=True)

    download_kbps = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text='Subscriber download rate in kbps.',
    )
    upload_kbps = models.PositiveIntegerField(
        validators=[MinValueValidator(1)],
        help_text='Subscriber upload rate in kbps.',
    )
    burst_download_kbps = models.PositiveIntegerField(null=True, blank=True)
    burst_upload_kbps = models.PositiveIntegerField(null=True, blank=True)

    price = models.DecimalField(
        max_digits=10, decimal_places=2,
        validators=[MinValueValidator(Decimal('0'))],
    )
    billing_cycle_days = models.PositiveIntegerField(
        default=30,
        validators=[MinValueValidator(1)],
        help_text='Days of service one payment buys.',
    )

    is_active = models.BooleanField(
        default=True,
        help_text='Inactive packages cannot be assigned to new subscribers.',
    )

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['download_kbps', 'name', 'id']

    def __str__(self):
        return self.name

    @property
    def profile_name(self) -> str:
        """Name of the mirrored PPP profile on each router.

        Packages are mirrored as PPP profiles and secrets point at them, so
        changing a package's speed is one profile edit per router instead of
        one edit per subscriber. See notes/phase-5-provisioning.md.
        """
        return f'ispms-{slugify(self.name)}'

    @property
    def rate_limit(self) -> str:
        """RouterOS rate-limit string.

        The format is rx/tx FROM THE ROUTER'S POINT OF VIEW: rx is what the
        subscriber uploads, tx is what they download. Reversing these ships
        everyone a fast upload and a slow download, and it gets reported as
        "the internet is slow", not as a config bug.

        Built here and only here. See test_rate_limit_direction.
        """
        return f'{self.upload_kbps}k/{self.download_kbps}k'

    @property
    def download_mbps(self) -> float:
        return self.download_kbps / 1000

    @property
    def upload_mbps(self) -> float:
        return self.upload_kbps / 1000


class Subscription(models.Model):
    """One billing period for one subscriber.

    Package and price are snapshotted, not referenced live. Raising a
    package's price must not retroactively change what a customer was billed
    last March.
    """

    subscriber = models.ForeignKey(
        'subscribers.Subscriber', on_delete=models.PROTECT,
        related_name='subscriptions')
    package = models.ForeignKey(Package, on_delete=models.PROTECT)

    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    price_charged = models.DecimalField(max_digits=10, decimal_places=2)

    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-period_start', '-id']
        indexes = [models.Index(fields=['subscriber', '-period_start'])]

    def __str__(self):
        return f'{self.subscriber_id} {self.period_start:%Y-%m-%d} → {self.period_end:%Y-%m-%d}'


class Invoice(models.Model):
    class Status(models.TextChoices):
        UNPAID = 'unpaid', 'Unpaid'
        PARTIAL = 'partial', 'Partially paid'
        PAID = 'paid', 'Paid'
        VOID = 'void', 'Void'

    number = models.CharField(max_length=30, unique=True)
    subscriber = models.ForeignKey(
        'subscribers.Subscriber', on_delete=models.PROTECT,
        related_name='invoices')
    subscription = models.ForeignKey(
        Subscription, null=True, blank=True, on_delete=models.PROTECT,
        related_name='invoices')

    issue_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField()

    subtotal = models.DecimalField(max_digits=10, decimal_places=2)
    discount = models.DecimalField(max_digits=10, decimal_places=2,
                                   default=Decimal('0'))
    total = models.DecimalField(max_digits=10, decimal_places=2)

    status = models.CharField(max_length=20, choices=Status,
                              default=Status.UNPAID)
    note = models.CharField(max_length=255, blank=True)

    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-issue_date', '-id']
        indexes = [
            models.Index(fields=['subscriber', '-issue_date']),
            models.Index(fields=['status', 'due_date']),
        ]
        permissions = [
            # Writing off money owed is a different decision from raising or
            # viewing an invoice, and belongs to whoever answers for revenue.
            ('waive_invoice', 'Can void or write off an invoice'),
        ]

    def __str__(self):
        return self.number

    @property
    def paid_amount(self):
        return self.payments.aggregate(s=Sum('amount'))['s'] or Decimal('0')

    @property
    def balance(self):
        return self.total - self.paid_amount

    @property
    def is_settled(self):
        return self.paid_amount >= self.total

    @property
    def is_overdue(self):
        return (self.status in (self.Status.UNPAID, self.Status.PARTIAL)
                and self.due_date < timezone.localdate())

    def recalculate_status(self):
        paid = self.paid_amount
        if self.status == self.Status.VOID:
            return self.status
        if paid >= self.total:
            self.status = self.Status.PAID
        elif paid > 0:
            self.status = self.Status.PARTIAL
        else:
            self.status = self.Status.UNPAID
        return self.status


class Payment(models.Model):
    """Money actually received.

    Immutable once written. Corrections are a separate adjustment entry with
    their own received_by, because this is the accountability record for cash
    handling and a collector must not be able to quietly rewrite it.
    """

    class Method(models.TextChoices):
        CASH = 'cash', 'Cash'
        BKASH = 'bkash', 'bKash'
        NAGAD = 'nagad', 'Nagad'
        BANK = 'bank', 'Bank transfer'
        ADJUSTMENT = 'adjustment', 'Adjustment'

    invoice = models.ForeignKey(
        Invoice, on_delete=models.PROTECT, related_name='payments')
    amount = models.DecimalField(
        max_digits=10, decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))])
    method = models.CharField(max_length=20, choices=Method)
    reference = models.CharField(
        max_length=100, blank=True,
        help_text='Transaction id for bKash, Nagad or a bank transfer.')

    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='payments_taken')
    received_at = models.DateTimeField(default=timezone.now)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ['-received_at', '-id']
        indexes = [
            models.Index(fields=['-received_at']),
            models.Index(fields=['received_by', '-received_at']),
        ]
        permissions = [
            # Distinct from view_payment. A collector must see payments to
            # do their job and to print a receipt; company-wide revenue,
            # every collector's daily take and the ledger position are a
            # different question and a different trust level.
            ('view_revenue_report', 'Can view revenue and reconciliation reports'),
        ]

    def __str__(self):
        return f'{self.amount} via {self.method} for {self.invoice_id}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError(
                'Payments are immutable. Record an adjustment instead.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError(
            'Payments cannot be deleted. Record a negative adjustment instead.')
