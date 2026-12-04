#!/usr/bin/env python3
"""Declarative testbed description consumed by provision.py (see topology_nd441.yaml for the schema by example)."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Switch:
    hostname: str
    ip: str
    role: str
    platform: str = "nx-os"


REPLICATION_MODES = ("multicast", "ingress")
TOOL_LINK_POLICIES = {"numbered", "unnumbered", "ebgpVrfLite"}
GENERATED_LINK_POLICIES = {"multisiteUnderlay", "multisiteOverlay", "iosXeNumbered"}


@dataclass(frozen=True)
class FabricLink:
    """A link the tool creates (golden baseline)."""

    src: str
    src_if: str
    dst: str
    dst_if: str
    policy: str
    src_ip: str
    dst_ip: str
    inputs: dict = field(default_factory=dict)


@dataclass(frozen=True)
class GeneratedLink:
    """A link ND generates itself; golden only checks that it exists."""

    src: str
    src_if: str
    dst: str
    dst_if: str
    policy: str
    owner: str


@dataclass(frozen=True)
class InterfaceIntent:
    switch: str
    interface: str
    policy: str
    type: str = "ethernet"
    description: str = ""
    inputs: dict = field(default_factory=dict)


def endpoint_key(a: str, a_if: str, b: str, b_if: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Direction-free identity of a link: the sorted pair of (switch, interface) endpoints."""
    first, second = sorted([(a, a_if), (b, b_if)])
    return first, second


@dataclass(frozen=True)
class Fabric:
    name: str
    type: str
    asn: str
    settings: dict = field(default_factory=dict)
    switches: list[Switch] = field(default_factory=list)
    links: list[FabricLink] = field(default_factory=list)
    generated_links: list[GeneratedLink] = field(default_factory=list)
    interfaces: list[InterfaceIntent] = field(default_factory=list)
    defaults: dict[str, dict] = field(default_factory=dict)
    # A free port must still be as ND imported it: its policy holds no key beyond those of the role default. ND expands a port's policy
    # (8 keys to about 30) on the first write and no API call shrinks it again, so only a re-import of the switch repairs it.
    pristine_ports: bool = False


@dataclass(frozen=True)
class FabricGroup:
    name: str
    settings: dict = field(default_factory=dict)
    members: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Link:
    src_fabric: str
    src: str
    src_if: str
    dst_fabric: str
    dst: str
    dst_if: str
    src_asn: str
    dst_asn: str
    src_ip: str
    dst_ip: str
    mtu: int = 9000


@dataclass(frozen=True)
class Wan:
    hostname: str
    fabric: str
    cdp_interfaces: list[str] = field(default_factory=list)
    loopback: dict = field(default_factory=dict)
    bgp_router_id: dict = field(default_factory=dict)


@dataclass(frozen=True)
class VpcPair:
    """One vPC pair, paired with ND's default template (ND generates the peer-link port-channel over the
    discovered leaf-to-leaf link and allocates the domain id in pairing order)."""

    fabric: str
    switch: str
    peer: str


@dataclass(frozen=True)
class TorPair:
    """One ToR (access) switch associated with a leaf vPC pair. ND's ToR pairing creates the ToR-facing
    vPC on both leafs and the uplink port-channel on the ToR; the leaf pair must be declared under vpc_pairs.
    `tor_po` / `leaf_po` (and `vpc_id`, default `leaf_po`) are the ids to allocate when ND recommends none
    (ND 4.2.1 answers every accessAssociations query with `resources: {}`); a recommendation from ND wins."""

    fabric: str
    tor: str
    leaf: str
    peer: str
    tor_po: int | None = None
    leaf_po: int | None = None
    vpc_id: int | None = None

    def resources(self) -> dict[str, int]:
        """The `resources` block of the associate call, or {} when the file gives no ids. The peer leaf's
        port-channel takes the same id as the leaf's (one vPC, one id on both members)."""
        if self.tor_po is None or self.leaf_po is None:
            return {}
        return {
            "accessOrTorPortChannelId": self.tor_po,
            "aggregationOrLeafPortChannelId": self.leaf_po,
            "aggregationOrLeafPeerPortChannelId": self.leaf_po,
            "aggregationOrLeafVpcId": self.vpc_id if self.vpc_id is not None else self.leaf_po,
        }


@dataclass(frozen=True)
class Isn:
    links: list[Link] = field(default_factory=list)
    wan: Wan | None = None


@dataclass(frozen=True)
class Overlay:
    vrfs: list[dict] = field(default_factory=list)
    networks: list[dict] = field(default_factory=list)
    vrf_attachments: list[dict] = field(default_factory=list)
    network_attachments: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class Topology:
    fabrics: list[Fabric]
    fabric_groups: list[FabricGroup]
    isn: Isn
    overlay: Overlay
    vpc_pairs: list[VpcPair] = field(default_factory=list)
    tor_pairs: list[TorPair] = field(default_factory=list)
    replication_mode: str | None = None
    mode_fabrics: tuple[str, ...] = ()

    def switches(self) -> dict[str, Switch]:
        return {s.hostname: s for f in self.fabrics for s in f.switches}

    def switch_fabric(self, hostname: str) -> str:
        for fabric in self.fabrics:
            if any(s.hostname == hostname for s in fabric.switches):
                return fabric.name
        raise ValueError(f"unknown switch {hostname}")


def _validate(topo: Topology) -> None:
    fabrics_by_hostname: dict[str, list[str]] = {}
    for fabric in topo.fabrics:
        for switch in fabric.switches:
            fabrics_by_hostname.setdefault(switch.hostname, []).append(fabric.name)
    for hostname, fabric_names in fabrics_by_hostname.items():
        if len(fabric_names) > 1:
            raise ValueError(f"switch {hostname} is declared in more than one fabric: {fabric_names}")
    names = set(fabrics_by_hostname)
    fabrics = {f.name for f in topo.fabrics}
    for group in topo.fabric_groups:
        for member in group.members:
            if member not in fabrics:
                raise ValueError(f"fabric group {group.name}: unknown member fabric {member}")
    owners = fabrics | {g.name for g in topo.fabric_groups}
    for fabric in topo.fabrics:
        for fl in fabric.links:
            for host in (fl.src, fl.dst):
                if host not in names:
                    raise ValueError(f"fabric {fabric.name}: link references unknown switch {host}")
            if fl.policy not in TOOL_LINK_POLICIES:
                raise ValueError(f"fabric {fabric.name}: link {fl.src}<->{fl.dst}: unknown policy {fl.policy}")
            if fl.policy == "numbered":
                for key in ("src_ip", "dst_ip"):
                    if not getattr(fl, key):
                        raise ValueError(f"fabric {fabric.name}: numbered link {fl.src}<->{fl.dst} requires {key}")
        for gl in fabric.generated_links:
            for host in (gl.src, gl.dst):
                if host not in names:
                    raise ValueError(f"fabric {fabric.name}: generated link references unknown switch {host}")
            if gl.policy not in GENERATED_LINK_POLICIES:
                raise ValueError(f"fabric {fabric.name}: generated link {gl.src}<->{gl.dst}: unknown policy {gl.policy}")
            if gl.owner not in owners:
                raise ValueError(f"fabric {fabric.name}: generated link {gl.src}<->{gl.dst}: unknown owner {gl.owner}")
        for intent in fabric.interfaces:
            if intent.switch not in names:
                raise ValueError(f"fabric {fabric.name}: interface intent references unknown switch {intent.switch}")
        if fabric.pristine_ports:
            for role in dict.fromkeys(s.role for s in fabric.switches):
                if role not in fabric.defaults:
                    raise ValueError(f"fabric {fabric.name}: pristine_ports needs defaults for role {role} (the keys of an untouched port)")
    for link in topo.isn.links:
        for host in (link.src, link.dst):
            if host not in names:
                raise ValueError(f"isn link references unknown switch {host}")
    if topo.isn.wan and topo.isn.wan.hostname not in names:
        raise ValueError(f"isn.wan references unknown switch {topo.isn.wan.hostname}")
    for pair in topo.vpc_pairs:
        for host in (pair.switch, pair.peer):
            if host not in names:
                raise ValueError(f"vpc_pairs: unknown switch {host}")
            if topo.switch_fabric(host) != pair.fabric:
                raise ValueError(f"vpc_pairs: {host} is not in fabric {pair.fabric}")
        if pair.switch == pair.peer:
            raise ValueError(f"vpc_pairs: {pair.switch} cannot pair with itself")
    vpc_pairs = {frozenset((p.switch, p.peer)) for p in topo.vpc_pairs}
    for tor_pair in topo.tor_pairs:
        for host in (tor_pair.tor, tor_pair.leaf, tor_pair.peer):
            if host not in names:
                raise ValueError(f"tor_pairs: unknown switch {host}")
            if topo.switch_fabric(host) != tor_pair.fabric:
                raise ValueError(f"tor_pairs: {host} is not in fabric {tor_pair.fabric}")
        if frozenset((tor_pair.leaf, tor_pair.peer)) not in vpc_pairs:
            raise ValueError(f"tor_pairs: {tor_pair.leaf}/{tor_pair.peer} is not declared under vpc_pairs (ToR pairing needs the leaf vPC first)")
        if (tor_pair.tor_po is None) != (tor_pair.leaf_po is None):
            raise ValueError(f"tor_pairs: {tor_pair.tor}: tor_po and leaf_po must be given together")
    for att in topo.overlay.vrf_attachments + topo.overlay.network_attachments:
        switch_name = att.get("switch")
        if not switch_name:
            raise ValueError(f"overlay attachment is missing 'switch': {att}")
        if switch_name not in names:
            raise ValueError(f"overlay attachment references unknown switch {switch_name}")


def merge_settings(current: dict, settings: dict) -> dict:
    """Deep-merge `settings` over `current` (nested dicts merge, anything else is replaced); `current` is not modified."""
    merged = copy.deepcopy(current)
    for key, value in settings.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_settings(merged[key], value)
        else:
            merged[key] = value
    return merged


def _leaf_paths(tree: dict, prefix: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    paths: set[tuple[str, ...]] = set()
    for key, value in tree.items():
        if isinstance(value, dict) and value:
            paths |= _leaf_paths(value, prefix + (key,))
        else:
            paths.add(prefix + (key,))
    return paths


def _check_modes(fabric: str, settings: dict, modes: dict) -> None:
    for name in modes:
        if name not in REPLICATION_MODES:
            raise ValueError(f"fabric {fabric}: unknown replication mode '{name}' (expected one of {', '.join(REPLICATION_MODES)})")
    if set(modes) != set(REPLICATION_MODES):
        raise ValueError(f"fabric {fabric}: replication_modes must declare both {' and '.join(REPLICATION_MODES)}")
    for name, delta in modes.items():
        delta = delta or {}
        if (delta.get("management") or {}).get("replicationMode") != name:
            raise ValueError(f"fabric {fabric}: replication mode {name} must set management.replicationMode to {name}")
        for path in sorted(_leaf_paths(delta) & _leaf_paths(settings)):
            raise ValueError(f"fabric {fabric}: {'.'.join(path)} is in both settings and replication_modes ({name})")


def declared_mode_fabrics(path: Path) -> list[str]:
    """Names of the fabrics that declare replication_modes, in file order; reads the yaml only (no validation)."""
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [f["name"] for f in raw.get("fabrics", []) if f.get("replication_modes")]


def load(path: Path, replication_mode: str | None = None) -> Topology:
    """Load a topology file. A file whose fabrics declare `replication_modes` needs `replication_mode` (there is no default);
    the chosen mode's delta is merged over each such fabric's settings. A file that declares none rejects a mode."""
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mode_fabrics = tuple(f["name"] for f in raw.get("fabrics", []) if f.get("replication_modes"))
    if replication_mode is not None and replication_mode not in REPLICATION_MODES:
        raise ValueError(f"unknown replication mode '{replication_mode}' (expected one of {', '.join(REPLICATION_MODES)})")
    if replication_mode is not None and not mode_fabrics:
        raise ValueError(f"{path.name} declares no replication_modes; drop --replication-mode")
    if replication_mode is None and mode_fabrics:
        raise ValueError(f"{path.name} declares replication_modes for {', '.join(mode_fabrics)}; pass --replication-mode {{{','.join(REPLICATION_MODES)}}}")
    for f in raw.get("fabrics", []):
        if f.get("replication_modes"):
            _check_modes(f["name"], f.get("settings", {}) or {}, f["replication_modes"])
    fabrics = [
        Fabric(
            name=f["name"],
            type=f["type"],
            asn=str(f["asn"]),
            settings=merge_settings(f.get("settings", {}) or {}, (f.get("replication_modes") or {}).get(replication_mode) or {}),
            switches=[Switch(**s) for s in f.get("switches", [])],
            links=[FabricLink(**{"src_ip": "", "dst_ip": "", **item}) for item in f.get("links", []) or []],
            generated_links=[GeneratedLink(**item) for item in f.get("generated_links", []) or []],
            interfaces=[InterfaceIntent(**item) for item in f.get("interfaces", []) or []],
            defaults=f.get("defaults", {}) or {},
            pristine_ports=bool(f.get("pristine_ports", False)),
        )
        for f in raw.get("fabrics", [])
    ]
    groups = [FabricGroup(**g) for g in raw.get("fabric_groups", [])]
    isn_raw = raw.get("isn", {}) or {}
    isn = Isn(links=[Link(**item) for item in isn_raw.get("links", [])], wan=Wan(**isn_raw["wan"]) if isn_raw.get("wan") else None)
    overlay = Overlay(**(raw.get("overlay", {}) or {}))
    pairs = [VpcPair(**item) for item in raw.get("vpc_pairs", []) or []]
    tor_pairs = [TorPair(**item) for item in raw.get("tor_pairs", []) or []]
    topo = Topology(
        fabrics=fabrics,
        fabric_groups=groups,
        isn=isn,
        overlay=overlay,
        vpc_pairs=pairs,
        tor_pairs=tor_pairs,
        replication_mode=replication_mode,
        mode_fabrics=mode_fabrics,
    )
    _validate(topo)
    return topo
