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
  agent/model plus eligible choices from OpenCode for that session's project.
  Agents in `subagent` mode and hidden agents are excluded; `primary`, `all`,
  and unspecified modes are selectable. Models come from the project's chat
  model list; disabled and deprecated models are excluded. Names and IDs are
  not hardcoded. If the current agent is not selectable, the user must choose
  an available primary agent before sending.
- Agent is a compact title-bar selector. Model is a compact title-bar button
  opening a searchable model list. Selecting either switches the OpenCode
  session; the displayed selection changes only after API confirmation. The
  model search filters name, provider, and model ID locally. Choices and the
  active agent/model are refreshed every 15 seconds to surface changes made by
  another OpenCode client.
- The title context line shows `Using <agent> · <model>`. While the live session
  state is `working`, it adds an OpenCode-style spinner and a Working label.
  The spinner is decorative to assistive technology, which receives the text
  status, and stops under reduced-motion preferences. A pending question
  suppresses the working spinner.
- The multiline composer sends to the selected session. **Enter** submits;
  **Shift+Enter** inserts a newline. OpenCode receives replies with
  `delivery: "queue"` so a reply waits for an active run rather than steering
  it. The HTTP acknowledgement means queued, not that the assistant has
  finished responding. The icon-only Send button is beside the text box; its
  tooltip and accessible description explain the keyboard controls. A context
  row above the input keeps `Using…` left and reply/queue status right-aligned.
- The reply textarea uses the assistant transcript's prose font, 1rem type
  size, 1.65 line height, normal letter spacing, and accent focus/caret
  treatment. Multiline resizing, touch-sized controls, and existing colors
  remain intact.
- A pending question for the selected session adds a clickable marker after
  transcript output. It opens the existing inline question pane; returning to
  the transcript preserves its scroll position and draft.
- The shared New session action creates the session with the Plan agent selected
  from OpenCode's project-scoped agent list. If no eligible Plan agent is
  configured for the selected project, creation fails with an explanatory
  error rather than silently using another agent.
- A successful New session action opens the new session in the compact
  transcript when compact view is active; from the full dashboard it continues
  to open the OpenCode Web UI in a new tab. Completion desktop notifications
  and the latest-actionable-notification shortcut follow the same view-specific
  handoff. Compact mode selects the session in the transcript and marks it
  viewed; full mode opens the Web UI, marks it viewed, and advances the compact
  selection. Pending-question notifications continue to open the answer form.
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
| `GET /api/opencode/session/{sessionID}/choices` | `GET /api/session/{sessionID}`, then project-scoped `GET /api/agent` and `GET /api/model` | Returns current agent/model refs plus eligible agent and enabled chat-model choices. Session directory is resolved server-side, not accepted from the browser. A model-list failure leaves agent choices available and reports `model_error`. |
| `POST /api/opencode/session/{sessionID}/agent` | `POST /api/session/{sessionID}/agent` | Accepts only `{agent}`; ID is bounded and rejects whitespace/control characters. Returns `{ok: true}` after upstream success. |
| `POST /api/opencode/session/{sessionID}/model` | `POST /api/session/{sessionID}/model` | Accepts only `{model: {id, providerID}}`; both strings are bounded. Returns `{ok: true}` after upstream success. |
| `POST /api/opencode/session/{sessionID}/prompt` | `POST /api/session/{sessionID}/prompt` | Accepts only `{id, text}`; ID must match `msg_…`, text must be nonblank and within the 64 KiB request/text limits. Forwards `delivery: "queue"` and returns `{ok: true}` without echoing prompt content. |
| `POST /api/opencode/session/{sessionID}/compact` | `POST /api/session/{sessionID}/compact` | Accepts only `{id}` with a `msg_…` retry ID. Forwards `delivery: "steer"` and returns `{ok: true}` once accepted. |
| `POST /api/opencode/session` | `GET /api/agent?location[directory]=…`, then `POST /api/session` | Creates the validated project session with the configured eligible Plan agent. Returns `409` if no Plan agent is available; it never silently falls back to another agent. |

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

- [ ] Verify Agent and searchable Model controls use eligible project-scoped
  OpenCode choices and reflect changes made in another client.
- [ ] Verify newly created sessions start on Plan and fail clearly when Plan is
  unavailable for a project.
- [ ] Verify completion alerts and new-session launches open the compact
  transcript in compact mode, while full mode keeps the OpenCode Web UI
  handoff and pending-question alerts keep opening the answer form.
- [ ] Verify the running spinner, reduced-motion behavior, inline icon Send,
  keyboard tooltip, and right-aligned status row.
- [ ] Verify Enter sends, Shift+Enter inserts a line break, and `/compact`
  invokes the native action.
- [ ] Verify drafts remain attached to the correct session and an ambiguous
  send retry reuses its original request ID.
- [ ] Verify a transcript question marker opens the inline question pane and
  returning preserves the transcript viewport and draft.
- [ ] Verify compact scrolling and controls on the target short, wide display.
- [ ] Run `make check`.
