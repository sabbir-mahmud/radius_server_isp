# Manual UI verification checklist

The 11 checkbox items in P2, P3 and P6 that need a human with a browser.
Everything else in those phases was verified mechanically; these cannot be —
"correct in dark mode" and "reachable by keyboard" are judgements, not
assertions.

Start the app:

```bash
make run            # builds CSS, then runs the dev server
# or: ./venv/bin/python manage.py runserver
```

Log in as a superuser. Then work down the table.

---

## 1. Light and dark (P2, P3)

The toggle is in the top bar. Check **both** themes on each screen, and
check that the toggle overrides the OS setting rather than losing to it —
switch your OS to dark, then force light in the app and reload.

| Screen | URL |
|--------|-----|
| Dashboard (incl. live panel) | `/dashboard/` |
| Subscriber list | `/subscribers/` |
| Subscriber detail | `/subscribers/<pk>/` |
| Subscriber form | `/subscribers/create/` |
| Enforcement console | `/subscribers/enforcement/` |
| Shadow report | `/subscribers/enforcement/shadow/` |
| Router list / detail | `/network/routers/` |
| Import report | `/network/routers/<pk>/import/` |
| Failed jobs | `/network/jobs/failed/` |
| Packages | `/billing/packages/` |
| Invoices / payments | `/billing/invoices/`, `/billing/payments/` |
| Collect payment | `/billing/collect/` |
| Receipt | `/billing/receipt/<pk>/` |
| Arrears / collection sheet / revenue | `/billing/reports/…` |

**What counts as a failure:** unreadable text contrast, a panel that stays
light-on-light in dark mode, a state pill whose colour disappears, a chart
or badge that only works in one theme.

- [ ] Every screen correct in light
- [ ] Every screen correct in dark
- [ ] Theme toggle overrides the OS preference in both directions

## 2. 360px viewport (P2, P3)

Chrome DevTools → device toolbar → set width to **360px**.

The rule: **the page body must never scroll sideways.** Wide tables are
allowed to scroll, but inside their own container — so the header and nav
stay put while the table moves.

- [ ] No horizontal scroll on the body of any screen above
- [ ] Tables scroll within their own container, not the page
- [ ] Tap targets at least 44px (buttons, nav links, table row actions)

## 3. Keyboard navigation (P2, P3)

Tab through each screen without touching the mouse.

- [ ] Every interactive control is reachable by Tab
- [ ] The focus ring is always visible — never `outline: none` with nothing
      replacing it
- [ ] Focus order follows visual order
- [ ] The typed-confirmation dialogs (suspend, delete, batch approval) are
      completable by keyboard alone

## 4. Collector flow under 20 seconds (P3, P6)

The one with a hard number attached. Do it at **360px**, one-handed, as a
user in the `collector` group — not as a superuser, since permissions change
what renders.

Time from a standing start:

1. Open `/billing/collect/`
2. Search a subscriber by phone or account number
3. Pick their outstanding invoice
4. Confirm the pre-filled amount
5. Submit
6. Stop the clock when the receipt appears

- [ ] Completes in under 20 seconds
- [ ] The amount is pre-filled with the outstanding balance
- [ ] The reference field appears for bKash/Nagad/bank, hides for cash
- [ ] The receipt shows a reconnection status that reflects the **router**,
      not just the database — expect "reconnection pending" against a
      dry-run or unreachable router, never a false "Reconnected"

If it takes longer than 20s, note *which step* dominated. The usual
suspects are search latency and too many taps to reach the invoice.

---

## Recording the result

Tick the matching boxes in `phase-2-design-system.md`,
`phase-3-ui-redesign.md` and `phase-6-billing.md`. If something fails,
write down what you saw rather than just leaving the box unticked — a bare
empty checkbox six months from now is indistinguishable from "nobody
looked", which is how this set of notes drifted out of date in the first
place.
