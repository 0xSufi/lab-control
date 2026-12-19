<p align="center"><img src="docs/mark.svg" width="84" alt=""></p>
<h1 align="center">LAB//CONTROL</h1>
<p align="center">
  A network-operations console for a homelab that serves LLMs.<br>
  See every machine, drag a model onto a node to serve it, and route requests across the lab.
</p>
<p align="center"><sub>Python standard library · plain HTML/CSS/JS · no build step · nothing installed on the nodes</sub></p>

![The console: model armory on the left, one bay per node with live CPU, memory, GPU and disk telemetry, topology, load balancer, operations, alerts and event log on the right](docs/screenshots/overview.png)

```sh
./run.sh            # → http://localhost:7700
```

Requirements: Python 3.9+ on the machine that runs the console, and `ssh` access to the other nodes. The
console pipes a small telemetry agent to each node over SSH; nothing is installed there except files under
`~/.labctl` (engine units, specs, logs) and, when you ask for them, runtime builds and transferred weights
in the directories named in `lab.json`.

## What it does

- **Shows the hardware.** CPU per thread, memory, GPUs (VRAM, load, temperature, power), disks and network
  for every node, once a second, with alerts for what needs attention.
- **Serves models by drag and drop.** Four runtimes: llama.cpp, ds4 (the `0xSufi/ds4` fork), Strata and Jev.
  Weights and runtimes are copied or built on the target node when it lacks them.
- **Balances requests.** One OpenAI-compatible endpoint in front of every engine, with failover.
- **Goes deep where it matters.** Decks for compute (fleet load, power, every running task), storage
  (drive health, volumes, live I/O) and network (what each link can do and what it actually delivers).
- **Works from an agent too.** An MCP server gives Claude Code and other agents the same controls.

## Serve a model

Drag a card from the armory onto a node. The deploy order shows whether the model fits, what has to be
copied first, and the exact command that will run:

![Deploy order: payload and target node, a note that weights will be transferred, accelerator choice, memory fit, runtime options and the launch command](docs/screenshots/deploy-order.png)

| Gesture | Result |
| --- | --- |
| Drag a model card onto a node | Deploy order: pick GPUs, runtime options, port → the engine starts as a `systemd --user` unit. Weights are transferred first if the node does not hold them. |
| Drag a model card onto a GPU tile | Same, pinned to that GPU. |
| Drag an engine card onto another node | Migration: starts on the target, verifies it is healthy, then removes the source. If the target fails, it is rolled back and the source is left running. |
| Drag an engine card onto a GPU of its own node | Re-pin to that GPU. |
| Click an engine | Live console log, a streaming chat test with tokens/s, start / stop / restart / reconfigure / decommission, boot-start toggle. |
| Click `≡` on a node | Inventory, volumes, GPU power cap, top processes, Docker containers (start / stop / restart / logs), runtime builds, reboot / power-off / Wake-on-LAN. |
| `COMPUTE` · `STORAGE` · `NETWORK` | The three decks described below. |
| `>_` or `` ` `` | Run a shell command on one node or all of them. |
| `CONFIG` | Edit `lab.json` in place; collectors restart on save. |

<table>
<tr>
<td width="50%"><img src="docs/screenshots/engine.png" alt="Engine panel: state, endpoint, resources, stop / restart / reconfigure / decommission, and the live console log"></td>
<td width="50%"><img src="docs/screenshots/node.png" alt="Node panel: platform, processor, memory, load, network, disk I/O and every volume with its usage"></td>
</tr>
<tr>
<td align="center"><sub>An engine: live log, test link, spec</sub></td>
<td align="center"><sub>A node: overview, GPUs, network, storage, processes, containers, runtimes, power</sub></td>
</tr>
</table>

Engines that were started outside the console (for example a system `llama-server.service`) show up as
**EXTERNAL**: you can inspect, restart or stop them, but they are not adopted.

## Compute

![Compute deck: threads busy, CPU package power, load average and GPU power for the whole lab over one hour, one colour per node, with a table of current values](docs/screenshots/compute-fleet.png)

`COMPUTE` in the header (`CPU` on a narrow screen), or any of the fleet tiles, opens the compute deck.

- **Fleet load & power** — threads busy across the lab, summed load average, CPU package power, GPU
  power and the total, with a daily energy figure at the current draw. Four plots, one colour per
  node throughout: threads busy and CPU power and GPU power as stacked areas, load average as
  lines. Three windows: live (one sample a second, five minutes), one hour and twelve hours (one-minute
  averages kept by the console in `state/trend.json`). Hover any plot for the value of every node at
  that moment. A table underneath gives each node's current figures, clock speed and governor.
- **Running tasks** — every process in the lab above 3% of one thread or 400 MB, with its node,
  owner, where it runs (container, systemd unit, engine or login session), threads in use with a
  three-minute history, memory and GPU memory. Filter by node, sort by CPU or memory, or group by
  workload to see one program's footprint across machines. A bar per node shows where its CPU goes.

CPU power is read from the RAPL energy counters. They are root-only, so the agent keeps one
`sudo -n` reader open per node for as long as it runs; it ends when the agent does. A node without
the counters (the DGX Spark) shows "no sensor" and is left out of the CPU power total.

![Running tasks: where each node's CPU goes, then every task in the lab with its owner, where it runs, threads in use, memory and GPU memory](docs/screenshots/compute-tasks.png)

## Storage

![Storage deck, drives: every physical drive with interface, SMART health, temperature, wear, measured sequential and random read speed, and plain-language notes](docs/screenshots/storage-drives.png)

`STORAGE` in the header (`DISK` on a narrow screen) opens the storage deck; each node's drawer has a STORAGE tab with the same data.

- **Drives** — every physical drive: model, firmware, capacity, interface and negotiated link
  (PCIe generation and lanes, or SATA speed against what the drive supports), SMART health,
  temperature, flash wear, power-on time, data written. Plain-language notes call out pending or
  reallocated sectors, cable CRC errors, a link running below the drive's capability, and a drive
  reading far slower than the same model elsewhere in the lab.
- **Volumes** — each mounted filesystem with its backing drive, usage, space reserved for root,
  inode usage, live read/write rate and how long an 80 GB model would take to load from it.
- **Live I/O** — read/write throughput per node over five minutes, per-device busy %, IOPS, wait
  time and queue depth, the kernel's I/O stall figure (PSI), and the busiest tasks.

SMART is read with `sudo -n smartctl` once every 30 minutes, in a mode that does not spin up a
sleeping disk. **Measure** on a drive runs a read-only test as root — 3 s of sequential 1 MiB
reads, then 2 s of random 4 KiB reads, direct from the device — and stores the result in
`state/disktest.json`. Nothing is written to the drive. One test runs per node at a time.

Alerts are raised for a failing SMART status, pending/uncorrectable/reallocated sectors, media
errors, flash wear of 90% or more, low spare, a hot drive, a degraded md array and sustained I/O stall.

![Storage deck, live I/O: read and write throughput per node over five minutes, then per-device busy %, IOPS, wait time and queue depth with the busiest tasks](docs/screenshots/storage-io.png)

## Network

![Network deck, interfaces: every adapter with negotiated speed against what the NIC and the far end support, addresses, traffic, errors and Wake-on-LAN state](docs/screenshots/network-interfaces.png)

`NETWORK → INTERFACES` lists every adapter on every node: model and driver,
negotiated speed against what the NIC supports and what the far end (the switch
port) advertises, MTU, addresses, live traffic, error and drop counters, and
whether Wake-on-LAN is armed. Each wired link gets a verdict: *at NIC limit*,
*headroom* (the NIC is faster than its switch port) or *degraded* (below
gigabit, with the likely cause).

`NETWORK → LINK MATRIX` shows round-trip time between every pair of nodes and to
the gateway (each node pings the others every 15 s) and measured TCP throughput.
Throughput is measured on demand, because a test saturates the path for 3 s:
click a cell to test one pair, or `MEASURE ALL PATHS`. The test is memory to
memory using Python on both ends (`nettest_port`, default 7719) and reports TCP
retransmits, which separates a slow port from a noisy cable.

![Network deck, link matrix: measured TCP throughput and round-trip time between every pair of nodes, and how long an 80 GB model takes to move](docs/screenshots/network-matrix.png)

## Load balancer

![Load balancer: endpoint, strategy, exposure, one pool per model name with each engine's state and load, recent requests, and a snippet for connecting a client](docs/screenshots/balancer.png)

One OpenAI-compatible endpoint in front of every engine in the lab:

```
http://<workstation LAN address>:7710/v1
```

Every engine that is online joins automatically, including ones started outside
the console. Engines that serve the same model name form a pool; deploy a model
on two nodes under the same name and requests are spread across both. `GET
/v1/models` lists what is live. The response headers `X-Labctl-Node` and
`X-Labctl-Engine` say which engine answered.

* **Strategy** — least busy (in-flight requests per slot, then latency), round
  robin, or fastest (measured tokens/s).
* **Failover** — if an engine refuses the connection or answers 5xx before any
  byte has reached the client, the request is retried on the next engine. Two
  failures in a row eject an engine for 15 s, doubling up to 2 min.
* **Drain** — take one engine out of rotation without stopping it.
* **Exposure** — `lan` listens on loopback and the workstation's LAN address;
  `local` on loopback only. The port serves inference routes and nothing else:
  the control API is not reachable through it. Set an API key if the LAN is not
  trusted. Engines bound to `127.0.0.1` are never exposed through it.

Settings live under `gateway` in `lab.json`: `enabled`, `bind`, `port`,
`strategy`, `key`, `disabled`, `timeout`.

## MCP — control the lab from an agent

`labctl_mcp.py` exposes the console to any MCP client (Claude Code, Claude Desktop, your own agents) as tools.
It speaks MCP over stdio, uses only the Python standard library, and opens no port: it calls the console's
HTTP API on this machine, so the console has to be running.

Register it with Claude Code:

```sh
# this project only: .mcp.json is in the repo (edit the path in it); approve it the next time you start `claude` here
# everywhere on this machine:
claude mcp add --scope user labctl -- python3 "$PWD/labctl_mcp.py" --access operate
```

From another machine, run it over SSH — stdio travels through the connection:

```json
{ "mcpServers": { "labctl": { "command": "ssh", "args": ["you@workstation", "python3", "/path/to/lab-control/labctl_mcp.py"] } } }
```

Access levels (`--access` or `LABCTL_MCP_ACCESS`). Tools above the level are not offered to the agent at all.

| Level | Adds |
| --- | --- |
| `read` | `lab_overview`, `node_details`, `list_models`, `list_engines`, `runtime_options`, `balancer_status`, `recent_events`, `metric_history`, `task_status`, `get_logs` |
| `operate` (default) | `preview_deploy`, `deploy_model`, `engine_action`, `reconfigure_engine`, `migrate_engine`, `install_runtime`, `test_engine`, `configure_balancer`, `run_link_test`, `run_drive_test`, `cancel_task`, `rescan` |
| `admin` | `container_action`, `service_action`, `set_gpu_power_limit`, `run_command`, `power_action`, and the balancer's exposure, port and key |

- Engine tools only act on engines the console deployed. Model servers started some other way are reported as
  `managed: false`; touching those takes `service_action` at `admin`.
- `deploy_model` runs the console's own preflight first and refuses when it reports a blocker (port taken,
  runtime missing with nothing to copy from, weights on no online node).
- Long jobs return a `task_id`; `task_status` follows them. The agent also sees progress while it waits.
- `power_action` needs the node id repeated in `confirm` for reboot and poweroff.
- Everything an agent changes appears in the console's operations log tagged `· via MCP`.
- `python3 labctl_mcp.py --access admin --list-tools` prints what a level exposes.

## Runtimes

* **ds4** — cloned from `ds4_repo`@`ds4_branch` (`https://github.com/0xSufi/ds4`,
  `main`) and built with `make <ds4_make>` (`cuda-generic`, or `cuda-spark` on
  the DGX Spark). A checkout whose `origin` is the fork is preferred over any
  upstream build. Deploying a ds4 model to a node without the fork installs it
  first.
* **llama.cpp** — built per node with CMake from the first existing `llama_src`
  checkout (or a clone of `llama_repo`). Binaries built on one machine are not
  assumed to run on another.
* **Strata** — detected from `strata_roots`. Its run configs
  (`<root>/install/*.json`) appear as models. Strata profiles hold absolute
  paths, so they are served only on the node that owns them.
* **Jev** (System One classifier) — a Python server (`python -m jev.server`) with its own
  virtualenv, found in the checkouts listed under `jev_dirs`. Each `checkpoints/*/` directory
  with a `jev_head.json` appears in the armory as a model. It has no public repository, so
  deploying to a node without it copies the package, the 1.7 GB backbone and the checkpoints
  from a node that has them, then builds the environment with `uv` — pinned to the exact
  package versions of a working node of the same architecture, because the package's own
  `[gpu]` extra does not resolve. The first request on a node compiles GPU kernels (tens of
  seconds); the deploy sends one so callers do not pay for it. Jev speaks
  `POST /v1/systemone`, which the balancer routes like any other model (`jev-latest`,
  `jev-preview`) and for which it supplies a bearer token when the caller sends none. A Jev
  server started outside the console (its own systemd unit) shows in its node's bay as
  EXTERNAL; one bound to 127.0.0.1 is not reachable by the balancer.
* A node with no CUDA toolkit receives a build **transplanted** from a node of
  the same architecture and GPU model, together with the CUDA runtime
  libraries it links. CPU feature flags are compared first.

## Configuration (`lab.json`)

Top level: `bind`, `port`, `token` (optional; required in the
`X-Labctl-Token` header when set), `ds4_repo`, `ds4_branch`, `llama_repo`.
`defaults` apply to every node; a key on a node replaces the default.

| Key | Meaning |
| --- | --- |
| `ssh` | `user@host`; `null` for the machine running the console. |
| `addr` | LAN address the node is expected at. The console follows the node if it moves (below). |
| `scan_dirs`, `scan_depth` | Where to look for `.gguf` files. |
| `model_dir` | Where transferred weights land. |
| `runtime_dir` | Where the console builds runtimes. |
| `llama_bins`, `llama_src`, `ds4_dirs`, `strata_roots` | Existing installs to detect. |
| `ds4_make` | Make target for the ds4 fork. |

### When a node changes address

A new DHCP lease, a different network adapter or a stale `/etc/hosts` entry can move a node away from what
`lab.json` says. The console follows it:

- Every inventory (each 90 s) reports the node's addresses. If the configured one is gone, the node's current
  LAN address is used everywhere — endpoints, the balancer, peer pings, link tests — and the operations log
  records `ADDRESS CHANGED`.
- If SSH can no longer reach the node, the console looks for it: the configured name, the last address that
  worked, `<hostname>.local` over mDNS, and the node's MAC addresses in the LAN neighbour table after pinging
  the console's subnet (at most once a minute, /22 or smaller). A candidate is adopted only if SSH verifies the
  host key stored for the configured name (`HostKeyAlias`) and the machine reports the same hostname.
- What it learned is kept in `state/addrs.json`, so a restart starts from the last known place. `lab.json`
  is never rewritten; a bay whose address differs from it shows the address in amber with `⇄`.

## Access

The console binds `127.0.0.1` by default. It can run arbitrary commands on every
node, so every mutating request must carry an `X-Labctl` header (which a
cross-site page cannot send) and a `Host` it recognises. To reach it from
another device, prefer an SSH tunnel (`ssh -L 7700:localhost:7700 workstation`);
if you bind a LAN address instead, set `token`.
The load balancer is a separate listener with its own exposure setting (see above).

## Run as a service

`~/.config/systemd/user/lab-control.service`:

```ini
[Unit]
Description=LAB//CONTROL homelab operations console
After=network-online.target

[Service]
WorkingDirectory=/path/to/lab-control
ExecStart=/usr/bin/python3 /path/to/lab-control/labctl.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```sh
systemctl --user enable --now lab-control.service
journalctl --user -u lab-control -f
```

## Layout

| File | Role |
| --- | --- |
| `labctl.py` | Backend: SSH collectors, SSE stream, deploy / migrate / transfer / build tasks, HTTP API. |
| `agent.py` | Telemetry agent. Piped to each node over SSH (`python3 -u -`), never installed. |
| `gateway.py` | The load balancer: request routing, failover, per-engine statistics. |
| `labctl_mcp.py` | MCP server: the same controls as tools for Claude Code and other agents. |
| `lab.json` | Nodes, SSH targets, model and runtime directories. |
| `docs/` | README screenshots and `shots.mjs`, the script that regenerates them. |
| `web/` | The console (plain HTML/CSS/JS, fonts vendored, works offline). `net.js` holds the network views, `compute.js` and `storage.js` those decks, `charts.js` the plots. |
| `state/` | Event log, recorded MAC addresses for Wake-on-LAN, link-test results, server log. |

On each node:

| Path | Content |
| --- | --- |
| `~/.labctl/deployments/<id>.json` / `.sh` | Engine spec and launcher. The node is the source of truth. |
| `~/.config/systemd/user/labctl-<id>.service` | The engine unit. |
| `~/.labctl/logs/<id>.log` | Engine output. |
| `<runtime_dir>/ds4`, `<runtime_dir>/llama.cpp` | Runtimes built by the console. |
| `<model_dir>` | Weights transferred by the console. |

## Screenshots

The images above come from a running console. To refresh them (Node 22+ and Google Chrome):

```sh
node docs/shots.mjs                       # all views
node docs/shots.mjs compute-fleet balancer
```

They show whatever the lab is doing at that moment, including host names, LAN addresses and process names.

Fonts: Chakra Petch, Share Tech Mono and Major Mono Display, vendored under `web/fonts` (SIL Open Font License).
