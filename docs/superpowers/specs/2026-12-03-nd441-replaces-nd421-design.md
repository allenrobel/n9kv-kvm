# ND 4.4.1.93 replaces ND 4.2.1.10: design

2026-12-03. Approved by Allen in conversation.

## Intent

ND 4.2.1 no longer needs support. The testbed it manages (SITE1, SITE2, ISN/WAN1, CAMPUS1, MSD, hosts `S1_H1`/`S2_H1`) moves to the
ND 4.4.1.93 development image so the lab tests what is still supported. ND 4.3.1.175 and its mirror testbed are untouched.

## Goals

- `nd.4.2.1.10.node1` is shut off but stays defined in libvirt with its disks intact, so it can be started again.
- A single-node ND 4.4.1.93 runs in its place and manages the same switch VMs.
- The fabric state is rebuilt from the existing golden baseline (the provision topology yaml), in the mode the testbed is in today (ingress).
- Repo names, docs and skills say 4.4.1 where they said 4.2.1.

## Non-goals

- No change to switch VMs, their YAML, bridges, or the ND 4.3.1 testbed.
- No use of Cisco's `kvm_deployer`.
- No new baseline content; ND 4.4 behaviour differences are fixed in the tool, not by editing the baseline, unless ND forces it.

## Anti-goals

- Deleting or overwriting anything under `/iso2/nd/4.2.1.10/` or `/iso1/nd/prod/4.2.1.10/` (the overlay disk's backing image).
- Both the 4.2.1 and 4.4.1 instances running at once: they share 10.10.20.10 and the persistent IPs.

## Constraints

- The 4.4 instance takes over the 4.2.1 identity: mgmt 10.10.20.10/16 on `outside`, data 192.168.12.x on `BR_ND_DATA_12`, the same
  persistent-IP pools, NTP 10.10.20.7, DNS 10.10.0.1. Exact values are copied from `nd_bootstrap_4.2.1.10.vnode1.yaml`.
- The image is under `/iso1/nd/beta/4.4.1.93/`, not `/iso1/nd/prod/`.
- First boot on the serial console is manual (admin password, mgmt IP, gateway, cluster leader).
- ND first boot / bootstrap may fail to resolve cisco.com subdomains if the Ubiquiti gateway still serves encrypted DNS. Allen has
  disabled it; if resolution fails, stop and ask Allen to reboot the gateway.
- `env_prod/` is never committed.

## Approaches

1. **Hand-rolled `virt-install` script + `nd_bootstrap.py`** (picked). The path ND 4.3.1.175 was installed with; it carries the OVS
   `virtualport_type=openvswitch` attach the data bridge needs.
2. **Cisco `kvm_deployer`**. YAML-driven `validate`/`deploy`/`destroy`. Never used here, and whether it can attach to an OVS bridge is unknown.
   Rejected by Allen in favour of the proven script.
3. **In-place upgrade of the 4.2.1 VM**. Rejected: the 4.2.1 instance must stay as it is on disk.

## Design

1. **Retire 4.2.1**: final `snapshot.py dump` for the record, `virsh shutdown`, confirm autostart is off, leave domain and disks alone.
2. **Launch 4.4**: `config/nd/nd-4-4-1-93-node1.sh`, cloned from the 4.3.1.175 script, source dir `/iso1/nd/beta/4.4.1.93`, install dir
   `/iso2/nd/4.4.1.93`, data net `BR_ND_DATA_12`.
3. **Bootstrap**: console first boot, then `nd_bootstrap.py` with a new `nd_bootstrap_4.4.1.93.vnode1.yaml` in the nd-bootstrap repo,
   `--dry-run` first because the bootstrap API may have changed.
4. **Rebuild**: `provision.py --phase all` from the existing topology file, then `golden.py drift` clean and cross-site pings from the
   host containers.
5. **Rename** `nd421` to `nd441` (topology file, golden snapshot dir, code, tests, docs, skills, `CLAUDE.md`, memory) as a separate PR
   after 4.4 is proven.

## Left to the builder

- How the existing switches, which still carry ND 4.2.1-deployed config, are imported (clean import vs relaunch to day-0).
- Any nd-bootstrap or provision-tool changes ND 4.4's API requires.
- Whether the golden reference snapshots are re-taken on 4.4.
