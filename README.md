# ISP Management

Subscriber, billing and network management for small Internet Service Providers.
Django 6, Tailwind, HTMX — built to eventually provision and enforce internet
service directly on MikroTik routers.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12%E2%80%933.14-blue)
![Django](https://img.shields.io/badge/django-6.0-092E20)

---

## Status: early. Read this before you deploy it.

This is **not production-ready**, and the headline feature is not built yet.

| Area | State |
|------|-------|
| Subscriber records, packages, POPs, ONUs, tasks, stock, staff | Working |
| Role-based access control, audit log | Working |
| Tailwind UI, light + dark, mobile | Working |
| Invoices, payments, collector flow | Working |
| MikroTik provisioning and reconciliation | **Mock-verified only — never run against real hardware** |
| **Automatic disconnection on expiry** | **Not implemented** |

What exists today is a well-tested subscriber, billing and administration
system, plus a complete RouterOS integration that has **only ever been
exercised against an in-memory test double** (`apps/network/fake.py`). The
logic — ownership tagging, idempotence, dry-run, suspension ordering, drift
policy — is covered by tests. Whether RouterOS behaves as assumed is not.

Before pointing this at a production router, read
[the hardware checklist](notes/README.md). Automatic disconnection on expiry
([phase 7](notes/phase-7-enforcement.md)) is not built at all.

### On the name

The repository is called `radius_server_isp` and older documentation called this
"a simple RADIUS server". **It has never contained any RADIUS code**, and by
design it will not — enforcement is planned via the RouterOS API instead. The
name is a leftover. Treat "ISP Management" as the real one.

---

## What it does

- **Subscribers** — records with a typed connection (PPPoE username or static
  IP), a package, a router, and a service state (`pending`, `active`, `grace`,
  `suspended`, `terminated`). Filter and search across name, account number,
  phone, username and IP.
- **Service state machine** — state changes only happen through a validated
  transition that writes an audit event. Nothing else may write the field.
- **Packages** — separate upload/download rates, burst, price and billing cycle.
  Renders the RouterOS `rate-limit` string that phase 5 will provision with.
- **Routers** — MikroTik devices with Fernet-encrypted credentials, a dry-run
  flag defaulted **on**, and API-SSL support. Stored but not yet connected to.
- **Audit log** — append-only `ServiceEvent`, enforced at the model. Records
  actor (null means automatic), before/after state, reason and raw payload.
- **Roles** — owner, manager, collector, technician. A collector can view
  subscribers but cannot change service state; those are deliberately different
  permissions.
- **Operations** — field tasks, warehouse stock, ONU inventory, POPs, staff, and
  a simple investment/earnings ledger.

## Tech

| | |
|---|---|
| Backend | Django 6.0, Python 3.12–3.14 |
| Database | PostgreSQL 16 (SQLite works for local dev) |
| Frontend | Tailwind CSS v4, HTMX 2, Alpine 3 — server-rendered, no SPA |
| Background | Celery 5.6 + Redis, django-celery-beat |
| Crypto | `cryptography` Fernet for router credentials |

No Node toolchain required — Tailwind runs from the standalone CLI binary.

Roughly 7,600 lines of Python across 13 apps, 25 models, 70 templates, 163 tests.

Architecture and the reasoning behind the main design decisions:
[`docs/architecture.md`](docs/architecture.md).

---

## Quick start

```bash
git clone https://github.com/sabbir-mahmud/radius_server_isp.git
cd radius_server_isp

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
```

Generate the two keys `.env` needs and paste them in:

```bash
python -c "from django.core.management.utils import get_random_secret_key as k; print(k())"
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Then:

```bash
make tailwind-install         # one-off: fetch the Tailwind binary
make css
python manage.py migrate
python manage.py createsuperuser
python manage.py seed_demo    # optional: 420 demo subscribers
python manage.py runserver
```

Open http://127.0.0.1:8000.

> `seed_demo` refuses to run when `DEBUG=False`. Seeded subscribers are
> indistinguishable from real ones, and one that later gets provisioned onto a
> router is a genuine outage.

### With PostgreSQL and Redis

SQLite and eager Celery are the defaults so a fresh clone runs with no
infrastructure. For anything beyond local experimentation:

```bash
docker compose up -d          # postgres + redis
```

```env
DATABASE_URL=postgres://isp:isp@localhost:5432/isp
CELERY_EAGER=False
```

PostgreSQL is required for the planned expiry sweep, which needs
`select_for_update(skip_locked=True)`.

---

## Configuration

All via `.env` (see `.env.example`).

| Variable | Required | Notes |
|----------|----------|-------|
| `SECRET_KEY` | yes | Django signing key |
| `DEBUG` | no | Defaults `False`. `True` only in dev |
| `ALLOWED_HOSTS` | in production | **No default in production** — the app refuses to boot without it rather than accepting any Host header |
| `DATABASE_URL` | no | Defaults to SQLite. `postgres://…` for Postgres |
| `ROUTER_CRED_KEY` | to store routers | Fernet key. **Lose it and every stored router password becomes unreadable** |
| `CELERY_BROKER_URL` | no | Defaults to local Redis |
| `CELERY_EAGER` | no | Dev only — runs tasks inline |

Settings are split `base` / `dev` / `prod`. `manage.py` defaults to dev; WSGI and
ASGI default to prod.

## Development

```bash
make help          # list targets
make css           # build stylesheet
make css-watch     # rebuild on change
make test          # run tests with warnings as errors
make check         # django checks, dev and production
make migrate
```

Tests must pass under `-W error::UserWarning`. That is deliberate:
`UnorderedObjectListWarning` marks a real pagination bug where rows silently
duplicate across pages, and it should fail the build rather than scroll past.

A few conventions worth knowing before contributing:

- **Never write `service_state` directly.** Use
  `apps.subscribers.services.transition()`, which validates the change and
  writes an audit event.
- **Money is `Decimal`**, never `float`.
- **Multi-line template comments use `{% comment %}`**, never `{#…#}` — the
  latter is single-line only and a multi-line one renders as visible text.
- **Network values render monospace** (`.val`) — IPs, usernames, MACs, rate
  limits. It signals "copy this exactly" and makes transposed digits visible.
- **Status is never conveyed by colour alone.** Every state pill has a label.

---

## Roadmap

Phases 0–3 are done. The full product requirements document — scope,
architecture, data model, RouterOS mapping, safety rails and risks — is
[`notes/prd.md`](notes/prd.md). Per-phase plans with tasks, code sketches and
exit criteria are in [`notes/`](notes/).

| Phase | | Status |
|-------|---|--------|
| 0 | [Foundation & security](notes/phase-0-foundation.md) — permissions, audit log, Celery | Done |
| 1 | [Data model](notes/phase-1-data-model.md) — Router, Package, Subscriber | Done |
| 2 | [Design system](notes/phase-2-design-system.md) — Tailwind, components | Done |
| 3 | [UI redesign](notes/phase-3-ui-redesign.md) — every screen converted | Done |
| 4 | [Router connectivity, read-only](notes/phase-4-router-readonly.md) | Done (mock-verified) |
| 5 | [Provisioning](notes/phase-5-provisioning.md) — the write path | Done (mock-verified) |
| 6 | [Billing](notes/phase-6-billing.md) — invoices and payments | Done |
| 7 | [Automatic enforcement](notes/phase-7-enforcement.md) — expiry sweep | Planned |

### What phases 4–7 will add

**Read-only router access first (4).** Connect over the RouterOS API, poll live
PPPoE sessions and interface stats, show router health. No write call exists in
the codebase until this is proven against real hardware.

**Provisioning (5).** Create PPPoE secrets and simple queues from Django. Two
design decisions carry this phase:

- Packages are mirrored as **PPP profiles** and secrets point at them, so
  changing a plan's speed is one profile edit per router instead of one per
  subscriber — no partial-failure state where half your customers got the new
  speed.
- Every object this system creates carries an **ownership tag** in its RouterOS
  `comment` field, and the reconciler touches nothing without it. Without this,
  the first reconciler run deletes every secret an engineer ever made by hand.

**Billing (6).** Prepaid periods, one invoice per cycle, manual payment capture
built for a collector on a phone at a customer's door. Recording a payment
extends `expires_at`.

**Enforcement (7).** The expiry sweep, grace handling, and suspension —
disabling a PPPoE secret *and* dropping the live session, because disabling
alone only blocks the next authentication and an already-connected subscriber
stays online indefinitely. Ships behind a **mass-disconnection circuit breaker**
that stops and asks for approval rather than cutting off more than a threshold
of subscribers at once.

### Beyond that

Not committed, roughly in order of usefulness:

- SMS notification before grace expires (the hook exists)
- Subscriber self-service portal — balance, payment history, usage
- Online payment gateway integration (bKash, Nagad) so reconnection is hands-off
- Usage-based and FUP packages, using accounting data the poller already collects
- Multi-tenancy, if there is demand for running it as a service for several ISPs
- A RADIUS backend implementing the same `RouterAdapter` interface, for fleets
  that outgrow direct API

---

## Contributing

Issues and pull requests welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

The most useful contributions right now are phase 4 work (RouterOS adapter,
tested against real hardware) and anything that improves the migration path for
existing ISP data.

If you run a small ISP and are willing to describe how your billing actually
works — fixed calendar day vs. rolling from payment date, how partial payments
are handled — that is genuinely valuable. Those are open questions in
[`notes/README.md`](notes/README.md).

## Security

Do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

Note that this software is designed to be able to **disconnect paying
customers**. Review the authorization model and the phase 7 safety rails before
running it anywhere real.

## License

MIT — see [LICENSE](LICENSE).
