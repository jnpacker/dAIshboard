# Agent & Inference Dashboard

A local, dependency-free dashboard that shows, in one page:

- **Hardware** — CPU utilization, RAM, and per-GPU utilization / VRAM
  (GPU 0, GPU 1, …) via `nvidia-smi`
- **llama.cpp** — model, slot activity, prompt/output token rates,
  context usage, from `llama-server`'s `/health`, `/slots`, and `/props`
- **Agents & sessions** — OpenCode sessions with status (working /
  completed / failed / idle), agent, model, tokens, cost, project.
  Completed sessions stay blue for ten minutes after their last update,
  then age to a muted grey; opening one — from its card, a notification,
  or the completion pop-up — ages it immediately. A session that runs again
  reads fresh until viewed or timed out. Failed dots pulse red, like the
  working dot's green pulse. A session waiting on an OpenCode question
  reads **Question** with an amber ? in place of its status dot — in both
  dashboard views — until the question is answered, cancelled, or closed.
- **Notifications** — permission requests, unanswered OpenCode questions,
  session completions and failures (from the OpenCode event stream), GPU VRAM
  alerts, and connect/disconnect events. The same area carries the recorded
  notification history: the newest page shows the live interactive feed,
  and ‹ Older steps back through read-only stored pages of the shared pager.
  Press **n** to jump to the newest one that still needs attention; the
  Notifications panel's **Shortcuts** help explains keyboard navigation
- **Costs & usage** — a persistent SQLite record of every OpenCode session
  (subagent children and archived sessions included) with cost and token
  totals in dedicated columns, presented one calendar month at a time (the
  1st through month end) as a monthly section of the Today's usage card,
  below the daily stats. Its ‹ Older / Newer › month pager steps in the
  labeled direction — Older back toward the oldest recorded history, Newer
  forward to the current month, disabling at each end — and the
  "N sessions this month" count appears only while viewing the current
  month. The per-agent / model / project breakdown tables cap at eight
  visible rows with a slim scrollbar (headers stay put, and every row stays
  reachable by scroll and keyboard), so a busy month cannot stretch the
  card. Totals and per-agent / model / project breakdowns come from
  per-message usage metadata, so a session spanning month boundaries lands
  in the month its usage actually happened
- **Session history** — the Agents & Sessions panel is the one session
  table: it pages through recorded history with the status filter and
  title search (subagent children stay out of the list, like the live view,
  while the store keeps them for cost aggregation). One shared pager steps
  the sessions list and the Notifications history together: ‹ Older sits at
  the bottom-left of the sessions panel and Newer › at the bottom-right of
  the notifications panel, and each click moves both one page; a list that
  runs out holds its empty state while the other keeps paging, a button
  disables only when neither list can move that way, and the filter or
  search returns both lists to their newest page. Horizontal day rulers separate
  each day's sessions, with stronger month rulers while paging back;
  timestamps stay relative ("2h ago") for the last day and switch to
  absolute dates for older items, and live rows overlay the stored ones so
  status and totals stay fresh between history refreshes. Sessions are grouped
  by attention and state: Questions, Completed · not viewed, Working,
  Completed · viewed, other recent sessions, then Done / older. A session
  becomes Done after 24 hours without updates unless it is working, has a pending
  question, or has an unsent draft; users can also mark Done early or reopen
  it. Drag a row across a group divider, use its far-right Done/Reopen control,
  or press **d** for the selected session. The dashboard-only Done choice
  persists and resets when new session activity arrives. Normal row clicks and
  taps continue opening the session or its pending question. See the
  [session list spec](docs/specs/PAGE_sessions.md).
- **Today's usage** — a collapsible daily-totals card at the top of the page:
  cost, tokens in/out, and context-cache traffic for the local day, the
  number of sessions active today, and a 7-day cost trend with today's bar
  highlighted. Daily bars use a $13 target (a $300 monthly allotment divided
  across 23 average workdays): they turn amber from 10% below to 10% above
  target, then red above that range. A $300 monthly allotment bar sits on the
  right of the trend row; it turns amber with 10% remaining and red with 5%
  or less remaining. Month-to-date usage runs from the local 1st through
  today and resets at each month boundary. Totals are built from per-message
  usage metadata
  synced from OpenCode and attributed to the local calendar day each message
  was created, so they include usage from earlier today before the dashboard
  started (message content is never read or stored). While the current
  run's history backfill is still in progress the card says so, since
  today's numbers may be incomplete until it finishes. See the
  [Today's Usage component spec](docs/specs/PAGE_today-usage.md).
- **Compact view** — a second layout for short, wide touch displays (the
  little monitor that sits under a main one). A floating button at the
  bottom-right toggles between the main dashboard and compact view, and the
  choice persists across reloads. By default, **System** stats (Hardware,
  Today's usage, and llama.cpp when reachable) use the left third, while
  **Agents & Sessions** uses the remaining two-thirds. The compact header
  hides the dashboard title from sight (it remains for screen readers) and
  left-aligns the color-coded graph of the fifteen most recent session states
  (green active, blue fresh completion, grey viewed or aged completion, orange
  pending question, red failure), keeping log-off and status controls on the
  right. Tapping either a session row or its horizontal status square opens
  its conversation directly in the left two-thirds, with **Agents & Sessions**
  on the right third and System hidden; a pending question opens its inline
  answer controls instead. Both entry points mark completed sessions viewed
  consistently. Selecting the open session again or choosing **‹ Close**
  returns to the default stats-and-sessions layout without ending the session
  or discarding its draft.
  Completion pop-ups and the latest-actionable shortcut open in-dashboard chat
  while compact mode is active; full view retains the OpenCode Web UI handoff,
  and pending-question notifications still open the answer form. The transcript
  renders in the OpenCode web UI output style — user and assistant prose uses
  readable proportional typography and is formatted as Markdown
  (headings, emphasis, links, nested/task lists, quotes, tables, and fenced
  code), with a compact usage footer when OpenCode provides token/cost
  metadata. Each assistant turn (including calls split across messages) has
  one collapsed **Tool calls** section that expands to individual calls and
  their input/output, and a collapsed Thinking section for reasoning — with
  no tabs, sidebar, or global status footer. It opens at the
  newest turn; **Load older…** pages back through earlier history without
  refetching what is already shown. It checks for new messages every four
  seconds, follows the end while the reader is there, and preserves the scroll
  position when they have scrolled back. The **‹ Close** control returns to
  the default layout, while **Open in OpenCode ↗** hands off to the full UI.
  The Open in OpenCode, Compact, and Close controls share a consistent height.
  Tapping another row or status square while a transcript is open switches
  directly to that session's conversation. Transcript pages are fetched
  through the dashboard's own authenticated proxy, rendered as untrusted input,
  and never written to the dashboard database. Selecting a pending question
  instead shows its details and answer controls in the left workspace, with
  long question text wrapping the same way. The Agent and Model selectors sit
  directly above the reply box, with one context line above them. That line
  shows “Ready to reply” when idle, the OpenCode-style square-grid spinner and
  working status while active, or a relevant notice. Success confirmations
  expire after four seconds; errors and actionable warnings remain visible.
  Tapping the Agent opens a custom pop-up of the eligible agents configured in
  OpenCode for that project; changing agents applies its configured model when
  available. Tapping the Model opens a custom searchable override list; **Use
  agent default** restores the configured model. Both pop-ups open upward, the
  selector arrows point upward, and the menus stay within the viewport. They
  support arrow-key navigation, Enter to select, and Escape to dismiss. Reply
  and queue status remains right-aligned on the context line. A pending
  question adds a clickable marker at the end of
  the transcript to reopen its inline answer controls. The multiline composer
  uses the transcript's readable prose typography: Enter sends and Shift+Enter
  inserts a newline. On wide displays, an icon-only Send button sits beside the
  text box with keyboard instructions on hover. Up to four PNG/JPEG/WebP
  screenshots (5 MiB each, 10 MiB total) can be pasted, previewed, removed, and
  sent, including image-only replies. Replies are queued through OpenCode;
  drafts (including images) stay per session in the current page only and
  appear as a pencil indicator in Agents & Sessions. Ambiguous delivery can be
  retried with the same request ID. **Compact**
  invokes OpenCode's native context-compaction action;
  entering `/compact` invokes that action instead of sending it as prompt text.
  New sessions always start with OpenCode's Plan agent. Creating from compact
  view opens that new conversation in the inline workspace; the full dashboard
  continues to open it in a new tab. Stop/cancel and general slash-command
  support are not included. See the
  [compact transcript interaction spec](docs/specs/PAGE_compact-transcript.md)
  for the API and behavior contract. The wide compact layout and keyboard
  shortcuts above apply to short, wide displays. Previous/next arrows page
  through individual question fields. Single-choice answers advance to the
  next field; choosing an answer on the final page submits the form.
  Multi-select and typed answers keep explicit next/submit actions so partial
  answers are not sent accidentally. After a form is answered, the next pending
  question remains available from its session row, status square, transcript
  marker, or notification; answering does not unexpectedly switch to another
  session. Completed question-tool prompts and answers appear inline in the
  relevant conversation. From any compact question entry point, answering
  opens that session's conversation; if it was already open, its scroll
  position and draft are preserved. While a question is open, its workspace
  uses the left two-thirds and **Agents & Sessions** the right third; System is
  hidden. Closing an unanswered question returns to its previous conversation
  when one was open, otherwise to the compact entry view. The session list
  scrolls independently inside its panel, and its heading carries **+ New
  session**.
  On phones, the dashboard opens in **Sessions** by default. Tap a session to
  go straight to chat or its pending question. **View chat** opens the
  conversation for context, and submitting an answer from any question entry
  point returns to that same session's conversation. Use **Next pending
  question** to move explicitly to another session. A
  question that arrives while typing or dictating appears as an action above
  chat without taking focus. Use Android's keyboard dictation, review the
  draft, then tap **Send** or **Queue reply**; Return adds a newline. **Usage**
  is a separate screen, with a summary on Sessions when idle. The phone layout
  omits the horizontal status graph.

The **Today's usage**, **Hardware**, and **llama.cpp** cards are collapsible:
click anywhere on a card to switch between the full view and a single-line
summary of small bar graphs (today's cost against the week's high plus tokens
and session counts; CPU, RAM, and per-GPU utilization and VRAM; status,
model, slots, context, and output rate). The Today's usage card's full view
also carries the monthly Costs & usage section below the daily stats — its
month pager buttons act without toggling the card — while its collapsed
summary stays daily plus the selected month's total spend. A collapsed card
is one compact row
— title, metric bars, and the always right-aligned chevron, with no divider
beneath it — and the metric line wraps only on narrow screens. All cards open
expanded the first time the page loads after a dashboard restart, and each
card's choice is remembered across page refreshes for as long as the
dashboard keeps running.

The whole dashboard sits behind a **password gate**: a first-run setup
screen creates the password (stored only as a one-way hash), each sign-in
lasts 8 hours, and five consecutive wrong passwords lock the dashboard
until it restarts. See [Sign-in & security](#sign-in--security).

Notifications do not expose session commands; the whole pending-question card is
clickable and opens the answer form. **Session failed** and **Session completed**
notifications in the full dashboard link to OpenCode without submitting a
retry. Desktop completion pop-ups and **n** use the current view: they open the
OpenCode web UI in a new tab in full view, or the in-dashboard transcript in
compact view. Opening one marks the session viewed: its card ages from blue to
grey immediately and its notification rows dim to the aged color at the same
time, in both panels. The
viewed state is kept by the server, so it survives reloads and restarts and
applies to every browser that opens the dashboard; pending questions keep
their attention color. Unviewed completed sessions also age from blue to grey
after ten minutes. Once a question is answered, cancelled, or closed, its
notification mutes the same way: the `?` icon, the text, and the status label
drop to the aged color so the panel no longer looks like something is waiting.
Press **n** to open the newest notification that still needs attention: a
  pending question opens its inline answer pane in compact view or its answer
  dialog in the full dashboard, and an unattended **Session completed**
  notification opens the conversation in the current view (inline transcript
  in compact, OpenCode in a new tab in full), marking the session viewed and
  muting the notification exactly like clicking its row. Newer notifications
  outrank older ones regardless of kind.
Failed sessions, warnings, settled questions, and completions you already
opened are skipped, so repeated presses walk through the remaining actionable
items. When nothing is actionable — or the backend is offline or still
connecting — a quiet status line under the panel header explains instead of
opening anything. The Notifications panel's **Shortcuts** disclosure
explains the **n** shortcut and question-answer keys: arrow keys move through
choices, **Enter** selects a single choice or submits an answer, and **Space**
toggles a multi-select choice. The **n** shortcut is enabled by default and
does not have a separate toggle. Typing into the search box or an answer field
never triggers it, and it stays inert while a question is being answered in
either view.
The Notifications panel has separate **Question** and **Completion** bell
controls, on by default and green when active. Click either to mute/unmute that
sound; the first click also requests browser notification permission if needed.
A muted bell is struck through, and unsupported or blocked browser alerts are
shown as disabled controls. Questions show a beaver notification and speak
“Huh?”; completed sessions use the moose notification and chime. Desktop
notifications request persistent display and are closed by the dashboard
after 30 seconds; the browser or OS may still dismiss one sooner. Mute
settings are remembered across reloads and do not hide pop-up notifications. Question
speech is limited to one alert per 60 seconds across question and completion
notifications, while completion chimes are not throttled. Alert preferences
are restored on reload when browser permission is still granted; a browser may
require another gesture to resume audio.

The header’s **A−** and **A+** controls adjust dashboard text from 80% to 150%
in 10% steps. The percentage button resets text to the 100% default, and the
selected size is remembered across reloads. The question dialog is exempt: it
always renders at its original text size, so the popup stays compact and
matches the core dashboard page. Next to them, the **Log off** button shows
the time left in the current sign-in session and ends that session when
clicked. If the logout request fails, the dashboard stays open and shows an
error so you can retry.

The **Theme** selector on the sign-in screen and at the bottom of the dashboard
offers Green, Amber, Black, Dark Grey, and the pastel Lavender, Mint, Rose, and
Sky palettes. Changing it previews the theme immediately; on the sign-in
screen, the choice is saved only after successful login or password setup. On
the dashboard, changes are saved immediately. Green is the default; saved
themes are remembered across reloads. Status colors remain distinct from each
theme’s accent colors.

Click anywhere on a pending question card in the full dashboard (or its desktop
notification) to open the matching OpenCode form. The dialog grows to show
every question and only scrolls once the form fills the screen. In compact
view, the form appears in the left workspace, which expands while System is
hidden; previous/next arrows page through individual fields. Forms with more
than one visible question number each question; single-question forms keep the
compact layout. Answers render as full cards that show the entire choice
— including its description when provided — with larger, higher-contrast
text for quick scanning; no dropdowns. Selected cards show a checkmark
alongside the green highlight. In compact view, choosing a single-choice
answer advances to the next field; choosing an answer on the last page submits
the form and returns to that session's conversation. Other pending questions
remain available from their sessions instead of opening automatically.
Multi-select and typed answers use the page arrows and an explicit
**Submit answer** action so a partial answer is not sent accidentally. In the
full dashboard, picking a single-choice card submits immediately when it is
the form's only question;
forms with several questions, a multi-select list, or a typed value collect
answers and submit them together with the **Submit answer** card or Enter. Multi-select
choices toggle on click or Space. Arrow keys move between answer cards,
and Enter selects the focused card. The dashboard submits answers through
the local server; OpenCode credentials are never sent to the browser. A
question is shown as answered only after OpenCode confirms the reply.
Replies or cancellations made in another OpenCode client are reflected when
their events arrive. If a question is no longer pending or OpenCode rejects
a reply, the form displays an error and remains unanswered.
In the full dashboard, each live or historical session card opens its
conversation in the OpenCode web UI in a new tab. In compact view, tapping a
session card opens its transcript inline instead.

Use **New session** in the Agents & Sessions panel — present in both the
full and compact views — to create an empty OpenCode session with the Plan
agent. In full view it opens in a new tab; in compact view it opens directly
in the compact conversation workspace. The project picker combines OpenCode's
existing project list with direct child folders of `DASH_PROJECT_ROOT`
(`~/workspace_git` by default), removes duplicate locations, and only allows
the server-verified choices to be submitted: type into the picker to filter
projects by name or path (case-insensitive), then choose a match with the
mouse or the arrow keys and Enter. OpenCode credentials stay on the
dashboard server. If the project list or OpenCode service is unavailable, the
dialog explains the problem instead of creating a session at an arbitrary
path. The picker uses nearly the full viewport, with results scrolling
independently so the list is not clipped by the dialog.

## Run

```sh
python3 server.py
# open https://localhost:7860
```

When the database has no saved password, the first visit shows a **setup
screen**: choose the dashboard password (8+ characters, typed twice). Setup
only succeeds once; it cannot replace a password that is already stored.
Every later visit asks for the password, and each sign-in grants access for
**8 hours** — the lock button in the header shows the time remaining and can
end the session immediately. Five consecutive wrong passwords lock the
dashboard until it is restarted (the saved password keeps working afterwards).

The dashboard binds to all network interfaces and serves HTTPS by default.
On first start it generates a self-signed certificate and stores it outside
the checkout at
`~/.local/state/llamacpp-dashboard/certs/dashboard-cert.pem` (with its
private key alongside it). OpenSSL 1.1.1 or newer is required when creating
the generated certificate; no Python packages are needed. The certificate is
valid for 10 years. Its directory is restricted to the service user (`0700`),
and the private key is readable only by that user (`0600`).

## HTTPS and network access

The generated certificate includes `localhost`, the machine's hostname, the
primary local network address when detectable, and loopback addresses. If
clients connect using other names or additional interface IP addresses, add
them to the generated certificate configuration:

```sh
export DASH_TLS_HOSTNAMES=dashboard.home.example
export DASH_TLS_IPS=192.168.1.25
python3 server.py
# open https://dashboard.home.example:7860 or https://192.168.1.25:7860
```

The certificate is self-signed, so browsers and other client devices will
show a trust warning until you install the generated **certificate** (never
the private key) as a trusted certificate authority on each device. Transfer
the certificate securely from the server, for example:

```sh
scp user@dashboard-host:~/.local/state/llamacpp-dashboard/certs/dashboard-cert.pem .
```

On each client, import that certificate using the operating system or browser's
trusted-CA settings. The exact steps differ by device. Do not copy or install
`dashboard-key.pem`. To avoid manual certificate installation, provide a
certificate signed by a CA already trusted by your devices, together with its
matching private key:

```sh
export DASH_TLS_CERT=~/.local/share/llamacpp-dashboard/certs/dashboard.pem
export DASH_TLS_KEY=~/.local/share/llamacpp-dashboard/certs/dashboard-key.pem
python3 server.py
```

Both certificate variables must be set together. If either is incomplete or
invalid, startup fails; the server never falls back to plaintext HTTP. With no
custom pair, the generated certificate is reused across restarts; after it has
been created, OpenSSL is not needed to reuse it. `DASH_TLS_DIR` only changes
the location of the generated pair and is ignored when a custom certificate
pair is configured. To apply changed `DASH_TLS_HOSTNAMES` or `DASH_TLS_IPS`
values, stop the dashboard, remove both `dashboard-cert.pem` and
`dashboard-key.pem` from the generated certificate directory, and start it
again. This creates a new certificate that client devices must trust again.
If only one generated file remains, startup fails closed; remove both to
regenerate the pair.

`DASH_HOST` defaults to `0.0.0.0`, allowing devices on reachable networks to
connect. Set it to `127.0.0.1` to restrict access to the local machine, or
choose another bind address. Binding all interfaces can expose the dashboard
outside your intended network depending on firewall and router configuration;
restrict access to trusted networks and retain the dashboard password gate.
A TLS listener serves the configured port only; it does not also serve HTTP
or redirect HTTP requests.

The listener and certificate lifecycle are specified in
[Dashboard transport and TLS](docs/specs/SPEC_dashboard-transport.md).

For the installed systemd user service (which does not read your shell
environment), put the variables in `~/.config/llamacpp-dashboard/env` and
restart. This is only needed when using a custom certificate or changing
the generated certificate directory/SANs. The service user must be able to
read both custom certificate files:

```sh
mkdir -p ~/.config/llamacpp-dashboard
cat > ~/.config/llamacpp-dashboard/env <<EOF
# For an operator-provided signed certificate:
DASH_TLS_CERT=$HOME/.local/share/llamacpp-dashboard/certs/dashboard.pem
DASH_TLS_KEY=$HOME/.local/share/llamacpp-dashboard/certs/dashboard-key.pem
# Or configure the generated certificate:
# DASH_TLS_DIR=$HOME/.local/state/llamacpp-dashboard/certs
# DASH_TLS_HOSTNAMES=dashboard.home.example
# DASH_TLS_IPS=192.168.1.25
EOF
systemctl --user restart llamacpp-dashboard
```

The unit reads that file through `EnvironmentFile`; a missing file uses the
generated HTTPS certificate and the default all-interface bind. Certificates
and private keys live outside the checkout, so they are never committed.

To install and start the dashboard as a user-level systemd service:

```sh
make install
systemctl --user status llamacpp-dashboard.service
```

`make install` installs the service unit from the directory where `make` is
run, reloads systemd, enables and starts the service, and updates the standard
`llstart` alias to start the dashboard with llama.cpp. If you run it from a
different checkout or worktree later, it rewrites the unit to use that
directory. Reload your shell with `source ~/.bashrc` to use the updated alias.

Control the service with `make start`, `make stop`, `make restart`, and
`make status`. Remove it with `make uninstall`; this stops and disables the
service, removes the unit, reloads systemd, and restores `llstart` to start
only llama.cpp.

Python 3.9+ standard library only; no Python packages to install. OpenSSL
1.1.1 or newer is needed once to generate the default self-signed certificate.

## Verification

```sh
make check    # lint + build + tests + smoke (everything below)
make lint     # ruff check + format check, plus esprima JS syntax check
make build    # byte-compilation of all Python sources
make test     # unit/runtime tests (loopback only, no external network)
make smoke    # boot the server with a temporary database and probe its endpoints
```

GitHub Actions runs all of these on every push to `main` and on pull
requests (`.github/workflows/ci.yml`): a lint job, a test job, and a
build-and-run job that byte-compiles the sources and smoke-tests the
running server. The smoke test needs no llama.cpp or OpenCode services —
it starts `server.py` on a free loopback port with a temporary `DASH_DB`,
walks the whole sign-in flow (first-run setup, the 8-hour session, the
five-strike lockout, and a restart that unlocks while keeping the
password), and probes the static assets and JSON endpoints.

The test suite covers parsing helpers, notification and form lifecycle,
session row building, both collectors and the form proxy against fake
loopback HTTP services, SQLite persistence and restart survival, the
paginated session sync, daily usage aggregation and its incremental message
sync, the history and cost endpoints, the dashboard's own HTTP server, the
password gate (first-run setup, concurrent setup protection, sign-in,
sign-out, session expiry, cross-site refusal, the five-strike lockout,
corrupt credential preservation, and the HTTPS mode (TLS startup, an
end-to-end request, generated certificate and Secure-cookie behavior, and
fail-fast configuration errors). The JavaScript
syntax check needs esprima
once: `make setup` (installs to the user site — no Node required).

## Configuration (environment variables)

| Variable                | Default                                    | Meaning                                       |
| ----------------------- | ------------------------------------------ | --------------------------------------------- |
| `DASH_PORT`             | `7860`                                     | Dashboard port                                |
| `DASH_HOST`             | `0.0.0.0`                                  | Bind address                                  |
| `DASH_TLS_CERT`         | _(unset)_                                 | Optional custom HTTPS certificate path        |
| `DASH_TLS_KEY`          | _(unset)_                                 | Optional custom HTTPS private key path        |
| `DASH_TLS_DIR`          | `~/.local/state/llamacpp-dashboard/certs` | Generated certificate directory               |
| `DASH_TLS_HOSTNAMES`    | machine hostname                           | Additional generated-cert DNS names, comma-separated |
| `DASH_TLS_IPS`          | detected primary local address              | Additional generated-cert IP addresses, comma-separated |
| `DASH_POLL`             | `2`                              | Collector poll interval (seconds)|
| `DASH_SYNC_INTERVAL`    | `1800`                           | Full session sync interval (seconds) |
| `DASH_PROJECT_ROOT`     | `~/workspace_git`                | Workspace whose direct child folders appear in the New session picker |
| `DASH_SESSION_SECONDS`  | `28800` (8 hours)                | Sign-in session length           |
| `DASH_PBKDF2_ITERATIONS`| `600000`                         | Password hash work factor (min 1000) |
| `DASH_DB`               | `~/.local/state/llamacpp-dashboard/dashboard.db` | SQLite history database |
| `LLAMA_URL`             | `http://127.0.0.1:8080`          | llama.cpp server base URL        |
| `OPENCODE_SERVICE_JSON` | `~/.local/state/opencode/service.json` | OpenCode service registration |
| `OPENCODE_URL`          | _(unset)_                        | Explicit OpenCode server URL     |
| `OPENCODE_PASSWORD`     | _(unset)_                        | Explicit OpenCode password       |

The OpenCode service URL and password are read from the local service
registration file (`opencode service status` shows the URL); the
`OPENCODE_*` variables override that when the dashboard runs on another
machine. HTTPS is always enabled. Set `DASH_TLS_CERT` and `DASH_TLS_KEY`
together to use a custom certificate; otherwise the dashboard generates and
reuses a self-signed certificate. See
[HTTPS and network access](#https-and-network-access); the TLS listener uses
the configured port.

## Sign-in & security

The dashboard requires a password. When no password credential is stored,
the page shows a setup screen instead of the dashboard. Setup is first-run
only and uses an atomic insert so concurrent requests cannot replace a
configured password. It stores only a **one-way salted hash**
(PBKDF2-HMAC-SHA256) in the SQLite database — the password itself is never
written anywhere and is never sent to the browser (sign-in POSTs compare
against the stored hash server-side).

- **Sessions.** A successful sign-in sets an HTTP-only `SameSite=Strict`,
  `Secure` session cookie over HTTPS that is valid for 8 hours
  (`DASH_SESSION_SECONDS`) from the moment of sign-in, then the sign-in screen
  returns. Restarting the
  dashboard ends all open sessions — sessions live in memory, only the
  password hash is persisted. The header's lock button shows the time left
  and ends the session on click.
- **What the gate covers.** Every API endpoint (`/api/summary`, history,
  costs, the OpenCode project/session-start routes, the form proxy —
  including answer replies — and the transcript proxy) and
  `app.js` require a session. Only the page shell, its stylesheet, the
  sign-in script (`auth.js`), icons, and the sign-in endpoints are served
  without one.
- **Lockout.** Five consecutive wrong passwords lock the whole dashboard —
  including already-open sessions — until the software restarts
  (`make restart` or `systemctl --user restart llamacpp-dashboard.service`).
  A successful sign-in resets the count; a restart clears the lock while
  keeping the saved password.
- **Cross-site protection.** `POST` requests carrying a foreign `Origin`
  header are refused outright, and the `SameSite=Strict` cookie never
  leaves the dashboard's own origin, so another page cannot drive the
  dashboard's endpoints from a signed-in browser.
- **Forgot the password?** Reset it locally from the CLI on the machine
  where the dashboard runs:

  ```sh
  make reset-password   # or: python3 scripts/reset_password.py
  make restart          # or: systemctl --user restart llamacpp-dashboard.service
  ```

  The command clears the stored hash from the dashboard database
  (`DASH_DB`; point `DASH_DB=<path> make reset-password` or
  `--db <path>` at a non-default database) and asks for confirmation —
  pass `--yes` to skip it when scripting. It also clears a lockout after
  five wrong attempts. Restart afterwards: a running dashboard keeps its
  in-memory copy of the password until it restarts, and the next visit
  shows the first-run setup screen again.

This is an access barrier for a trusted local network, not a hardened login
system: someone who controls the machine, the browser profile, or the
database file can bypass it.

## Persistence

Agents, sessions, and notifications are stored in a local SQLite database
(`DASH_DB`, default `~/.local/state/llamacpp-dashboard/dashboard.db`), so
history and costs survive restarts. The database lives outside the checkout,
so switching between worktrees keeps one shared history.

- **Sessions** — every session OpenCode lists is backfilled on startup by
  walking the paginated `/api/session` listing (subagent children and
  archived sessions included), then refreshed every poll and re-synced in
  full on OpenCode reconnects and every `DASH_SYNC_INTERVAL` seconds. Cost
  and token totals live in their own columns, so usage is aggregated with
  plain SQL (month totals join the per-message usage table and group by
  agent, model, or project).
- **Deletions** — sessions removed upstream (including OpenCode's own
  retention pruning) are flagged `deleted` locally but retained, so recorded
  cost history is never lost; they appear in the sessions panel's status
  filter and are excluded from cost totals.
- **Notifications** — the notification feed is persisted and reloaded on
  startup. Completion and failure notifications keep their session id, so
  their OpenCode web UI links are rebuilt after a restart. Pending OpenCode
  questions keep their status across restarts and
  are reconciled after reconnects: forms settled elsewhere are marked
  answered/cancelled, and forms that no longer exist are marked closed.
- **Daily and monthly usage** — per-message usage metadata (id, session,
  creation time, tokens, cost) is stored in its own table and attributed to
  local calendar days. It is backfilled for every session on startup and
  re-synced on OpenCode reconnects and every `DASH_SYNC_INTERVAL` seconds;
  between full syncs, each poll refreshes the messages of sessions that
  advanced, so the Today's usage card tracks live work. Syncs stop at the
  first upstream page that is already known and unchanged, which keeps the
  steady state at one small request per session. The Costs & Usage panel's
  month totals come from the same table, bucketed by each message's local
  calendar month. Sessions deleted upstream are excluded from daily and
  monthly totals alike.
- **Privacy** — only metadata is stored (titles, agents, models, tokens,
  costs); message and reasoning content never enters the database. The
  dashboard's own password is stored as a salted one-way hash in the same
  database, never in readable form.

## Data sources

| Source        | Endpoints / files                                                     |
| ------------- | --------------------------------------------------------------------- |
| OpenCode      | `GET /api/info`, `/api/project`, `/api/session` (paginated for the full backfill), `/api/session/active`, `/api/agent`, `/api/model`, `/api/permission/request`, `/api/session/{id}/message` (paginated, usage metadata only), per-session form routes, SSE `/api/event`; `POST /api/session` creates a session at a selected location with the Plan agent |
| llama.cpp     | `GET /health`, `GET /slots`, `GET /props` (no `--metrics` needed)     |
| CPU / RAM     | `/proc/stat`, `/proc/meminfo`, `/proc/loadavg`                        |
| GPUs          | `nvidia-smi --query-gpu=index,name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw` |

The dashboard serves `GET /api/summary` (JSON snapshot of everything the
collectors gathered), session-start routes `GET /api/opencode/projects`
(OpenCode-known projects plus direct workspace folders) and
`POST /api/opencode/session` (create a session at a listed directory using
OpenCode's Plan agent),
server-side OpenCode form routes:
`GET /api/opencode/session/{sessionID}/form/{formID}` and
`POST /api/opencode/session/{sessionID}/form/{formID}/reply`, the read-only
transcript proxy
`GET /api/opencode/session/{sessionID}/messages?limit&cursor` (one
cursor-paginated page of OpenCode message history at a time; content passes
straight to the browser and is never persisted), transcript interaction
routes `GET /api/opencode/session/{sessionID}/choices` and
`POST /api/opencode/session/{sessionID}/{agent|model|prompt|compact}` (agent
and model choices are scoped to the session's OpenCode project, and prompt text
is proxied but never persisted), and read-only
views over the persistent history:
`GET /api/history/sessions?limit&offset&status&agent&model&project&q`,
`GET /api/history/notifications?limit&offset&kind`, and `GET /api/costs`
(one calendar month at a time — optional `month=YYYY-MM`, defaulting to the
current month, with `earliest_month` and `current_month` for the pager —
plus a `today` section for the daily card). Session creation rechecks the
selected directory against the current OpenCode project list and workspace
folders before sending the request upstream. The server attaches local
OpenCode credentials to upstream form, session, agent, model, prompt, and
compaction requests.

The sign-in API is the only part served without a session:
`GET /api/auth/status` (what the gate should show), `POST /api/auth/setup`
(first-run password creation), and `POST /api/auth/login`; `POST
/api/auth/logout` ends the current session. All the other endpoints above
require the session cookie.

## Notes & limitations

- **Hardware metrics are device-wide.** When several agents share the
  machine, utilization cannot be attributed to a single session.
- **Cost attribution follows the current session row.** OpenCode reports one
  running cost total per session; per-agent and per-model totals reflect
  each session's current assignment rather than a historical audit trail of
  model switches within a session.
- **Daily totals come from message metadata.** Usage is attributed to the day
  a message was created, so a message that was still streaming when it was
  last observed settles at the next sync (a few seconds while its session is
  active, otherwise the next full sync). Usage from sessions OpenCode pruned
  before the dashboard ever saw them cannot be recovered, and the card flags
  itself as incomplete until the current run's history backfill finishes.
- **OpenCode's event stream is volatile.** Notifications that fire while the
  dashboard (or OpenCode) is down may not be recoverable; question status is
  reconciled from the forms themselves after reconnects.
- **WSL:** CPU/RAM reflect the WSL VM, not the Windows host. GPU
  numbers come from `nvidia-smi` and reflect the real device.
- **GPU monitoring:** cards are shown only for GPUs reported by
  `nvidia-smi`. Intel GPUs (including Intel Arc) are not currently monitored.
- Token rates are computed by diffing `/slots` counters between polls
  (smoothed); enabling `--metrics` on `llama-server` is not required.
- **HTTPS is encryption only.** HTTPS encrypts traffic but does not grant
  certificate trust to client devices or replace the password gate.
- The server binds `0.0.0.0` by default, and a password gate protects the page
  and every API. Restrict access with network/firewall rules as appropriate.
  Cookies are
  host-scoped, not port-scoped: running two dashboard instances on the
  same host at once means each sign-in replaces the other's browser
  session.
