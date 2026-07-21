from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from apps.subscribers.models import Subscriber

from .adapter import is_ours, parse_tag
from .adopt import AdoptionError, adopt, plan_adoption, unadopt
from .exceptions import RouterError
from django.utils import timezone

from .models import (ProvisioningJob, Router, RouterSnapshot, ServiceEvent,
                     record_event)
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
        # candidates for adoption: subscribers on this router, since adopting
        # an object for a subscriber assigned elsewhere is always a mistake
        'adoptable': Subscriber.objects.filter(router=router)
                                       .order_by('account_no'),
    })


@login_required(login_url='login')
@permission_required('network.change_router_credentials', raise_exception=True)
@require_POST
def set_dry_run(request, pk):
    """Turn writes on or off for a router.

    Taking a router out of dry-run is the moment this system stops being an
    observer and starts changing customer connections, so it is gated and
    audited rather than being a checkbox in a settings form. Turning dry-run
    back *on* is deliberately allowed for the same people — the safe
    direction should never be harder than the dangerous one.
    """
    router = get_object_or_404(Router, pk=pk)
    enable_writes = request.POST.get('dry_run') != 'on'
    reason = request.POST.get('reason', '').strip()

    if enable_writes and not reason:
        messages.error(
            request,
            'Enabling writes needs a reason. This is the change that lets the '
            'system modify customer connections.')
        return redirect('network:router-detail', pk=pk)

    was = router.dry_run
    router.dry_run = not enable_writes
    router.save(update_fields=['dry_run', 'updated'])

    record_event(
        subject=router, action='dry_run_changed', actor=request.user,
        reason=reason,
        payload={'dry_run_before': was, 'dry_run_after': router.dry_run},
    )

    if router.dry_run:
        messages.success(
            request, f'{router.name} is back in dry-run. Provisioning will '
                     f'record what it would do and write nothing.')
    else:
        messages.warning(
            request, f'Writes are now ENABLED on {router.name}. Provisioning '
                     f'will change real router configuration.')

    return redirect('network:router-detail', pk=pk)


@login_required(login_url='login')
@permission_required('network.change_router', raise_exception=True)
@require_POST
def adopt_objects(request, pk):
    """Take ownership of hand-made router objects. Two steps, never one.

    The first POST previews; only a second POST against a freshly computed
    plan writes anything. Adoption is the one action that lets this system
    start managing config a person made by hand, so it is worth the extra
    click and the re-check.
    """
    router = get_object_or_404(Router, pk=pk)

    kinds = request.POST.getlist('kind')
    identifiers = request.POST.getlist('identifier')
    subscriber_pks = request.POST.getlist('subscriber')

    subscribers = Subscriber.objects.in_bulk(
        [p for p in subscriber_pks if p])

    pairs = []
    for kind, identifier, sub_pk in zip(kinds, identifiers, subscriber_pks):
        if not sub_pk:
            continue  # left unmatched — skipped, not an error
        subscriber = subscribers.get(int(sub_pk))
        if subscriber is not None:
            pairs.append((kind, identifier, subscriber))

    if not pairs:
        messages.error(
            request, 'Nothing selected. Match at least one object to a '
                     'subscriber before adopting.')
        return redirect('network:router-import', pk=pk)

    try:
        if request.POST.get('confirm') == 'yes':
            adopted = adopt(router, pairs, actor=request.user)
            messages.success(
                request,
                f'{len(adopted)} objects adopted on {router.name}. They are '
                f'now managed by this system and will be provisioned on the '
                f'next run.')
            return redirect('network:router-import', pk=pk)

        plan = plan_adoption(router, pairs)
    except (AdoptionError, RouterError) as exc:
        messages.error(request, str(exc))
        return redirect('network:router-import', pk=pk)

    return render(request, 'network/adopt_confirm.html', {
        'router': router,
        'plan': plan,
        'blocked': [e for e in plan if not e['ok']],
        'actionable': [e for e in plan if e['ok']],
    })


@login_required(login_url='login')
@permission_required('network.change_router', raise_exception=True)
@require_POST
def unadopt_object(request, pk):
    """Release an adopted object, leaving it exactly as we found it."""
    router = get_object_or_404(Router, pk=pk)
    subscriber = get_object_or_404(
        Subscriber, pk=request.POST.get('subscriber'))

    try:
        unadopt(router, request.POST.get('kind'),
                request.POST.get('identifier'), subscriber,
                actor=request.user,
                reason=request.POST.get('reason', ''))
    except (AdoptionError, RouterError) as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            'Released. The object is back to how it was and this system no '
            'longer manages it.')

    return redirect('network:router-import', pk=pk)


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


@login_required(login_url='login')
def operations_panel(request):
    """The live operations panel (P3.2), polled by HTMX.

    Deliberately a fragment rather than a page. The dashboard also carries
    accounting figures that change daily; polling the whole page every
    fifteen seconds to refresh a session count would be wasteful and would
    fight anyone reading the rest of it.

    Values are colored only when they are a problem — a zero in "routers
    down" is neutral, not red. A dashboard where everything is always
    colored is a dashboard nobody reads.
    """
    now = timezone.now()

    states = Subscriber.objects.aggregate(
        active=Count('pk', filter=Q(service_state=Subscriber.State.ACTIVE)),
        grace=Count('pk', filter=Q(service_state=Subscriber.State.GRACE)),
        suspended=Count('pk',
                        filter=Q(service_state=Subscriber.State.SUSPENDED)),
        drifted=Count('pk', filter=Q(sync_state=Subscriber.Sync.DRIFTED)),
    )

    routers = list(Router.objects.filter(enabled=True).select_related('pop'))

    # name the specific routers that are down — "2 routers down" costs a
    # click to act on, "mirpur-core, uttara-2 down" does not
    down = [r for r in routers
            if r.status in (Router.Status.UNREACHABLE, Router.Status.AUTH_FAILED)]

    # online now: sessions from each router's most recent snapshot
    latest_snapshots = {}
    for snapshot in (RouterSnapshot.objects
                     .filter(router__in=routers, reachable=True)
                     .order_by('router_id', '-created_at')):
        latest_snapshots.setdefault(snapshot.router_id, snapshot)

    stale_after = now - timezone.timedelta(minutes=5)
    online_now = 0
    fresh = False

    for router in routers:
        snapshot = latest_snapshots.get(router.pk)
        # hang the figures off the router so the template does not have to
        # do dictionary lookups it cannot express
        router.latest_sessions = snapshot.active_sessions if snapshot else None
        router.latest_cpu = f'{snapshot.cpu_load}%' if snapshot and snapshot.cpu_load else None

        if snapshot and snapshot.created_at >= stale_after:
            online_now += snapshot.active_sessions
            fresh = True

    return render(request, 'network/_operations_panel.html', {
        'states': states,
        'routers': routers,
        'down': down,
        'down_names': ', '.join(r.name for r in down),
        'dry_run_count': sum(1 for r in routers if r.dry_run),
        'online_now': online_now,
        # a session count from a snapshot older than the poll interval is not
        # "now", and saying so beats showing a confidently wrong number
        'online_detail': ('live' if fresh else 'no recent poll'),
        # kept short on purpose: the feed is peripheral vision, not a log
        # viewer, and a long one leaves the router table stranded beside a
        # column of whitespace
        'events': ServiceEvent.objects.all()[:8],
        'refreshed_at': now,
    })


@login_required(login_url='login')
def reconnect_status(request, pk):
    """HTMX fragment: has the router actually confirmed this reconnection?

    The collector is standing there. What they need is the truth about the
    router, not the truth about the database — the subscriber row says
    'active' the instant a payment lands, which is several seconds before
    the secret is actually re-enabled, and could be never if the router is
    unreachable. Showing a green tick off the database would teach
    collectors to trust a signal that does not mean what they think.
    """
    subscriber = get_object_or_404(
        Subscriber.objects.select_related('router'), pk=pk)

    if not (request.user.has_perm('subscribers.view_subscriber')
            or request.user.has_perm('billing.add_payment')):
        raise PermissionDenied

    job = (ProvisioningJob.objects
           .filter(subscriber=subscriber)
           .order_by('-created_at', '-id')
           .first())

    if job is None or job.state in (ProvisioningJob.State.QUEUED,
                                    ProvisioningJob.State.RUNNING):
        status, keep_polling = 'pending', True
    elif job.state == ProvisioningJob.State.FAILED:
        status, keep_polling = 'failed', False
    elif job.dry_run:
        status, keep_polling = 'dry_run', False
    else:
        status, keep_polling = 'done', False

    return render(request, 'network/_reconnect_status.html', {
        'subscriber': subscriber,
        'job': job,
        'status': status,
        'keep_polling': keep_polling,
    })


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
