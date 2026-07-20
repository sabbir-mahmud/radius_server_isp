from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from apps.subscribers.models import Subscriber

from .adapter import is_ours, parse_tag
from .exceptions import RouterError
from .models import ProvisioningJob, Router, record_event
from .reconcile import reconcile


class RouterListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    permission_required = 'network.view_router'
    model = Router
    template_name = 'network/router_list.html'
    context_object_name = 'routers'

    def get_queryset(self):
        return (super().get_queryset()
                .select_related('pop')
                .annotate(subscriber_count=Count('subscribers'))
                .order_by('name', 'id'))

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['counts'] = Router.objects.aggregate(
            down=Count('pk', filter=Q(status=Router.Status.UNREACHABLE)),
            auth=Count('pk', filter=Q(status=Router.Status.AUTH_FAILED)),
            dry=Count('pk', filter=Q(dry_run=True, enabled=True)),
        )
        ctx['drifted'] = Subscriber.objects.filter(
            sync_state=Subscriber.Sync.DRIFTED).count()
        return ctx


class RouterDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    permission_required = 'network.view_router'
    model = Router
    template_name = 'network/router_detail.html'
    context_object_name = 'router'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['snapshots'] = self.object.snapshots.all()[:20]
        ctx['latest'] = self.object.snapshots.first()
        ctx['subscriber_count'] = self.object.subscribers.count()
        ctx['recent_jobs'] = (self.object.provisioning_jobs
                              .select_related('subscriber')[:10])
        return ctx


@login_required(login_url='login')
@permission_required('network.change_router', raise_exception=True)
@require_POST
def test_connection(request, pk):
    """Connect once and report. Distinguishes all three failure modes."""
    router = get_object_or_404(Router, pk=pk)
    result = router.adapter().probe()

    if result['ok']:
        Router.objects.filter(pk=router.pk).update(
            status=result['status'],
            last_seen=result['checked_at'],
            routeros_version=result['version'],
            board_name=result['board_name'],
        )
        messages.success(
            request,
            f'Connected to {result["identity"]} — RouterOS {result["version"]} '
            f'on {result["board_name"]}.')
    else:
        Router.objects.filter(pk=router.pk).update(status=result['status'])
        if result['status'] == Router.Status.AUTH_FAILED:
            messages.error(request,
                           'The router refused these credentials. Check the '
                           'username and password, and that the API user has '
                           'the api policy enabled.')
        else:
            messages.error(request, f'Could not reach the router. {result["error"]}')

    record_event(subject=router, action='test_connection', actor=request.user,
                 succeeded=result['ok'], reason=result.get('error', '')[:200])
    return redirect('network:router-detail', pk=router.pk)


@login_required(login_url='login')
@permission_required('network.view_router', raise_exception=True)
def import_report(request, pk):
    """What is already on this router, and how it lines up with the database.

    Read-only. This is the input to adopting existing objects — it tells you
    exactly what a first reconciler run would encounter.
    """
    router = get_object_or_404(Router, pk=pk)

    matched, on_router_only, in_db_only, untagged = [], [], [], []
    error = ''

    try:
        with router.adapter() as adapter:
            secrets = adapter.secrets()
            queues = adapter.queues()

        by_username = {
            s.pppoe_username: s for s in
            Subscriber.objects.filter(router=router).exclude(pppoe_username=None)
        }
        by_ip = {
            str(s.static_ip): s for s in
            Subscriber.objects.filter(router=router).exclude(static_ip=None)
        }
        seen = set()

        for row in secrets:
            if not is_ours(row):
                untagged.append({'kind': 'secret', 'name': row.get('name', ''),
                                 'comment': row.get('comment', '')})
                continue
            tag = parse_tag(row)
            sub = by_username.get(row.get('name'))
            if sub:
                seen.add(sub.pk)
                matched.append({'kind': 'secret', 'name': row.get('name'),
                                'subscriber': sub})
            else:
                on_router_only.append({'kind': 'secret', 'name': row.get('name'),
                                       'tag': tag})

        for row in queues:
            if not is_ours(row):
                untagged.append({'kind': 'queue', 'name': row.get('name', ''),
                                 'comment': row.get('comment', '')})
                continue
            target = (row.get('target') or '').split('/')[0]
            sub = by_ip.get(target)
            if sub:
                seen.add(sub.pk)
                matched.append({'kind': 'queue', 'name': target, 'subscriber': sub})
            else:
                on_router_only.append({'kind': 'queue', 'name': target,
                                       'tag': parse_tag(row)})

        in_db_only = list(Subscriber.objects.filter(router=router).exclude(pk__in=seen))

    except RouterError as exc:
        error = str(exc)

    return render(request, 'network/import_report.html', {
        'router': router, 'matched': matched, 'on_router_only': on_router_only,
        'in_db_only': in_db_only, 'untagged': untagged, 'error': error,
    })


@login_required(login_url='login')
@permission_required('network.change_router', raise_exception=True)
@require_POST
def run_reconcile(request, pk):
    router = get_object_or_404(Router, pk=pk)
    heal = request.POST.get('heal') == 'yes'
    report = reconcile(router, heal=heal)

    if report.error:
        messages.error(request, f'Reconcile failed: {report.error}')
    else:
        messages.success(
            request,
            f'Checked {report.checked} subscribers — {len(report.healed)} healed, '
            f'{len(report.flagged)} flagged, {report.ignored_untagged} untagged '
            f'objects left alone.')
    return redirect('network:router-detail', pk=router.pk)


class DeadLetterView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """Provisioning jobs an operator needs to see and retry."""

    permission_required = 'network.view_router'
    template_name = 'network/dead_letters.html'
    context_object_name = 'jobs'
    paginate_by = 25

    def get_queryset(self):
        return (ProvisioningJob.objects
                .filter(state=ProvisioningJob.State.FAILED)
                .select_related('subscriber', 'router')
                .order_by('-created_at', '-id'))
