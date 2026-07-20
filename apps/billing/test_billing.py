from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.network.models import Router
from apps.subscribers.models import Subscriber

from .models import Invoice, Package, Payment
from .services import (
    create_invoice,
    extend_service,
    generate_invoices,
    next_invoice_number,
    post_to_ledger,
    record_payment,
    void_invoice,
)

User = get_user_model()
TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY)
class BillingTestCase(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user('collector@x.com', 'pw-Str0ng!23')
        self.router = Router.objects.create(
            name='r1', host='10.0.0.1', username='api')
        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=2000,
            price=Decimal('1200.00'), billing_cycle_days=30)
        self.sub = Subscriber.objects.create(
            account_no='1001', name='Kamrul', phone='017', address='Dhaka',
            connection_type=Subscriber.Connection.PPPOE,
            pppoe_username='kamrul', router=self.router, package=self.package,
            service_state=Subscriber.State.ACTIVE,
            expires_at=timezone.now() + timedelta(days=10),
        )


class MoneyTests(BillingTestCase):
    def test_all_money_is_decimal(self):
        invoice = create_invoice(self.sub)
        self.assertIsInstance(invoice.total, Decimal)
        self.assertIsInstance(self.package.price, Decimal)

    def test_no_float_rounding_error(self):
        """Amounts chosen to expose float arithmetic if it crept back in."""
        package = Package.objects.create(
            name='Odd', download_kbps=1000, upload_kbps=1000,
            price=Decimal('0.10'), billing_cycle_days=30)
        self.sub.package = package
        self.sub.save()

        invoice = create_invoice(self.sub)
        for _ in range(3):
            Payment.objects.create(invoice=invoice, amount=Decimal('0.01'),
                                   method=Payment.Method.CASH,
                                   received_by=self.actor)
        self.assertEqual(invoice.paid_amount, Decimal('0.03'))
        self.assertEqual(invoice.balance, Decimal('0.07'))


class ExpiryExtensionTests(BillingTestCase):
    def test_paying_early_preserves_remaining_days(self):
        """Extending from now would silently steal days already bought."""
        original = self.sub.expires_at
        invoice = create_invoice(self.sub)
        record_payment(invoice, amount=self.package.price,
                       method=Payment.Method.CASH, actor=self.actor)

        self.sub.refresh_from_db()
        expected = original + timedelta(days=30)
        self.assertAlmostEqual(
            self.sub.expires_at.timestamp(), expected.timestamp(), delta=5)

    def test_paying_late_extends_from_now(self):
        self.sub.expires_at = timezone.now() - timedelta(days=20)
        self.sub.service_state = Subscriber.State.SUSPENDED
        self.sub.save()

        invoice = create_invoice(self.sub)
        record_payment(invoice, amount=self.package.price,
                       method=Payment.Method.CASH, actor=self.actor)

        self.sub.refresh_from_db()
        expected = timezone.now() + timedelta(days=30)
        self.assertAlmostEqual(
            self.sub.expires_at.timestamp(), expected.timestamp(), delta=5)

    def test_extension_crosses_month_boundary(self):
        self.sub.expires_at = timezone.now().replace(month=1, day=25)
        self.sub.save()
        extend_service(self.sub)
        self.sub.refresh_from_db()
        self.assertIsNotNone(self.sub.expires_at)

    def test_null_expiry_extends_from_now(self):
        self.sub.expires_at = None
        self.sub.save()
        extend_service(self.sub)
        self.sub.refresh_from_db()
        self.assertGreater(self.sub.expires_at, timezone.now())


class PaymentTests(BillingTestCase):
    def test_full_payment_settles_and_restores(self):
        self.sub.service_state = Subscriber.State.SUSPENDED
        self.sub.save()

        invoice = create_invoice(self.sub)
        payment, restored = record_payment(
            invoice, amount=self.package.price,
            method=Payment.Method.BKASH, actor=self.actor, reference='TRX881')

        invoice.refresh_from_db()
        self.sub.refresh_from_db()

        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertTrue(restored)
        self.assertEqual(self.sub.service_state, Subscriber.State.ACTIVE)

    def test_partial_payment_does_not_restore_by_default(self):
        """Restoring on a part payment gives service away silently."""
        self.sub.service_state = Subscriber.State.SUSPENDED
        self.sub.save()

        invoice = create_invoice(self.sub)
        _, restored = record_payment(invoice, amount=Decimal('600'),
                                     method=Payment.Method.CASH, actor=self.actor)

        invoice.refresh_from_db()
        self.sub.refresh_from_db()

        self.assertEqual(invoice.status, Invoice.Status.PARTIAL)
        self.assertFalse(restored)
        self.assertEqual(self.sub.service_state, Subscriber.State.SUSPENDED)

    @override_settings(BILLING_PARTIAL_RESTORES=True)
    def test_partial_payment_restores_when_configured(self):
        self.sub.service_state = Subscriber.State.SUSPENDED
        self.sub.save()

        invoice = create_invoice(self.sub)
        _, restored = record_payment(invoice, amount=Decimal('600'),
                                     method=Payment.Method.CASH, actor=self.actor)
        self.sub.refresh_from_db()

        self.assertTrue(restored)
        self.assertEqual(self.sub.service_state, Subscriber.State.ACTIVE)

    def test_two_partial_payments_settle(self):
        invoice = create_invoice(self.sub)
        record_payment(invoice, amount=Decimal('600'),
                       method=Payment.Method.CASH, actor=self.actor)
        record_payment(invoice, amount=Decimal('600'),
                       method=Payment.Method.CASH, actor=self.actor)

        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.PAID)
        self.assertEqual(invoice.balance, Decimal('0'))

    def test_payment_is_immutable(self):
        invoice = create_invoice(self.sub)
        payment, _ = record_payment(invoice, amount=Decimal('100'),
                                    method=Payment.Method.CASH, actor=self.actor)
        payment.amount = Decimal('9999')
        with self.assertRaises(ValueError):
            payment.save()

    def test_payment_cannot_be_deleted(self):
        invoice = create_invoice(self.sub)
        payment, _ = record_payment(invoice, amount=Decimal('100'),
                                    method=Payment.Method.CASH, actor=self.actor)
        with self.assertRaises(ValueError):
            payment.delete()

    def test_received_by_is_recorded(self):
        invoice = create_invoice(self.sub)
        payment, _ = record_payment(invoice, amount=Decimal('100'),
                                    method=Payment.Method.CASH, actor=self.actor)
        self.assertEqual(payment.received_by, self.actor)

    def test_payment_writes_an_audit_event(self):
        from apps.network.models import ServiceEvent

        invoice = create_invoice(self.sub)
        record_payment(invoice, amount=self.package.price,
                       method=Payment.Method.NAGAD, actor=self.actor,
                       reference='NGD42')

        event = ServiceEvent.objects.for_subject(self.sub).filter(
            action='payment').first()
        self.assertIsNotNone(event)
        self.assertEqual(event.payload['method'], 'nagad')
        self.assertFalse(event.is_automatic)


class InvoiceNumberingTests(BillingTestCase):
    def test_numbers_are_sequential_and_gapless(self):
        numbers = []
        for i in range(5):
            sub = Subscriber.objects.create(
                account_no=f'900{i}', name=f'S{i}', phone='017', address='x',
                connection_type=Subscriber.Connection.PPPOE,
                pppoe_username=f's{i}', router=self.router,
                package=self.package)
            numbers.append(create_invoice(sub).number)

        year = timezone.localdate().year
        self.assertEqual(numbers, [f'ISP-{year}-{i:06d}' for i in range(1, 6)])

    def test_number_is_unique(self):
        create_invoice(self.sub)
        self.assertEqual(next_invoice_number().rsplit('-', 1)[1], '000002')


class InvoiceLifecycleTests(BillingTestCase):
    def test_snapshot_survives_a_price_change(self):
        """A repricing must not rewrite what a customer was billed."""
        invoice = create_invoice(self.sub)
        original = invoice.total

        self.package.price = Decimal('9999')
        self.package.save()

        invoice.refresh_from_db()
        self.assertEqual(invoice.total, original)
        self.assertEqual(invoice.subscription.price_charged, Decimal('1200.00'))

    def test_overdue_detection(self):
        invoice = create_invoice(self.sub)
        invoice.due_date = timezone.localdate() - timedelta(days=1)
        invoice.save()
        self.assertTrue(invoice.is_overdue)

    def test_paid_invoice_is_not_overdue(self):
        invoice = create_invoice(self.sub)
        invoice.due_date = timezone.localdate() - timedelta(days=1)
        invoice.save()
        record_payment(invoice, amount=self.package.price,
                       method=Payment.Method.CASH, actor=self.actor)
        invoice.refresh_from_db()
        self.assertFalse(invoice.is_overdue)

    def test_void_requires_no_payments(self):
        invoice = create_invoice(self.sub)
        record_payment(invoice, amount=Decimal('100'),
                       method=Payment.Method.CASH, actor=self.actor)
        with self.assertRaises(ValueError):
            void_invoice(invoice, actor=self.actor, reason='mistake')

    def test_void_works_on_unpaid(self):
        invoice = create_invoice(self.sub)
        void_invoice(invoice, actor=self.actor, reason='raised in error')
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.VOID)


class GenerationTests(BillingTestCase):
    def test_generates_for_expiring_subscriber(self):
        self.sub.expires_at = timezone.now() + timedelta(days=2)
        self.sub.save()
        created = generate_invoices()
        self.assertEqual(len(created), 1)

    def test_does_not_generate_twice(self):
        self.sub.expires_at = timezone.now() + timedelta(days=2)
        self.sub.save()
        generate_invoices()
        self.assertEqual(len(generate_invoices()), 0)

    def test_skips_terminated(self):
        self.sub.expires_at = timezone.now() + timedelta(days=2)
        self.sub.service_state = Subscriber.State.TERMINATED
        self.sub.save()
        self.assertEqual(len(generate_invoices()), 0)

    def test_skips_null_expiry(self):
        """Migrated subscribers have no expiry and must not be billed blindly."""
        self.sub.expires_at = None
        self.sub.save()
        self.assertEqual(len(generate_invoices()), 0)

    def test_skips_auto_renew_off(self):
        self.sub.expires_at = timezone.now() + timedelta(days=2)
        self.sub.auto_renew = False
        self.sub.save()
        self.assertEqual(len(generate_invoices()), 0)


class LedgerTests(BillingTestCase):
    def test_payment_posts_to_ledger(self):
        from apps.accountants.models import Earning

        invoice = create_invoice(self.sub)
        payment, _ = record_payment(invoice, amount=Decimal('1200'),
                                    method=Payment.Method.CASH, actor=self.actor)
        post_to_ledger(payment)

        earning = Earning.objects.first()
        self.assertIsNotNone(earning)
        self.assertEqual(earning.earning_amount, 1200)
        self.assertIn(invoice.number, earning.earning_details)
