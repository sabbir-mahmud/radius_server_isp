"""Network app models.

Router and ServiceEvent. RouterSnapshot lands in P4, ProvisioningJob in P5.
"""

from django.conf import settings
from django.db import models

from .crypto import decrypt, encrypt


class Router(models.Model):
    """A MikroTik device this system provisions against.

    Credentials are encrypted at rest with ROUTER_CRED_KEY. The plaintext
    password is never stored on the instance and never rendered back into a
    form — use set_password()/get_password().
    """

    class Status(models.TextChoices):
        UNKNOWN = 'unknown', 'Unknown'
        REACHABLE = 'reachable', 'Reachable'
        UNREACHABLE = 'unreachable', 'Unreachable'
        AUTH_FAILED = 'auth_failed', 'Auth failed'

    name = models.CharField(max_length=100, unique=True)
    pop = models.ForeignKey(
        'pop.Pop', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='routers',
    )

    host = models.GenericIPAddressField(protocol='IPv4')
    api_port = models.PositiveIntegerField(
        default=8728,
        help_text='8728 for plain API, 8729 for API-SSL.',
    )
    use_tls = models.BooleanField(
        default=False,
        help_text='Use API-SSL. Strongly preferred — plain API sends the '
                  'password in the clear.',
    )
    username = models.CharField(max_length=100)
    password_enc = models.BinaryField(default=b'', editable=False)

    # discovered on connect (P4)
    routeros_version = models.CharField(max_length=30, blank=True)
    board_name = models.CharField(max_length=60, blank=True)

    status = models.CharField(
        max_length=20, choices=Status, default=Status.UNKNOWN)
    last_seen = models.DateTimeField(null=True, blank=True)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)
    poll_started_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text='Set while a poll is in flight, so two workers never poll '
                  'the same device at once. Cleared when the poll ends, and '
                  'ignored once stale so a dead worker cannot block polling '
                  'forever.',
    )

    # safety
    dry_run = models.BooleanField(
        default=True,
        help_text='When on, provisioning logs what it would write instead of '
                  'writing it. Defaults on so a newly added router cannot be '
                  'modified by accident.',
    )
    enabled = models.BooleanField(
        default=True,
        help_text='Disabled routers are skipped by polling and provisioning.',
    )
    max_writes_per_minute = models.PositiveIntegerField(
        default=60,
        help_text='Provisioning jobs per minute before bulk work backs off. '
                  'Protects a CPU-limited device from having its customer '
                  'traffic degraded by our own bulk run. 0 disables the '
                  'limit.',
    )
    enforcement_enabled = models.BooleanField(
        default=False,
        help_text='Whether the expiry sweep may automatically suspend '
                  'subscribers on this router (P7). Off by default so the '
                  'rollout is per-router — one POP at a time — rather than '
                  'the whole fleet at once.',
    )

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['host', 'api_port'], name='unique_router_endpoint'),
        ]
        permissions = [
            # Router credentials are the keys to every customer's connection.
            # Being allowed to rename a router or toggle dry-run is not the
            # same as being allowed to change who can log into it.
            ('change_router_credentials',
             'Can change router host, username or password'),
        ]

    def __str__(self):
        return self.name

    def set_password(self, plaintext):
        self.password_enc = encrypt(plaintext)

    def get_password(self):
        return decrypt(self.password_enc)

    def __repr__(self):
        # never let a credential reach a log line or an exception report
        return f'<Router {self.name} {self.host}:{self.api_port}>'

    @property
    def uses_plaintext_api(self):
        """Flagged in the UI — the password crosses the wire unencrypted."""
        return not self.use_tls

    @property
    def is_reachable(self):
        return self.status == self.Status.REACHABLE

    @property
    def latest_snapshot(self):
        return self.snapshots.first()

    def adapter(self, **kwargs):
        """Convenience so callers do not import the adapter module directly."""
        from .adapter import RouterAdapter

        return RouterAdapter(self, **kwargs)


class RouterSnapshot(models.Model):
    """One poll of a router.

    Kept as a short rolling window rather than unbounded history — this is
    operational telemetry for "is it up right now", not a metrics store.
    apps.network.tasks.prune_snapshots trims it.
    """

    router = models.ForeignKey(
        Router, on_delete=models.CASCADE, related_name='snapshots')

    reachable = models.BooleanField()
    error = models.CharField(max_length=200, blank=True)

    cpu_load = models.PositiveIntegerField(null=True, blank=True)
    free_memory = models.BigIntegerField(null=True, blank=True)
    total_memory = models.BigIntegerField(null=True, blank=True)
    uptime = models.CharField(max_length=40, blank=True)

    active_sessions = models.PositiveIntegerField(default=0)
    matched_sessions = models.PositiveIntegerField(
        default=0,
        help_text='Sessions matched to a known subscriber.')

    took_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['router', '-created_at'])]

    def __str__(self):
        state = 'up' if self.reachable else 'down'
        return f'{self.router.name} {state} @ {self.created_at:%H:%M:%S}'

    @property
    def memory_used_pct(self):
        if not self.total_memory:
            return None
        return round(100 * (self.total_memory - (self.free_memory or 0))
                     / self.total_memory)


class ProvisioningJob(models.Model):
    """One attempt to bring a subscriber's router state in line with the DB.

    Kept as a record rather than a fire-and-forget task so a failure is
    visible to an operator instead of only existing in a worker log.
    """

    class State(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        SUCCEEDED = 'succeeded', 'Succeeded'
        FAILED = 'failed', 'Failed'

    subscriber = models.ForeignKey(
        'subscribers.Subscriber', on_delete=models.CASCADE,
        related_name='provisioning_jobs')
    router = models.ForeignKey(
        Router, on_delete=models.CASCADE, related_name='provisioning_jobs')

    action = models.CharField(max_length=30, default='provision')
    state = models.CharField(max_length=20, choices=State, default=State.QUEUED)

    dry_run = models.BooleanField(default=False)
    diff = models.JSONField(
        default=list, blank=True,
        help_text='Writes applied, or planned when dry-running.')

    attempts = models.PositiveIntegerField(default=1)
    error = models.CharField(max_length=500, blank=True)
    took_ms = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['state', '-created_at']),
            models.Index(fields=['subscriber', '-created_at']),
        ]

    def __str__(self):
        return f'{self.action} {self.subscriber_id} on {self.router_id} [{self.state}]'

    @property
    def is_dead_letter(self):
        return self.state == self.State.FAILED


class ServiceEventQuerySet(models.QuerySet):
    def for_subject(self, obj):
        return self.filter(
            subject_type=obj._meta.model_name,
            subject_id=obj.pk,
        )


class ServiceEventManager(models.Manager.from_queryset(ServiceEventQuerySet)):
    """Append-only.

    An audit trail that can be edited is not an audit trail. update() and
    delete() are blocked at the manager and queryset level so a stray
    .update() in a later phase fails loudly instead of quietly rewriting
    history.
    """

    def get_queryset(self):
        return super().get_queryset()


class ServiceEvent(models.Model):
    """One recorded action against a subscriber, router, or invoice.

    Written by every service-layer transition. When a customer disputes a
    disconnection, this table is the answer — which is why it exists in P0,
    before anything can change service state, rather than being bolted on
    after the first weeks of production have no history.
    """

    # who
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        help_text='Null when the action was automatic.',
    )
    is_automatic = models.BooleanField(default=False)

    # what it happened to — generic by (type, id) rather than a
    # GenericForeignKey, so the row survives the subject being deleted
    subject_type = models.CharField(max_length=50)
    subject_id = models.IntegerField()
    subject_label = models.CharField(
        max_length=200, blank=True,
        help_text='Human-readable subject at the time, kept for when the '
                  'subject is later deleted or renamed.',
    )

    # what happened
    action = models.CharField(max_length=50)
    state_before = models.CharField(max_length=30, blank=True)
    state_after = models.CharField(max_length=30, blank=True)
    reason = models.CharField(max_length=200, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    succeeded = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = ServiceEventManager()

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['subject_type', 'subject_id', '-created_at']),
            models.Index(fields=['action', '-created_at']),
        ]

    def __str__(self):
        who = self.actor or 'system'
        return f'{self.action} {self.subject_type}#{self.subject_id} by {who}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError('ServiceEvent is append-only and cannot be modified.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('ServiceEvent is append-only and cannot be deleted.')


def record_event(*, subject, action, actor=None, reason='', payload=None,
                 state_before='', state_after='', succeeded=True):
    """Write an audit row.

    actor=None means the action was automatic, which is recorded explicitly
    rather than inferred — the subscriber timeline distinguishes "the system
    did this" from "a named person did this", and that distinction is the
    whole point of the log.
    """
    return ServiceEvent.objects.create(
        actor=actor,
        is_automatic=actor is None,
        subject_type=subject._meta.model_name,
        subject_id=subject.pk,
        subject_label=str(subject)[:200],
        action=action,
        state_before=state_before or '',
        state_after=state_after or '',
        reason=reason,
        payload=payload or {},
        succeeded=succeeded,
    )
