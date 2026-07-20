# Security

## Reporting a vulnerability

Please do **not** open a public issue. Email
[sabbir.mahmud.zim@gmail.com](mailto:sabbir.mahmud.zim@gmail.com) with a
description, reproduction steps, and the affected version or commit.

## Threat model

Be aware of what this software is capable of before deploying it:

- It stores **credentials for core network routers**. A full compromise of the
  application, or of the machine holding `ROUTER_CRED_KEY`, is a compromise of
  your network.
- Once phase 7 lands, it can **disconnect paying customers automatically**, at
  scale, without a human in the loop. An authorization hole is not just a data
  breach — it is an outage.

Treat it as infrastructure, not as a CRUD app.

## Deployment checklist

- [ ] `DEBUG=False`, and `ALLOWED_HOSTS` set to real hostnames. The production
      settings module has no default and refuses to boot without it.
- [ ] `manage.py check --deploy` passes clean.
- [ ] `SECRET_KEY` and `ROUTER_CRED_KEY` generated fresh, held outside the
      database and outside version control.
- [ ] `ROUTER_CRED_KEY` backed up somewhere you can actually recover from.
      Losing it makes every stored router password unreadable.
- [ ] Served over HTTPS. `SECURE_SSL_REDIRECT` and HSTS are on in production
      settings and assume a TLS terminator in front.
- [ ] PostgreSQL, not SQLite.
- [ ] Every user assigned the narrowest role that lets them do their job.
      Superuser accounts kept to a minimum.
- [ ] No demo data. `seed_demo` refuses to run with `DEBUG=False`, but check.
- [ ] The RouterOS API account is **permission-limited on the router itself**,
      not `full`. Prefer API-SSL on port 8729; port 8728 sends the password in
      the clear.
- [ ] Router `dry_run` left on until you have read the diff of intended writes.

## Known issues in this repository

**A Django `SECRET_KEY` is present in git history.** It was committed in
`9c7e502` and removed in a later commit, but remains recoverable from history.
The current code reads the key from the environment and that historical value is
not used anywhere.

If you fork or deploy this: generate your own `SECRET_KEY`. Never reuse the one
in history — it can forge session cookies and password-reset tokens for any
deployment using it.

The value has not been rewritten out of history because doing so changes every
commit hash. If this project is ever known to have been deployed with that key,
rewriting history with `git-filter-repo` and rotating is the right move.

## Security-relevant fixes already made

Recorded because anyone auditing a fork should know these were once wrong:

- `apps/users/views.py` had **no authentication on any view**. `/users`,
  `/create/` and `/users/del/<pk>` were reachable anonymously, and deletion
  happened on `GET` — no CSRF token required, triggerable by an `<img>` tag.
- `User.has_perm()` and `has_module_perms()` returned `True` unconditionally,
  making every authenticated account a full administrator.
- `ALLOWED_HOSTS` was `['*']` in all environments.
- Password validators were configured but never applied to any user-facing form.

All are fixed and covered by regression tests in `apps/users/tests.py`.
