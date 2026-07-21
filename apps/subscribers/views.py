from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.messages.views import SuccessMessageMixin
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, ListView, UpdateView

from apps.network.models import ServiceEvent

from . import alerts, breaker
from .filters import SubscriberFilter
from .forms import SubscriberForm
from .models import (EnforcementPolicy, ShadowDecision, Subscriber,
                     SuspensionBatch, SweepRun)
from .services import InvalidTransition, manual_restore, transition


class SubscriberListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    permission_required = 'subscribers.view_subscriber'
    model = Subscriber
    template_name = 'subscribers/subscriber_list.html'
    context_object_name = 'subscribers'
    paginate_by = 25

    def get_queryset(self):
        queryset = (
            super().get_queryset()
            .select_related('package', 'router', 'pop')
            .order_by('-created', '-id')
        )
        self.filterset = SubscriberFilter(self.request.GET, queryset=queryset)
        return self.filterset.qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filter'] = self.filterset

        counts = Subscriber.objects.aggregate(
            active=Count('pk', filter=Q(service_state=Subscriber.State.ACTIVE)),
            grace=Count('pk', filter=Q(service_state=Subscriber.State.GRACE)),
            suspended=Count('pk', filter=Q(service_state=Subscriber.State.SUSPENDED)),
            drifted=Count('pk', filter=Q(sync_state=Subscriber.Sync.DRIFTED)),
        )
        context['counts'] = counts
        return context


class SubscriberDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    permission_required = 'subscribers.view_subscriber'
    model = Subscriber
    template_name = 'subscribers/subscriber_detail.html'
    context_object_name = 'subscriber'

    def get_queryset(self):
        return super().get_queryset().select_related('package', 'router', 'pop', 'onu')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # the timeline merges billing, state changes and router operations
        # into one record — this is the screen opened when a customer
        # disputes a disconnection
        context['events'] = ServiceEvent.objects.for_subject(self.object)[:50]
        # the last few provisioning attempts, so "what would this write?" is
        # answerable per subscriber and not only per router
        context['jobs'] = self.object.provisioning_jobs.select_related(
            'router')[:5]
        return context


class SubscriberFormMixin:
    """Hands the form the user, so it can gate the package field."""

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), 'user': self.request.user}


class SubscriberCreateView(LoginRequiredMixin, PermissionRequiredMixin,
                           SubscriberFormMixin, SuccessMessageMixin,
                           CreateView):
    permission_required = 'subscribers.add_subscriber'
    model = Subscriber
    form_class = SubscriberForm
    template_name = 'subscribers/subscriber_form.html'
    success_message = 'Subscriber "%(name)s" created'

    def get_success_url(self):
        return reverse('subscribers:detail', args=[self.object.pk])


class SubscriberUpdateView(LoginRequiredMixin, PermissionRequiredMixin,
                           SubscriberFormMixin, SuccessMessageMixin,
                           UpdateView):
    permission_required = 'subscribers.change_subscriber'
    model = Subscriber
    form_class = SubscriberForm
    template_name = 'subscribers/subscriber_form.html'
    success_message = 'Subscriber "%(name)s" updated'

    def get_success_url(self):
        return reverse('subscribers:detail', args=[self.object.pk])


class SubscriberDeleteView(LoginRequiredMixin, PermissionRequiredMixin, DeleteView):
    permission_required = 'subscribers.delete_subscriber'
    model = Subscriber
    template_name = 'subscribers/subscriber_confirm_delete.html'
    success_url = reverse_lazy('subscribers:list')


@require_POST
def change_state(request, pk, to_state):
    """Manual state override.

    Gated on its own permissions, not on change_subscriber. Editing a
    subscriber's address and disconnecting them are different acts at
    different trust levels, and terminating them — which tears their config
    off the router — is a third. A role that needs to fix typos must not
    acquire the ability to cut customers off as a side effect.
    """
    required = ('subscribers.terminate_subscriber'
                if to_state == Subscriber.State.TERMINATED
                else 'subscribers.suspend_subscriber')

    if not request.user.has_perm(required):
        messages.error(
            request, 'You do not have permission to change service state.')
        return redirect('subscribers:detail', pk=pk)

    subscriber = get_object_or_404(Subscriber, pk=pk)
    reason = request.POST.get('reason', '').strip()

    if not reason:
        messages.error(
            request,
            'Give a reason. An override without one is indistinguishable '
            'from a mistake when someone reads the timeline later.')
        return redirect('subscribers:detail', pk=pk)

    try:
        if to_state == Subscriber.State.ACTIVE:
            # Restoring by hand extends the expiry a few days rather than
            # only flipping the state, or the next sweep undoes it.
            manual_restore(subscriber, actor=request.user, reason=reason)
            messages.success(
                request,
                f'{subscriber.name} is back online until '
                f'{subscriber.expires_at:%-d %b}. Take payment before then or '
                f'they lapse again normally.')
        else:
            transition(subscriber, to_state, reason=reason, actor=request.user)
            messages.success(request, f'{subscriber.name} is now {to_state}.')
    except InvalidTransition as exc:
        messages.error(request, str(exc))

    return redirect('subscribers:detail', pk=pk)


# ----------------------------------------------------------------------
# enforcement console (P7)
# ----------------------------------------------------------------------
class EnforcementConsoleView(LoginRequiredMixin, PermissionRequiredMixin,
                             ListView):
    """One screen for the state of the enforcement loop.

    Deliberately a single page: during an incident nobody should have to
    remember which of four screens holds the kill switch.
    """

    permission_required = 'subscribers.view_suspensionbatch'
    model = SuspensionBatch
    template_name = 'subscribers/enforcement.html'
    context_object_name = 'batches'
    paginate_by = 20

    def get_queryset(self):
        # order_by is explicit because annotate() builds a GROUP BY query,
        # and Django ignores Meta.ordering on those. Without it pagination
        # silently duplicates and drops rows — the P0 defect, reintroduced.
        return (super().get_queryset()
                .select_related('reviewed_by')
                .annotate(item_count=Count('items'))
                .order_by('-created_at', '-id'))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.now()

        context['policy'] = EnforcementPolicy.load()
        context['alerts'] = alerts.active_alerts()
        context['kpis'] = alerts.enforcement_kpis()
        context['last_sweep'] = context['kpis']['last_sweep']

        context['counts'] = Subscriber.objects.aggregate(
            active=Count('pk', filter=Q(service_state=Subscriber.State.ACTIVE)),
            grace=Count('pk', filter=Q(service_state=Subscriber.State.GRACE)),
            suspended=Count('pk',
                            filter=Q(service_state=Subscriber.State.SUSPENDED)),
        )

        # who the sweep would cut right now — the number a manager acts on,
        # by calling people before they are disconnected
        from .tasks import grace_elapsed
        context['due_now'] = grace_elapsed(now).count()

        return context


class SuspensionBatchDetailView(LoginRequiredMixin, PermissionRequiredMixin,
                                DetailView):
    """Exactly who would be cut, and why.

    Shows the snapshotted expiry next to the live one. If the breaker
    tripped because of a date bug, the disagreement between those two
    columns is where it shows up.
    """

    permission_required = 'subscribers.view_suspensionbatch'
    model = SuspensionBatch
    template_name = 'subscribers/suspension_batch_detail.html'
    context_object_name = 'batch'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['items'] = (self.object.items
                            .select_related('subscriber',
                                            'subscriber__package',
                                            'subscriber__router')
                            .all())
        context['can_approve'] = self.request.user.has_perm(
            'subscribers.approve_suspensionbatch')
        context['batch_approve_url'] = reverse(
            'subscribers:batch-approve', args=[self.object.pk])
        return context


@require_POST
def approve_suspension_batch(request, pk):
    """Execute a held batch. Owner-only, and logged with the approver."""
    if not request.user.has_perm('subscribers.approve_suspensionbatch'):
        messages.error(
            request, 'Approving a batch of suspensions is restricted to owners.')
        return redirect('subscribers:batch-detail', pk=pk)

    batch = get_object_or_404(SuspensionBatch, pk=pk)
    note = request.POST.get('note', '').strip()

    try:
        executed, skipped = breaker.approve_batch(
            batch, actor=request.user, note=note)
    except breaker.BatchNotActionable as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'{executed} subscribers suspended. {skipped} skipped — they paid '
            f'or were reactivated after the batch was raised.')

    return redirect('subscribers:batch-detail', pk=pk)


@require_POST
def reject_suspension_batch(request, pk):
    if not request.user.has_perm('subscribers.approve_suspensionbatch'):
        messages.error(request, 'Reviewing a batch is restricted to owners.')
        return redirect('subscribers:batch-detail', pk=pk)

    batch = get_object_or_404(SuspensionBatch, pk=pk)
    note = request.POST.get('note', '').strip()

    if not note:
        messages.error(
            request,
            'Give a reason for rejecting. A batch rejected without one leaves '
            'the next person with no idea whether the bug was ever fixed.')
        return redirect('subscribers:batch-detail', pk=pk)

    try:
        breaker.reject_batch(batch, actor=request.user, note=note)
    except breaker.BatchNotActionable as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, 'Batch rejected. Nobody was suspended.')

    return redirect('subscribers:batch-detail', pk=pk)


@require_POST
def set_enforcement_policy(request):
    """The kill switch.

    Reachable without a deploy, by design — a switch that needs a release is
    not a kill switch. Every flip writes an audit row naming who flipped it.
    """
    if not request.user.has_perm('subscribers.change_enforcementpolicy'):
        messages.error(request, 'Changing enforcement policy is restricted.')
        return redirect('subscribers:enforcement')

    policy = EnforcementPolicy.load()
    before = {'enabled': policy.enabled, 'shadow_mode': policy.shadow_mode}

    policy.enabled = request.POST.get('enabled') == 'on'
    policy.shadow_mode = request.POST.get('shadow_mode') == 'on'
    policy.updated_by = request.user
    policy.save()

    ServiceEvent.objects.create(
        actor=request.user,
        is_automatic=False,
        subject_type='enforcementpolicy',
        subject_id=policy.pk,
        subject_label=str(policy),
        action='enforcement_policy_changed',
        reason=request.POST.get('reason', '')[:200],
        payload={'before': before,
                 'after': {'enabled': policy.enabled,
                           'shadow_mode': policy.shadow_mode}},
    )

    if not policy.enabled:
        messages.warning(
            request, 'Kill switch engaged — automatic suspension is off. '
                     'Nobody will be disconnected until it is turned back on.')
    elif policy.shadow_mode:
        messages.success(
            request, 'Enforcement is in shadow mode: decisions are recorded, '
                     'nobody is disconnected.')
    else:
        messages.warning(
            request, 'Enforcement is LIVE. The sweep will now suspend '
                     'subscribers on routers where enforcement is enabled.')

    return redirect('subscribers:enforcement')


class ShadowReportView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """What the sweep would have done, for comparison against reality.

    P7's exit criterion is a week where these predictions match what staff
    did by hand. This is the screen that gets read every morning during that
    week.
    """

    permission_required = 'subscribers.view_suspensionbatch'
    model = ShadowDecision
    template_name = 'subscribers/shadow_report.html'
    context_object_name = 'decisions'
    paginate_by = 50

    def get_queryset(self):
        queryset = (super().get_queryset()
                    .select_related('subscriber', 'subscriber__router',
                                    'sweep_run'))
        to_state = self.request.GET.get('to_state')
        if to_state:
            queryset = queryset.filter(to_state=to_state)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        since = timezone.now() - timezone.timedelta(days=7)

        context['week'] = ShadowDecision.objects.filter(
            created_at__gte=since).aggregate(
                to_grace=Count('pk', filter=Q(to_state=Subscriber.State.GRACE)),
                to_suspended=Count(
                    'pk', filter=Q(to_state=Subscriber.State.SUSPENDED)),
        )
        context['runs'] = SweepRun.objects.filter(started_at__gte=since).count()
        context['to_state'] = self.request.GET.get('to_state', '')
        context['accuracy'] = alerts.shadow_accuracy()
        return context


