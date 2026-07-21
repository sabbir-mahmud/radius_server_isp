# imports
from datetime import datetime, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.messages.views import SuccessMessageMixin
from django.core.paginator import Paginator
from django.db.models import Sum
from django.db.models.functions import TruncDate
from django.shortcuts import render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.generic import CreateView, DeleteView, UpdateView

from apps.employ.models import Employ
from apps.onu.models import Onu
from apps.tasks.models import Tasks
from apps.warehouse.models import Warehouse

from .decorator import owner_roles
from .filters import EarningFilter, InvestFilter, OwnerFilter
from .forms import (CommissionForm, CompanyProfileForm, EarningForm,
                    InvestForm, OwnerForm)
from .models import Commission, CompanyProfile, Earning, Invest, Owner


# Dashboard
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('subscribers.view_subscriber', raise_exception=True),
    name='dispatch')
class OwnerDashboard(View):
  """The operational dashboard.

  Two things changed from the version this replaces.

  **It reads the real models.** The old dashboard counted `Clients`, which
  P1 emptied when it migrated everyone to `Subscriber` — so it reported
  zero subscribers and zero billing on a system with a full customer base.
  A dashboard that is confidently wrong is worse than no dashboard, because
  people stop checking the screens that are right.

  **It is no longer owner-only.** The sidebar shows "Dashboard" to every
  role, so a manager clicking the first nav item got a 403. The operational
  half is now visible to anyone who can already view subscribers, and only
  the ledger — earnings, investment, profit — stays gated, which matches
  where the money permissions already sit.

  Ordered by what a person opens it to find out: what is broken, what the
  fleet is doing, what money moved, and who to chase. The live network
  panel loads separately over HTMX so its 15-second refresh does not drag
  the daily figures with it.
  """

  def get(self, request):
    from apps.billing import reports
    from apps.billing.models import Payment
    from apps.subscribers import alerts as enforcement_alerts
    from apps.subscribers.models import Subscriber

    now = timezone.now()
    today = timezone.localdate()

    # ---- money -----------------------------------------------------
    day_start = timezone.make_aware(
      datetime.combine(today, datetime.min.time()))
    month_start = day_start.replace(day=1)

    collected_today = Payment.objects.filter(
      received_at__gte=day_start).aggregate(s=Sum('amount'))['s'] or Decimal('0')
    collected_month = Payment.objects.filter(
      received_at__gte=month_start).aggregate(s=Sum('amount'))['s'] or Decimal('0')

    arrears = reports.arrears_summary()

    # 14 days of collections for the sparkline. Zero-filled, because a gap
    # in a bar chart reads as "no data" when it means "no money".
    daily = {
      r['day']: r['total'] for r in
      Payment.objects
      .filter(received_at__gte=day_start - timedelta(days=13))
      .annotate(day=TruncDate('received_at'))
      .values('day').annotate(total=Sum('amount')).order_by('day')
    }
    series = [
      {'day': today - timedelta(days=offset),
       'total': daily.get(today - timedelta(days=offset), Decimal('0'))}
      for offset in range(13, -1, -1)
    ]
    peak = max((row['total'] for row in series), default=Decimal('0')) or Decimal('1')
    for row in series:
      # percentage height, floored so a non-zero day is never invisible
      pct = float(row['total']) / float(peak) * 100
      row['height'] = max(pct, 2) if row['total'] else 0
      row['is_today'] = row['day'] == today

    # ---- who to chase ----------------------------------------------
    top_arrears = reports.arrears()[:5]
    due_soon = (Subscriber.objects
                .select_related('package', 'pop')
                .filter(service_state=Subscriber.State.GRACE)
                .order_by('expires_at')[:5])

    context = {
      'alerts': enforcement_alerts.active_alerts(),

      'collected_today': collected_today,
      'collected_month': collected_month,
      'outstanding': arrears['outstanding'],
      'overdue': arrears['overdue'],
      'open_invoices': arrears['invoices'],
      'series': series,
      'peak': peak,

      'top_arrears': top_arrears,
      'due_soon': due_soon,

      # field work, kept compact — it is context, not a headline
      'open_tasks': Tasks.objects.exclude(status='complete').count(),
      'onu_spare': Onu.objects.filter(status='Stored').count(),
      'onu_damaged': Onu.objects.filter(status='Damaged').count(),
      'active_employ': Employ.objects.filter(status='active').count(),
    }

    # ---- ledger: owner-level, and only rendered for them ------------
    if request.user.has_perm('accountants.view_earning'):
      earn = Earning.objects.aggregate(s=Sum('earning_amount'))['s'] or 0
      invest = Invest.objects.aggregate(s=Sum('invest_amount'))['s'] or 0
      profit, loss = max(earn - invest, 0), max(invest - earn, 0)
      context.update({
        'show_ledger': True,
        'loss': loss,
        # formatted here rather than in the template: chaining `add` and
        # `stringformat` across a str and an int silently yields an empty
        # string when the types do not line up
        'earn_display': f'৳{earn:,}',
        'invest_display': f'৳{invest:,}',
        'profit_display': f'৳{profit:,}',
        'loss_display': f'৳{loss:,}',
      })

    return render(request, 'dashboard/dashboard.html', context)

    

# owners view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.view_owner', raise_exception=True),
    name='dispatch')
class OwnerView(View):
 def get(self, request):
  owners = Owner.objects.all()
  filters = OwnerFilter(request.GET, queryset=owners)
  paginator = Paginator(filters.qs, 7)
  page_number = request.GET.get('paginator')
  owners = paginator.get_page(page_number)
  context = {
   'owners':owners, 'filters':filters
  }
  return render(request, 'dashboard/owner/owner.html', context)

# owner create view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.add_owner', raise_exception=True),
    name='dispatch')
class OwnerCreate(SuccessMessageMixin,CreateView):
 form_class = OwnerForm
 template_name = 'dashboard/owner/owner_form.html'
 success_url = '/dashboard/owners'
 success_message = 'owner created'
 error_message = 'owner not created'

# owner update view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.change_owner', raise_exception=True),
    name='dispatch')
class OwnerUpdate(SuccessMessageMixin,UpdateView):
 model = Owner
 form_class = OwnerForm
 template_name = 'dashboard/owner/owner_form.html'
 success_url = '/dashboard/owners'
 success_message = 'owner updated'
 error_message = 'owner not updated'

# owner delete view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.delete_owner', raise_exception=True),
    name='dispatch')
class OwnerDelete(SuccessMessageMixin,DeleteView):
 model = Owner
 template_name = 'dashboard/owner/owner_delete_confirm.html'
 success_url = '/dashboard/owners'
 success_message = 'owner deleted'
 error_message = 'owner not deleted'

# invest view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.view_invest', raise_exception=True),
    name='dispatch')
class InvestView(View):
  def get(self, request,):
    invests = Invest.objects.all()
    filters = InvestFilter(request.GET, queryset=invests)
    paginator = Paginator(filters.qs, 25)
    page_number = request.GET.get('paginator')
    invests = paginator.get_page(page_number)
    context = {
      'invests':invests, 'filters':filters
    }
    return render(request, 'dashboard/invest/invest.html', context)

# invest create view 
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.add_invest', raise_exception=True),
    name='dispatch')
class InvestCreateView(SuccessMessageMixin,CreateView):
  form_class = InvestForm
  template_name = 'dashboard/invest/invest_form.html'
  success_message = 'Invest Details Created'
  error_message = 'Invest Details Not Created'
  success_url = '/dashboard/invest'

# invest update view 
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.change_invest', raise_exception=True),
    name='dispatch')
class InvestUpdateView(SuccessMessageMixin,UpdateView):
  model = Invest
  form_class = InvestForm
  template_name = 'dashboard/invest/invest_form.html'
  success_message = 'Invest Details updated'
  error_message = 'Invest Details Not updated'
  success_url = '/dashboard/invest'

# invest delete view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.delete_invest', raise_exception=True),
    name='dispatch')
class InvestDelete(SuccessMessageMixin,DeleteView):
  model = Invest
  template_name = 'dashboard/invest/invest_delete_confirm.html'
  success_url = '/dashboard/invest'
  success_message = 'Invests Details Deleted'
  error_message = 'Invests Details Not Deleted'

# * earn view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.view_earning', raise_exception=True),
    name='dispatch')
class EarnView(View):
  def get(self, request,):
    earnings = Earning.objects.all()
    filters = EarningFilter(request.GET, queryset=earnings)
    paginator = Paginator(filters.qs, 25)
    page_number = request.GET.get('paginator')
    earnings = paginator.get_page(page_number)
    context = {
      'earnings':earnings, 'filters':filters
    }
    return render(request, 'dashboard/earnings/earnings.html', context)

# earning create view 
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.add_earning', raise_exception=True),
    name='dispatch')
class EarnCreateView(SuccessMessageMixin,CreateView):
  form_class = EarningForm
  template_name = 'dashboard/earnings/earning_form.html'
  success_message = 'Earning Details Created'
  error_message = 'Earning Details Not Created'
  success_url = '/dashboard/earns'

# earn update view 
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.change_earning', raise_exception=True),
    name='dispatch')
class EarnUpdateView(SuccessMessageMixin,UpdateView):
  model = Earning
  form_class = EarningForm
  template_name = 'dashboard/earnings/earning_form.html'
  success_message = 'Earning Details updated'
  error_message = 'Earning Details Not updated'
  success_url = '/dashboard/earns'

# earn delete view
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.delete_earning', raise_exception=True),
    name='dispatch')
class EarnDelete(SuccessMessageMixin,DeleteView):
  model = Earning
  template_name = 'dashboard/earnings/earn_delete_confirm.html'
  success_url = '/dashboard/earns'
  success_message = 'Earning Details Deleted'
  error_message = 'Earning Details Not Deleted'

# Commission Update View
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.change_commission', raise_exception=True),
    name='dispatch')
class CommissionUpdateView(SuccessMessageMixin,UpdateView):
  model = Commission
  form_class = CommissionForm
  template_name = 'dashboard/commission/commission_form.html'
  success_url = '/dashboard'
  success_message = 'Commission Details Updated'
  error_message = 'Commission Details Not Updated'


# Company Profile View
@method_decorator(login_required(login_url='login'), name='dispatch')
@method_decorator(
    permission_required('accountants.change_companyprofile', raise_exception=True),
    name='dispatch')
class CompanyProfileView(SuccessMessageMixin,UpdateView):
  model = CompanyProfile
  form_class = CompanyProfileForm
  template_name = 'dashboard/profile/profile_form.html'
  success_url = '/dashboard'
  success_message = 'Commission Details Updated'
  error_message = 'Commission Details Not Updated'