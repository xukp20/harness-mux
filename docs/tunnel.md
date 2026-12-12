# On-Demand Reverse SSH Tunnel Guide (`hmux tunnel`)

**English** | [简体中文](zh-CN/tunnel.md)

> Operator / setup guide — agents read only when setting up or troubleshooting on-demand reverse SSH tunnels.

`hmux tunnel` manages **on-demand, loopback-only OpenSSH `-R` reverse tunnels** so NAT-bound Windows, macOS, or Linux workstations can be reached through a bridge host without deploying any persistent public relay daemon or OS auto-start service.

## Design & Safety Model

1. **Zero persistent relay daemon**: every tunnel is a plain OpenSSH client (`ssh -NT -R 127.0.0.1:<remote_port>:127.0.0.1:<local_port> <bridge>`) that you start when needed (`tunnel up`) and stop when done (`tunnel down`).
2. **Safe-by-default with concrete fix guidance + explicit override**:
   - **User `~/.ssh/config` respected by default**: `hmux` reads your normal SSH config so custom `ProxyJump`, `IdentityFile`, and corporate aliases keep working. If inherited forwards are detected, `hmux` warns; pass `--isolated-ssh-config` if you want a minimal isolated `-F` config (never uses `ClearAllForwardings=yes`, which would clear CLI `-R`).
   - **Pre-flight & post-bind loopback verification**: before starting `-R`, `hmux` probes bridge `sshd -T` for `GatewayPorts` / `AllowTcpForwarding`. Confirmed `GatewayPorts yes` is blocked by default with exact remediation steps; non-root bridges where `sshd -T` is unavailable warn and proceed to post-bind IPv4/IPv6 listener verification (`ss → netstat → /proc/net/tcp + /proc/net/tcp6` on Linux, merged `lsof + netstat -anv -p tcp` on macOS, PowerShell `Get-NetTCPConnection → netstat -ano` on Windows). Pass `--allow-non-loopback` or `--skip-bridge-checks` to explicitly override for custom topologies.
   - **Positive SSH option allowlist**: `--ssh-option` accepts safe transport keys (`ServerAliveInterval`, `ConnectTimeout`, `IdentityFile`, etc.) by default; pass `--unsafe-ssh-options` to explicitly pass custom directives.
3. **Two separate SSH key directions**:
   - **Direction 1 (`local -> bridge`)**: normal SSH key authorized on the bridge (port forwarding allowed; optionally scoped with `permitlisten="127.0.0.1:<PORT>"`).
   - **Direction 2 (`bridge/peer -> local`)**: bridge/peer key authorized on the local host with `restrict,pty,from="127.0.0.1,::1,::ffff:127.0.0.1"`.
4. **Independent ephemeral bridge registry**: `--register-as <name>` writes only to `<stateDir>/tunnels/registered-nodes.json` on the bridge (never mutating `config.json` or overwriting manually configured nodes), requires explicit opt-in on the bridge (`hmux config set --allow-tunnel-registration true`), and stores only a SHA-256 hash of the registration token.

## Quick Start

### 1. Preview & Run Adaptive Setup

```bash
# Always preview first (read-only; computes deterministic planHash)
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --dry-run --format text

# Interactive confirmation (TTY [y/N])
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345

# Non-interactive / Agent-assisted execution (requires exact reviewed planHash)
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 \
  --yes --accept-plan-hash <PLAN_HASH>

# Print SSH config snippet without modifying ~/.ssh/config
hmux tunnel setup <bridge> --name win-laptop --remote-port 22345 --print-ssh-config --dry-run
```

> **Windows Administrators note**: OpenSSH Server on Windows reads `C:\ProgramData\ssh\administrators_authorized_keys` for accounts in `BUILTIN\Administrators`. If run from a non-elevated terminal, `hmux tunnel setup` exits with code `4` (`incomplete`) and prints an elevated PowerShell snippet using locale-independent SID ACLs (`*S-1-5-18` and `*S-1-5-32-544`).

### 2. Enable Ephemeral Registration on the Bridge (Optional)

On the bridge host (v0.8.0+):

```bash
hmux config set --allow-tunnel-registration true
```

### 3. Start, Inspect, and Stop Tunnels

```bash
# Start reverse tunnel (optionally registering ephemeral node on bridge)
hmux tunnel up win-laptop --register-as win-laptop --remote-os windows

# Start with detached reconnect supervisor (exponential backoff)
hmux tunnel up win-laptop --reconnect

# Check status or list all locally tracked tunnels
hmux tunnel status win-laptop
hmux tunnel list --format text

# Stop tunnel and deregister ephemeral node on bridge
hmux tunnel down win-laptop
hmux tunnel down --all
```

If the bridge is unreachable during `tunnel down`, `hmux` stops the local tunnel immediately and writes a `deregister_pending` tombstone (exit code `1`) so you can clean up the stale bridge entry once reachable. Lost registration replies are also tracked per binding in `pending-register/<name>.json`; `hmux tunnel down <name>` and `hmux tunnel down --all` clean them up directly via recovery credentials even if the tunnel name was restarted on another bridge/port or the bridge later disabled new registrations.

Compare `desired` with the SSH process (`running`), supervisor (`supervisorRunning`) and `lastError`. Neither `tunnel status` nor `tunnel list` restarts a tunnel. The list exits `0`, so inspect each entry.

| Status | Interpretation |
| --- | --- |
| `failed` | A permanent error stopped SSH and set `desired=stopped`. Single status exits `3` even while the supervisor exits. Review `lastError` and `logTail`. Check authentication, bridge policy and loopback binding before manual recovery. Never relax safety checks automatically. |
| `running` / `reconnecting` | SSH is live, or only the supervisor is live and retrying. A past error alone cannot establish permanent failure. |
| `stale` / `stopped` | Both processes are absent. A stale tunnel is still expected to run. Stopped indicates a normal stop or no record. |
| `deregister_pending` / `cleanup_pending` | Registration removal or cleanup is outstanding. Single status exits `1`. Check remaining records once connectivity returns. |

### 4. Optional Persistent Auto-Start on Login (`hmux tunnel autostart`)

By default, `hmux tunnel` stays strictly on-demand (zero background OS services). If you want a workstation (macOS, Windows, or Linux) to automatically reconnect its loopback reverse tunnel at login and recover across sleep/wake or Wi-Fi changes without root/Administrator elevation, you can opt in via `hmux tunnel autostart`:

- **macOS**: user-level `launchd` LaunchAgent (`~/Library/LaunchAgents/io.harness-mux.tunnel.<name>.plist`)
- **Windows**: user-level `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` entry (`HarnessMuxTunnel-<name>`, zero Administrator rights required, `pythonw.exe` zero-popup)
- **Linux**: user-level `systemd --user` service (`~/.config/systemd/user/hmux-tunnel-<name>.service`)

> **Cross-`stateDir` safety**: `hmux tunnel autostart install` and `uninstall` verify ownership across `--state-dir` roots for the current user so two different state directories cannot silently overwrite or uninstall each other's OS autostart service.

```bash
# Always preview the generated plist / .reg / systemd unit and planHash with the exact same options first
hmux tunnel autostart install win-laptop --register-as win-laptop --remote-os windows \
  --dry-run --format text

# Install & start immediately using the matching planHash
hmux tunnel autostart install win-laptop --register-as win-laptop --remote-os windows \
  --yes --accept-plan-hash <PLAN_HASH>

# Inspect OS service state + live tunnel status
hmux tunnel autostart list --format text
hmux tunnel autostart status win-laptop

# Stop service, remove OS registration, tear down tunnel, and deregister bridge node cleanly
hmux tunnel autostart uninstall win-laptop
```

## Common Override & Troubleshooting Flags

| Flag | When to use |
| :--- | :--- |
| `--allow-non-loopback` | Explicitly proceed when bridge `sshd` allows non-loopback `GatewayPorts` |
| `--skip-bridge-checks` | Skip pre-flight `sshd -T` and post-bind port inspection on restricted bridges |
| `--isolated-ssh-config` | Launch `ssh` with a minimal generated `-F` config to ignore `~/.ssh/config` forwards |
| `--unsafe-ssh-options` | Pass SSH `-o` options outside the default safe allowlist |
| `--require-register` | Tear down the tunnel and fail if bridge `tunnel.register` RPC fails or bridge is pre-v0.8.0 |
| `--allow-remote-mutations` | Explicitly permit `tunnel setup` to update bridge `~/.ssh/hmux-tunnels.conf` and `~/.ssh/hmux_known_hosts` |
