# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository Purpose

This is **not** a deployable software project. It is a collection of scripts, configs, playbooks, and docs used to bring up a multi-site VXLAN lab built
from Cisco Nexus Dashboard (ND) + Cisco Nexus9000v VMs running on an Ubuntu 24.04 KVM/libvirt host. The lab topology, intended audience, and full install
procedure live in `README.md` and `docs/`. Treat changes here as lab infrastructure tweaks — most files are run on (or copied to) a specific Ubuntu lab
host, not a generic dev environment.

## Environment Setup

The project assumes you have sourced the environment before running anything. Two parallel environment trees exist:

- `env/` — primary/dev environment (safe to commit)
- `env_prod/` — production lab host environment. **NEVER commit `env_prod/`.** It contains real passwords and other secrets that must not be made public.
  Treat it as untracked-only: do not `git add env_prod/`, do not include it in a `git add -A` / `git add .`, and do not stage individual files inside it. If
  a future change needs to share *structure* from `env_prod/`, copy the relevant file into `env/` with secrets stripped and commit that instead.

Source one of them (they wire up `VIRTUAL_ENV`, Ansible vars, `LIBVIRT_DEFAULT_URI`, and `PYTHONPATH`):

```bash
source env/env.sh        # or: source env_prod/env.sh
```

Key variables these set (do not hardcode — read from env when possible):

- `ND_IP4`, `ND_USERNAME`, `ND_PASSWORD`, `ND_FABRIC_*` — Nexus Dashboard target + fabric names
- `ANSIBLE_COLLECTIONS_PATH` points at `$HOME/repos/ansible/collections` (the Cisco `cisco.nd` collection is expected to be checked out there)
- `LIBVIRT_DEFAULT_URI=qemu:///system` — switch to `qemu:///session` only if virt-manager was started as non-root

The `dynamic_inventory.py` files under `config/ansible/` and `config/ansible_local/` build their entire inventory from these env vars, falling back to
hardcoded defaults. Changing IPs/credentials should be done via the env scripts, not the inventory.

## Tooling

- Python 3.13 (see `.python-version`); deps managed with `uv` (`uv.lock` present, `pyproject.toml` is the source of truth).
- Line length is **169** everywhere — `black`, `flake8`, and `pylint` are all configured to it in `pyproject.toml` / `.flake8`. Don't reformat to PEP 8's 79/88 default.
- Unit tests (`pytest`) live in a `tests/` directory beside the code: `config/nd/provision/tests` (the bulk), `config/nd/tests`, `config/cat9kv/tests`,
  `config/8000v/tests` and `config/nexus9000v/tests`. Run them all with `uv run pytest config -q`, or one directory at a time. `config/containers/`,
  `monitor/` and the shell scripts have none, except `nd-4-4-node1.sh`, which `config/nd/tests` runs against stub `virsh`/`qemu-img`/`virt-install`,
  and `config/lab_shutdown.sh`, which `config/tests` runs against stub `ps`/`virsh`/`sshpass`/`uv` and a fake QEMU monitor.
  The tests run without a lab, so a green run says nothing about behaviour against a live ND or switch: also validate Python changes
  with `mypy`, `flake8`, and by exercising the script against the lab (or `--dry-run` where supported), and report the two separately.
- Use `pymarkdown scan <file>` to ensure Markdown files are formatted correctly and `pymarkdown fix <file>` to fix.

```bash
# Lint / type-check a module
mypy config/nexus9000v/startup_config.py
flake8 config/containers/
black --check config/
uv run pytest config -q
```

## High-Level Layout

The repo is organized by **lab subsystem**, not by language. Each subdir is largely self-contained:

<!-- pyml disable-num-lines 12 line-length -->
| Path | What it does |
|------|--------------|
| `config/nexus9000v/` | YAML per-switch configs (`S1_BG1.yaml`, `S1_SP1.yaml`, …) + `global_config.yaml`. `nexus9000v.py` reads those YAMLs and launches each switch as a raw `qemu-system-x86_64` process, attaching data interfaces to OVS bridges. `startup_config.py` renders the per-switch NX-OS day-0 startup-config and builds its boot ISO from the same YAML (the single source of truth). `con_*` / `ssh_*` are one-liner helpers that telnet/ssh to each switch's serial console or mgmt IP. |
| `config/nd/` | Shell scripts that run `virt-install` for each ND release/node combination (e.g. `nd-42-1-4-node1.sh`). One script == one ND VM. Versions in filenames are intentional; do not consolidate. The exception is ND 4.4, whose dev builds are reinstalled often: `nd-4-4-node1.sh <build>` takes the build as an argument and `rebuild_nd44.py <build>` drives a whole rebuild (see below). `config/nd/provision/` is a separate Python package (see below) that provisions fabrics/switches/ISN/overlay into a running ND over REST; it does not launch VMs. |
| `config/nd/provision/` | Declarative, idempotent ND provisioning tool (`provision.py`, `snapshot.py`, `nd_client.py`, `topology.py`) driven by `topology_nd441.yaml` / `topology_nd431.yaml`. `provision.py --phase {fabrics,msd,switches,vpc,tor,isn,overlay,deploy,all}` builds one testbed on one ND controller (`--replication-mode multicast|ingress` picks the mode the topology files declare); `snapshot.py dump`/`diff` proves two testbeds mirror each other. `golden.py drift`/`restore`/`adopt` compare, repair or bootstrap a live ND against the topology files; `golden.py convert` moves a testbed between multicast and ingress replication. See `config/nd/provision/README.md`. |
| `config/ansible/` and `config/ansible_local/` | Each now contains only a `dynamic_inventory.py` (env-var-driven inventory; `ansible/` covers SITE1–SITE4, `ansible_local/` covers SITE1/SITE2 + the edge router). The former `cisco.dcnm` fabric playbooks were removed — fabric/overlay config now happens through Nexus Dashboard from a separate `ansible-nd` repo. The inventories are retained for ad-hoc use and as the canonical source of per-switch IPs/interfaces. |
| `config/containers/` | A Python package (no `__init__.py`, run via `main.py`) implementing SOLID-style orchestration for creating libvirt-LXC "host" containers (e.g. `S1_H1`, `S2_H1`, `S3_H1`, `S4_H1`) used as endpoint hosts on the leaves/TORs. See `config/containers/README.md` for the module breakdown and usage. Entry point: `sudo python3 main.py --config <yaml> <CONTAINER_NAME>`. |
| `config/8000v/` | Launches Cisco Catalyst 8000V (IOS-XE) router VMs, mirroring the `config/nexus9000v/` pattern (raw QEMU, day-0 ISO via `startup_config.py`). `WAN1.yaml`/`WAN2.yaml` are the ND 4.4.1 / ND 4.3.1 cross-site ISN routers. See `config/8000v/README.md`. |
| `config/cat9kv/` | Catalyst 9000v (IOS-XE) launcher mirroring `config/8000v/`. `C1_LE1.yaml`/`C3_LE1.yaml` are the `CAMPUS1` leaves. See its README. |
| `config/bridges/` | Shell + netplan YAML that provisions the Linux bridges (`BR_ND_DATA_12`, `BR_S1_T1_H1_1`, etc.) connecting all the VMs. `bridges_config_ovs.sh` (re)creates them; the `*-bridges.yaml` are netplan variants. MTU 9216 is intentional (VXLAN overhead). |
| `monitor/` | Ad hoc operator scripts (`show_bridges`, `show_nd_interfaces`, …) for inspecting the lab from the host. |
| `cockpit/` | Two optional Cockpit extensions (bridge monitor, n9kv monitor) installed onto the lab host. Each has its own README. |
| `docs/` | The authoritative step-by-step bringup guide; `README.md` is essentially an index into `docs/`. |

## Architectural Notes That Aren't Obvious From Browsing

- **Switch identity is encoded in YAML `sid` + `base_mac`.** `nexus9000v.py` derives per-interface MAC addresses deterministically from `sid` (1–255) and the
  `52:54:00` OUI; bridges named in `mgmt_bridge` / `isl_bridges` must already exist on the host (see `config/bridges/`). The constraint
  `len(neighbors) == len(isl_bridges)` is enforced — these are paired lists, not independent. `config/cat9kv/` only: an optional `isl_ports` gives the
  front-panel port number for each `isl_bridges` entry (default `1..N`), letting a link land on a non-contiguous port instead of the first N.
- **The startup-config flow is Python, sourced from the per-switch YAML.** The former Ansible flow (`startup_config_iso.yaml` + `nxos_startup_config.j2`)
  and the `cisco.dcnm` fabric playbooks have been fully removed — fabric config now lives in the separate `ansible-nd` repo. `config/nexus9000v/startup_config.py`
  reads `global_config.yaml` (`nxos_boot_image`) + a per-switch `S*.yaml` (`mgmt_ip`, `mgmt_gw`, `isl_bridges`), renders
  `config/nexus9000v/nxos_startup_config.j2`, and wraps the output in a per-switch ISO via `genisoimage`. The n9kv VM mounts that ISO as a cdrom on first
  boot and NX-OS POAP/auto-config consumes it. Data-plane
  interfaces are derived as `Ethernet1/1..N` for `N = len(isl_bridges)`; the admin password comes from `$NXOS_PASSWORD`. So changing bootstrap behavior
  means editing the per-switch YAML or that Jinja template, not the launch script.
- **`config/ansible/` vs `config/ansible_local/`** are not "remote vs local" — both are localhost env-var-driven inventories that target different fabrics
  (`ansible/` covers SITE1–SITE4; `ansible_local/` covers SITE1/SITE2 + the edge router). Don't merge them.
- **Two testbeds share one host, on separate device-management (ND data) segments.** SITE1/SITE2/WAN1/S1_H1/S2_H1 belong to ND 4.4.1
  (10.10.20.10, data on `BR_ND_DATA_12`; it replaced ND 4.2.1 there on 2026-12-03, hence `nd441` in file names);
  SITE3/SITE4/WAN2/S3_H1/S4_H1 are their exact mirror under ND 4.3.1
  (10.10.20.20, data on `BR_ND_DATA_14`), with identical fabric names, ASNs and pools. Only hostnames, sids and the
  third octet of the mgmt IPs (12 -> 14) differ. `9914-bridges.yaml` is the
  SITE3/SITE4 bridge set including their management bridge `BR_ND_DATA_14`. Each controller also has a `CAMPUS1` campus fabric with
  a Catalyst 9000v leaf and spine (`C1_LE1`/`C1_SP1`, `C3_LE1`/`C3_SP1`, `.181`/`.182`) joined by one link on the leaf's `Gi1/0/8`,
  and a `LAN1` Classic LAN fabric with an aggregation vPC pair (`S1_AG1`/`S1_AG2`, `S3_AG1`/`S3_AG2`, `.191`/`.192`, launched by
  `config/nexus9000v/lan_s1.sh`/`lan_s3.sh`). `LAN1`'s free ports must stay as ND imported them (`pristine_ports`): `drift` reports a
  written one and only `golden.py restore --reimport LAN1` (switches reload) clears it.
- **ND has multiple coexisting versions** (`nd_321e.sh`, `nd_411g.sh`, `nd-42-1-*-node*.sh`, …). Each is a distinct VM definition; the lab can run several
  ND clusters simultaneously on different bridges. The numeric suffixes (`.105`, `.119`, `.4`) are the management IP last octet, not version numbers.
  The retired `nd.4.2.1.10.node1` is kept shut off (disks under `/var/lib/libvirt/images/nd/4.2.1.10/`) and shares 10.10.20.10 with
  the running ND 4.4 build (`nd.4.4.<build>.node1`): never run both. The ND 4.3.1 testbed runs `nd.4.3.1.185.node1`, installed from scratch
  on 2026-12-16 (`nd-4-3-1-185-node1.sh`; see the 4.3.1.185 notes in `config/nd/provision/README.md`); the `nd.4.3.1.175.node1` it replaced
  was deleted the same day. ND 4.4 dropped the app virtual profile, so `nd-4-4-node1.sh <build>` uses the
  data profile (32 vCPU / 128 GB / 3 TB).
- **ND 4.4 dev builds are reinstalled, never upgraded.** Each new build is a qcow2 under `/iso1/nd/beta/<build>/`; `config/nd/rebuild_nd44.py <build>`
  rebuilds the 10.10.20.10 testbed from it to zero drift (steps `preflight retire launch firstboot bootstrap wait provision restore`, `--from` to
  resume). Its `retire` step deletes the previous 4.4 build's domain and disks, by design; it refuses to wipe a fabric that is not in the baseline
  (another session's `PROBE_*`), or an old
  build that is shut off and so cannot be asked, without `--discard-extra-fabrics`. Unlike the other ND launch scripts, the 4.4 one takes the build as an argument.
- **Every launch rebuilds the per-VM disk from the base image** (`_prepare_vm_disk` in all three launchers), so a plain relaunch boots day-0 and
  needs a full ND re-provision. After a host reboot relaunch with `--reuse-disk` (`site*.sh` pass it through), which keeps the existing qcow2 and
  its saved startup-config; the launcher falls back to the copy only when no disk exists.
- **A planned host reboot starts with `config/lab_shutdown.sh`** (on the lab host, env sourced; `--dry-run` first). It checks `golden.py drift`,
  saves every switch/router config over SSH, then stops the containers, the libvirt domains (ND, never destroyed) and last the raw-QEMU VMs through
  their monitors. It does not reboot the host or start anything; the restart is the `--reuse-disk` relaunch above.
- **The provision topology yaml is the golden baseline.** `config/nd/provision/golden.py restore` pushes a live ND back to `topology_nd4*.yaml`; it
  never deletes ND-generated links or switches, resets an unlisted physical port to the role default (`defaults:`) instead of deleting it, and
  really deletes only logical interfaces ND did not generate, and even with no drift it Recalculates and Deploys every golden fabric (CAMPUS1 and ISN
  too) that has pending config. `golden/{nd441,nd431}/<mode>/` are reference snapshots it does not read. Run it only
  when no tests are running. The topology files declare both replication modes (`replication_modes:`); changing a populated testbed between
  them is `golden.py convert`, which tears down the overlay and rebuilds it, not a settings edit (see the Replication modes section of
  `config/nd/provision/README.md`).
- **`n9kv-kvm/` subdirectory at the repo root** is a stray Python venv (note `pyvenv.cfg`, `bin/`, `lib/`), not source. The real venv is `.venv/`. Ignore
  `n9kv-kvm/` for code reading.

## Conventions

- Lab IPs, fabric names, and credentials are read from environment variables with hardcoded fallbacks in `dynamic_inventory.py`. When adding a new
  switch/device, update both the dynamic inventory and the env scripts.
- Switch/host hostnames encode site explicitly: `S<site>_<role><idx>` (e.g. `S1_BG1`, `S2_SP1`, `S1_LE1`, `S1_H1`, `S1_TOR1`). Roles: `BG` (border gateway),
  `SP` (spine), `LE` (leaf), `TOR` (top-of-rack), `AG` (Classic LAN aggregation, sid role digit `8`),
  `H` (host container). Indices renumber per-site starting at 1. Catalyst 9000v campus leaves use
  `C<n>_LE<idx>` (`C1_LE1` on ND 4.4.1, `C3_LE1` on the ND 4.3.1 mirror); their `sid` uses SRII role digit `7` (1701, 3701) and their mgmt IPs the
  `.18x` block. Campus spines use `C<n>_SP<idx>` (`C1_SP1`, `C3_SP1`); their `sid` uses the same role digit `7` with the `02` suffix (1702, 3702) and
  mgmt `.182`. Bridge names are subject to the Linux
  IFNAMSIZ limit (15 chars), so they use shorter codes than hostnames: intra-site bridges follow `BR_S<site>_<upper>_<lower>_<n>` with the higher-tier
  endpoint first (BG > SP > LE > T) — note `TOR` is shortened to `T` in bridge names only (e.g. hostname `S1_TOR1` ↔ bridge `BR_S1_LE1_T1_1`). The
  link-index suffix `_<n>` is always present. Same-tier peer bridges sort endpoints alphabetically/numerically. Cross-site (ISN) bridges use
  `BR_ISN_S<a>_S<b>_<n>` (the per-side BG identifier is omitted; each site is assumed to have one BG today). Shared management bridges (`BR_ND_DATA_12`,
  `BR_ND_DATA_14`, `BR_ND_MGMT`) are not site-prefixed.
- Shell scripts assume `sudo` where needed; don't `sudo` inside the script unless it's already the pattern there (`bridges_config_ovs.sh` expects to be invoked
  with sudo; the `config/nd/*.sh` scripts invoke `sudo virt-install` internally).
