# Agent & Inference Dashboard

A local, dependency-free dashboard that shows, in one page:

- **Hardware** — CPU utilization, RAM, and per-GPU utilization / VRAM
  (GPU 0, GPU 1, …) via `nvidia-smi`
- **llama.cpp** — model, slot activity, prompt/output token rates,
  context usage, from `llama-server`'s `/health`, `/slots`, and `/props`
- **Agents & sessions** — OpenCode sessions with status (working /
  completed / failed / idle), agent, model, tokens, cost, project
- **Notifications** — permission requests, unanswered OpenCode questions,
  session completions and failures (from the OpenCode event stream), GPU VRAM
  alerts, and connect/disconnect events

Notifications are informational only — no links or session commands.
The Notifications panel has separate **Question** and **Completion** bell
controls, on by default and green when active. Click either to mute/unmute that
sound; the first click also requests browser notification permission if needed.
A muted bell is struck through, and unsupported or blocked browser alerts are
shown as disabled controls. Questions show a beaver notification and speak
“Huh?”; completed sessions use the moose notification and chime. Mute settings
are remembered across reloads and do not hide pop-up notifications. Question
speech is limited to one alert per 60 seconds across question and completion
notifications, while completion chimes are not throttled. Alert preferences
are restored on reload when browser permission is still granted; a browser may
require another gesture to resume audio.

## Run

```sh
python3 server.py
# open http://127.0.0.1:7860
```

To install and start the dashboard as a user service:

```sh
make install       # or: make systemctl
systemctl --user start llamacpp-dashboard.service
```

The service runs independently of llama.cpp. Installation updates the standard
`llstart` alias in `~/.bashrc` to start both services. Open a new shell or
reload the file with `source ~/.bashrc` to use the updated alias.

Remove the installed dashboard service with `make uninstall` (or
`make systemctl-remove`). This stops and disables the service, removes its unit
file, reloads the user service manager, and restores the standard `llstart`
alias to start only llama.cpp.

Python 3.9+ standard library only; no packages to install.

## Verification

```sh
make check    # lint + build + tests (everything below)
make lint     # ruff check + format check, plus esprima JS syntax check
make build    # byte-compilation of all Python sources
make test     # unit/runtime tests (loopback only, no external network)
```

The test suite covers the parsing helpers, notification pipeline
(including a reasoning-content leak check), session row building, both
collectors against fake llama.cpp/OpenCode HTTP services, and the
dashboard's own HTTP server. The JavaScript syntax check needs esprima
once: `make setup` (installs to the user site — no Node required).

## Configuration (environment variables)

| Variable                | Default                          | Meaning                          |
| ----------------------- | -------------------------------- | -------------------------------- |
| `DASH_PORT`             | `7860`                           | Dashboard HTTP port              |
| `DASH_HOST`             | `127.0.0.1`                      | Bind address                     |
| `DASH_POLL`             | `2`                              | Collector poll interval (seconds)|
| `LLAMA_URL`             | `http://127.0.0.1:8080`          | llama.cpp server base URL        |
| `OPENCODE_SERVICE_JSON` | `~/.local/state/opencode/service.json` | OpenCode service registration |
| `OPENCODE_URL`          | _(unset)_                        | Explicit OpenCode server URL     |
| `OPENCODE_PASSWORD`     | _(unset)_                        | Explicit OpenCode password       |

The OpenCode service URL and password are read from the local service
registration file (`opencode service status` shows the URL); the
`OPENCODE_*` variables override that when the dashboard runs on another
machine.

## Data sources

| Source        | Endpoints / files                                                     |
| ------------- | --------------------------------------------------------------------- |
| OpenCode      | `GET /api/info`, `/api/session`, `/api/session/active`, `/api/agent`, `/api/permission/request`, SSE `/api/event` |
| llama.cpp     | `GET /health`, `GET /slots`, `GET /props` (no `--metrics` needed)     |
| CPU / RAM     | `/proc/stat`, `/proc/meminfo`, `/proc/loadavg`                        |
| GPUs          | `nvidia-smi --query-gpu=index,name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw` |

The dashboard itself serves one endpoint: `GET /api/summary` (JSON
snapshot of everything the collectors gathered).

## Notes & limitations

- **Hardware metrics are device-wide.** When several agents share the
  machine, utilization cannot be attributed to a single session.
- **WSL:** CPU/RAM reflect the WSL VM, not the Windows host. GPU
  numbers come from `nvidia-smi` and reflect the real device.
- **GPU monitoring:** cards are shown only for GPUs reported by
  `nvidia-smi`. Intel GPUs (including Intel Arc) are not currently monitored.
- Token rates are computed by diffing `/slots` counters between polls
  (smoothed); enabling `--metrics` on `llama-server` is not required.
- Everything stays on localhost; the server binds `127.0.0.1` by
  default.
