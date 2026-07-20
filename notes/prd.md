# PRD — From CRUD app to network control plane

> Product requirements and technical plan for turning this project from a
> record-keeping system into one that provisions and enforces internet service
> on MikroTik routers.
>
> Rendered version with styled diagrams and UI mockups:
> https://claude.ai/code/artifact/08635ccb-3c47-40f8-a389-01f2e80bb333

| | |
|---|---|
| Enforcement | RouterOS API, direct |
| Frontend | Tailwind · HTMX · Alpine |
| Scale target | Single ISP, ~5k subscribers |
| Baseline | Django 6.0 · Python 3.14 |

The system currently records who your subscribers are. This plan makes it
*enforce* what they have paid for — provisioning PPPoE and static-IP service,
shaping bandwidth to the package, and cutting access when a subscription lapses.

**Phases 0–3 of this plan are implemented.** Phases 4–7 are not. See
[README.md](README.md) for current status.

---

## 1. Where we stand

An honest read of the codebase as it was before this work started.

What existed was a competent set of CRUD screens: clients, ONU devices, POPs,
packages, tasks, warehouse stock, employees, and a small accounting ledger. It
was a **record-keeping system**. Every gap below is the distance between that
and the product described here.

| Capability | Then | Gap |
|---|---|---|
| MikroTik connection | None | No router model, no credentials, no API client. Entirely greenfield. |
| RADIUS | None | The README called this "a Radius server". There is no RADIUS code anywhere. Per the decision below we go direct-API and **drop the RADIUS framing** — the name should change. |
| Subscription expiry | None | `Clients` had no expiry date, no billing period, no renewal. "Cut on expiry" had nothing to hang off. |
| Billing & payments | None | `Invest`/`Earning` are freetext ledger lines, not per-subscriber invoices. No payment records, no receipts, no arrears. |
| Connection identity | Conflated | `Clients.ip` was one `CharField` labelled *"IP/UserName"*, holding either a static IP or a PPPoE username. Must be split before anything can be provisioned. |
| Speed definition | Insufficient | `Package.speed` was a single integer. RouterOS rate-limits need separate upload and download, plus burst. |
| Scheduled jobs | None | No Celery, no cron. Automatic anything requires a worker. |
| Authorization | **Broken** | `has_perm()` and `has_module_perms()` returned `True` unconditionally — every logged-in user was a full admin. |
| Audit trail | None | Nothing recorded who changed what. Unacceptable once the software can disconnect paying customers. |
| Database | SQLite | Fine for CRUD; will not survive concurrent Celery workers writing provisioning state. |

> **Blocking defect.** The permissions bug was not a "later" item. The moment
> this system can disable a subscriber's internet, an authorization hole means
> any account can cut service for the entire customer base. Fixed in Phase 0,
> before any router ever gets touched.

---

## 2. Scope & users

Four roles, each with a genuinely different job. Originally they all shared one
god-mode login.

| Role | Needs to | Must never |
|---|---|---|
| **Owner** | See revenue, arrears, churn, router health. Approve pricing. | — |
| **Manager** | Add and edit subscribers, change packages, waive fees, override a suspension. | Edit router credentials or the accounting ledger. |
| **Collector** | Record a payment from a doorstep visit and reconnect that subscriber on the spot. | Edit packages, delete subscribers, or reach any router directly. |
| **Technician** | See assigned tasks, ONU and POP data, live signal, subscriber contacts. | Touch billing or payments. |

### The stories that define the release

1. As a **manager**, I add a subscriber, pick a package and a router, choose
   PPPoE, and the account is live on the router within seconds — without opening
   WinBox.
2. As the **system**, when a subscription passes expiry plus grace, I suspend the
   account, drop the live session, and log why.
3. As a **collector**, I record a cash payment on my phone and the subscriber is
   back online before I leave their door.
4. As a **manager**, I upgrade a subscriber from 10 Mbps to 20 Mbps and their
   speed changes without a reconnect.
5. As an **owner**, I see which subscribers are online right now, and which
   routers have stopped answering.

### Out of scope for this release

Multi-tenancy, a subscriber-facing portal, automated payment gateways (bKash and
Nagad are recorded manually as payment *methods*), SMS notifications, and
hotspot/voucher management. Each is additive later; none changes the core design.

---

## 3. Architecture

Django owns the truth. Routers are treated as caches of that truth, and are made
to agree with it.

```mermaid
flowchart TB
    subgraph browser["Browser"]
        UI["Tailwind + HTMX + Alpine<br/>server-rendered pages"]
    end

    subgraph django["Django 6.0"]
        V["Views &amp; Forms"]
        SVC["Service layer<br/>subscriber / billing / provisioning"]
        M[("PostgreSQL<br/>source of truth")]
    end

    subgraph workers["Celery"]
        BEAT["Beat scheduler"]
        W1["Provisioning worker"]
        W2["Reconciler"]
        W3["Poller"]
    end

    subgraph net["Field"]
        R1["MikroTik router"]
        R2["MikroTik router"]
    end

    UI --> V
    V --> SVC
    SVC --> M
    SVC -- enqueue --> Q(["Redis queue"])
    BEAT -- expiry sweep --> Q
    Q --> W1
    Q --> W2
    Q --> W3
    W1 -- "write: secrets, queues" --> R1
    W2 -- "read + heal" --> R1
    W3 -- "poll sessions" --> R2
    W1 --> M
    W2 --> M
    W3 --> M
```

### Stack additions

| Component | Choice | Why this one |
|---|---|---|
| RouterOS client | `librouteros 4.1.1` | Pure-Python, actively maintained, supports API-SSL on 8729. Thin enough that we wrap it in our own adapter rather than depending on its shape. |
| Database | PostgreSQL 16+ | Concurrent workers, row locking for the expiry sweep, real `JSONB` for audit payloads. |
| Queue & scheduler | Celery 5.6 + Redis | Beat drives the expiry sweep and reconciler; the same broker backs interactive provisioning jobs. |
| Credential encryption | `cryptography` Fernet | Router passwords encrypted at rest with a key from the environment, never in the database in plaintext. |
| CSS | Tailwind CLI (standalone) | No Node toolchain in the Django image. Replaces `crispy-forms`. |
| Interactivity | HTMX 2 + Alpine 3 | Live dashboards and inline actions without an API layer or an SPA. |

### New Django apps

`apps.clients` is superseded by `apps.subscribers` — a rename that carries real
meaning, since a subscriber has a service state and a billing relationship that
a "client" record never did.

- `apps.network` — routers, credentials, the RouterOS adapter, provisioning
  jobs, reconciliation, audit log.
- `apps.subscribers` — subscriber identity, connection config, service state machine.
- `apps.billing` — packages, subscriptions, invoices, payments.

---

## 4. The drift problem

Going direct-API instead of RADIUS buys simplicity and hands you one hard
problem in exchange. This is how we pay for it.

With RADIUS, the router asks permission on every authentication — it holds no
state worth losing. Direct API inverts that: we *push* configuration onto the
router and it keeps that config indefinitely. Every push is a chance for the two
to disagree.

**How the two fall out of sync**

- A push fails midway — router unreachable, API timeout, worker dies.
- A technician edits a PPPoE secret by hand in WinBox at 2am to fix an outage.
- A router is restored from an older backup, silently reverting weeks of changes.
- Someone deletes a subscriber in Django while the router is offline.

Left alone, drift means a subscriber who paid stays cut off, or — far worse for
the business — a subscriber who stopped paying stays online for months.

### Rule 1 — Desired state, not commands

The database stores what *should* be true on each router. Provisioning never
expresses "disable this user"; it expresses "this subscriber's desired state is
suspended" and a worker makes the router match. Every operation is idempotent,
so replaying it is always safe.

### Rule 2 — We only ever touch what we own

Every object this system creates on a router carries an ownership marker in its
`comment` field. The reconciler will not modify or delete anything lacking that
marker, so hand-built config, other tooling, and infrastructure rules survive.

```python
# Every managed object is tagged on create, and matched on tag thereafter
COMMENT_PREFIX = "ispms"

# /ppp/secret comment   ->  ispms:sub:1042
# /queue/simple comment ->  ispms:sub:1042
# /ppp/profile comment  ->  ispms:pkg:7

def owned_tag(kind: str, pk: int) -> str:
    return f"{COMMENT_PREFIX}:{kind}:{pk}"

def is_ours(row: dict) -> bool:
    return row.get("comment", "").startswith(COMMENT_PREFIX + ":")
```

> **Why this matters more than it looks.** Without ownership tags, the first
> reconciler run on a production router deletes every PPPoE secret an engineer
> ever made by hand, because none of them appear in the database. This single
> convention is the difference between a safe reconciler and an outage.

### Rule 3 — Reconcile continuously, heal deliberately

Every 15 minutes a reconciler pulls each router's owned objects, diffs them
against desired state, and records the delta. What it does next depends on the
direction of the error:

| Drift | Business risk | Action |
|---|---|---|
| Should be suspended, is active | Revenue loss | Heal immediately, automatically. Log it. |
| Should be active, is suspended | **Customer harm** | Heal immediately, automatically. Alert loudly — a paying customer was offline. |
| Speed doesn't match package | Moderate | Heal automatically on the next pass. |
| Owned object on router, no subscriber in DB | Ambiguous | **Never auto-delete.** Flag for human review — this is what a bad migration looks like. |
| Untagged object | None | Ignore entirely. Not ours. |

---

## 5. Data model

The reshaping is concentrated in three places: connection identity, the billing
period, and router state.

```mermaid
erDiagram
    ROUTER ||--o{ SUBSCRIBER : serves
    ROUTER ||--o{ PROVISIONING_JOB : targets
    POP ||--o{ ROUTER : houses
    PACKAGE ||--o{ SUBSCRIBER : shapes
    PACKAGE ||--o{ ROUTER_PROFILE : "mirrored as"
    SUBSCRIBER ||--o{ SUBSCRIPTION : has
    SUBSCRIBER ||--o{ INVOICE : billed
    SUBSCRIBER ||--o{ SESSION : connects
    SUBSCRIBER ||--o{ SERVICE_EVENT : logs
    INVOICE ||--o{ PAYMENT : settles
    ONU ||--o| SUBSCRIBER : "installed at"

    ROUTER {
        string name
        string host
        int api_port
        bytes password_enc
        string status
        datetime last_seen
    }
    SUBSCRIBER {
        string name
        string connection_type
        string pppoe_username
        inet static_ip
        string service_state
        datetime expires_at
    }
    PACKAGE {
        int download_kbps
        int upload_kbps
        int billing_cycle_days
        decimal price
    }
    INVOICE {
        string number
        decimal total
        string status
        date due_date
    }
```

### Subscriber — the central rework

The single `ip` field becomes an explicit connection type with type-specific
fields, and gains the service state and expiry that everything else keys off.

| Field | Type | Notes |
|---|---|---|
| `connection_type` | choice | `pppoe` \| `static_ip`. Determines which fields are required and which RouterOS objects get created. |
| `pppoe_username` | char, unique, null | Required when `pppoe`. Unique across the whole system, not per-router — prevents a subscriber existing twice. |
| `pppoe_password` | encrypted char | Auto-generated on create. Retrievable by staff for support calls, so encrypted rather than hashed. |
| `static_ip` | inet, unique, null | Required when `static_ip`. A real `GenericIPAddressField`, not a `CharField`. |
| `mac_address` | char, null | Optional ARP binding for static-IP subscribers. |
| `router` | FK → Router | Which router terminates this subscriber. |
| `package` | FK → Package | Drives the rate limit. |
| `service_state` | choice | `pending` · `active` · `grace` · `suspended` · `terminated`. Never edited directly — only through service-layer transitions. |
| `expires_at` | datetime | The field the entire product hinges on. Indexed, since the expiry sweep queries it every 15 minutes. |
| `grace_days` | int, default 3 | Per-subscriber override of the global default. |
| `auto_renew` | bool | Whether an invoice is raised automatically at period end. |
| `sync_state` | choice | `synced` · `pending` · `drifted` · `failed`. Surfaced in the UI so operators can see what the router hasn't caught up on. |

> **Migration note.** The existing `Clients.ip` column holds a mix of IPs and
> usernames. A data migration must classify each row — anything parsing as an
> IPv4 address becomes `static_ip`, everything else becomes `pppoe_username` —
> and write unclassifiable rows to a report for manual cleanup rather than
> guessing. Also note `client_id` is a manually-entered unique integer; keep it
> as a human-facing account number, but stop treating it as a key.

### Package — speed made real

`speed` splits into `download_kbps` and `upload_kbps`, with optional burst. It
also gains `billing_cycle_days`, which is what converts a payment into an expiry
date.

### Router

Host, API port (`8728` plain, `8729` for API-SSL), username, a Fernet-encrypted
password, a `reachable` flag with `last_seen`, and the RouterOS version
discovered on connect. A `dry_run` boolean per router lets you point at
production and watch what *would* happen before enabling writes.

### ServiceEvent — the audit log

Append-only. Every state transition, every provisioning attempt, every manual
override records actor, subscriber, router, action, before/after state, the raw
RouterOS response, and whether it was automatic. When a customer insists they
were cut off unfairly, this table is the answer.

---

## 6. RouterOS mapping

### Packages become PPP profiles

The obvious approach sets a `rate-limit` on each individual PPPoE secret.
**Don't.** Instead mirror each package as a **PPP profile** on every router and
point secrets at the profile.

The payoff: changing a package's speed becomes *one* profile edit per router
rather than an edit per subscriber. Repricing 800 subscribers on the 10 Mbps
plan is a handful of API calls instead of eight hundred — and there is no
partial-failure state where some subscribers got the new speed and others didn't.

```
# Package "Home 10M" -> one profile per router, tagged as ours
/ppp/profile/add
    name=ispms-home-10m
    rate-limit=2M/10M          # rx (upload) / tx (download)
    comment=ispms:pkg:7

# Subscriber -> secret bound to that profile, no per-user rate-limit
/ppp/secret/add
    name=rahman.k
    password=<generated>
    service=pppoe
    profile=ispms-home-10m
    comment=ispms:sub:1042
```

> **Direction trap.** RouterOS `rate-limit` is written `rx-rate/tx-rate` from the
> *router's* point of view: `rx` is the subscriber's **upload**, `tx` is their
> **download**. Getting this backwards ships everyone a 10 Mbps upload and a
> 2 Mbps download, and it will be reported as "the internet is slow", not as a
> config bug. The adapter must build this string in exactly one function, with a
> test asserting the order.

### Object map

| Action | PPPoE subscriber | Static-IP subscriber |
|---|---|---|
| Provision | `/ppp/secret/add` bound to the package profile | `/queue/simple/add` with `target=<ip>`, `max-limit=up/down`; optional `/ip/arp/add` |
| Change package | `/ppp/secret/set profile=` — applies on next reconnect, or immediately if we bounce the session | `/queue/simple/set max-limit=` — applies instantly |
| Suspend | `/ppp/secret/set disabled=yes`, then `/ppp/active/remove` | Add IP to the `ispms-suspended` address-list, which a firewall rule drops |
| Restore | `/ppp/secret/set disabled=no` | Remove from the suspended address-list |
| Terminate | Remove secret and active session | Remove queue, ARP entry, and address-list entry |
| Observe | `/ppp/active/print` — uptime, address, bytes | `/queue/simple/print stats` — throughput counters |

> **Disabling alone is not disconnecting.** Setting `disabled=yes` on a PPPoE
> secret stops the *next* authentication. An already-connected subscriber stays
> online — potentially for weeks, since PPPoE sessions don't re-auth on a timer.
> Suspension is only real when the active session is removed too. Both calls,
> always, in that order.

### Adapter shape

`librouteros` is wrapped rather than used directly throughout the codebase. The
adapter owns connection pooling, timeouts, retries with backoff, dry-run
short-circuiting, ownership tagging, and translating RouterOS errors into typed
exceptions the service layer can reason about. Views and tasks never import
`librouteros`.

```python
class RouterAdapter:
    def __init__(self, router: Router, *, dry_run: bool = False): ...

    # raises RouterUnreachable | RouterAuthFailed | RouterRejected
    def ensure_profile(self, package: Package) -> str: ...
    def ensure_pppoe_secret(self, sub: Subscriber) -> None: ...
    def ensure_queue(self, sub: Subscriber) -> None: ...
    def set_enabled(self, sub: Subscriber, enabled: bool) -> None: ...
    def kick_session(self, sub: Subscriber) -> bool: ...
    def list_owned(self, kind: str) -> list[dict]: ...
```

Every method is named `ensure_*` deliberately: each one is idempotent and
converges toward desired state, whether the object already exists or not.

---

## 7. Service lifecycle

Five states and the transitions between them. Nothing else may write
`service_state`.

```mermaid
stateDiagram-v2
    [*] --> pending: created
    pending --> active: first payment recorded
    active --> grace: expires_at passed
    grace --> active: payment recorded
    grace --> suspended: grace period elapsed
    suspended --> active: payment recorded
    active --> suspended: manual suspend
    suspended --> terminated: manual termination
    active --> terminated: manual termination
    terminated --> [*]

    note right of grace
        Still online.
        Warned, not cut.
    end note

    note right of suspended
        Secret disabled and
        session dropped, or
        IP blackholed.
    end note
```

### The expiry sweep

A Celery beat task every 15 minutes. It selects candidates with
`select_for_update(skip_locked=True)` so overlapping runs can't double-process a
subscriber, and it enqueues provisioning rather than calling routers inline — a
slow or dead router must never stall the sweep.

```python
@shared_task
def sweep_expiries():
    now = timezone.now()

    # active -> grace
    for sub in Subscriber.objects.select_for_update(skip_locked=True).filter(
        service_state="active", expires_at__lt=now
    ):
        transition(sub, "grace", reason="expired", actor=None)

    # grace -> suspended, once grace_days have elapsed
    for sub in Subscriber.objects.select_for_update(skip_locked=True).filter(
        service_state="grace",
        expires_at__lt=now - F("grace_days") * timedelta(days=1),
    ):
        transition(sub, "suspended", reason="grace_elapsed", actor=None)
        provision_subscriber.delay(sub.pk)   # router work happens off the sweep
```

### Reconnection is the fast path

A collector standing at a subscriber's door needs reconnection to feel instant.
Recording a payment writes the payment, extends `expires_at` by the package's
cycle, transitions to `active`, and enqueues provisioning on a **high-priority
queue** that jumps ahead of bulk reconciliation work. The UI then polls the job
until the router confirms, so the collector sees "Reconnected" rather than
having to guess.

---

## 8. Billing

Deliberately simple: prepaid periods, one invoice per cycle, manual payment
capture.

Model the common ISP arrangement — subscribers pay for a period in advance, and
service runs until that period ends. `expires_at` is therefore a *derived*
value: recording a payment extends it by `package.billing_cycle_days`, and
nothing else moves it except an explicit manual adjustment, which is logged.

| Model | Purpose | Key fields |
|---|---|---|
| `Subscription` | One billing period for one subscriber. Preserves the package and price *as they were*, so a later price change never rewrites history. | `period_start`, `period_end`, `price_charged` |
| `Invoice` | The bill for a period. | `number`, `issue_date`, `due_date`, `total`, `status` |
| `Payment` | Money actually received. Multiple payments may settle one invoice. | `amount`, `method`, `reference`, `received_by`, `received_at` |

`method` covers cash, bKash, Nagad, and bank transfer as recorded values with a
reference number. No gateway integration in this release — the collector types
what they received. `received_by` is never editable, since it is the
accountability record for cash handling.

> **Connect this to the existing ledger.** The current `Earning` model is
> freetext lines. Payments should post into it automatically rather than being
> re-keyed, otherwise the accounting screens and the billing screens will
> disagree and staff will stop trusting both.

---

## 9. Safety rails

This software can take an entire customer base offline. It needs brakes that
work before it needs features.

### Mass-disconnection circuit breaker

If a single sweep would suspend more than a configured threshold — say 5% of
active subscribers, or 25 accounts, whichever is lower — it **stops and asks**.
It writes a pending batch, alerts an owner, and suspends nothing until a human
approves.

A clock skew, a botched migration, or a bad timezone conversion is far more
likely to produce "3,000 subscribers expired simultaneously" than reality is.
The breaker is what turns that from a company-ending Saturday into a
notification.

### Dry-run mode

Per-router, on by default for newly added routers. The adapter performs every
read but logs writes instead of executing them. You point at production, run a
full sweep, read the log of what *would* have happened, and only then enable
writes.

### Credential handling

- Router passwords Fernet-encrypted with a key from the environment, never in
  source or fixtures.
- Prefer API-SSL on `8729`; flag plaintext `8728` routers visibly in the UI.
- The router API account should be permission-limited on RouterOS itself — not `full`.
- Passwords never rendered back into forms, never logged, redacted in exception reports.

### Real authorization

Replace the `return True` stubs with Django's permission framework, backed by
the four roles as groups. Suspend, terminate, package change, payment waiver,
and router credential edit each become distinct permissions — because "can
record a payment" and "can cut off a customer" are not the same trust level.

### Rate limiting and blast radius

Provisioning tasks are throttled per router so a bulk operation can't saturate a
CPU-limited RouterOS device and take a POP offline. Failed jobs retry with
exponential backoff and land in a dead-letter view an operator can actually see
and retry.

---

## 10. Interface

Tailwind replacing Bootstrap, but the real change is informational: state has to
be legible at a glance.

### Design system

A NOC tool is scanned, not read. The palette is built around that: one
restrained brass accent for structure and primary actions, and a strictly
separate semantic set for service state. Status is never carried by color alone
— every pill has a text label, so it survives both colorblindness and a phone
screen in daylight.

| Token | Hex | Use |
|---|---|---|
| Accent | `#8A6A2F` | brass — actions, focus, active nav |
| Active | `#047857` | emerald |
| Grace | `#B45309` | amber |
| Suspended | `#BE123C` | rose |
| Inactive | `#5C6773` | slate |
| Ink | `#10151C` | navy-black |

Type pairs a system sans for the interface with a monospace face for every piece
of network data — IPs, usernames, MAC addresses, rate limits, router responses.
That distinction is functional: monospace signals "this is a value the router
cares about, copy it exactly", and it makes transposed digits visible. All
numeric columns use tabular figures.

### Operations dashboard

Summary before detail. The five numbers that decide whether anyone needs to act
sit above everything else, and are colored **only** when they are actually a
problem — a zero in "routers down" is neutral, not red. Naming the specific
router inline removes a click. Dry-run is a first-class visible state, not a
hidden setting.

KPIs: online now · in grace · suspended · routers down · sync drift.
Below them, a router table: state, session count, CPU, last seen.

### Subscriber detail

**The timeline is the feature.** It merges billing events, state transitions,
and router operations into one record, distinguishing automatic actions from
named people. This is what you open when a customer disputes a disconnection —
and it's why the audit log is in Phase 0 rather than bolted on later.

Header carries name, state pill, account number, router and expiry. Panels for
connection (type, username, session IP, rate limit, uptime, sync state) and
billing (package, price, balance due).

### Front-end conventions

- **HTMX polling** on the dashboard and any in-flight provisioning job, so router
  state appears live without a WebSocket layer.
- **Alpine** for local UI state only — dropdowns, modals, the connection-type
  toggle that swaps PPPoE and static-IP fields.
- **Destructive actions confirm with typing**, not an OK button. Suspending
  requires typing the subscriber's account number; a bulk suspend requires
  typing the count.
- **Optimistic never.** A row shows the router-confirmed state, or it shows
  pending. Never a state we merely hope is true.
- **Forms** render through a small set of Tailwind field partials, replacing
  crispy-forms.

---

## 11. Implementation phases

Ordered by dependency and by risk. Read-only router access comes well before
write access — you earn trust in the integration before it can hurt anyone.

> The delivered order differs slightly from the original plan below: the UI
> redesign was pulled forward ahead of the router work at the user's request,
> and split into a design-system phase and a conversion phase. See
> [README.md](README.md) for the actual phase list.

| # | Phase | Goal | Exit |
|---|---|---|---|
| P0 | Foundation & security | Make the app safe and able to support workers. No new features. | A non-admin is provably blocked from admin. Beat runs a scheduled task in staging. Audit rows written. |
| P1 | Data model rework | Reshape the schema so provisioning and billing have something to stand on. | Every client row migrated or explicitly listed for review. Transitions unit-tested. Zero router code. |
| P2 | Router connectivity — read only | Prove we can talk to real hardware before we can break it. | Dashboard shows live session counts from a production router. No write call exists in the codebase. |
| P3 | Provisioning — write path | Create and modify router objects, behind dry-run. | Subscriber created in Django appears correctly on a lab router. A hand-made secret survives a full reconciler pass untouched. |
| P4 | Billing | Turn money received into an expiry date. | Payment extends `expires_at` correctly across month boundaries. Invoice totals reconcile against the ledger. |
| P5 | Automatic enforcement | Close the loop. This is the phase that can cause an outage. | A full week in shadow mode where predicted suspensions exactly match what staff would have done manually. |
| P6 | Tailwind redesign | Rebuild the interface on the design system, screen by screen. | No Bootstrap classes remain. Collector flow completes on a 360px viewport in under 20 seconds. |

> **On sequencing.** The redesign sat last on purpose, but it is the phase most
> likely to get pulled forward — new UI is visible progress and the current
> screens are dated. Moving it earlier is defensible, as long as it moves as a
> *whole*: converting some screens to Tailwind while others stay on Bootstrap
> means maintaining two design systems across every subsequent phase.

---

## 12. Risks

Ordered by what would actually hurt most.

| Risk | Severity | Mitigation |
|---|---|---|
| **Mass wrongful disconnection.** A timezone bug, clock skew, or bad migration expires everyone at once. | Critical | Circuit breaker with owner approval; shadow mode before enablement; staged POP-by-POP rollout. |
| **Reconciler destroys hand-built config.** | Critical | Ownership tagging; never auto-delete; untagged objects ignored entirely. |
| **Router credentials leak.** Full API access to core routers. | Critical | Fernet at rest, key outside the DB; permission-limited RouterOS accounts; API-SSL; redaction in logs. |
| **Silent drift.** Non-payers stay online for months. | High | Continuous reconciliation; drift count as a dashboard KPI; alert on sustained drift. |
| **Direct-API scaling ceiling.** Per-router connection cost grows with subscribers and routers. | High | Accepted trade-off at ~5k. Keep the adapter behind an interface so a RADIUS backend can slot in without touching the service layer. |
| **Rate-limit direction inverted.** | Moderate | One construction function, one asserting test, one verification against real hardware. |
| **Migration data loss** from the ambiguous `ip` column. | Moderate | Report-and-review rather than best-guess classification; reversible migration; full backup gate. |
| **RouterOS version differences** between v6 and v7 API paths. | Low | Detect version on connect; capability flags in the adapter; test against both. |

---

## 13. Open decisions

Needed before the data model is final.

1. **IP assignment for PPPoE.** Does the router hand out addresses from a pool,
   or does each subscriber need a fixed address on their secret? This changes
   whether we manage IP pools.
2. **Grace period policy.** Global default, per-package, or per-subscriber?
   Modeled per-subscriber with a global default, which is the most flexible.
3. **Billing anchor.** Does a cycle run from the payment date, or from a fixed
   calendar day of the month? Fixed-day billing is more work but far easier for
   collectors to plan routes around.
4. **Partial payments.** Does ৳600 against a ৳1,200 invoice restore service, or
   does restoration require settlement in full?
5. **Existing router inventory.** How many routers, and RouterOS v6 or v7?

### Where I'd push back

Direct RouterOS API over RADIUS is the right call for this scale — it removes an
entire piece of infrastructure and gets to a working product far sooner. The
cost is real though: drift management is genuine complexity that RADIUS gives
you for free, and the approach gets uncomfortable somewhere north of a few
thousand subscribers or a dozen routers.

So the plan keeps all router interaction behind `RouterAdapter`. If you later
outgrow direct API, a RADIUS backend implements the same interface and the
service layer, billing, state machine, and UI never learn about the change. That
optionality costs almost nothing now and is expensive to retrofit later.

One thing to change regardless: **the project should stop calling itself a
RADIUS server.** It never was one, and after this plan it deliberately won't be.
Naming it for what it does — ISP subscriber and network management — will save
every future engineer the same confusion.
