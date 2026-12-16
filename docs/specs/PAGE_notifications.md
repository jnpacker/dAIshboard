# Notification Bell and Drawer

## Purpose

Keep notifications available in the full dashboard without a permanent
column: a header bell carries an attention count and opens a dismissible
drawer with the live feed, recorded history, sound controls, and keyboard
shortcut help.

## Sources

- `public/index.html`: header bell, badge, and drawer with the feed, pager,
  sound controls, and Shortcuts help.
- `public/app.js`: badge counting, drawer open/close, row interactions, and
  the split notification pager.
- `public/style.css`: bell, badge, and drawer styling (hidden in compact).
- `tests/test_dashboard.py`: layout, badge, and interaction assertions.

## Behavior

- The bell sits in the header of the full view only; the compact view keeps
  its own header without a notifications surface.
- The badge counts actionable notes in the live feed: pending questions plus
  completions that have not been viewed or muted. It hides when the count is
  zero, and the bell's accessible label names the count otherwise.
- The drawer opens below the bell, right-aligned, and always lands on the
  live page (newest events). It closes via its ✕ button, a click outside the
  control, or Escape; both dismissals return focus to the bell, and the
  outside click does not.
- The drawer carries the whole notifications surface: the **Shortcuts**
  disclosure, the **Question** and **Completion** sound controls, the live
  status line, the feed, and a ‹ Older / Newer › pager that steps only
  notification history. Stored pages are read-only; only the live page
  carries question answering and viewed marking.
- Clicking a linked row (**Session completed** or **Session failed**) closes
  the drawer, marks the session viewed, opens its conversation in the shared
  workspace, and highlights its row in Agents & Sessions. A modified click
  (middle-click, Ctrl/Cmd-click) keeps the OpenCode Web UI handoff instead.
- Clicking a pending-question row closes the drawer and opens that
  question's inline answer controls in the workspace.
- The **n** shortcut opens the newest actionable notification the same way.
  When nothing is actionable — or the backend is offline or connecting — it
  writes the quiet status line and opens the drawer in the full view so the
  status is visible.
- Desktop notification pop-ups behave the same way from either view: they
  open the conversation (completions) or the inline answer form (questions)
  in the shared workspace.

## Verification

- [ ] Verify the bell, badge, and drawer appear only in the full view.
- [ ] Verify the badge matches the pending-question and unattended-completion
  count, updates as notes arrive, and hides at zero.
- [ ] Verify all three dismissal paths (✕, outside click, Escape) and focus
  behavior.
- [ ] Verify linked rows and question rows open the workspace with the drawer
  closed and the session highlighted; verify modified clicks still open the
  OpenCode Web UI.
- [ ] Verify the drawer's pager steps only notifications and the sessions
  panel's pager steps only sessions.
- [ ] Run `make check`.
