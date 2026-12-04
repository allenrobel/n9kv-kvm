"""Tests for the golden drift Applier against a stub NDClient."""

import pytest
import requests

import provision
from golden_apply import ApplyError, Applier, spare_link_subnets
from golden_drift import Op
from provision import Provisioner
from tests.test_provision_phases import StubClient, _topo


@pytest.fixture(autouse=True)
def _no_settle_sleep(monkeypatch):
    monkeypatch.setattr(provision.time, "sleep", lambda _seconds: None)


class Stub(StubClient):
    """StubClient plus delete(), scripted per-call outcomes for POST/PUT, and a `writes` view (no reads)."""

    def __init__(self, responses=None, post_results=None, put_errors=None):
        super().__init__(responses)
        self.post_results = post_results or {}
        self.put_errors = list(put_errors or [])

    def post(self, path, json=None, timeout=None):
        self.calls.append(("POST", path, json))
        return self.post_results.get(path, self.responses.get(path))

    def put(self, path, json=None):
        self.calls.append(("PUT", path, json))
        error = self.put_errors.pop(0) if self.put_errors else None
        if error is not None:
            raise error
        return None

    def delete(self, path):
        self.calls.append(("DELETE", path, None))
        return None

    @property
    def writes(self):
        return [c for c in self.calls if c[0] in ("PUT", "DELETE") or (c[0] == "POST" and not c[1].endswith("/query"))]


def _applier(client, dry_run=False):
    return Applier(Provisioner(client, _topo(), dry_run=dry_run), _topo())


def test_apply_runs_ops_in_class_order_and_returns_touched():
    client = Stub()
    ops = [
        Op("pair_vpc", "SITE1", "PUT", "/fabrics/SITE1/switches/S1/vpcPair", {"a": 1}),
        Op("attach", "SITE1", "POST", "/fabrics/SITE1/networkAttachments", {"attachments": []}),
        Op("create_network", "SITE1", "POST", "/fabrics/SITE1/networks", {"networks": []}),
        Op("create_vrf", "SITE1", "POST", "/fabrics/SITE1/vrfs", {"vrfs": []}),
        Op("delete_network", "SITE2", "DELETE", "/fabrics/SITE2/networks/N", None),
        Op("detach", "SITE2", "POST", "/fabrics/SITE2/networkAttachments", {"attachments": []}),
        Op("put_interface", "SITE1", "PUT", "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5", {"i": 1}),
        Op("put_link", "SITE1", "PUT", "/links/1", {"l": 1}),
        Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {"s": 1}),
        Op("deploy_owner", "MSD", "", "", None),
    ]
    touched = _applier(client).apply(ops)
    assert touched == {"SITE1", "SITE2", "MSD"}
    assert [(c[0], c[1]) for c in client.writes] == [
        ("PUT", "/fabrics/SITE1"),
        ("PUT", "/links/1"),
        ("PUT", "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"),
        ("POST", "/fabrics/SITE2/networkAttachments"),
        ("DELETE", "/fabrics/SITE2/networks/N"),
        ("POST", "/fabrics/SITE1/vrfs"),
        ("POST", "/fabrics/SITE1/networks"),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("PUT", "/fabrics/SITE1/switches/S1/vpcPair"),
    ]


def test_apply_stops_at_first_failure_with_apply_error():
    bad = {"results": [{"status": "success"}, {"status": "failed", "message": "vlan in use"}]}
    client = Stub(post_results={"/fabrics/SITE1/networkAttachments": bad})
    ops = [
        Op("attach", "SITE1", "POST", "/fabrics/SITE1/networkAttachments", {"attachments": []}),
        Op("pair_vpc", "SITE1", "PUT", "/fabrics/SITE1/switches/S1/vpcPair", {}),
    ]
    with pytest.raises(ApplyError, match="attach.*vlan in use"):
        _applier(client).apply(ops)
    assert [c[1] for c in client.writes] == ["/fabrics/SITE1/networkAttachments"]


def test_put_interface_retries_through_detach_on_policy_type_refusal():
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    other = {"networkName": "N2", "switchId": "S1", "vlanId": 20, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/6", "mode": "access"}]}
    client = Stub(
        post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows + [other]}},
        put_errors=[RuntimeError("HTTP 400 Policy type change from a to b is not allowed")],
    )
    _applier(client).apply([Op("put_interface", "SITE1", "PUT", port, {"i": 1})])
    seq = [(c[0], c[1]) for c in client.calls]
    assert seq == [
        ("PUT", port),
        ("POST", "/fabrics/SITE1/networkAttachments/query"),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("POST", "/fabrics/SITE1/networkActions/deploy"),
        ("PUT", port),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("POST", "/fabrics/SITE1/networkActions/deploy"),
    ]
    posts = [c[2] for c in client.calls if c[0] == "POST"]
    assert posts[1] == {"attachments": [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "interfaces": [], "attach": False}]}
    assert posts[2] == {"networkNames": ["N1"], "switchIds": ["S1"]}
    assert posts[3] == {"attachments": [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "interfaces": rows[0]["interfaces"], "attach": True}]}


def test_deploy_orders_members_before_groups():
    client = Stub()
    topo = _topo()
    _applier(client).deploy({"MSD", "SITE1"}, topo)
    saves = [c[1] for c in client.calls if c[0] == "POST" and c[1].endswith("/configSave")]
    assert saves == ["/fabrics/SITE1/actions/configSave", "/fabrics/MSD/actions/configSave"]


def test_dry_run_writes_nothing():
    client = Stub()
    ops = [
        Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {"s": 1}),
        Op("attach", "SITE1", "POST", "/fabrics/SITE1/networkAttachments", {"attachments": []}),
        Op("delete_network", "SITE1", "DELETE", "/fabrics/SITE1/networks/N", None),
    ]
    applier = _applier(client, dry_run=True)
    touched = applier.apply(ops)
    applier.deploy(touched, _topo())
    assert client.writes == []


def test_unknown_action_is_rejected_before_anything_is_sent():
    client = Stub()
    ops = [Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {}), Op("bogus", "SITE1", "PUT", "/x", {})]
    with pytest.raises(ApplyError, match="bogus"):
        _applier(client).apply(ops)
    assert client.calls == []


def test_failed_retry_reattaches_and_names_the_networks():
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    client = Stub(
        post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows}},
        put_errors=[RuntimeError("HTTP 400 Policy type change x"), RuntimeError("HTTP 500 boom")],
    )
    with pytest.raises(ApplyError, match=r"N1.*Ethernet1/5.*re-attached"):
        _applier(client).apply([Op("put_interface", "SITE1", "PUT", port, {"i": 1})])
    assert [(c[0], c[1]) for c in client.calls[-3:]] == [
        ("PUT", port),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("POST", "/fabrics/SITE1/networkActions/deploy"),
    ]
    assert client.calls[-2][2]["attachments"][0]["attach"] is True


def test_put_207_failed_item_raises():
    class PutStub(Stub):
        def put(self, path, json=None):
            self.calls.append(("PUT", path, json))
            return {"results": [{"status": "failed", "message": "x"}]}

    client = PutStub()
    ops = [Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {}), Op("pair_vpc", "SITE1", "PUT", "/fabrics/SITE1/switches/S1/vpcPair", {})]
    with pytest.raises(ApplyError, match="x"):
        _applier(client).apply(ops)
    assert [c[1] for c in client.writes] == ["/fabrics/SITE1"]


def test_top_level_status_string_is_not_a_failure():
    client = Stub(post_results={"/fabrics/SITE1/networkActions/deploy": {"status": "No switches pending for deployment."}})
    ops = [Op("deploy_overlay", "SITE1", "POST", "/fabrics/SITE1/networkActions/deploy", {}), Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {})]
    _applier(client).apply(ops)
    assert len(client.writes) == 2


@pytest.mark.parametrize("action,path", [("pair_tor", "associate"), ("unpair_tor", "disassociate")])
def test_failed_tor_association_item_stops_the_apply(action, path):
    url = f"/fabrics/SITE1/accessAssociationActions/{path}"
    bad = {"associations": [{"accessOrTorSwitchId": "T", "aggregationOrLeafSwitchId": "L", "aggregationOrLeafPeerSwitchId": "P", "status": "failed", "message": "x"}]}
    client = Stub(post_results={url: bad})
    ops = [Op(action, "SITE1", "POST", url, [{}]), Op(action, "SITE2", "POST", url.replace("SITE1", "SITE2"), [{}])]
    with pytest.raises(ApplyError, match=f"{action}.*'failed'.*x"):
        _applier(client).apply(ops)
    assert [c[1] for c in client.writes] == [url]


def test_reset_interface_detaches_retries_and_leaves_the_network_detached():
    """A free port carrying a network attachment (test residue) is reset to its role default through the detach / retry path; the
    networks are not re-attached, since a free port's golden state has none (the attachment fix op sets the golden attachment)."""
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    client = Stub(
        post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows}},
        put_errors=[RuntimeError("HTTP 400 Policy type change from accessHost to trunkHost is not allowed")],
    )
    _applier(client).apply([Op("reset_interface", "SITE1", "PUT", port, {"i": 1})])
    assert [(c[0], c[1]) for c in client.calls] == [
        ("PUT", port),
        ("POST", "/fabrics/SITE1/networkAttachments/query"),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("POST", "/fabrics/SITE1/networkActions/deploy"),
        ("PUT", port),
    ]
    detach = [c[2] for c in client.calls if c[0] == "POST"][1]
    assert detach == {"attachments": [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "interfaces": [], "attach": False}]}


def test_failed_reset_retry_reattaches_and_raises():
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    client = Stub(
        post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows}},
        put_errors=[RuntimeError("HTTP 400 Policy type change x"), RuntimeError("HTTP 500 boom")],
    )
    with pytest.raises(ApplyError, match=r"boom.*N1.*Ethernet1/5.*re-attached"):
        _applier(client).apply([Op("reset_interface", "SITE1", "PUT", port, {"i": 1})])
    assert [(c[0], c[1]) for c in client.calls[-3:]] == [
        ("PUT", port),
        ("POST", "/fabrics/SITE1/networkAttachments"),
        ("POST", "/fabrics/SITE1/networkActions/deploy"),
    ]
    assert client.calls[-2][2]["attachments"][0] == {**{k: rows[0][k] for k in ("networkName", "switchId", "vlanId", "interfaces")}, "attach": True}


def test_transport_error_becomes_apply_error_and_stops_the_apply():
    client = Stub(put_errors=[requests.ConnectionError("connection aborted")])
    ops = [Op("put_settings", "SITE1", "PUT", "/fabrics/SITE1", {}), Op("put_link", "SITE1", "PUT", "/links/1", {})]
    with pytest.raises(ApplyError, match="put_settings PUT /fabrics/SITE1: connection aborted"):
        _applier(client).apply(ops)
    assert [c[1] for c in client.writes] == ["/fabrics/SITE1"]


def test_add_switch_missing_password_is_an_apply_error():
    client = Stub()
    applier = _applier(client)

    def phase_switches():
        raise SystemExit("NXOS_PASSWORD is not set; it is required to add NX-OS switches to fabric SITE1")

    applier.prov.phase_switches = phase_switches  # type: ignore[method-assign]
    ops = [Op("add_switch", "SITE1", "POST", "/fabrics/SITE1/switches", None), Op("put_link", "SITE1", "PUT", "/links/1", {})]
    with pytest.raises(ApplyError, match="add_switch: NXOS_PASSWORD is not set"):
        applier.apply(ops)
    assert client.writes == []


def test_port_put_is_retried_while_the_detach_is_still_in_progress():
    """networkActions/deploy answers 202 before the detach is done; ND keeps refusing the policy-type change until then."""
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    refusal = "HTTP 400 Policy type change from trunkHost to accessHost is not allowed"
    client = Stub(post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows}}, put_errors=[RuntimeError(refusal)] * 3)
    _applier(client).apply([Op("put_interface", "SITE1", "PUT", port, {"i": 1})])
    assert [c[0] for c in client.calls] == ["PUT", "POST", "POST", "POST", "PUT", "PUT", "PUT", "POST", "POST"]


def test_port_put_gives_up_after_the_retry_budget_and_reattaches():
    port = "/fabrics/SITE1/switches/S1/interfaces/Ethernet1%2F5"
    rows = [{"networkName": "N1", "switchId": "S1", "vlanId": 10, "attach": True, "interfaces": [{"interfaceRange": "Ethernet1/5", "mode": "access"}]}]
    client = Stub(post_results={"/fabrics/SITE1/networkAttachments/query": {"attachments": rows}}, put_errors=[RuntimeError("HTTP 400 Policy type change x")] * 50)
    with pytest.raises(ApplyError, match="re-attached"):
        _applier(client).apply([Op("put_interface", "SITE1", "PUT", port, {"i": 1})])
    assert len([c for c in client.calls if c[0] == "PUT"]) == 13  # the first attempt plus TYPE_CHANGE_TRIES after the detach


def _membership_ops():
    return [
        Op("attach", "SITE1", "POST", "/fabrics/SITE1/networkAttachments", {"attachments": []}),
        Op("create_network", "MSD", "POST", "/fabrics/MSD/networks", {"networks": []}),
        Op("put_link", "SITE1", "PUT", "/links/1", {"l": 1}),
        Op("add_member", "MSD", "POST", "/fabrics/MSD/actions/addMembers", {"members": [{"name": "SITE1"}]}),
    ]


def test_apply_with_add_member_deploys_fabrics_then_group_before_any_overlay_op():
    client = Stub()
    topo = _topo()
    assert topo.mode_fabrics == ("SITE1", "SITE2")
    _applier(client).apply(_membership_ops())
    assert [(c[0], c[1]) for c in client.calls if c[0] in ("PUT", "POST") and not c[1].endswith("/query")] == [
        ("POST", "/fabrics/MSD/actions/addMembers"),
        ("PUT", "/links/1"),
        ("POST", "/fabrics/SITE1/actions/configSave"),
        ("POST", "/fabrics/SITE1/actions/deploy"),
        ("POST", "/fabrics/SITE2/actions/configSave"),
        ("POST", "/fabrics/SITE2/actions/deploy"),
        ("POST", "/fabrics/MSD/actions/configSave"),
        ("POST", "/fabrics/MSD/actions/deploy"),
        ("POST", "/fabrics/MSD/networks"),
        ("POST", "/fabrics/SITE1/networkAttachments"),
    ]


def test_apply_without_add_member_keeps_todays_order():
    client = Stub()
    ops = _membership_ops()[:3]
    _applier(client).apply(ops)
    assert [(c[0], c[1]) for c in client.calls] == [("PUT", "/links/1"), ("POST", "/fabrics/MSD/networks"), ("POST", "/fabrics/SITE1/networkAttachments")]


def test_rank_orders_member_add_and_the_ir_put():
    from golden_apply import RANK

    assert RANK["set_role"] < RANK["add_member"] < RANK["clear_link"]
    assert RANK["put_network_ir"] == RANK["attach"] > RANK["create_network"]
    assert RANK["put_network_ir"] < RANK["deploy_network_ir"] < RANK["unpair_tor"]


def test_enable_ir_fix_from_the_drift_applies_the_put_before_the_deploy():
    from dataclasses import replace

    from golden_drift import drift_overlay
    from golden_live import read_live_from_snapshot
    from tests.test_golden_drift import BASE, SNAPSHOTS
    from topology import load

    topo = replace(load(BASE / "topology_nd441_base.yaml"), replication_mode="ingress", mode_fabrics=("SITE1",))
    live = read_live_from_snapshot(SNAPSHOTS / "nd441", topo)
    fix = next(d.fix for d in drift_overlay(topo, live) if d.cls == "networks")
    assert isinstance(fix, list)
    client = Stub()
    _applier(client).apply(list(reversed(fix)))
    assert [(c[0], c[1]) for c in client.calls] == [("PUT", "/fabrics/SITE1/networks/LAB_NET1"), ("POST", "/fabrics/SITE1/networkActions/deploy")]


class RefusingDelete(Stub):
    def __init__(self, refusals, message="DELETE /fabrics/MSD/networks/N -> HTTP 400: network is attached"):
        super().__init__()
        self.refusals = refusals
        self.message = message

    def delete(self, path):
        self.calls.append(("DELETE", path, None))
        if self.refusals:
            self.refusals -= 1
            raise RuntimeError(self.message)
        return None


def test_restore_applier_does_not_retry_a_refused_overlay_delete():
    client = RefusingDelete(1)
    ops = [Op("delete_network", "MSD", "DELETE", "/fabrics/MSD/networks/N", None), Op("delete_vrf", "MSD", "DELETE", "/fabrics/MSD/vrfs/V", None)]
    with pytest.raises(ApplyError, match="HTTP 400"):
        _applier(client).apply(ops)
    assert client.writes == [("DELETE", "/fabrics/MSD/networks/N", None)]


def test_waiting_applier_retries_a_refused_overlay_delete_with_the_detach_budget(monkeypatch):
    import golden_apply

    slept: list = []
    monkeypatch.setattr(golden_apply.time, "sleep", slept.append)
    client = RefusingDelete(2)
    applier = Applier(Provisioner(client, _topo()), _topo(), wait_overlay_deletes=True)
    applier.apply([Op("delete_vrf", "MSD", "DELETE", "/fabrics/MSD/vrfs/V", None)])
    assert [c[1] for c in client.writes] == ["/fabrics/MSD/vrfs/V"] * 3 and slept == [golden_apply.TYPE_CHANGE_WAIT] * 2


@pytest.mark.parametrize("message", ["DELETE /x -> HTTP 404: not found", "DELETE /x -> HTTP 500: boom", "connection aborted"])
def test_waiting_applier_does_not_retry_a_delete_error_that_is_not_a_refusal(monkeypatch, message):
    import golden_apply

    monkeypatch.setattr(golden_apply.time, "sleep", lambda s: pytest.fail("no wait expected"))
    client = RefusingDelete(5, message)
    with pytest.raises(ApplyError):
        Applier(Provisioner(client, _topo()), _topo(), wait_overlay_deletes=True).apply([Op("delete_network", "MSD", "DELETE", "/fabrics/MSD/networks/N", None)])
    assert len(client.writes) == 1


# --- one request per overlay object per fabric (ND 4.2.1: a vPC peer attached or detached alone fails "VPC details not found for Peer") ---


def _att(action, fabric, name, serial, kind="vrf"):
    key = "vrfName" if kind == "vrf" else "networkName"
    item = {key: name, "switchId": serial, "attach": action == "attach"}
    return Op(action, fabric, "POST", f"/fabrics/{fabric}/{kind}Attachments", {"attachments": [item]})


def test_vpc_pair_attaches_of_one_vrf_arrive_as_one_post_with_both_items_in_order():
    client = Stub()
    _applier(client).apply([_att("attach", "SITE1", "LAB", "SN-LE1"), _att("attach", "SITE1", "LAB", "SN-LE2")])
    assert client.writes == [
        (
            "POST",
            "/fabrics/SITE1/vrfAttachments",
            {"attachments": [{"vrfName": "LAB", "switchId": "SN-LE1", "attach": True}, {"vrfName": "LAB", "switchId": "SN-LE2", "attach": True}]},
        )
    ]


def test_detaches_of_one_network_merge_at_the_position_of_the_first():
    client = Stub()
    deploy = Op("deploy_overlay", "SITE1", "POST", "/fabrics/SITE1/networkActions/deploy", {"networkNames": ["N"], "switchIds": ["SN-LE1", "SN-LE2"]})
    _applier(client).apply([_att("detach", "SITE1", "N", "SN-LE1", "network"), deploy, _att("detach", "SITE1", "N", "SN-LE2", "network")])
    assert [(c[1], [i["switchId"] for i in c[2].get("attachments", [])]) for c in client.writes] == [
        ("/fabrics/SITE1/networkAttachments", ["SN-LE1", "SN-LE2"]),
        ("/fabrics/SITE1/networkActions/deploy", []),
    ]


def test_attachments_of_different_objects_fabrics_or_actions_are_not_merged():
    from golden_apply import coalesce_attachments

    ops = [
        _att("attach", "SITE1", "LAB", "SN-LE1"),
        _att("attach", "SITE1", "OTHER", "SN-LE2"),  # another VRF
        _att("attach", "SITE2", "LAB", "SN-S2LE1"),  # another fabric
        _att("attach", "SITE1", "LAB", "SN-LE1", "network"),  # a network of the same name: another path
        _att("detach", "SITE1", "LAB", "SN-BG1"),  # a detach is never merged into an attach
        _att("attach", "SITE1", "LAB", "SN-LE2"),
    ]
    merged = coalesce_attachments(ops)
    assert [(o.action, o.path, [i["switchId"] for i in o.body["attachments"]]) for o in merged] == [
        ("attach", "/fabrics/SITE1/vrfAttachments", ["SN-LE1", "SN-LE2"]),
        ("attach", "/fabrics/SITE1/vrfAttachments", ["SN-LE2"]),
        ("attach", "/fabrics/SITE2/vrfAttachments", ["SN-S2LE1"]),
        ("attach", "/fabrics/SITE1/networkAttachments", ["SN-LE1"]),
        ("detach", "/fabrics/SITE1/vrfAttachments", ["SN-BG1"]),
    ]
    assert coalesce_attachments(merged) == merged  # coalescing twice changes nothing
    assert ops[0].body["attachments"] == [{"vrfName": "LAB", "switchId": "SN-LE1", "attach": True}]  # the input ops are not modified


def test_a_failed_item_in_a_merged_response_raises_naming_the_item():
    bad = {"results": [{"status": "success", "switchId": "SN-LE1"}, {"status": "failed", "switchId": "SN-LE2", "message": "VPC details not found"}]}
    client = Stub(post_results={"/fabrics/SITE1/vrfAttachments": bad})
    with pytest.raises(ApplyError, match="attach POST /fabrics/SITE1/vrfAttachments: item SN-LE2 status 'failed': VPC details not found"):
        _applier(client).apply([_att("attach", "SITE1", "LAB", "SN-LE1"), _att("attach", "SITE1", "LAB", "SN-LE2")])
    assert len(client.writes) == 1


def test_an_item_repeated_across_merged_attach_ops_is_sent_once():
    """Each drifted vPC peer's fix carries both peers, so when both drift the merge sees every item twice."""
    from golden_apply import coalesce_attachments

    def both(first: str, second: str) -> Op:
        items = [{"vrfName": "LAB", "switchId": s, "attach": True} for s in (first, second)]
        return Op("attach", "SITE1", "POST", "/fabrics/SITE1/vrfAttachments", {"attachments": items})

    (merged,) = coalesce_attachments([both("SN-LE1", "SN-LE2"), both("SN-LE2", "SN-LE1"), _att("attach", "SITE1", "LAB", "SN-BG1")])
    assert [i["switchId"] for i in merged.body["attachments"]] == ["SN-LE1", "SN-LE2", "SN-BG1"]


# --- numbered links ND refuses because another link holds the pinned /30 (ND 4.4 allocates in its own order) ---


ALLOCATION_ERROR = 'PUT /links/A -> HTTP 400: {"message":"IP/Subnet allocation failed: 10.14.0.0/30 is allocated to [X/S1_SP1]."}'


def _link_op(link_id, src_ip, dst_ip, fabric="SITE1"):
    body = {"srcSwitchName": "S", "configData": {"policyType": "numbered", "templateInputs": {"srcIp": src_ip, "dstIp": dst_ip, "mtu": 9216}}}
    return Op("put_link", fabric, "PUT", f"/links/{link_id}", body)


def _ips(call):
    inputs = call[2]["configData"]["templateInputs"]
    return call[1], inputs["srcIp"], inputs["dstIp"]


def test_a_refused_link_address_parks_the_unsent_links_on_spare_subnets_then_pins_them():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR)])
    ops = [_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")]

    _applier(client).apply(ops)

    assert [_ips(c) for c in client.writes] == [
        ("/links/A", "10.14.0.2", "10.14.0.1"),  # refused
        ("/links/A", "10.14.0.254", "10.14.0.253"),  # parked, oriented like the pinned body (higher address on the source side)
        ("/links/B", "10.14.0.249", "10.14.0.250"),
        ("/links/A", "10.14.0.2", "10.14.0.1"),
        ("/links/B", "10.14.0.5", "10.14.0.6"),
    ]
    assert client.writes[1][2]["configData"]["templateInputs"]["mtu"] == 9216  # the rest of the body is the pinned one


def test_parking_skips_a_spare_subnet_the_baseline_uses():
    topo = _topo()
    site1 = next(f for f in topo.fabrics if f.name == "SITE1")
    first = site1.links[0]
    taken = type(first)(first.src, first.src_if, first.dst, first.dst_if, "numbered", "10.14.0.253", "10.14.0.254", {})
    object.__setattr__(site1, "links", [*site1.links, taken])

    assert next(spare_link_subnets(topo, "10.14.0.2")) == ("10.14.0.249", "10.14.0.250")
    assert next(spare_link_subnets(_topo(), "10.14.0.2")) == ("10.14.0.253", "10.14.0.254")
    assert next(spare_link_subnets(_topo(), "10.99.7.2")) == ("10.99.7.253", "10.99.7.254")


def test_links_of_another_fabric_or_already_sent_are_not_parked():
    client = Stub(put_errors=[None, RuntimeError(ALLOCATION_ERROR)])
    ops = [_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6"), _link_op("C", "10.24.0.1", "10.24.0.2", fabric="SITE2")]

    _applier(client).apply(ops)

    assert [c[1] for c in client.writes] == ["/links/A", "/links/B", "/links/B", "/links/B", "/links/C"]


def test_a_refused_parking_put_stops_the_restore_naming_the_link():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR), RuntimeError("PUT /links/A -> HTTP 400: no")])

    with pytest.raises(ApplyError, match=r"put_link PUT /links/A: could not park the link on 10\.14\.0\.25[34]"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")])

    assert len(client.writes) == 2


def test_a_link_still_refused_after_parking_raises_instead_of_parking_again():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR), None, RuntimeError(ALLOCATION_ERROR)])

    with pytest.raises(ApplyError, match="IP/Subnet allocation failed"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1")])

    assert len(client.writes) == 3


def test_a_link_error_that_is_not_an_allocation_refusal_is_not_parked():
    client = Stub(put_errors=[RuntimeError("PUT /links/A -> HTTP 500: boom")])

    with pytest.raises(ApplyError, match="boom"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")])

    assert len(client.writes) == 1


def test_a_refused_link_without_numbered_addresses_is_not_parked():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR)])

    with pytest.raises(ApplyError, match="IP/Subnet allocation failed"):
        _applier(client).apply([Op("put_link", "SITE1", "PUT", "/links/A", {"configData": {"policyType": "ebgpVrfLite", "templateInputs": {}}})])

    assert len(client.writes) == 1


def test_a_failure_after_parking_says_which_links_sit_on_spare_subnets_and_how_to_recover():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR), None, None, RuntimeError("PUT /links/A -> HTTP 500: boom")])

    with pytest.raises(ApplyError, match=r"(?s)boom.*parked.*/links/A on 10\.14\.0\.254/10\.14\.0\.253.*/links/B on 10\.14\.0\.249/10\.14\.0\.250.*restore again"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")])


def test_a_later_link_refused_after_parking_also_reports_the_parked_links():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR), None, None, None, RuntimeError(ALLOCATION_ERROR)])

    with pytest.raises(ApplyError, match=r"(?s)/links/B.*allocation failed.*parked.*/links/B on 10\.14\.0\.249"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")])


def test_links_in_two_address_blocks_are_parked_each_in_its_own_block():
    client = Stub(put_errors=[RuntimeError(ALLOCATION_ERROR)])

    _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.1.5", "10.14.1.6"), _link_op("C", "10.14.0.9", "10.14.0.10")])

    parked = [_ips(c) for c in client.writes[1:4]]
    assert parked == [("/links/A", "10.14.0.254", "10.14.0.253"), ("/links/B", "10.14.1.253", "10.14.1.254"), ("/links/C", "10.14.0.249", "10.14.0.250")]


def test_an_allocation_failure_that_does_not_name_a_holder_is_not_parked():
    client = Stub(put_errors=[RuntimeError("PUT /links/A -> HTTP 400: IP/Subnet allocation failed: pool SUBNET exhausted")])

    with pytest.raises(ApplyError, match="exhausted"):
        _applier(client).apply([_link_op("A", "10.14.0.2", "10.14.0.1"), _link_op("B", "10.14.0.5", "10.14.0.6")])

    assert len(client.writes) == 1
