"""Billing reports (P6.5, P6.6).

The recurring trap in all of these is aggregating money in Python instead of
SQL — it works on a demo database and falls over at five thousand
subscribers. The other is NULL: an invoice nobody has paid anything towards
aggregates to NULL, and `total - NULL` is NULL, which quietly drops exactly
the rows an arrears report exists to show.
"""

from decimal import Decimal

from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accountants.models import Earning
from apps.network.models import Router
from apps.pop.models import Pop
from apps.subscribers.models import Subscriber
from apps.users.models import User
from apps.users.roles import sync_roles

from . import reports
from .models import Invoice, Package, Payment
from .services import post_to_ledger, record_payment

TEST_KEY = 'Xzvm28uurts1tnEdyEt3hqZjDrUZK8st2st0DuevKJc='


@override_settings(ROUTER_CRED_KEY=TEST_KEY, CELERY_TASK_ALWAYS_EAGER=True)
class ReportTestCase(TestCase):

    def setUp(self):
        sync_roles()
        self.router = Router(name='r1', host='10.0.0.1', username='api')
        self.router.set_password('pw')
        self.router.save()

        self.package = Package.objects.create(
            name='Home 10M', download_kbps=10000, upload_kbps=5000,
            price=Decimal('1000'))
        self.pop_a = Pop.objects.create(name='Mirpur')
        self.pop_b = Pop.objects.create(name='Uttara')

        self.collector = User.objects.create_user('col@example.com', 'pw',
                                                  first_name='Nasir')
        self.collector.groups.add(Group.objects.get(name='collector'))

    def make_subscriber(self, account_no, pop=None, **kw):
        defaults = dict(service_state=Subscriber.State.ACTIVE)
        sub = Subscriber(
            account_no=account_no, name=f'Sub {account_no}', phone='017',
            address='Dhaka', connection_type=Subscriber.Connection.PPPOE,
            pppoe_username=f'user{account_no}', router=self.router,
            package=self.package, pop=pop, **{**defaults, **kw})
        sub.set_pppoe_password('pw')
        sub.save()
        return sub

    def make_invoice(self, subscriber, total='1000', due_offset=0, **kw):
        return Invoice.objects.create(
            number=f'ISP-2026-{Invoice.objects.count() + 1:06d}',
            subscriber=subscriber,
            due_date=timezone.localdate() + timezone.timedelta(days=due_offset),
            subtotal=Decimal(total), total=Decimal(total), **kw)


class ArrearsTests(ReportTestCase):

    def test_an_invoice_with_no_payments_appears(self):
        """The NULL trap: total - NULL is NULL, and the row vanishes."""
        sub = self.make_subscriber('1001')
        self.make_invoice(sub, '1000')

        rows = list(reports.arrears())

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].owed, Decimal('1000'))

    def test_a_partially_paid_invoice_shows_the_remainder(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        Payment.objects.create(invoice=invoice, amount=Decimal('400'),
                               method=Payment.Method.CASH,
                               received_by=self.collector)
        invoice.recalculate_status()
        invoice.save()

        rows = list(reports.arrears())

        self.assertEqual(rows[0].owed, Decimal('600'))

    def test_a_settled_invoice_is_excluded(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        Payment.objects.create(invoice=invoice, amount=Decimal('1000'),
                               method=Payment.Method.CASH,
                               received_by=self.collector)
        invoice.recalculate_status()
        invoice.save()

        self.assertEqual(list(reports.arrears()), [])

    def test_sorted_by_amount_owed(self):
        for i, amount in enumerate(['500', '2500', '1200']):
            sub = self.make_subscriber(str(2000 + i))
            self.make_invoice(sub, amount)

        rows = list(reports.arrears())

        self.assertEqual([r.owed for r in rows],
                         [Decimal('2500'), Decimal('1200'), Decimal('500')])

    def test_summary_totals_outstanding_and_overdue(self):
        current = self.make_subscriber('1001')
        self.make_invoice(current, '1000', due_offset=5)
        late = self.make_subscriber('1002')
        self.make_invoice(late, '2000', due_offset=-10)

        summary = reports.arrears_summary()

        self.assertEqual(summary['outstanding'], Decimal('3000'))
        self.assertEqual(summary['overdue'], Decimal('2000'))
        self.assertEqual(summary['invoices'], 2)

    def test_void_invoices_are_excluded(self):
        sub = self.make_subscriber('1001')
        self.make_invoice(sub, '1000', status=Invoice.Status.VOID)

        self.assertEqual(list(reports.arrears()), [])


class CollectionSheetTests(ReportTestCase):

    def test_grouped_by_pop(self):
        now = timezone.now()
        self.make_subscriber('1001', pop=self.pop_a,
                             expires_at=now + timezone.timedelta(days=2))
        self.make_subscriber('1002', pop=self.pop_b,
                             expires_at=now + timezone.timedelta(days=3))
        self.make_subscriber('1003', pop=self.pop_a,
                             expires_at=now + timezone.timedelta(days=1))

        groups = reports.collection_sheet(days=7)

        by_pop = {g['pop']: g for g in groups}
        self.assertEqual(len(by_pop['Mirpur']['rows']), 2)
        self.assertEqual(len(by_pop['Uttara']['rows']), 1)

    def test_subscribers_beyond_the_horizon_are_excluded(self):
        self.make_subscriber(
            '1001', pop=self.pop_a,
            expires_at=timezone.now() + timezone.timedelta(days=40))

        self.assertEqual(reports.collection_sheet(days=7), [])

    def test_null_expiry_is_excluded(self):
        """Migrated subscribers have no expiry and cannot be 'due'."""
        self.make_subscriber('1001', pop=self.pop_a, expires_at=None)

        self.assertEqual(reports.collection_sheet(days=7), [])

    def test_terminated_subscribers_are_excluded(self):
        self.make_subscriber(
            '1001', pop=self.pop_a,
            service_state=Subscriber.State.TERMINATED,
            expires_at=timezone.now() + timezone.timedelta(days=2))

        self.assertEqual(reports.collection_sheet(days=7), [])

    def test_subscribers_without_a_pop_are_still_listed(self):
        self.make_subscriber(
            '1001', pop=None,
            expires_at=timezone.now() + timezone.timedelta(days=2))

        groups = reports.collection_sheet(days=7)

        self.assertEqual(groups[0]['pop'], 'Unassigned')

    def test_carries_the_amount_owed(self):
        sub = self.make_subscriber(
            '1001', pop=self.pop_a,
            expires_at=timezone.now() + timezone.timedelta(days=2))
        self.make_invoice(sub, '1500')

        groups = reports.collection_sheet(days=7)

        self.assertEqual(groups[0]['rows'][0]['owed'], Decimal('1500'))
        self.assertEqual(groups[0]['total'], Decimal('1500'))


class CollectorSummaryTests(ReportTestCase):

    def test_totals_split_cash_and_digital(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '2000')
        Payment.objects.create(invoice=invoice, amount=Decimal('600'),
                               method=Payment.Method.CASH,
                               received_by=self.collector)
        Payment.objects.create(invoice=invoice, amount=Decimal('400'),
                               method=Payment.Method.BKASH,
                               received_by=self.collector)

        row = list(reports.collector_summary())[0]

        self.assertEqual(row['total'], Decimal('1000'))
        self.assertEqual(row['cash'], Decimal('600'))
        self.assertEqual(row['digital'], Decimal('400'))
        self.assertEqual(row['count'], 2)

    def test_yesterdays_payments_are_not_counted_today(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        payment = Payment.objects.create(
            invoice=invoice, amount=Decimal('1000'),
            method=Payment.Method.CASH, received_by=self.collector)
        Payment.objects.filter(pk=payment.pk).update(
            received_at=timezone.now() - timezone.timedelta(days=2))

        self.assertEqual(list(reports.collector_summary()), [])


class ReconciliationTests(ReportTestCase):

    def test_balanced_when_every_payment_posted(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        payment, _ = record_payment(invoice, amount=Decimal('1000'),
                                    method=Payment.Method.CASH,
                                    actor=self.collector)
        post_to_ledger(payment)

        result = reports.ledger_reconciliation()

        self.assertTrue(result['balanced'])
        self.assertEqual(result['difference'], Decimal('0'))

    def test_a_missing_ledger_entry_is_surfaced(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        record_payment(invoice, amount=Decimal('1000'),
                       method=Payment.Method.CASH, actor=self.collector)
        # ledger posting never happened

        result = reports.ledger_reconciliation()

        self.assertFalse(result['balanced'])
        self.assertEqual(result['difference'], Decimal('1000'))

    def test_manual_ledger_entries_do_not_break_reconciliation(self):
        """Hand-entered earnings are not payments and must not be compared."""
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        payment, _ = record_payment(invoice, amount=Decimal('1000'),
                                    method=Payment.Method.CASH,
                                    actor=self.collector)
        post_to_ledger(payment)
        Earning.objects.create(earning_details='Sold a router',
                               earning_amount=5000)

        self.assertTrue(reports.ledger_reconciliation()['balanced'])


class RevenueBreakdownTests(ReportTestCase):

    def test_revenue_by_pop(self):
        for account, pop, amount in (('1001', self.pop_a, '1000'),
                                     ('1002', self.pop_b, '2000'),
                                     ('1003', self.pop_a, '500')):
            sub = self.make_subscriber(account, pop=pop)
            invoice = self.make_invoice(sub, amount)
            Payment.objects.create(invoice=invoice, amount=Decimal(amount),
                                   method=Payment.Method.CASH,
                                   received_by=self.collector)

        rows = {r['invoice__subscriber__pop__name']: r['total']
                for r in reports.revenue_by_pop()}

        self.assertEqual(rows['Mirpur'], Decimal('1500'))
        self.assertEqual(rows['Uttara'], Decimal('2000'))

    def test_revenue_by_package(self):
        sub = self.make_subscriber('1001')
        invoice = self.make_invoice(sub, '1000')
        Payment.objects.create(invoice=invoice, amount=Decimal('1000'),
                               method=Payment.Method.CASH,
                               received_by=self.collector)

        row = list(reports.revenue_by_package())[0]

        self.assertEqual(row['invoice__subscriber__package__name'], 'Home 10M')
        self.assertEqual(row['total'], Decimal('1000'))


class ReportViewTests(ReportTestCase):

    def setUp(self):
        super().setUp()
        self.manager = User.objects.create_user('mgr@example.com', 'pw')
        self.manager.groups.add(Group.objects.get(name='manager'))

    def test_arrears_page_renders(self):
        sub = self.make_subscriber('1001')
        self.make_invoice(sub, '1000')
        self.client.force_login(self.manager)

        response = self.client.get(reverse('billing:arrears'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['rows']), 1)

    def test_collection_sheet_renders(self):
        self.make_subscriber(
            '1001', pop=self.pop_a,
            expires_at=timezone.now() + timezone.timedelta(days=2))
        self.client.force_login(self.manager)

        response = self.client.get(reverse('billing:collection-sheet'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['count'], 1)

    def test_collection_sheet_horizon_is_bounded(self):
        """A hostile ?days= must not turn into an unbounded query."""
        self.client.force_login(self.manager)

        response = self.client.get(reverse('billing:collection-sheet'),
                                   {'days': '99999'})

        self.assertEqual(response.context['days'], 90)

    def test_collection_sheet_rejects_junk_input(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse('billing:collection-sheet'),
                                   {'days': 'drop table'})

        self.assertEqual(response.context['days'], 7)

    def test_revenue_page_renders(self):
        self.client.force_login(self.manager)

        response = self.client.get(reverse('billing:revenue'))

        self.assertEqual(response.status_code, 200)

    def test_collector_cannot_see_revenue(self):
        """A collector takes money; they do not get the company's books."""
        self.client.force_login(self.collector)

        response = self.client.get(reverse('billing:revenue'))

        self.assertEqual(response.status_code, 403)
