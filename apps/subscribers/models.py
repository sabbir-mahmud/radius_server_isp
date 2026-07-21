"""Subscriber — replaces apps.clients.Clients.

Three things changed from the old model and each one matters:

  * `ip`, a single CharField labelled "IP/UserName" holding either a static
    IP or a PPPoE username, splits into a typed connection.
  * `service_state` and `expires_at` appear, which is what the whole
    enforcement loop keys off.
  * Foreign keys become PROTECT/SET_NULL. The old model used CASCADE
    everywhere, so deleting a package deleted its subscribers and a damaged
    ONU deleted the customer.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.network.crypto import decrypt, encrypt


class Subscriber(models.Model):
    class Connection(models.TextChoices):
        PPPOE = 'pppoe', 'PPPoE'
        STATIC_IP = 'static_ip', 'Static IP'

    class State(models.TextChoices):
        PENDING = 'pending', 'Pending'
        ACTIVE = 'active', 'Active'
        GRACE = 'grace', 'Grace'
        SUSPENDED = 'suspended', 'Suspended'
        TERMINATED = 'terminated', 'Terminated'

    class Sync(models.TextChoices):
        SYNCED = 'synced', 'Synced'
        PENDING = 'pending', 'Pending'
        DRIFTED = 'drifted', 'Drifted'
        FAILED = 'failed', 'Failed'

    # identity
    account_no = models.CharField(
        max_length=30, unique=True,
        help_text='Human-facing account number shown to the customer.',
    )
    name = models.CharField(max_length=150)
    email = models.EmailField(max_length=150, blank=True)
    phone = models.CharField(max_length=30)
    nid = models.CharField(max_length=50, blank=True)
    address = models.CharField(max_length=255)

    # connection
    connection_type = models.CharField(max_length=20, choices=Connection)
    pppoe_username = models.CharField(
        max_length=64, unique=True, null=True, blank=True,
        help_text='Unique across the whole system, not per router, so a '
                  'subscriber cannot exist twice.',
    )
    pppoe_password_enc = models.BinaryField(default=b'', editable=False)
    static_ip = models.GenericIPAddressField(
        protocol='IPv4', unique=True, null=True, blank=True)
    mac_address = models.CharField(
        max_length=17, blank=True,
        help_text='Optional ARP binding for static-IP subscribers.',
    )

    # service
    router = models.ForeignKey(
        'network.Router', on_delete=models.PROTECT, related_name='subscribers')
    package = models.ForeignKey(
        'billing.Package', on_delete=models.PROTECT, related_name='subscribers')
    onu = models.ForeignKey(
        'onu.Onu', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='subscribers')
    pop = models.ForeignKey(
        'pop.Pop', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='subscribers')

    service_state = models.CharField(
        max_length=20, choices=State, default=State.PENDING,
        help_text='Never assign directly — go through '
                  'apps.subscribers.services.transition().',
    )
    expires_at = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text='When paid service ends. NULL never expires — migrated '
                  'subscribers have no source data for this and must not be '
                  'suspended until a payment sets it.',
    )
    grace_days = models.PositiveIntegerField(
        default=3,
        help_text='Days of service after expiry before suspension.',
    )
    auto_renew = models.BooleanField(default=True)

    sync_state = models.CharField(
        max_length=20, choices=Sync, default=Sync.PENDING)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created', '-id']
        indexes = [
            models.Index(fields=['service_state', 'expires_at']),
            models.Index(fields=['sync_state']),
        ]
        constraints = [
            models.CheckConstraint(
                name='pppoe_requires_username',
                condition=~Q(connection_type='pppoe') | Q(pppoe_username__isnull=False),
            ),
            models.CheckConstraint(
                name='static_requires_ip',
                condition=~Q(connection_type='static_ip') | Q(static_ip__isnull=False),
            ),
        ]
        permissions = [
            # Deliberately separate from change_subscriber. Correcting a
            # typo in someone's address and cutting off their internet are
            # not the same act, and a role that needs the first must not
            # silently acquire the second.
            ('suspend_subscriber',
             'Can suspend or restore a subscriber\'s service'),
            ('terminate_subscriber',
             'Can terminate a subscriber permanently'),
            ('change_package',
             'Can move a subscriber onto a different package'),
        ]

    def __str__(self):
        return f'{self.name} ({self.account_no})'

    # credentials
    def set_pppoe_password(self, plaintext):
        self.pppoe_password_enc = encrypt(plaintext)

    def get_pppoe_password(self):
        """Readable, not hashed — support staff read it back to customers."""
        return decrypt(self.pppoe_password_enc)

    # derived state
    @property
    def is_online_eligible(self):
        """Whether the router should currently be letting this user connect."""
        return self.service_state in (self.State.ACTIVE, self.State.GRACE)

    @property
    def suspend_at(self):
        """When grace ends. None if there is no expiry."""
        if self.expires_at is None:
            return None
        return self.expires_at + timezone.timedelta(days=self.grace_days)

    @property
    def days_until_expiry(self):
        if self.expires_at is None:
            return None
        return (self.expires_at - timezone.now()).days

    @property
    def connection_identifier(self):
        """What identifies this subscriber on the router."""
        if self.connection_type == self.Connection.PPPOE:
            return self.pppoe_username
        return self.static_ip

    @property
    def owned_comment(self):
        """Ownership tag written into the RouterOS comment field (P5).

        The reconciler only touches objects carrying this marker, which is
        what stops it deleting hand-built router config.
        """
        return f'ispms:sub:{self.pk}'


class EnforcementPolicy(models.Model):
    """Runtime switches for the automatic enforcement loop (P7). Singleton.

    These live in the database rather than in settings because the two most
    important of them — the kill switch and shadow mode — have to be
    reachable in the middle of an incident, by someone who cannot deploy.
    A setting that needs a release to flip is not a kill switch.

    Defaults are the safe end of every switch: enforcement off, shadow on.
    A fresh install therefore observes and reports but disconnects nobody.
    """

    enabled = models.BooleanField(
        default=False,
        help_text='Master switch for automatic suspension. Off means the '
                  'sweep still runs and still records what it would do, but '
                  'nothing is suspended. This is the kill switch.',
    )
    shadow_mode = models.BooleanField(
        default=True,
        help_text='Compute every transition and record it, execute none of '
                  'them. The gate P7 must pass for a full week before '
                  'enforcement is allowed to touch anyone.',
    )

    breaker_percent = models.PositiveIntegerField(
        default=5,
        help_text='A sweep suspending more than this share of active '
                  'subscribers stops and asks for approval.',
    )
    breaker_absolute = models.PositiveIntegerField(
        default=25,
        help_text='Hard ceiling on one sweep, whichever is lower.',
    )
    breaker_floor = models.PositiveIntegerField(
        default=5,
        help_text='Sweeps at or below this size never trip, regardless of '
                  'percentage. Without a floor a small or brand-new fleet '
                  'has a threshold near zero and every routine suspension '
                  'needs approval, which trains operators to approve '
                  'without reading.',
    )
    batch_ttl_hours = models.PositiveIntegerField(
        default=12,
        help_text='How long a pending suspension batch stays approvable. A '
                  'stale batch must not execute a day later against data '
                  'that has since changed.',
    )

    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )

    class Meta:
        verbose_name = 'enforcement policy'
        verbose_name_plural = 'enforcement policy'

    def __str__(self):
        if not self.enabled:
            return 'Enforcement: OFF (kill switch engaged)'
        return f'Enforcement: {"shadow" if self.shadow_mode else "LIVE"}'

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def is_live(self):
        """Whether this sweep may actually suspend anyone."""
        return self.enabled and not self.shadow_mode

    def breaker_threshold(self, active_count):
        """Suspending more than this many in one sweep stops and asks.

        The share of the active base, floored so small fleets stay workable
        and capped so large ones cannot lose hundreds of customers to one
        bad sweep. On 2,000 active that is 25; on 100 it is 5.
        """
        share = active_count * self.breaker_percent // 100
        return min(max(share, self.breaker_floor), self.breaker_absolute)


class SweepRun(models.Model):
    """One execution of the expiry sweep.

    Recorded even when it does nothing, because "the sweep has not run in 30
    minutes" is itself an alertable condition — a silently dead beat leaves
    non-payers online indefinitely and nobody notices until the month's
    revenue is wrong.
    """

    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    shadow = models.BooleanField(default=True)
    live = models.BooleanField(
        default=False,
        help_text='Whether this run was permitted to execute suspensions.')

    to_grace = models.PositiveIntegerField(default=0)
    to_suspended = models.PositiveIntegerField(default=0)
    candidates = models.PositiveIntegerField(
        default=0,
        help_text='Suspension candidates found, whether or not executed.')

    breaker_tripped = models.BooleanField(default=False)
    batch = models.ForeignKey(
        'SuspensionBatch', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='sweep_runs')

    error = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['-started_at', '-id']

    def __str__(self):
        mode = 'shadow' if self.shadow else 'live'
        return f'sweep {self.started_at:%Y-%m-%d %H:%M} ({mode})'

    @property
    def took_ms(self):
        if self.finished_at is None:
            return None
        return int((self.finished_at - self.started_at).total_seconds() * 1000)


class SuspensionBatch(models.Model):
    """A set of suspensions the circuit breaker held back for approval.

    A clock skew, a botched migration or a bad billing_cycle_days is far more
    likely to produce "3,000 subscribers expired at once" than reality is.
    This model is what turns that into a notification instead of an outage.
    """

    class State(models.TextChoices):
        PENDING = 'pending', 'Pending approval'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'
        EXPIRED = 'expired', 'Expired unapproved'
        EXECUTED = 'executed', 'Executed'

    state = models.CharField(
        max_length=20, choices=State, default=State.PENDING, db_index=True)

    candidate_count = models.PositiveIntegerField()
    active_count = models.PositiveIntegerField(
        help_text='Active subscribers at the time, for context on the share.')
    threshold = models.PositiveIntegerField(
        help_text='The limit that was exceeded.')

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(
        help_text='After this the batch can no longer be approved.')

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='reviewed_batches')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        permissions = [
            ('approve_suspensionbatch',
             'Can approve a held-back batch of suspensions'),
        ]

    def __str__(self):
        return (f'batch of {self.candidate_count} '
                f'({self.get_state_display().lower()})')

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_actionable(self):
        return self.state == self.State.PENDING and not self.is_expired

    @property
    def share_of_active(self):
        if not self.active_count:
            return 0.0
        return round(100 * self.candidate_count / self.active_count, 1)


class SuspensionBatchItem(models.Model):
    """One subscriber inside a held batch.

    Snapshots the expiry that made them a candidate, so an approver can see
    the actual dates rather than trusting that the sweep read them correctly
    — if the batch was caused by a date bug, the dates are the evidence.
    """

    batch = models.ForeignKey(
        SuspensionBatch, on_delete=models.CASCADE, related_name='items')
    subscriber = models.ForeignKey(
        Subscriber, on_delete=models.CASCADE, related_name='batch_items')

    expires_at_snapshot = models.DateTimeField(null=True, blank=True)
    grace_days_snapshot = models.PositiveIntegerField(default=0)
    executed = models.BooleanField(default=False)
    skipped_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ['subscriber__account_no', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['batch', 'subscriber'], name='one_batch_row_per_sub'),
        ]

    def __str__(self):
        return f'{self.subscriber} in {self.batch_id}'


class ShadowDecision(models.Model):
    """What the sweep would have done, when it was not allowed to do it.

    The exit criterion for P7 is a week where these match what staff did by
    hand. Storing them individually rather than as a count is the difference
    between "close enough" and being able to explain every difference.
    """

    sweep_run = models.ForeignKey(
        SweepRun, on_delete=models.CASCADE, related_name='decisions')
    subscriber = models.ForeignKey(
        Subscriber, on_delete=models.CASCADE, related_name='shadow_decisions')

    from_state = models.CharField(max_length=20)
    to_state = models.CharField(max_length=20)
    reason = models.CharField(max_length=200)
    expires_at_snapshot = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['subscriber', '-created_at']),
            models.Index(fields=['to_state', '-created_at']),
        ]

    def __str__(self):
        return (f'would move {self.subscriber_id} '
                f'{self.from_state} -> {self.to_state}')
