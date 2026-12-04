"""Tests for golden_reimport: the standalone check and the unpair / remove / import sequence against a stub NDClient."""

from pathlib import Path
from types import SimpleNamespace

import pytest

import golden
import golden_reimport
import provision
from provision import Provisioner
from topology import load

HERE = Path(__file__).resolve().parents[1]
TOPO_PATH = HERE / "topology_nd441.yaml"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(provision.time, "sleep", lambda _seconds: None)


def _topo():
    return load(TOPO_PATH, replication_mode="ingress")


@pytest.mark.parametrize(
    "name, reason",
    [
        ("NOPE", "not a fabric of the topology"),
        ("SITE1", "it is a member of MSD; it has fabric links; an ISN link ends in it; it has a ToR pair; it has overlay attachments"),
        ("SITE2", "it is a member of MSD; it has fabric links; an ISN link ends in it; it has overlay attachments"),
        ("ISN", "it is a member of MSD; an ISN link ends in it"),
        ("CAMPUS1", "it has fabric links"),
    ],
)
def test_check_refuses_anything_but_a_standalone_golden_fabric(name, reason):
    with pytest.raises(golden_reimport.ReimportRefused, match=f"--reimport {name}: .*{reason}"):
        golden_reimport.check(_topo(), name)


def test_check_returns_the_standalone_fabric():
    assert golden_reimport.check(_topo(), "LAN1").name == "LAN1"


class StubND:
    """LAN1 holds a paired S1_AG1/S1_AG2 with old serials. The remove empties the list (after `lag` more reads), the add fills it
    again with the serials the discovery reports."""

    def __init__(self, listed: bool = True, lag: int = 0) -> None:
        self.creds = SimpleNamespace(ip="192.0.2.1")
        self.calls: list[tuple] = []
        self.switches = [{"hostname": h, "serialNumber": f"OLD-{h}", "switchRole": "aggregation"} for h in ("S1_AG1", "S1_AG2")] if listed else []
        self.pairs = [{"switchId": "OLD-S1_AG2", "peerSwitchId": "OLD-S1_AG1"}] if listed else []
        self.lag = lag
        self.removing = False
        self.held = True  # False: ND lists the pair only because it discovered it on the switches

    def get(self, path: str, params: dict | None = None):
        self.calls.append(("GET", path))
        if path == "/fabrics/LAN1/switches":
            if self.removing:
                if self.lag:
                    self.lag -= 1
                else:
                    self.switches, self.removing = [], False
            return {"switches": list(self.switches)}
        if path == "/fabrics/LAN1/vpcPairs":
            return {"vpcPairs": list(self.pairs)}
        if path.endswith("/pendingConfig"):
            return {"pendingConfigs": []}
        if path.endswith("/vpcPair") and self.held:
            serial = path.split("/")[-2]
            for pair in self.pairs:
                if serial in (pair["switchId"], pair["peerSwitchId"]):
                    return {"switchId": pair["switchId"], "peerSwitchId": pair["peerSwitchId"], "useVirtualPeerLink": False}
        raise RuntimeError(f"GET {path} -> HTTP 404")

    def put(self, path: str, json=None):
        self.calls.append(("PUT", path, json))
        if json == {"vpcAction": "unPair"}:
            self.pairs = []

    def post(self, path: str, json=None, timeout=None):
        self.calls.append(("POST", path, json))
        if path == "/fabrics/LAN1/switchActions/remove":
            self.removing = True
        if path == "/fabrics/LAN1/actions/shallowDiscovery":
            hosts = {"192.168.12.191": "S1_AG1", "192.168.12.192": "S1_AG2"}
            return {"switches": [{"ip": ip, "hostname": h, "serialNumber": f"NEW-{h}", "model": "N9K-C9300v", "status": "manageable"} for ip, h in hosts.items()]}
        if path == "/fabrics/LAN1/switches":
            self.switches = [{"hostname": e["hostname"], "serialNumber": e["serialNumber"], "switchRole": e["switchRole"]} for e in json["switches"]]
        return None


def _writes(client: StubND) -> list[str]:
    return [f"{call[0]} {call[1]}" for call in client.calls if call[0] != "GET"]


def test_run_unpairs_removes_waits_then_imports_and_pairs(monkeypatch):
    monkeypatch.setenv("NXOS_PASSWORD", "nxos-pw")  # ggignore: unit-test placeholder, not a credential
    topo = _topo()
    client = StubND(lag=2)
    lines: list[str] = []
    naps: list[float] = []
    golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lines.append, sleep=naps.append)
    assert _writes(client) == [
        "PUT /fabrics/LAN1/switches/OLD-S1_AG2/vpcPair",
        "POST /fabrics/LAN1/switchActions/remove",
        "POST /fabrics/LAN1/actions/shallowDiscovery",
        "POST /fabrics/LAN1/switches",
        "POST /fabrics/LAN1/actions/configSave",
        "POST /fabrics/LAN1/actions/deploy",
        "PUT /fabrics/LAN1/switches/NEW-S1_AG1/vpcPair",
        "POST /fabrics/LAN1/actions/configSave",
        "POST /fabrics/LAN1/actions/deploy",
    ]
    remove = next(call for call in client.calls if call[1].endswith("switchActions/remove"))
    assert remove[2] == {"switchIds": ["OLD-S1_AG1", "OLD-S1_AG2"]}
    assert naps == [golden_reimport.REMOVE_POLL] * 2
    assert lines == ["reimport: removing S1_AG1, S1_AG2 from LAN1", "reimport: importing S1_AG1, S1_AG2 into LAN1; each switch reloads"]
    assert not any("SITE1" in call[1] or "CAMPUS1" in call[1] for call in client.calls)


def test_run_imports_without_a_remove_when_nd_lists_no_golden_switch(monkeypatch):
    monkeypatch.setenv("NXOS_PASSWORD", "nxos-pw")  # ggignore: unit-test placeholder, not a credential
    topo = _topo()
    client = StubND(listed=False)
    golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lambda line: None)
    assert _writes(client)[:2] == ["POST /fabrics/LAN1/actions/shallowDiscovery", "POST /fabrics/LAN1/switches"]


def test_run_gives_up_when_nd_keeps_listing_the_removed_switches(monkeypatch):
    topo = _topo()
    client = StubND(lag=10**6)
    monkeypatch.setattr(golden_reimport, "REMOVE_TIMEOUT", 0)
    with pytest.raises(TimeoutError, match="LAN1: ND still lists S1_AG1, S1_AG2"):
        golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lambda line: None, sleep=lambda s: None)
    assert _writes(client)[-1] == "POST /fabrics/LAN1/switchActions/remove"  # nothing is imported over a switch ND still holds


def test_run_stops_on_a_failed_listing_instead_of_reading_it_as_removed():
    topo = _topo()
    client = StubND()
    client.get = lambda path, params=None: (_ for _ in ()).throw(RuntimeError("GET /fabrics/LAN1/switches -> HTTP 503"))  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="HTTP 503"):
        golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lambda line: None)
    assert _writes(client) == []


# -- golden.py restore --reimport ---------------------------------------------------------------------------------------------


def _args(**kw):
    base = dict(topology=TOPO_PATH, nd_ip="1.2.3.4", yes=False, reimport=["LAN1"])
    base.update(kw)
    return SimpleNamespace(**base)


def _prov():
    return SimpleNamespace(client=SimpleNamespace(creds=SimpleNamespace(ip="1.2.3.4")))


def test_run_reimport_refuses_a_fabric_that_is_not_standalone_before_asking():
    lines: list[str] = []
    asked: list[str] = []
    code = golden.run_reimport(_args(reimport=["LAN1", "SITE1"]), _topo(), _prov(), lambda prompt: asked.append(prompt) or "y", lines.append)
    assert code == 2 and asked == [] and "only a standalone fabric can be re-imported" in lines[0]


def test_run_reimport_asks_and_sends_nothing_on_no(monkeypatch):
    ran: list[str] = []
    monkeypatch.setattr(golden_reimport, "run", lambda prov, topo, fabric, out: ran.append(fabric.name))
    lines: list[str] = []
    prompts: list[str] = []
    code = golden.run_reimport(_args(), _topo(), _prov(), lambda prompt: prompts.append(prompt) or "n", lines.append)
    assert code == 2 and ran == [] and lines == ["restore: cancelled"]
    assert prompts == ["Remove S1_AG1, S1_AG2 from LAN1 on 1.2.3.4 and import them again (each switch reloads)? [y/N] "]


def test_run_reimport_with_yes_runs_each_fabric_once(monkeypatch):
    ran: list[str] = []
    monkeypatch.setattr(golden_reimport, "run", lambda prov, topo, fabric, out: ran.append(fabric.name))
    assert golden.run_reimport(_args(yes=True, reimport=["LAN1", "LAN1"]), _topo(), _prov(), lambda prompt: "n", lambda line: None) == 0
    assert ran == ["LAN1"]


@pytest.mark.parametrize("error", [RuntimeError("POST -> HTTP 500: boom"), TimeoutError("still importing"), SystemExit("NXOS_PASSWORD is not set")])
def test_run_reimport_reports_a_failure_as_exit_4(monkeypatch, error):
    def fail(prov, topo, fabric, out):
        raise error

    monkeypatch.setattr(golden_reimport, "run", fail)
    lines: list[str] = []
    assert golden.run_reimport(_args(yes=True), _topo(), _prov(), lambda prompt: "y", lines.append) == 4
    assert lines == [f"restore: reimport of LAN1 failed: {error}"]


def test_restore_parser_takes_reimport_more_than_once():
    parsed = golden._parser().parse_args(["restore", "--topology", "t.yaml", "--reimport", "LAN1", "--reimport", "LAN2"])  # pylint: disable=protected-access
    assert parsed.reimport == ["LAN1", "LAN2"]
    assert golden._parser().parse_args(["restore", "--topology", "t.yaml"]).reimport == []  # pylint: disable=protected-access


def test_run_does_not_unpair_a_pair_nd_only_discovered(monkeypatch):
    """Seen on ND 4.3.1 after an interrupted re-import: /vpcPairs lists the pair, unPair answers HTTP 400 'not a part of any vPC pair'."""
    monkeypatch.setenv("NXOS_PASSWORD", "nxos-pw")  # ggignore: unit-test placeholder, not a credential
    topo = _topo()
    client = StubND(lag=0)
    client.held = False
    golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lambda line: None, sleep=lambda s: None)
    assert _writes(client)[:2] == ["POST /fabrics/LAN1/switchActions/remove", "POST /fabrics/LAN1/actions/shallowDiscovery"]


def test_run_removes_nothing_while_nd_cannot_reach_a_switch(monkeypatch):
    monkeypatch.setenv("NXOS_PASSWORD", "nxos-pw")  # ggignore: unit-test placeholder, not a credential
    topo = _topo()
    client = StubND(lag=0)
    client.switches[0]["additionalData"] = {"discoveryStatus": "unreachable"}
    with pytest.raises(RuntimeError, match="nothing removed"):
        golden_reimport.run(Provisioner(client, topo, settle_seconds=0), topo, golden_reimport.check(topo, "LAN1"), lambda line: None, sleep=lambda s: None)
    assert _writes(client) == []
