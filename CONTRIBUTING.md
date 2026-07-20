# Contributing

Thanks for looking. This project manages real subscribers' internet access, so a
few of the conventions below are stricter than they might be elsewhere.

## Getting set up

See [Quick start](README.md#quick-start). Short version:

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in SECRET_KEY and ROUTER_CRED_KEY
make tailwind-install && make css
python manage.py migrate
python manage.py seed_demo  # 420 demo subscribers
python manage.py runserver
```

## Before you open a pull request

```bash
make test     # must pass, including under -W error::UserWarning
make check    # django checks, dev and production
```

If you touched templates, run `make css` and confirm the screen works in **both
light and dark**, and at **360px wide**.

## Conventions

These exist for reasons, not taste.

**Never assign `service_state` directly.** Go through
`apps.subscribers.services.transition()`. It validates the change against the
state machine and writes a `ServiceEvent`. A subscriber losing internet with no
record of who did it or why is not acceptable — that audit trail is what you
show a customer disputing a disconnection.

**Money is `Decimal`.** Never `float`. The original code used floats for prices
and it was migrated away deliberately.

**Paginated querysets need a deterministic order ending in a unique column.**
Ordering by a non-unique field alone lets rows duplicate across pages and
disappear from others. Note that `annotate()` sets `group_by`, and Django
reports a grouped queryset as unordered *even with* `Meta.ordering` — those need
an explicit `.order_by()`. There is a test that walks every page and asserts
each row appears exactly once; keep it passing.

**Multi-line template comments use `{% comment %}`,** never `{#…#}`. The latter
is single-line only; a multi-line one is not parsed as a comment at all and
renders as visible text to users. This has already happened twice.

**Network values render monospace** via the `.val` class — IPs, PPPoE usernames,
MAC addresses, rate limits, account numbers. It is functional, not decorative:
it signals "this is a value the router cares about, copy it exactly" and makes
transposed digits visible.

**Status is never carried by colour alone.** Every state pill renders a text
label so it survives colourblindness and a phone screen in daylight. Semantic
colours (`state-active`, `state-grace`, `state-suspended`) are for service state
only — never a button, never a heading. `brass` is the only accent.

**Destructive actions use typed confirmation** (`ui/confirm.html`), not an OK
button. Suspending requires typing the subscriber's account number.

**Never show optimistic state.** A row displays what the server confirmed, or it
displays pending. An interface that reports a subscriber as suspended when the
router never got the message teaches operators to distrust the screen.

## Working on the router integration

Phases 4–7 in [`notes/`](notes/) are the plan, and they are sequenced by risk on
purpose:

- **Phase 4 adds no write calls at all.** Connect, poll, display. Prove the
  integration against real hardware where the worst outcome is a wrong number on
  a dashboard.
- **Phase 5 writes, behind dry-run,** which defaults on for every new router.
- **Phase 7 is the first thing that can disconnect anyone,** and more than half
  of it is safety machinery.

Two rules the reconciler depends on, if you touch that code:

1. Every object this system creates on a router carries `ispms:<kind>:<pk>` in
   its `comment` field, and **nothing untagged is ever modified or deleted**.
   Without this, the first reconciler run on a production router wipes every
   PPPoE secret an engineer made by hand.
2. Operations are `ensure_*` and idempotent — they converge toward a desired
   state rather than issuing commands, which is what makes retrying safe.

If you have access to a real MikroTik (a CHR in a VM is fine), integration
testing against it is the single most valuable thing you can contribute. Record
real API responses as fixtures — RouterOS output shapes are quirky and
hand-written fixtures are usually wrong.

## Commit messages

Explain *why*, not just what. If you fixed a bug, say what it actually broke
from a user's point of view. The existing history is a reasonable guide.

## Reporting bugs

Include the Django and Python versions, whether you are on SQLite or PostgreSQL,
and the full traceback. For UI issues, the viewport width and theme.

For anything security-related, see [SECURITY.md](SECURITY.md) — do not open a
public issue.
