"""`golden.py restore --reimport FABRIC`: remove a fabric's golden switches from ND and import them again.

A port ND has imported and nothing has written since carries a short policy (8 keys on a trunk host). The first write expands it to about
30 keys and no call shrinks it again, so a fabric that declares `pristine_ports` can only be brought back by a new import. The import
write-erases and reloads each switch (the VM and its disk stay, so the serial number does too) and takes the switch away for many minutes.

Only a standalone fabric is rebuilt this way: one that is in no fabric group and that no fabric link, ISN link, ToR pair or overlay
attachment refers to. Its vPC pairs are unpaired first and paired again by the vpc phase.
"""

from __future__ import annotations

import time
from typing import Callable

from provision import Provisioner
from topology import Fabric, Topology

REMOVE_TIMEOUT = 600  # seconds for ND to stop listing the removed switches
REMOVE_POLL = 10


class ReimportRefused(ValueError):
    """The fabric is unknown or not standalone; nothing was sent."""


def check(topo: Topology, name: str) -> Fabric:
    """The golden fabric `name`, or ReimportRefused with every reason it cannot be re-imported."""
    fabric = next((f for f in topo.fabrics if f.name == name), None)
    if fabric is None:
        raise ReimportRefused(f"--reimport {name}: not a fabric of the topology ({', '.join(f.name for f in topo.fabrics)})")
    reasons = []
    groups = [g.name for g in topo.fabric_groups if name in g.members]
    if groups:
        reasons.append(f"it is a member of {', '.join(groups)}")
    if fabric.links or fabric.generated_links:
        reasons.append("it has fabric links")
    if any(name in (link.src_fabric, link.dst_fabric) for link in topo.isn.links):
        reasons.append("an ISN link ends in it")
    if any(pair.fabric == name for pair in topo.tor_pairs):
        reasons.append("it has a ToR pair")
    if any(att.get("fabric") == name for att in [*topo.overlay.vrf_attachments, *topo.overlay.network_attachments]):
        reasons.append("it has overlay attachments")
    if reasons:
        raise ReimportRefused(f"--reimport {name}: only a standalone fabric can be re-imported; {'; '.join(reasons)}")
    return fabric


def _listed(prov: Provisioner, name: str) -> dict[str, dict]:
    """hostname -> switch object. Unlike Provisioner.fabric_switches a failed read raises: an empty answer here means "removed"."""
    body = prov.client.get(f"/fabrics/{name}/switches") or {}
    return {s["hostname"]: s for s in (body.get("switches", []) if isinstance(body, dict) else body)}


def run(prov: Provisioner, topo: Topology, fabric: Fabric, out: Callable[[str], None], sleep: Callable[[float], None] = time.sleep) -> None:
    """Unpair, remove, wait until ND no longer lists the switches, then run the switches and vpc phases for this fabric alone."""
    name = fabric.name
    listed = _listed(prov, name)
    serials = {s.hostname: listed[s.hostname]["serialNumber"] for s in fabric.switches if s.hostname in listed}
    down = sorted(h for h in serials if ((listed[h].get("additionalData") or {}).get("discoveryStatus") or "ok") != "ok")
    if down:
        # A switch that is still reloading cannot be discovered again, and the fabric would be left empty (ND 4.3.1, 2026-12-04).
        raise RuntimeError(f"{name}: ND cannot reach {', '.join(down)} (still reloading?); nothing removed, run it again when they answer")
    if serials:
        for pair in prov._read(f"/fabrics/{name}/vpcPairs", "vpcPairs"):  # pylint: disable=protected-access
            # ND also lists a pair it only discovered on the switches; unPair of one of those is refused (HTTP 400)
            if {pair.get("switchId"), pair.get("peerSwitchId")} & set(serials.values()) and prov.vpc_paired(name, pair["switchId"], pair["peerSwitchId"]):
                prov._put(f"/fabrics/{name}/switches/{pair['switchId']}/vpcPair", {"vpcAction": "unPair"})  # pylint: disable=protected-access
        out(f"reimport: removing {', '.join(serials)} from {name}")
        prov._post(f"/fabrics/{name}/switchActions/remove", {"switchIds": sorted(serials.values())})  # pylint: disable=protected-access
        deadline = time.time() + REMOVE_TIMEOUT
        while not prov.dry_run:
            left = sorted(set(serials) & set(_listed(prov, name)))
            if not left:
                break
            if time.time() >= deadline:
                raise TimeoutError(f"{name}: ND still lists {', '.join(left)} {REMOVE_TIMEOUT}s after the remove")
            sleep(REMOVE_POLL)
    out(f"reimport: importing {', '.join(s.hostname for s in fabric.switches)} into {name}; each switch reloads")
    scoped = Provisioner(prov.client, topo, dry_run=prov.dry_run, settle_seconds=prov.settle_seconds, only={name})
    scoped.import_timeout = prov.import_timeout
    try:
        scoped.phase_switches()
    except RuntimeError as exc:
        missing = sorted({s.hostname for s in fabric.switches} - set(_listed(prov, name)))
        if not missing:
            raise
        raise RuntimeError(f"{name}: {', '.join(missing)} not imported (not reachable from ND?); run it again when they answer. ND said: {str(exc)[:200]}") from exc
    scoped.phase_vpc()
