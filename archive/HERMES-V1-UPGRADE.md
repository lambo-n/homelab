# Hermes Agent v2026.9.24 → v1.0.8

> 📦 **Archived 2026-12-20.** How the Hermes setup was ported to v1.0.8, and
> what the rehearsal showed. Current state:
> [`../GPU-VM.md`](../GPU-VM.md#consumers).

## 2026-12-20 — the port

**Why it wasn't a version bump.** v1.0 moved every session out of the CLI
into one gateway process per machine. The goal-supervisor plugin was built on
the CLI object (`cli._pending_input`, interrupting the CLI's agent), which a
plugin in the gateway never sees, and it kept one session's state in module
globals, which one process serving every session would have mixed.

**Plugin 2.0.0.** State is kept per gateway session. A steer is handed back
through a wrapper on `GoalManager.evaluate_after_turn` instead of the CLI's
input queue, and costs no judge call or goal turn. Interrupts became
`agent.steer` messages, which arrive after the current tool batch and never
stop a running tool, so the special case for REA calls in flight went away.

**Patches.** Seven of eight carried over. `iteration-summary-cache-prefix` was
dropped: upstream fixed it. The judge patch moved from the CLI and TUI to the
gateway's goal loops.

**Installer.** `--branch <tag>` no longer works on an existing checkout: the
v1 installer fetches `refs/heads/<branch>` only. The pin is now `--branch main
--commit <sha>`. The Python environment moved out of the checkout to
`~/.hermes/installs/<key>/environments/`.

**Defaults pinned back** because the new ones hurt a single-slot local model
or changed the workflow: background compaction off, `clarify` timeout an hour
(new default 90 s), language servers on (new default off), and four
auto-installed catalog plugins left out.

**Rehearsed on a copy** of the PC's checkout, profiles and chat databases,
against a mock model:

| Check | Result |
|---|---|
| Installer stages `repository` to `config` over the v2026.9.24 checkout | at v1.0.8, old patches in a stash |
| `install.sh --config-only` | 7 patches applied, 7 profiles written, a second run changed nothing |
| `hermes -z` on 6 profiles, and with `--provider llama -m` | right preset, thinking flag, effort and sampling in each request |
| `hermes sessions adopt` | 64 of 67 default chats, 10 of 10 heretic; 3 named a model route that is gone |
| Resuming an old heretic chat | its 170 messages sent |
| REA and the Ghidra bridge | connected, 274 and 8 tools |
| `/supervisor status`, `/goal status` in the CLI | answered |
| Plugin test (two sessions, real gateway) | passed |
| ~250 upstream test files with the patches on | no failure caused by them but the failed-turn trade-off in that patch's header; a goal-continuation test also fails, because its mock takes "Judge feedback" in our prompt for a judge request |

Not rehearsed: the installer's `products` stage, which writes
`~/.local/bin/hermes` and shell startup files, and MK and Roblox Studio's MCP
servers, left off so the copy wouldn't touch a live client.

## 2026-12-20 — cutover on the PC

The old `hermes-gateway` user service was stopped and uninstalled with the
old release, `~/.hermes` (2.1 GB) and the launcher were copied aside, and
`install.sh` ran in full. The `products` stage replaced `~/.local/bin/hermes`
with a two-line launcher and added `~/.local/bin` to `PATH` in `~/.zprofile`.

The installer's default-plugin pass ran against the old `config.yaml`, before
`install.sh` replaced it, so `google`, `hermes-mobile-app-connector`, `qqbot`
and `weixin` were installed in all seven profiles, `google` enabled. They were
removed with `hermes plugins remove`; the marker keeps them out on later runs.

| Check | Result |
|---|---|
| `hermes doctor` | v60, auxiliary routing to `custom@192.168.50.107`; only optional keys missing |
| `hermes sessions adopt` per profile | default 67, heretic 10, humanizer 3, supervisor 58; the rest had none |
| `hermes -p <profile> -z "Reply with just OK"` on the real presets | `OK` from all seven: humanizer, chat, qwen4-35b-agent (default, roblox, supervisor), qwen3.8-27b-agent (no reasoning), uncensored-4-agent (reasoning) |
| `hermes mcp test` | rea 274 tools, mk 16, ghidra-mcp 8, roblox-studio 47 (16 selected); Studio and Ghidra were not open, so no tool was called |

## 2026-12-20 — cutover on the dev VM

Same steps as the PC, with nothing running and no gateway service to stop.
`~/.hermes` (1.3 GB) and the three launchers were copied to
`~/hermes-pre-v1-2026-12-20/` first. The dev VM has no REA, MK, Ghidra bridge
or Roblox Studio wrapper, so it got six profiles (no `roblox`) and no MCP
servers. The default-plugin pass installed the same four plugins in all six
profiles; `hermes -p <profile> plugins remove` took them out again.

| Check | Result |
|---|---|
| `install.sh`, then `install.sh --config-only` | 7 patches applied, then all 7 "already applied"; config v60, auxiliary routing to `custom@192.168.50.107` |
| `hermes doctor` | no ✗; only optional keys and dependencies missing |
| `hermes sessions adopt` per profile | default 22; the rest had none |
| Plugin test, mock model | passed (Hermes' environment has no pytest: it ran with pytest from a `uv pip install --target` directory on `PYTHONPATH`) |
| `hermes -z` per profile | not run: `uncensored-4-agent` was mid-generation for another client, and a request from here would have overwritten its cached prompt on the single slot |

**No phone app here.** The PC's route is Tailscale SSH straight into it; the
dev VM runs no `tailscaled` and is reached by ProxyJump through
`tailscale-gateway`, where Tailscale SSH is off. Hermes' documentation for the
app and for SSH clients names no jump host or ProxyJump option, so the dev VM
was left without one. The Webapp and a gateway login service were set up as
on the PC, then removed (`hermes gateway uninstall --decline`, linger off,
`webapp` deleted from `config.yaml`): they serve only remote clients, and the
CLI starts the gateway itself.

Two things seen on the way:

- `hermes webapp` starts a gateway outside systemd, so a login service
  installed after it exits "already serves profile 'default'" and restarts in
  a loop until that gateway is stopped. Install the service first.
- `install.sh` drops `gateway.multiplex_profiles: true`, which `gateway
  install` writes; harmless, since the gateway writes it back each time it
  starts (`hermes_cli/gateway_multiplex_mode.py`, `persist_resolved_default`).

## 2026-12-20 — the phone app

Hermes Mobile offers a gateway address (an HTTPS URL, e.g. through
`tailscale serve`, with Nous Portal OAuth, a session token or a password) or
SSH. SSH was chosen: Tailscale SSH was already on for the PC, so it needs no
new account, no sign-in provider and no listener beyond loopback. Push
notifications, which need Nous's relay, were given up for that.

The app asks for a gateway session token after the SSH settings. A token file
was provisioned first; it failed to be written, and the gateway refused to
start its Webapp with `HERMES_DASHBOARD_SESSION_TOKEN` naming a missing file.
The app's own note settled it: an empty token is for a gateway without
sign-in, which a loopback-only Webapp is. The variable was removed, the
Webapp turned on at `127.0.0.1:9120`, and the gateway installed as a login
service, since the app's SSH mode expects one already running.

`install.sh` replaced `config.yaml` whole, which would have turned the
Webapp off again on the next run, so it now keeps `webapp` and
`gateway.service_install_choice` beside `command_allowlist`. A
`--config-only` run and a gateway restart kept both; the phone connected
with an empty token.
