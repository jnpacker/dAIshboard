# Compact Transcript Component

## Purpose

Show an OpenCode session transcript in the compact dashboard and let the user
reply, switch the session's agent, or request OpenCode-native context
compaction without leaving the dashboard.

## Sources

- `public/index.html`: transcript header, agent picker, composer, status regions.
- `public/app.js`: session-scoped UI state, transcript polling, prompt submission,
  agent switching, and compaction.
- `public/style.css`: constrained transcript scrolling and touch-friendly
  composer controls.
- `server.py`: authenticated transcript and action proxy routes.
- `tests/test_dashboard.py`: proxy validation, auth, upstream behavior, and
  rendered-control assertions.

## Behavior

- Opening a session loads the newest transcript page and fetches its current
  agent plus visible primary agents for that session's OpenCode project.
  Agents in `subagent` mode and hidden agents are excluded; `primary`, `all`,
  and unspecified modes are selectable. Names and IDs come from OpenCode, not a
  dashboard-maintained list. If the session's current agent is not selectable,
  the user must choose an available primary agent before sending.
- Changing the picker switches the OpenCode session agent. The picker displays
  the new value only after the API confirms the change; an error restores the
  previous selection. While the transcript is open, the current agent and
  available list are refreshed every 15 seconds so a change made in another
  OpenCode client is surfaced.
- The multiline composer sends to the selected session. **Enter** submits;
  **Shift+Enter** inserts a newline. OpenCode receives replies with
  `delivery: "queue"` so a reply waits for an active run rather than steering
  it. The HTTP acknowledgement means queued, not that the assistant has
  finished responding.
- The reply textarea uses the assistant transcript's prose font, 1rem type
  size, 1.65 line height, normal letter spacing, and accent focus/caret
  treatment. Multiline resizing, touch-sized controls, and existing colors
  remain intact.
- Drafts and retry IDs live in JavaScript memory, keyed by session ID. Drafts
  survive switching sessions while the page remains open, but are not stored
  in browser storage or the dashboard database. Successful sends clear only
  the unchanged submitted draft. If delivery is ambiguous, the textarea locks
  and **Retry send** reuses the same message ID to prevent duplicate turns.
- **Compact** requests OpenCode-native context compaction. Typing exactly
  `/compact` and submitting calls the same operation rather than sending that
  command as prompt text. The dashboard reports that compaction was queued and
  disables another request until a new compaction message appears in refreshed
  transcript history. It does not claim completion based only on the HTTP
  acknowledgement.
- A pending question continues to cover the transcript pane; returning to the
  transcript retains its scroll position and draft.
- Stop/cancel, attachments, other slash commands, and a full-dashboard composer
  are not part of this component's contract.

## API and backend

All action routes require the dashboard session cookie. POST requests are
same-origin checked. OpenCode credentials are attached only by the server and
are never returned to the browser.

| Dashboard route | Upstream behavior | Contract |
|---|---|---|
| `GET /api/opencode/session/{sessionID}/agents` | `GET /api/session/{sessionID}`, then `GET /api/agent?location[directory]=…` using the session's returned directory | Returns `{agents: [{id, name, mode}], agent}`. Directory is resolved server-side, not accepted from the browser. |
| `POST /api/opencode/session/{sessionID}/agent` | `POST /api/session/{sessionID}/agent` | Accepts only `{agent}`; ID is bounded and rejects whitespace/control characters. Returns `{ok: true}` after upstream success. |
| `POST /api/opencode/session/{sessionID}/prompt` | `POST /api/session/{sessionID}/prompt` | Accepts only `{id, text}`; ID must match `msg_…`, text must be nonblank and within the 64 KiB request/text limits. Forwards `delivery: "queue"` and returns `{ok: true}` without echoing prompt content. |
| `POST /api/opencode/session/{sessionID}/compact` | `POST /api/session/{sessionID}/compact` | Accepts only `{id}` with a `msg_…` retry ID. Forwards `delivery: "steer"` and returns `{ok: true}` once accepted. |

The existing `GET /api/opencode/session/{sessionID}/messages` remains a
read-only, cursor-paginated history proxy. Message content, drafts, and
compaction content are not written to SQLite or server logs.

## Errors and retries

- Dashboard auth failures are returned before proxying; foreign-origin POSTs
  receive `403`.
- Invalid request bodies receive `400`; unavailable OpenCode receives `503`;
  unknown sessions receive `404`; OpenCode conflicts receive `409`; upstream
  network or unexpected failures receive `502`.
- A `502` after a write is treated as an ambiguous delivery. The browser keeps
  the same request ID for a manual retry. Prompt IDs are OpenCode's
  idempotency key, so retrying an accepted-but-unacknowledged reply does not
  create another turn.
- Other non-success upstream statuses do not automatically retry. Prompt
  contents are never included in dashboard error responses.

## Acceptance checks

- [ ] Verify the picker shows only eligible agents returned for the selected
  session's project and reflects agent changes made in another OpenCode client.
- [ ] Verify Enter sends, Shift+Enter inserts a line break, and `/compact`
  invokes the native action.
- [ ] Verify drafts remain attached to the correct session and an ambiguous
  send retry reuses its original request ID.
- [ ] Verify questions continue to take over and restore the transcript pane.
- [ ] Verify compact scrolling and controls on the target short, wide display.
- [ ] Run `make check`.
