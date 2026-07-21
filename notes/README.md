# ISP Management Platform — Rebuild Plan

Working notes for taking this project from a CRUD record-keeping app to a system that
actively provisions and enforces internet service on MikroTik routers.

**Full PRD:** [`prd.md`](prd.md) — scope, architecture, data model, RouterOS
mapping, safety rails and risks, with diagrams.

A rendered version with styled UI mockups also exists at
https://claude.ai/code/artifact/08635ccb-3c47-40f8-a389-01f2e80bb333 — but
`prd.md` is the copy that ships with the repository and is the one to keep
current.

---

## Phases

Ordered by dependency. Each phase has its own note with tasks, code sketches, and exit criteria.

| # | Phase | Status | Depends on |
|---|-------|--------|------------|
| 0 | [Foundation & security](phase-0-foundation.md) | **Done** | — |
| 1 | [Data model rework](phase-1-data-model.md) | **Done** | P0 |
| 2 | [Design system & Tailwind setup](phase-2-design-system.md) | **Done** | P0 |
| 3 | [Full UI redesign](phase-3-ui-redesign.md) | **Done** | P1, P2 |
| 4 | [Router connectivity — read only](phase-4-router-readonly.md) | **Done (mock-verified)** | P1 |
| 5 | [Provisioning — write path](phase-5-provisioning.md) | **Done (mock-verified)** | P4 |
| 6 | [Billing & payments](phase-6-billing.md) | **Done** | P1 |
| 7 | [Automatic enforcement](phase-7-enforcement.md) | **Built (mock-verified), not enabled** | P5, P6 |

### The checkboxes are now accurate

Every phase note was audited on 2026-07-21 and its checkboxes set against
the actual code rather than against the status table. Items were ticked only
where the behaviour was verified — by reading the code, by a test, or by
running the command. **The 32 items still unchecked are the honest
remainder**, and they fall into exactly four groups:

| Group | Count | What unblocks it |
|-------|-------|------------------|
| Needs real MikroTik hardware | 13 | A lab router or CHR in a VM |
| Needs a browser (light/dark, 360px, keyboard, timed flows) | 11 | Someone opening the app and looking |
| Needs PostgreSQL / Redis / beat running | 5 | `docker compose --profile workers up -d` |
| Needs a week of elapsed time (the shadow week) | 3 | Running it |

Nothing in that list is a missing feature. The audit did find four real code
gaps, all since closed: the five custom permissions from P0.1 never existed,
the operations dashboard from P3.2 was deferred to P4 and never picked back
up, the poller had no per-router concurrency limit, and dry-run could not be
switched off through the UI at all.

### P7 is built but switched off

Everything in P7 exists and is tested against the fake: sweep, circuit
breaker, shadow mode, kill switch, per-router rollout flag, suspension
verification, priority reconnection, manual override, alerts. `EnforcementPolicy`
ships with `enabled=False, shadow_mode=True`, so a fresh install observes and
records but disconnects nobody.

Before enabling, in order:

1. Move to PostgreSQL. The sweep degrades to unlocked queries on SQLite and
   logs a warning every run; overlapping sweeps could double-process a
   subscriber.
2. Run a real Redis + worker + beat. Nothing has been observed running
   unattended.
3. Turn shadow mode on and read the shadow report daily for a full week.
4. Enable `enforcement_enabled` on one router, smallest POP first.

### Deferred out of P0–P3

Carried forward deliberately, not forgotten:

- **PostgreSQL is configured but not running.** `DATABASE_URL` drives the DB
  and `docker-compose.yml` is ready, but there is no Docker or Postgres on the
  dev machine, so local dev is still SQLite. Switching is a one-line env change.
  **P7 cannot ship on SQLite** — `select_for_update(skip_locked=True)` needs Postgres.
- **Celery runs eagerly in dev** (`CELERY_EAGER=True`) because there is no Redis.
  The beat heartbeat has not been observed running unattended for an hour, which
  was P0's stated exit criterion.
- **The migrated `Package` has a placeholder `upload_kbps`** equal to download,
  because the old single `speed` integer could not tell us the upload rate. Every
  migrated package needs a real upload value before P5 provisions from it.
- **All migrated subscribers point at a disabled placeholder router**
  (`UNASSIGNED-migrated`), since `Clients` had no router column. They must be
  reassigned before P5.
- **3 legacy client rows are unmigrated**, listed in `migration-unclassified.csv`.

### Phases 4, 5 and 7 have never touched real hardware

Everything is verified against `apps/network/fake.py`, an in-memory RouterOS
stand-in. That is enough to test ownership tagging, idempotence, dry-run,
suspension ordering and the drift policy — the logic — but it cannot test
whether RouterOS actually behaves as assumed.

Still required before enabling writes on a production router:

- Verify the rate-limit direction with a real speed test. The string is
  `rx/tx` from the *router's* point of view, so `rx` is the subscriber's
  upload. Reversing it is reported as "slow internet", not as a config bug.
- Confirm `/ppp/active/remove` actually drops a connected session. The code
  now re-reads `/ppp/active` after kicking and marks `sync_state='failed'`
  when the session persists, but the fake cannot tell us what a real device
  does — only that we handle the bad answer correctly.
- Test against both RouterOS v6 and v7 if the fleet has both.
- Run a week of dry-run on one production router and read the diff daily.
- Confirm the `ispms-suspended` address-list firewall rule really drops
  traffic. Provisioning refuses to suspend a static-IP subscriber without
  it, but has never seen it work.

### Why this order

The UI redesign is pulled forward ahead of all MikroTik work, but sits behind the data
model rework. The redesign rewrites every subscriber screen, and P1 changes the fields
those screens render — doing the redesign first means building them twice.

P2 (design system) only depends on P0, so it can run in parallel with P1 if there are
two people. P4 (read-only router access) can also start during P3, since it is mostly
backend.

Everything that can hurt a customer is deliberately late: P5 is the first phase that
writes to a router, and P7 is the first that can disconnect anyone.

---

## Baseline as of 2026-07-20

Already done — the app runs, but nothing below is production-ready.

- Django 6.0.7 on Python 3.14.3 (upgraded from a pinned Django 4.1 that could not
  install on this venv — see the memory note on the upgrade rationale)
- `django-crispy-forms` 2.6 + `crispy-bootstrap5` — **both removed in P3**
- SQLite — **replaced with PostgreSQL in P0**
- All migrations applied clean, no model drift
- Dev superuser `admin@example.com` — delete before any real deployment

## Known defects carried in from the existing codebase

Tracked here so they don't get lost; each is assigned to a phase.

| Defect | Impact | Fixed in |
|--------|--------|----------|
| `has_perm`/`has_module_perms` return `True` unconditionally | Any logged-in user is a full admin | P0 |
| No audit trail anywhere | Cannot answer "who disconnected this customer" | P0 |
| `UnorderedObjectListWarning` on every list view | Paginated rows silently duplicate or vanish | P0 |
| `apps/clients/Templates/`, `apps/onu/Templates/` capital-T | Breaks on case-sensitive Linux filesystems | P0 |
| `ALLOWED_HOSTS = ['*']` | Host header attacks | P0 |
| `Clients.ip` holds either an IP or a PPPoE username | Cannot provision anything | P1 |
| `Package.speed` is one integer | RouterOS needs separate up/down | P1 |

## Open decisions

Listed in the PRD §13. Most now have a code-level default that an operator
can change without a deploy; what remains open is which value is right here.

1. **PPPoE addressing** — router pool, or fixed address per secret? *Still open.*
2. **Grace period** — modeled per-subscriber with a global default. *Settled.*
3. **Billing anchor** — `BILLING_ANCHOR` setting, `rolling` by default. *Settled in code, unconfirmed with the business.*
4. **Partial payments** — `BILLING_PARTIAL_RESTORES`, off by default. *Same.*
5. **Router inventory** — how many, and RouterOS v6 or v7? *Still open, and it gates the hardware checklist above.*
6. **Manual restore window** — `MANUAL_RESTORE_DAYS`, 3 days. A restore without
   payment extends the expiry rather than setting a permanent exemption, so
   the sweep stays in charge. *Settled in code.*

## Conventions

- **Router object ownership:** everything this system creates on a router carries
  `ispms:<kind>:<pk>` in its `comment` field. Nothing untagged is ever touched. See P5.
- **Service state is never written directly** — only through service-layer transitions
  that emit a `ServiceEvent`. See P1.
- **All router operations are `ensure_*`** and idempotent. See P5.
