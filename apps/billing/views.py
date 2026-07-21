from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import (
    CreateView, DeleteView, DetailView, ListView, UpdateView,
)

from apps.subscribers.models import Subscriber

from . import reports
from .forms import PackageForm, PaymentForm
from .models import Invoice, Package, Payment
from .services import (create_invoice, post_to_ledger, record_payment,
                       void_invoice)


class PackageListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    permission_required = 'billing.view_package'
    model = Package
    template_name = 'billing/package_list.html'
    context_object_name = 'packages'
    paginate_by = 25

    def get_queryset(self):
        # subscriber counts drive the "in use" column, and a package in use
        # cannot be deleted (PROTECT), so the count explains why
        #
        # order_by is explicit because annotate() sets group_by, and Django
        # reports a grouped queryset as unordered regardless of Meta.ordering
        # — which brings back the pagination bug P0 fixed.
        return super().get_queryset().annotate(
            subscriber_count=Count('subscribers'),
            active_count=Count('subscribers',
                               filter=Q(subscribers__service_state='active')),
        ).order_by('download_kbps', 'name', 'id')


class PackageCreateView(LoginRequiredMixin, PermissionRequiredMixin,
                        SuccessMessageMixin, CreateView):
    permission_required = 'billing.add_package'
    model = Package
    form_class = PackageForm
    template_name = 'billing/package_form.html'
    success_url = reverse_lazy('billing:packages')
    success_message = 'Package "%(name)s" created'


class PackageUpdateView(LoginRequiredMixin, PermissionRequiredMixin,
                        SuccessMessageMixin, UpdateView):
    permission_required = 'billing.change_package'
    model = Package
    form_class = PackageForm
    template_name = 'billing/package_form.html'
    success_url = reverse_lazy('billing:packages')
    success_message = 'Package "%(name)s" updated'


class PackageDeleteView(LoginRequiredMixin, PermissionRequiredMixin,
                        SuccessMessageMixin, DeleteView):
    permission_required = 'billing.delete_package'
    model = Package
    template_name = 'billing/package_confirm_delete.html'
    success_url = reverse_lazy('billing:packages')
    success_message = 'Package deleted'


# ---------------------------------------------------------------- billing


class InvoiceListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    permission_required = 'billing.view_invoice'
    model = Invoice
    template_name = 'billing/invoice_list.html'
    context_object_name = 'invoices'
    paginate_by = 25

    def get_queryset(self):
        qs = (Invoice.objects.select_related('subscriber')
              .order_by('-issue_date', '-id'))
        status = self.request.GET.get('status')
        if status:
            qs = qs.filter(status=status)
        if self.request.GET.get('overdue'):
            qs = qs.filter(status__in=[Invoice.Status.UNPAID,
                                       Invoice.Status.PARTIAL],
                           due_date__lt=timezone.localdate())
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['totals'] = Invoice.objects.aggregate(
            unpaid=Count('pk', filter=Q(status=Invoice.Status.UNPAID)),
            partial=Count('pk', filter=Q(status=Invoice.Status.PARTIAL)),
            overdue=Count('pk', filter=Q(
                status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIAL],
                due_date__lt=timezone.localdate())),
        )
        ctx['arrears'] = (
            Invoice.objects
            .filter(status__in=[Invoice.Status.UNPAID, Invoice.Status.PARTIAL])
            .aggregate(total=Sum('total'))['total'] or 0
        )
        return ctx


class InvoiceDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    permission_required = 'billing.view_invoice'
    model = Invoice
    template_name = 'billing/invoice_detail.html'
    context_object_name = 'invoice'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['payments'] = self.object.payments.select_related('received_by')
        ctx['form'] = PaymentForm(invoice=self.object)
        return ctx


class PaymentListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    permission_required = 'billing.view_payment'
    model = Payment
    template_name = 'billing/payment_list.html'
    context_object_name = 'payments'
    paginate_by = 25

    def get_queryset(self):
        qs = (Payment.objects
              .select_related('invoice', 'invoice__subscriber', 'received_by')
              .order_by('-received_at', '-id'))
        if self.request.GET.get('mine'):
            qs = qs.filter(received_by=self.request.user)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        today = timezone.localdate()
        ctx['today_total'] = (
            Payment.objects.filter(received_at__date=today)
            .aggregate(t=Sum('amount'))['t'] or 0)
        ctx['my_today_total'] = (
            Payment.objects.filter(received_at__date=today,
                                   received_by=self.request.user)
            .aggregate(t=Sum('amount'))['t'] or 0)
        return ctx


@login_required(login_url='login')
@permission_required('billing.add_payment', raise_exception=True)
def collect(request, pk=None):
    """Payment capture.

    The flow a collector runs at a customer's door: find them, confirm the
    amount, record it, see whether service actually came back. Target is
    under 20 seconds one-handed on a mid-range phone.
    """
    invoice = None
    subscriber = None

    if pk is not None:
        invoice = get_object_or_404(
            Invoice.objects.select_related('subscriber', 'subscription'), pk=pk)
        subscriber = invoice.subscriber

    query = request.GET.get('q', '').strip()
    results = []
    if query and invoice is None:
        results = (Subscriber.objects
                   .select_related('package')
                   .filter(Q(name__icontains=query)
                           | Q(account_no__icontains=query)
                           | Q(phone__icontains=query)
                           | Q(pppoe_username__icontains=query))[:10])

    form = PaymentForm(invoice=invoice)

    if request.method == 'POST' and invoice is not None:
        form = PaymentForm(request.POST, invoice=invoice)
        if form.is_valid():
            payment, restored = record_payment(
                invoice,
                amount=form.cleaned_data['amount'],
                method=form.cleaned_data['method'],
                reference=form.cleaned_data.get('reference', ''),
                note=form.cleaned_data.get('note', ''),
                actor=request.user,
            )
            post_to_ledger(payment)

            if restored:
                # Deliberately not "is back online" — at this point the
                # database says active but the router has not confirmed
                # anything. The receipt polls for the real answer.
                messages.success(
                    request,
                    f'৳{payment.amount} recorded. Reconnecting {subscriber.name}…')
            elif invoice.balance > 0:
                messages.warning(
                    request,
                    f'৳{payment.amount} recorded. ৳{invoice.balance} still '
                    f'outstanding — service was not restored.')
            else:
                messages.success(request, f'৳{payment.amount} recorded.')

            return redirect('billing:receipt', pk=payment.pk)

    return render(request, 'billing/collect.html', {
        'invoice': invoice, 'subscriber': subscriber,
        'form': form, 'query': query, 'results': results,
    })


@login_required(login_url='login')
def receipt(request, pk):
    payment = get_object_or_404(
        Payment.objects.select_related(
            'invoice', 'invoice__subscriber', 'received_by'),
        pk=pk)
    if not (request.user.has_perm('billing.view_payment')
            or payment.received_by_id == request.user.pk):
        raise PermissionDenied

    # Only poll the router when this payment could have restored service.
    subscriber = payment.invoice.subscriber
    restored = (payment.invoice.is_settled
                and subscriber.service_state == Subscriber.State.ACTIVE)

    return render(request, 'billing/receipt.html',
                  {'payment': payment, 'restored': restored})


@login_required(login_url='login')
@permission_required('billing.waive_invoice', raise_exception=True)
@require_POST
def void_invoice_view(request, pk):
    """Write off an invoice.

    Separate permission from raising one: deciding money will never be
    collected is a revenue decision, not a data-entry one. An invoice with
    payments against it cannot be voided at all — the service layer refuses,
    because that would erase a record of money actually received.
    """
    invoice = get_object_or_404(Invoice, pk=pk)
    reason = request.POST.get('reason', '').strip()

    if not reason:
        messages.error(request, 'Voiding an invoice requires a reason.')
        return redirect('billing:invoice-detail', pk=pk)

    try:
        void_invoice(invoice, actor=request.user, reason=reason)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'Invoice {invoice.number} voided.')

    return redirect('billing:invoice-detail', pk=pk)


@login_required(login_url='login')
@permission_required('billing.view_invoice', raise_exception=True)
def arrears_report(request):
    """Who owes money. The list a collection round is planned from."""
    rows = reports.arrears()

    paginator = Paginator(rows, 50)
    page = paginator.get_page(request.GET.get('page'))

    return render(request, 'billing/reports/arrears.html', {
        'page_obj': page, 'rows': page.object_list,
        'is_paginated': page.has_other_pages(),
        'summary': reports.arrears_summary(),
        'today': timezone.localdate(),
    })


@login_required(login_url='login')
@permission_required('billing.view_invoice', raise_exception=True)
def collection_sheet(request):
    """Tomorrow's round, grouped by POP."""
    try:
        days = max(1, min(int(request.GET.get('days', 7)), 90))
    except (TypeError, ValueError):
        days = 7

    groups = reports.collection_sheet(days=days)

    return render(request, 'billing/reports/collection_sheet.html', {
        'groups': groups,
        'days': days,
        'total': sum((g['total'] for g in groups), Decimal('0')),
        'count': sum(len(g['rows']) for g in groups),
    })


@login_required(login_url='login')
@permission_required('billing.view_revenue_report', raise_exception=True)
def revenue_report(request):
    """Where the money came from, and whether the ledger agrees."""
    return render(request, 'billing/reports/revenue.html', {
        'by_month': reports.revenue_by_month(),
        'by_package': reports.revenue_by_package(),
        'by_pop': reports.revenue_by_pop(),
        'collectors': reports.collector_summary(),
        'reconciliation': reports.ledger_reconciliation(),
        'today': timezone.localdate(),
    })


@login_required(login_url='login')
@permission_required('billing.add_invoice', raise_exception=True)
@require_POST
def raise_invoice(request, subscriber_pk):
    subscriber = get_object_or_404(Subscriber, pk=subscriber_pk)
    invoice = create_invoice(subscriber, actor=request.user)
    messages.success(request, f'Invoice {invoice.number} raised.')
    return redirect('billing:collect-invoice', pk=invoice.pk)
