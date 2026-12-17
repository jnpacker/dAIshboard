# Conversation Workspace Component

## Purpose

Show an OpenCode session transcript in the dashboard's shared conversation
workspace — persistently beside Agents & Sessions in the full view, and as
the on-demand left two-thirds in compact view — and let the user reply,
switch the session's agent, or request OpenCode-native context compaction
without leaving the dashboard.

## Sources

- `public/index.html`: transcript header, composer, agent/model pickers, and status regions.
- `public/app.js`: session-scoped UI state, transcript polling, prompt submission,
  agent switching, and compaction.
- `public/style.css`: constrained transcript scrolling, upward-opening composer
  pickers, and touch-friendly controls.
- `server.py`: authenticated transcript and action proxy routes.
- `tests/test_dashboard.py`: proxy validation, auth, upstream behavior, and
  rendered-control assertions.

## Behavior

- The default compact layout uses two columns: System statistics (Hardware,
  Today's usage, and llama.cpp when connected) occupy the left third, and
  Agents & Sessions occupy the right two-thirds. The separate transcript and
  question workspace is hidden until a session is opened. Today's Usage
  behavior and budget indicators are specified in
  [PAGE_today-usage.md](PAGE_today-usage.md).
- The full view keeps its collapsible stats cards above a two-column row: the
  workspace sits on the left (about two-thirds) and Agents & Sessions on the
  right. The workspace is always visible — it shows an empty state
  ("No conversation open") until a session is selected, restores the
  last-viewed session's conversation once its row is available after a
  reload, and any later explicit selection cancels that restore. One
  workspace panel serves both views: switching views moves it between the
  active view's grid without closing the conversation or discarding drafts.
  The full view does not show the fifteen-square session status graph.
- A session row or horizontal status square opens its pending question or
  transcript in one tap. The active workspace occupies the left two-thirds,
  Agents & Sessions occupies the right third, and System is hidden. Opening a
  completed session marks it viewed from either entry point. On wide compact
  displays, selecting the already-open session again closes the conversation
  view. The “‹ Close” transcript-header control does the same and restores the
  default stats-and-sessions layout without ending the OpenCode session or
  discarding its draft. The transcript-header actions share a consistent
  height on wide compact displays. On phones, the workspace retains its
  “‹ Sessions” navigation.
- Creating a session opens the newly created Plan-agent session in the
  workspace from either view; the picker's copy says the new session opens
  here with OpenCode's Plan agent.
- Opening a session loads the newest transcript page and fetches its current
  agent/model plus eligible choices from OpenCode for that session's project.
  Agents in `subagent` mode and hidden agents are excluded; `primary`, `all`,
  and unspecified modes are selectable. Models come from the project's chat
  model list; disabled and deprecated models are excluded. Names and IDs are
  not hardcoded. If the current agent is not selectable, the user must choose
  an available primary agent before sending.
- Directly above the composer input, compact `Agent <name> · Model <name>`
  controls show the actual current choices. Clicking either value opens its
  custom pop-up. The Agent menu lists all eligible project agents returned by
  OpenCode; the Model menu provides a searchable override list for enabled chat
  models. Changing Agent applies its configured model when available. **Use
  agent default** restores that model after an override. If applying the
  configured model fails, sending is blocked until a model is selected
  successfully. Both menus support pointer/touch selection, Up/Down and
  Home/End navigation, Enter to choose, and Escape to close. The displayed
  selection changes only after API confirmation. Choices and the active
  agent/model are refreshed every 15 seconds; after changing the agent, the
  dashboard immediately refreshes choices so the displayed model stays
  accurate. The menus open upward over the transcript, their selector arrows
  point upward, and their full contents stay inside the viewport.
- One context line sits above the Agent/Model controls and combines the
  readiness/working state with relevant agent, model, or compaction notices;
  reply/queue status remains right-aligned on that line. When idle, it shows
  `Ready to reply`; while the live session is `working`, it shows the
  OpenCode-style 5×5 square-grid activity spinner and `OpenCode is working`.
  Success confirmations expire after four seconds, while errors and actionable
  warnings remain visible. This keeps the selectors close to the input without
  adding another permanent status row.
  The spinner is decorative to assistive technology, which receives the text
  status, and stops under reduced-motion preferences. A pending question
  suppresses the working spinner.
- The multiline composer sends to the selected session. On wide compact
  displays, **Enter** submits and **Shift+Enter** inserts a newline, with an
  icon-only Send button and keyboard instructions. OpenCode receives replies with
  `delivery: "queue"` so a reply waits for an active run rather than steering
  it. The HTTP acknowledgement means queued, not that the assistant has
  finished responding. The icon-only Send button is beside the text box; its
  tooltip and accessible description explain the keyboard controls.
- The reply textarea uses the assistant transcript's prose font, 1rem type
  size, 1.65 line height, normal letter spacing, and accent focus/caret
  treatment. A thick, keyboard-accessible horizontal drag bar is centered on
  the textarea's top edge instead of a boxed button or the browser's
  bottom-right grip. Dragging upward expands the box while its bottom edge stays
  anchored; dragging downward shrinks it. Arrow keys adjust by 16px, Page Up/Down
  by 64px, and Home/End set the minimum/maximum height. Desktop height is bounded
  by 320px and 40dvh, with a 58px minimum; phone height uses a 44px minimum and
  24dvh maximum.
  Touch input, visible keyboard focus, and viewport changes are supported.
- Pasting PNG, JPEG, or WebP screenshots into the composer stages up to four
  previews. Each image is limited to 5 MiB and combined image bytes to 10 MiB.
  Images can be removed before sending, and an image-only reply is valid.
  OpenCode receives inline data-URL attachments with the prompt retry ID;
  ambiguous retries preserve the exact text and images. Image understanding
  depends on the selected model supporting image input. The composer blocks
  image pastes when the selected model is GLM 5.3 from the `enmaas` provider
  and explains that a vision-capable model is needed; any plain text included
  in the same clipboard paste is still inserted into the prompt.
- On wide compact displays, a pending question for the selected session adds
  a clickable marker after the transcript output. It opens the existing inline
  question pane; returning preserves the transcript's scroll position and draft.
- Completed OpenCode `question` tool calls render their prompts and submitted
  answers inline at the tool's chronological position in the assistant
  conversation. Each field shows its question and answer, including selected
  option labels, multi-select values, and typed/custom text. The exchange title
  uses the same amber attention color as pending questions in Agents & Sessions.
  Completed question calls are shown as question/answer exchanges instead of
  being hidden inside the collapsed **Tool calls** section. Pending or cancelled
  calls are not presented as answered. This comes from OpenCode's
  session-message history; the dashboard does not persist question or answer
  content.
- Answering from any compact question entry point (session row, status graph,
  transcript marker, notification, or the phone workspace) returns to the
  conversation for that same session. If its transcript was already open,
  returning preserves the scroll position and draft. Otherwise, the transcript
  opens at the latest conversation. Other pending questions remain available
  from their own session or the transcript marker; answering one does not
  automatically switch to a different session. Closing an unanswered question
  restores its previously open transcript, or the compact entry view if there
  was no transcript.
- The shared New session action creates the session with the Plan agent selected
  from OpenCode's project-scoped agent list. The lookup resolves the project
  location first — OpenCode registers locations lazily and would otherwise
  serve an empty agent list on a cold project — and retries the read-only
  agent listing briefly, so the first attempt succeeds without a resubmit. In
  compact view it opens the
  session in the inline conversation workspace; in full view it opens a new
  tab. If no eligible Plan agent is configured for the selected project,
  creation fails with an explanatory error rather than silently using another
  agent.
- A successful New session action opens the new session in the conversation
  workspace from either view. Completion desktop notifications and the
  latest-actionable shortcut open the in-dashboard transcript in both views,
  and pending question notifications open the inline answer form. Every
  handoff selects the session and marks it viewed; selecting the open
  session again is a no-op.
- Drafts and retry IDs live in JavaScript memory, keyed by session ID. Drafts
  survive switching sessions while the page remains open, but are not stored
  in browser storage or the dashboard database. An unsent text or image draft
  adds a pencil marker beside its session title in Agents & Sessions and
  prevents automatic 24-hour Done aging. Successful sends clear only the
  unchanged submitted draft, updating the marker; if delivery is ambiguous, the
  textarea locks and **Retry send** reuses the same message ID to prevent
  duplicate turns. Session grouping, Done state, and draft protection are
  specified in [PAGE_sessions.md](PAGE_sessions.md).
- **Compact** requests OpenCode-native context compaction. Typing exactly
  `/compact` and submitting calls the same operation rather than sending that
  command as prompt text. The dashboard reports that compaction was queued and
  disables another request until a new compaction message appears in refreshed
  transcript history. It does not claim completion based only on the HTTP
  acknowledgement. After completion, the notice remains visible until a
  subsequent reply is accepted, then clears; failed or unconfirmed sends do not
  dismiss it.
- A pending question continues to cover the transcript pane; returning to the
  transcript retains its scroll position and draft.
- Stop/cancel, non-image attachments, other slash commands, and a full-dashboard
  composer are not part of this component's contract.

### Phone layout (Android Chrome)

- Sessions is the default at widths up to 700 CSS pixels, or up to 980 CSS
  pixels with a coarse pointer. The full/compact switch has a separate phone
  preference. Sessions groups pending questions first, then other sessions.
  Tapping a row opens its question or chat in one step. The horizontal session
  graph is hidden. Usage opens from the bottom navigation or the idle summary;
  neither is displayed in the session workspace.
- The workspace identifies its session. A question arriving during chat
  reveals an **Answer pending question** button without taking focus or
  replacing the composer. **View chat** returns to that session's conversation.
  A confirmed answer returns to the same conversation; **Next pending
  question** is an explicit action for moving to another session.
- A completed OpenCode question-tool exchange appears inline in the session
  conversation with each prompt and its submitted answer. Refreshing the
  transcript displays the persisted exchange from OpenCode history.
- Chat text remains per session in page memory. The open transcript keeps its
  reading position while a question covers it. The workspace and question
  transitions use browser history so Back returns to the previous screen;
  leaving for Sessions restores the list's scroll position.
- Chrome resizes the page when the system keyboard opens. The transcript or
  question content scrolls independently of its action button. In the chat
  composer, Return inserts a newline and only **Send** (or **Queue reply**
  during an active run) submits. Question navigation does not focus a text
  input on open, and mobile forms always require **Submit answer**. Dictation
  is provided by the phone keyboard.

## API and backend

All action routes require the dashboard session cookie. POST requests are
same-origin checked. OpenCode credentials are attached only by the server and
are never returned to the browser.

| Dashboard route | Upstream behavior | Contract |
|---|---|---|
| `GET /api/opencode/session/{sessionID}/choices` | `GET /api/session/{sessionID}`, then project-scoped `GET /api/agent` and `GET /api/model` | Returns current agent/model refs plus eligible agent choices, including a configured model ref when available, and enabled chat-model choices. Session directory is resolved server-side, not accepted from the browser. A model-list failure leaves agent choices available and reports `model_error`. |
| `POST /api/opencode/session/{sessionID}/agent` | `POST /api/session/{sessionID}/agent` | Accepts only `{agent}`; ID is bounded and rejects whitespace/control characters. Returns `{ok: true}` after upstream success. |
| `POST /api/opencode/session/{sessionID}/model` | `POST /api/session/{sessionID}/model` | Accepts only `{model: {id, providerID, variant?}}`; strings are bounded and control characters are rejected. Returns `{ok: true}` after upstream success. |
| `POST /api/opencode/session/{sessionID}/prompt` | `POST /api/session/{sessionID}/prompt` | Accepts `{id, text}` and optional `files` with up to four inline PNG/JPEG/WebP data URLs. Text is limited to 64 KiB; each image is limited to 5 MiB and aggregate image bytes to 10 MiB. ID must match `msg_…`. Forwards `delivery: "queue"` and returns `{ok: true}` without echoing prompt content. |
| `POST /api/opencode/session/{sessionID}/compact` | `POST /api/session/{sessionID}/compact` | Accepts only `{id}` with a `msg_…` retry ID. Forwards `delivery: "steer"` and returns `{ok: true}` once accepted. |
| `POST /api/opencode/session` | `GET /api/location?location[directory]=…` (warm-up), then `GET /api/agent?location[directory]=…` (bounded read-only retry), then `POST /api/session` | Creates the validated project session with the configured eligible Plan agent. The warm-up resolves the project location first because OpenCode registers locations lazily and otherwise serves an empty agent list for a cold location; the session-creation POST is never retried. Returns `409` if no Plan agent is available; it never silently falls back to another agent. |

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

- [ ] Verify the active Agent and Model appear directly above the composer
  input; the existing pop-ups open upward, use project-scoped OpenCode choices,
  preserve searchable model selection, apply configured agent models, restore
  agent defaults, and reflect changes made in another client.
- [ ] Verify the single context line above the pickers shows readiness, working
  state, or relevant notices; success confirmations expire after four seconds
  while errors and actionable warnings remain visible.
- [ ] Verify newly created sessions start on Plan and fail clearly when Plan is
  unavailable for a project.
- [ ] Verify completion alerts and new-session launches open the conversation
  workspace in either view, and pending-question alerts keep opening the
  answer form.
- [ ] Verify the square-grid working spinner, reduced-motion behavior, inline
  icon Send, keyboard tooltip, and right-aligned reply status on the context line.
- [ ] Verify screenshot paste, previews/removal, image limits, image-only
  prompts, per-session drafts, and same-ID retries. With EnMaaS GLM 5.3
  selected, verify pasted images are blocked with an explanation while any
  accompanying plain text is preserved; verify a vision-capable model still
  accepts image pastes.
- [ ] Verify Enter sends and Shift+Enter inserts a line break on wide compact
  displays, and `/compact` invokes the native action.
- [ ] Verify drafts remain attached to the correct session and an ambiguous
  send retry reuses its original request ID.
- [ ] Verify a transcript question marker opens the inline question pane and
  returning preserves the transcript viewport and draft.
- [ ] Verify completed question-tool prompts and answers appear inline in
  transcript order, including multiple questions, option labels, custom text,
  refreshes, and safe rendering of untrusted content; verify the exchange title
  uses the same amber color as pending questions in Agents & Sessions.
- [ ] Verify answering from session rows, status squares, transcript markers,
  and question notifications returns to the same session conversation without
  automatically opening another pending session; preserve an existing draft
  and scroll position.
- [ ] Verify row and status-square clicks open the same session/question in one
  tap, mark completed sessions viewed, and switch between default and active
  compact layouts; verify New session opens the Plan conversation in the
  shared workspace from either view.
- [ ] On a wide compact display, verify selecting the open session again or
  using “‹ Close” returns to the overview without ending the session or losing
  the draft, and that transcript header actions have matching heights.
- [ ] Verify compact scrolling and controls on the target short, wide display.
- [ ] On Android Chrome, dictate a reply while a question arrives. Verify the
  composer retains focus, Return does not send, the action buttons stay above
  the keyboard, and answering returns to the same draft and reading position.
- [ ] Verify Android Back dismisses the keyboard first and restores the
  previous dashboard screen and session-list position when used again.
- [ ] Run `make check`.
