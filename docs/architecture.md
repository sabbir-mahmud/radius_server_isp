# Architecture

How the pieces fit, and why they are arranged this way. For the phase-by-phase
build plan see [`notes/`](../notes/).

## Shape

Server-rendered Django. HTMX handles live regions and inline actions; Alpine
handles local UI state. There is no API layer and no SPA — the whole product is
an internal tool for a handful of staff, and an API would be surface area with
no consumer.

```
Browser  ──▶  Django views ──▶  service layer ──▶  PostgreSQL
                                      │
                                      └──▶ Redis queue ──▶ Celery workers ──▶ MikroTik routers
                                                                              (phases 4–7)
```

Django owns the truth. Routers are treated as caches of that truth and are made
to agree with it — see [Drift](#drift-phases-5).

## Apps

| App | Holds |
|-----|-------|
| `apps.core` | Shared form plumbing (`TailwindFormMixin`), template tags, `seed_demo` |
| `apps.users` | Custom email-based `User`, role groups, `Profile` |
| `apps.network` | `Router`, `ServiceEvent` audit log, credential crypto, Celery tasks |
| `apps.subscribers` | `Subscriber`, the service state machine, filters |
| `apps.billing` | `Package`; invoices and payments arrive in phase 6 |
| `apps.onu` `apps.pop` | Equipment and distribution points |
| `apps.tasks` `apps.warehouse` `apps.employ` | Field operations |
| `apps.accountants` | Dashboard, owners, investment/earnings ledger |
| `apps.clients` `apps.packages` | **Legacy.** Superseded by `subscribers` and `billing`. Models kept so the historical data migration stays reversible; routes redirect |

## Key decisions

### Service state is a state machine

`Subscriber.service_state` moves through `pending → active → grace → suspended`
(plus `terminated`), and **only** `apps.subscribers.services.transition()` may
write it. That function validates the move against a transition table, marks the
subscriber out of sync, writes a `ServiceEvent`, and enqueues provisioning.

The alternative — letting views set the field — means a customer can lose
internet with no record of who did it or why. The audit trail is the point.

### The audit log is append-only

`ServiceEvent.save()` raises if the row already has a primary key, and
`delete()` always raises. An audit trail that can be edited is not an audit
trail. It stores `subject_label` alongside the foreign key so a row stays
readable after its subject is deleted, and `actor=None` explicitly means the
action was automatic rather than being inferred later.

### Connection identity is typed

The original model had one `CharField` labelled `"IP/UserName"` holding either a
static IP or a PPPoE username. That is unprovisionable — you cannot tell what to
create on the router. It is now `connection_type` plus typed fields, with
database check constraints so a PPPoE row cannot exist without a username.

### Packages will map to PPP profiles

`Package.rate_limit` renders the RouterOS string, and `Package.profile_name`
renders the name of a PPP profile mirrored onto each router. Phase 5 points
PPPoE secrets at those profiles rather than setting a rate limit per secret, so
changing a plan's speed is one edit per router instead of one per subscriber —
and there is no partial-failure state where some subscribers got the new speed.

`rate_limit` is built in exactly one place, with a test asserting the order:
RouterOS writes `rx/tx` **from the router's point of view**, so `rx` is the
subscriber's *upload*. Reversing it ships a fast upload and a slow download and
gets reported as "the internet is slow", not as a config bug.

### Foreign keys protect data

`Subscriber.router` and `.package` are `PROTECT`; `.onu` and `.pop` are
`SET_NULL`. The original schema used `CASCADE` throughout, so deleting a package
deleted its subscribers and a damaged ONU deleted the customer.

### Router credentials are encrypted, not hashed

The provisioning worker has to *use* them, so they are Fernet-encrypted with
`ROUTER_CRED_KEY` from the environment — never in the database. `Router.__repr__`
is overridden so a credential cannot reach a log line or an exception report.

`dry_run` defaults to `True` on new routers so one cannot be written to by
accident.

### `expires_at` may be NULL, and NULL never expires

Subscribers migrated from the old schema have no billing history, so their
expiry is `NULL`. The phase 7 sweep must filter these out explicitly. Inventing
a date instead would suspend the entire migrated customer base on the first run.

## Drift (phases 5+)

Going direct-API instead of RADIUS buys simplicity and costs one hard problem:
the router holds state we pushed, and the two can disagree — a failed push, a
technician editing WinBox at 2am, a config restored from an old backup.

Three rules pay for it:

1. **Desired state, not commands.** Every operation is `ensure_*` and
   idempotent, so replaying it is always safe.
2. **We only touch what we own.** Every created object carries
   `ispms:<kind>:<pk>` in its RouterOS `comment`, and the reconciler ignores
   anything without it. Without this, its first run on a production router
   deletes every hand-made secret.
3. **Reconcile continuously, heal deliberately.** Drift that costs revenue or
   harms a customer is healed automatically and logged loudly. An owned object
   with no matching subscriber is *never* auto-deleted — that is what a bad
   migration looks like, and it needs a human.

## Frontend

Tailwind v4, configured CSS-first in `static/src/input.css`. Colours resolve to
custom properties that flip per theme, so utilities are theme-aware without a
`dark:` variant on any colour, and the theme toggle beats
`prefers-color-scheme` in both directions.

Rules: `brass` is the only accent; `state-*` colours are for service state only;
status always carries a text label, never colour alone; network values render
monospace with tabular numerals.

Components live in `templates/ui/` — `pill`, `field`, `form`, `kpi`, `empty`,
`confirm`, `nav_link`, `pagination`. Forms are a loop over `ui/field.html`, with
widget classes applied by `TailwindFormMixin` in Python. This is what replaced
crispy-forms.

`templates/generic/form.html` and `confirm_delete.html` back the plain CRUD
screens, which are genuinely identical. List screens stay per-app because their
columns differ and that is where the information design lives.

## Testing

56 tests, run under `-W error::UserWarning`. Notable areas:

- **Authorization** (`apps/users/tests.py`) — both historical holes are pinned as
  regressions: anonymous access to user management, and `has_perm` returning
  `True` unconditionally.
- **Pagination** (`apps/subscribers/test_pagination.py`) — walks every page and
  asserts each row appears exactly once. An unordered queryset returns 200 on
  every page while silently duplicating and dropping rows, so this is the only
  check that catches it.
- **Rate-limit direction** — asserts upload comes first in the RouterOS string.
- **Credentials** — round-trip encryption, and that a password never appears in
  `repr()` or the stored bytes.
- **State machine** — every legal and illegal transition.
