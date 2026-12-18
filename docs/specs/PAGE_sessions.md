# Agents & Sessions List

## Purpose

Make pending attention, active work, recently completed sessions, user-marked
Done sessions, and older sessions easy to scan while preserving existing
session-opening behavior.

## Sources

- `public/index.html`: session lists, keyboard help, and action feedback.
- `public/app.js`: grouped rendering, local draft markers, drag/drop, and the
  `d` shortcut.
- `public/style.css`: group rulers, Done controls, and drag feedback.
- `server.py`: authenticated session Done endpoint and session snapshot state.
- `store.py`: additive SQLite migration, durable Done overrides, global group
  ordering, and paginated session history.
- `tests/test_dashboard.py` and `tests/test_store.py`: endpoint, persistence,
  grouping, interaction-contract, and regression coverage.
- [`tests/browser/session-list.html`](../../tests/browser/session-list.html):
  rendered order, age boundaries, chevrons, and drop-target regression fixture.

## Behavior

- The same session list is used in full, compact, and phone layouts. History
  remains paginated and searchable; the server orders rows by group before
  applying the page window so the group order is consistent across pages.
  The sessions panel carries its own ‹ Older / Newer › pager that steps only
  the sessions list; the notification drawer's pager steps notification
  history separately.
- Sessions are ordered by these groups, newest first within each group:
  1. **Questions** — any session with a pending question; its row says **Needs
     answer**.
  2. **Completed · not viewed** — completed sessions without a stored viewed
     timestamp; its row says **Completed · not viewed**.
  3. **Working** — active runs.
  4. **Completed · viewed** — completed sessions the user has opened.
  5. **Other recent sessions** — recent failed, idle, and other non-completed
     states.
  6. **Done / older** — user-marked Done sessions and eligible sessions with no
     update for 24 hours.
- **Done / older** is the only visible group divider. Within Done, age markers
  label the first row on the page in each non-empty range: **Yesterday** (24
  hours to under 7 days), **Last week** (7 to under 30 days), and **Last month**
  (30 days or more). The thresholds use elapsed time, matching the 24-hour
  automatic Done rule; there are no markers for newer Done rows or higher-
  priority groups.
- A pending question or working state stays in its prominent group even when a
  manual Done override exists. The execution status from OpenCode remains
  distinct from the dashboard's Done organization state.
- Automatic aging excludes working sessions, pending questions, and sessions
  with an unsent text or image draft. Drafts are page-local in-memory state;
  only their session IDs are included in a history query to keep eligible
  sessions out of the Done page window. Draft content is not sent to the server
  or persisted by the dashboard.
- A manually marked Done/reopened state is stored per session. A later
  upstream session update clears that manual choice so new activity returns to
  the usual groups. Reopening an old session suppresses automatic aging until
  new upstream activity arrives.
- Mouse users can start a drag anywhere on a session row and drop it on Done or
  the active rows to mark Done or reopen it. A Done-only page shows a reopen
  target during drag. The far-right button stacks an up chevron, checkmark, and
  down chevron. The chevrons are larger than the unchanged checkmark. Above the
  Done boundary, the control uses a green checkmark on a pastel-green button;
  below it, the checkmark is blue on a pastel-blue button. The emphasized
  directional chevron is bold neutral slate, separate from the state-colored
  checkmark; the inactive chevron stays muted. It emphasizes down for Mark done
  and up for Reopen, appears on row hover or keyboard focus, and has a 42 px
  touch target. Touch users use a 450 ms long press, then drag;
  ordinary taps and vertical scrolling remain session navigation.
  A drag movement is swallowed so it cannot accidentally activate the row.
- The action button and **d** shortcut provide non-drag alternatives. The
  shortcut toggles the selected/focused session and is inactive while typing,
  composing, answering a question, or using a dialog or agent/model menu.
  Feedback announces the change and offers Undo; the feedback toast floats
  above the bottom-right view toggle and above the phone navigation bar so the
  Undo control stays clear. The action button remains visible on touch
  devices and has an accessible action-specific name.
- A pencil **Draft** marker appears beside a session title when its unsent
  composer contains text or images. It updates as drafts change and disappears
  when the submitted draft is cleared or the user removes the remaining draft.
- Session row clicks and taps open the selected session's conversation — or
  its pending question's answer controls — in the shared conversation
  workspace, and highlight the selected row in whichever list it appears.
  Modified clicks (middle-click, Ctrl/Cmd-click) still open the OpenCode Web
  UI from the row link. Done controls are siblings of the existing session
  navigation control, not nested inside it.

## API and persistence

- `POST /api/opencode/session/{session_id}/done` accepts
  `{"done": true}` to mark Done, `{"done": false}` to reopen, and
  `{"done": null}` to clear the manual override and restore automatic aging.
  The endpoint requires the dashboard's normal same-origin authenticated POST
  protections and accepts only an existing, valid session ID.
- Session `done_state` and its activity-time snapshot are additive SQLite
  columns. The state is dashboard-only; no OpenCode session status or message
  content is changed or stored.
- `GET /api/history/sessions` orders pending, unviewed completion, working,
  viewed completion, other recent, and Done/older rows before pagination.
  Its optional `drafts` parameter contains up to 50 session IDs whose drafts
  suppress automatic aging for that request.

## Verification

- [ ] Verify group priority and pagination keep questions and working sessions
  prominent and place 24-hour idle sessions in Done / older. Verify that Done
  is the only group divider and the age markers appear only inside Done.
- [ ] Verify pending questions, working sessions, and local drafts do not age
  automatically.
- [ ] Mark Done, reopen, restart the store, and verify persistence; then update
  the session and verify the manual state resets.
- [ ] Verify mouse drag, touch long-press, Undo, and the **d** shortcut while
  preserving normal click/tap navigation, scrolling, question actions, and
  keyboard access.
- [ ] Verify text-only and image-only drafts show a pencil marker and clear it
  after sending/removal.
- [ ] Run `make check`.
