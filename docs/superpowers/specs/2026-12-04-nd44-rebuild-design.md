# Rebuilding the ND 4.4 testbed from a new image: design

Date: 2026-12-04. Approved by Allen Robel in conversation.

## Why

ND 4.4 dev builds cannot be upgraded in place. Each one arrives as a new qcow2 and the testbed on 10.10.20.10 is rebuilt from scratch.
Allen expects 8 to 10 builds before release. The first build (`4.4.1.93`, 2026-12-03) took most of a day, with four hand-run or throwaway
steps. The goal is one command per build, about an hour and a half, mostly unattended.

## Goals

- `uv run config/nd/rebuild_nd44.py <build>` takes the testbed from "new qcow2 in `/iso1/nd/beta/<build>/`" to "zero drift from
  `topology_nd441.yaml`", and `--from <step>` resumes after a failure.
- `golden.py restore` moves numbered links back onto their pinned /30s even when ND handed those /30s to other links.

## Non-goals and anti-goals

- No multi-node clusters, no other ND trains, no change to the baseline files.
- It must never touch the retired `nd.4.2.1.10.node1`, ND 4.3.1, or any base image under `/iso1`.
- It must never wipe another session's fabrics silently: a fabric on the old instance that is not in the baseline (`PROBE_*`) stops the
  run unless `--discard-extra-fabrics` is given.
- The admin password is read from the environment (`ND_PASSWORD`, set by `env_prod/env.sh`) and never appears in arguments or logs.

## Approaches

1. **One Python orchestrator that calls the existing tools as subprocesses** (chosen). Each step is a function; the launch script,
   `nd_bootstrap.py`, `provision.py` and `golden.py` stay as they are and stay usable alone. Testable with a fake command runner.
2. A shell script chaining the same commands. Smaller, but the console first-boot needs a pty state machine and the waits need output
   matching; both are awkward and untestable in shell.
3. Folding everything into `provision.py`. Rejected: that tool configures a running ND and deliberately does not launch VMs.

## Design

Steps, in order; each prints a banner and its log file, and a failure prints the `--from` command to resume:

| Step | What it does |
| --- | --- |
| `preflight` | new image exists; `nd.4.2.1.10.node1` is shut off; old instance has no non-baseline fabric (or flag); free space on `/iso2` |
| `retire` | shut down, undefine and delete the disks of every `nd.4.4.*.node1` domain other than the new build |
| `launch` | `config/nd/nd-4-4-node1.sh <build>` (data profile: 32 vCPU / 128 GB / 3 TB sparse) |
| `firstboot` | answers the console prompts over `virsh console` (password, mgmt address, gateway, cluster leader) |
| `bootstrap` | `nd_bootstrap.py nd_bootstrap_4.4.vnode1.yaml --poll-status` in the nd-bootstrap checkout; a `Failed` poll is not fatal |
| `wait` | repeats `provision.py --phase fabrics` every 2 minutes while ND is still activating services, for up to 2 hours |
| `provision` | phases `msd switches vpc tor isn overlay deploy` |
| `restore` | `golden.py restore`, then `golden.py drift`; the run succeeds only when drift exits 0 |

Decisions:

- `nd-4-4-1-93-node1.sh` and `start-nd-4-4-1-93-node1` become `nd-4-4-node1.sh <build>` and `start-nd-4-4-node1 <build>`. The launch script
  also refuses while any other `nd.4.4.*` domain is running (same addresses).
- Deleting the previous build's disks before installing the new one is approved by Allen; the base image under `/iso1/nd/beta/` is the
  way back.
- Link re-addressing: when ND refuses a numbered link PUT with `IP/Subnet allocation failed`, the restore applier parks every not-yet-sent
  numbered link of that fabric on a spare /30 (top of the same /24, not used by any baseline link), then sends the pinned addresses.
  ND releases a link's old /30 on PUT (lab, 2026-12-03).
- nd-bootstrap gains a build-neutral `nd_bootstrap_4.4.vnode1.yaml` (cluster `ND-4-4-c1`); the `.93` file is removed.
- The container pings need root and stay manual; the tool prints them at the end.

## Left to the builder

Log file names, exact wording, timeouts other than those above.

## Known gap

Steps `retire` to `wait` cannot be proven end to end without a new image. They are tested with stub commands; `restore` is exercised
against the live `.93` instance. The first real build is the true test.
