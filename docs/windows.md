# Windows Platform Guide

**English** | [简体中文](zh-CN/windows.md)

> Operator / setup guide — agents read only when setting up or troubleshooting Windows hosts, ACLs, or Codex Desktop coexistence.

This guide explains how `harness-mux` (`hmux`) works on native Windows, why Windows Codex Desktop behaves differently from macOS/Linux SSH daemons, how to run standalone managed App Servers, and how to communicate cleanly between Codex Desktop sessions, managed Codex threads, and external harnesses (Antigravity/Gemini, Claude Code, Pi, DSH).

---

## 1. How Windows Codex Desktop Differs

On Windows (`win32`), **Codex Desktop App (`ChatGPT.exe` / `OpenAI.Codex` MSIX)** spawns its own private `codex.exe app-server` child process over anonymous **`stdio://` pipes** and intentionally disables connecting to `~/.codex/app-server-control/app-server-control.sock`.

As a result:

1. **Opening Codex Desktop on Windows does not create `app-server-control.sock`.** That is expected behavior, not a broken install.
2. **External processes cannot attach to Desktop's private `stdio://` child.** Because `hmux` never injects into host agent processes, driving the default provider (`openai`) from external harnesses requires an independent `unix://`-listening `codex.exe app-server`.
3. **Even if you manually start `codex app-server daemon start`**, Windows Codex Desktop continues talking to its own `stdio://` child. Both processes share `~/.codex/sessions/` and `state_5.sqlite` on disk, so threads created on a separate server do not stream live into the Desktop sidebar — refresh or restart Codex Desktop to view completed history, and inspect live progress with `hmux list` / `hmux read` / `hmux wait`.

---

## 2. Default Provider Routing (`managed` vs `app-only`)

`defaultProviderMode` has **two modes** (always preferring `app-server-control.sock` first whenever reachable):

| Mode | Behavior when `app-server-control.sock` is unavailable | Recommended For |
| --- | --- | --- |
| **`managed`** *(default)* | Automatically starts and manages an isolated `codex.exe app-server` for the default provider (blocks only if an unreachable external `--listen unix://` daemon is already holding `app-server-control.sock`) | **Windows Desktop**, headless servers, CI, local CLI setups |
| **`app-only`** | Fails fast instead of starting a managed default server | SSH remote Linux hosts where Codex Desktop's remote UI owns `app-server-control.sock`, or strict no-fallback environments |

*(Legacy `auto` configs/env vars remain accepted in `v0.x` and normalize to `managed`.)*

```powershell
# Default on Windows: no extra configuration needed; verify with doctor
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" doctor

# Optional: switch to strict App-only mode (requires running `codex app-server daemon start` first)
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" config set --default-provider-mode app-only

# Restore default (managed)
python -I -B "$HOME\.codex\tool-sources\harness-mux\scripts\run.py" config unset --default-provider-mode
```

### Stopping Managed Servers Safely

`hmux server stop --provider openai --request-id stop-1` stops **only** an `hmux`-owned managed server after verifying PID, process start time, exact socket path, and zero `inProgress` turns. It never touches Codex Desktop or an external `codex app-server daemon`.

---

## 3. Running Dual Same-Provider Servers & Communicating Across Them

You can safely run **Codex Desktop (`stdio://`)** and an **`hmux` managed `openai` server (`unix://`)** at the same time on Windows:

- **Safe concurrency boundary**: both instances share `~/.codex` on disk, so running **different `thread_id`s** on each side works cleanly. **Never** drive the **same active `thread_id`** from both Codex Desktop UI and `hmux send` at the same time.
- **Communication matrix on Windows**:

| Direction | Layer 1 (`hmux send` / `wait --thread`) | Layer 2 (`hmux mail` / `inbox` + `wait --inbox`) |
| --- | --- | --- |
| **Codex Desktop session -> `hmux` managed session** | **Works** (Desktop shell calls `hmux create/send/wait` against managed `unix://` server) | **Works** (symmetric shared `busDir`) |
| **`hmux` managed session / AGY / Claude -> Codex Desktop session** | Not available (Desktop's `stdio://` child has no external socket) | **Works** (offline `mail` or Desktop-armed `wait --inbox`) |
| **AGY / Claude / Pi / DSH <-> `hmux` managed session** | **Works** (`--external --as <NAME>`) | **Works** (symmetric shared `busDir`) |

### Recommended Windows Collaboration Pattern

Use **Codex Desktop** as your interactive foreground lead, **`hmux` managed server** (default `openai` or third-party providers) for background worker threads, and **Layer 2 (`agent-mailbox`)** for symmetric callbacks:

```powershell
$HMUX = "$HOME\.codex\tool-sources\harness-mux\scripts\run.py"

# 1. Dispatch a background worker thread from Desktop (or AGY/Claude with --external --as Antigravity)
$created = python -I -B $HMUX create --provider openai --title "Windows Audit" --cwd (Get-Location).Path --request-id win-create-1 | ConvertFrom-Json
$threadId = $created.threadId
python -I -B $HMUX send --thread $threadId --message "Run verification and report via inbox channel win-lead." --request-id win-send-1

# 2. Check live progress (do not rely on the Desktop sidebar for real-time streaming of managed threads)
python -I -B $HMUX list
python -I -B $HMUX read --thread $threadId

# 3. Foreground Desktop session arms a background doorbell listener (uses stat-polling automatically on Windows)
python -I -B $HMUX wait --inbox win-lead --inbox-kind milestone --inbox-kind blocked --inbox-kind mail --consumer desktop-lead --timeout 3600

# 4. Worker (or AGY/Claude) pushes a wakeup event or sends pull-only mail back to Desktop
python -I -B $HMUX inbox push --as worker-1 --channel win-lead --kind milestone --summary "Audit passed" --request-id ev-1
python -I -B $HMUX mail send --as worker-1 --scope myproj --to desktop-lead --new --subject "Audit Report" --body "All checks green." --notify-inbox win-lead --request-id m-1
```

---

## 4. Windows Troubleshooting

| Symptom / Error | Cause | Resolution |
| --- | --- | --- |
| `Error: socket directory is not private to the current user` | `%TEMP%\cpr-*` inherited `SYSTEM` / `Administrators` ACEs | Fixed automatically in `v0.6.1+` via atomic Win32 protected DACL (`SetNamedSecurityInfoW`). If an external policy blocks `%TEMP%`, set `HMUX_RUNTIME_DIR` to a private folder outside `%TEMP%`. |
| `daemon connection requires non-elevated current-user tokens` | Terminal or IDE is running as **Administrator** | Close the elevated terminal and run `hmux` from a standard non-elevated user shell (`hmux doctor` reports `"elevated": true` when detected). |
| Dispatched thread succeeded in AGY/Claude, not visible in Codex Desktop sidebar | Thread belongs to a third-party provider, or runs on an independent managed/daemon server, or has no user turn yet | Normal behavior. Verify with `hmux --external list` and `hmux --external read --thread <ID>`; refresh/restart Desktop to view persisted `openai` history. |
| `Codex binary unavailable` or npm `codex.cmd` error | Only Microsoft Store Codex Desktop installed, or custom npm shim location | `hmux` automatically checks `app-server-daemon`, `%LOCALAPPDATA%\OpenAI\Codex`, Store MSIX registry (`OpenAI.Codex_*`), and resolves npm `codex.cmd` to native `codex.exe`. Override manually with `--binary` or `HMUX_CODEX_BINARY`. |
| `WinError 1314` when creating links | Standard Windows user without Developer Mode symlink privilege | `scripts/install.py` and `hmux harness setup` automatically fall back to NTFS directory junctions (no Admin required). |

---

## 5. Combining Windows with WSL or Remote Linux Nodes

If your main development happens on a remote Linux workstation or server where Codex Desktop connects via SSH, that remote Linux host *does* run a shared `app-server-control.sock`. Register it with `hmux node add` (see [multi-node.md](multi-node.md)) so Windows agents can drive remote Linux threads directly over UTF-8 SSH JSON-RPC (`hmux --node <name> ...`) with zero daemon setup on Windows.
