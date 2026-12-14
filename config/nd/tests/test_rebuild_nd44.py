"""rebuild_nd44.py against a scripted command runner: no test runs virsh, a console or reaches an ND."""

from pathlib import Path

import pytest

import rebuild_nd44
from rebuild_nd44 import ConsoleClosed, Rebuild, Redactor, Result, StepFailed, answer_prompts, main

BUILD = "4.4.1.200"
SECRET = "s3cret-Pw"
OK = Result(0, "")


class Runner:
    """Records every command; answers from `script`, a list of (substring of the joined argv, Result or list of Results), first match wins."""

    def __init__(self, script=()):
        self.script = [(key, list(value) if isinstance(value, list) else value) for key, value in script]
        self.calls: list[str] = []
        self.envs: list[dict] = []

    def __call__(self, argv, cwd=None, env=None, log=None):
        line = " ".join(str(a) for a in argv)
        self.calls.append(line)
        self.envs.append(dict(env or {}))
        for key, value in self.script:
            if key in line:
                if isinstance(value, list):
                    return value.pop(0) if len(value) > 1 else value[0]
                return value
        return OK

    def matching(self, text):
        return [c for c in self.calls if text in c]


def _virsh(domains="", retired="shut off", states=None):
    """Script entries for the virsh reads: the defined domains, the retired instance's state and per-domain states."""
    entries = [("domstate nd.4.2.1.10.node1", Result(0, retired + "\n"))]
    for name, state in (states or {}).items():
        entries.append((f"domstate {name}", state if isinstance(state, list) else Result(0, state + "\n")))
    entries.append(("list --all --name", Result(0, domains)))
    return entries


@pytest.fixture
def host(tmp_path):
    (tmp_path / "source" / BUILD).mkdir(parents=True)
    (tmp_path / "source" / BUILD / f"nd-dk9.{BUILD}.qcow2").write_text("image")
    (tmp_path / "install").mkdir()
    (tmp_path / "bootstrap").mkdir()
    (tmp_path / "bootstrap" / "nd_bootstrap_4.4.vnode1.yaml").write_text("clusterConfig: {}\n")
    return tmp_path


def _rebuild(host, runner, **overrides):
    said: list[str] = []
    slept: list[float] = []
    settings = {
        "build": BUILD,
        "run": runner,
        "env": {"ND_USERNAME": "admin", "ND_PASSWORD": SECRET, "NXOS_PASSWORD": "x", "IOSXE_PASSWORD": "y"},
        "repo": Path(rebuild_nd44.__file__).resolve().parents[2],
        "bootstrap_dir": host / "bootstrap",
        "source_root": host / "source",
        "install_root": host / "install",
        "log_dir": host / "logs",
        "live_fabrics": lambda: ["SITE1", "SITE2", "ISN", "CAMPUS1", "MSD"],
        "console": lambda domain, steps, log: None,
        "ui_online": lambda: False,
        "sleep": slept.append,
        "say": said.append,
        "free_bytes": lambda path: 500 * 2**30,
    }
    settings.update(overrides)
    rebuild = Rebuild(**settings)
    rebuild.said, rebuild.slept = said, slept  # type: ignore[attr-defined]
    return rebuild


# ---------------------------------------------------------------- preflight


def test_preflight_passes_on_a_ready_host(host):
    runner = Runner(_virsh("nd.4.3.1.175.node1\nnd.4.2.1.10.node1\nnd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))

    _rebuild(host, runner).preflight()

    assert not [c for c in runner.calls if any(word in c for word in ("shutdown", "destroy", "undefine", "start"))]


@pytest.mark.parametrize(
    "break_it, expected",
    [
        (lambda h: (h / "source" / BUILD / f"nd-dk9.{BUILD}.qcow2").unlink(), f"nd-dk9.{BUILD}.qcow2"),
        (lambda h: (h / "bootstrap" / "nd_bootstrap_4.4.vnode1.yaml").unlink(), "nd_bootstrap_4.4.vnode1.yaml"),
    ],
)
def test_preflight_names_a_missing_file(host, break_it, expected):
    break_it(host)

    with pytest.raises(StepFailed, match=expected):
        _rebuild(host, Runner(_virsh())).preflight()


def test_preflight_reports_every_problem_at_once(host):
    (host / "source" / BUILD / f"nd-dk9.{BUILD}.qcow2").unlink()
    rebuild = _rebuild(host, Runner(_virsh(retired="running")), env={"ND_USERNAME": "admin"})

    with pytest.raises(StepFailed) as failure:
        rebuild.preflight()

    text = str(failure.value)
    assert "nd-dk9" in text and "nd.4.2.1.10.node1" in text and "ND_PASSWORD" in text and "NXOS_PASSWORD" in text


@pytest.mark.parametrize("state", ["running", "paused", "error: failed to get domain"])
def test_preflight_refuses_unless_the_retired_instance_is_shut_off(host, state):
    with pytest.raises(StepFailed, match=r"nd\.4\.2\.1\.10\.node1"):
        _rebuild(host, Runner(_virsh(retired=state))).preflight()


def test_preflight_refuses_when_the_new_build_is_already_defined(host):
    with pytest.raises(StepFailed, match="--from firstboot"):
        _rebuild(host, Runner(_virsh(f"nd.{BUILD}.node1\n"))).preflight()


def test_preflight_refuses_to_wipe_a_fabric_that_is_not_in_the_baseline(host):
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))
    fabrics = lambda: ["SITE1", "PROBE_LANE", "MSD", "PROBE_NX"]  # noqa: E731

    with pytest.raises(StepFailed, match=r"PROBE_LANE, PROBE_NX.*--discard-extra-fabrics"):
        _rebuild(host, runner, live_fabrics=fabrics).preflight()

    _rebuild(host, runner, live_fabrics=fabrics, discard_extra_fabrics=True).preflight()


def test_preflight_refuses_when_the_running_instance_cannot_be_asked(host):
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))

    def unreachable():
        raise RuntimeError(f"login failed for admin/{SECRET}")

    with pytest.raises(StepFailed, match="--discard-extra-fabrics") as failure:
        _rebuild(host, runner, live_fabrics=unreachable).preflight()

    assert SECRET not in str(failure.value)
    _rebuild(host, runner, live_fabrics=unreachable, discard_extra_fabrics=True).preflight()


def test_preflight_refuses_when_an_old_build_is_shut_off_and_cannot_be_asked_for_its_fabrics(host):
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "shut off"}))

    def never():
        raise AssertionError("asked")

    with pytest.raises(StepFailed, match=r"nd\.4\.4\.1\.93\.node1 is not running.*--discard-extra-fabrics"):
        _rebuild(host, runner, live_fabrics=never).preflight()
    _rebuild(host, runner, live_fabrics=never, discard_extra_fabrics=True).preflight()


def test_preflight_treats_a_login_that_exits_as_fabrics_unknown(host):
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))

    def exits():
        raise SystemExit("missing environment variable 'ND_PASSWORD'")

    with pytest.raises(StepFailed, match="--discard-extra-fabrics"):
        _rebuild(host, runner, live_fabrics=exits).preflight()


@pytest.mark.parametrize("root", ["relative/nd", "{source}", "{source}/sub"])
def test_preflight_and_retire_refuse_an_install_root_that_is_relative_or_inside_the_image_store(host, root):
    install = Path(root.format(source=host / "source"))
    rebuild = _rebuild(host, Runner(_virsh()), install_root=install)

    with pytest.raises(StepFailed, match="install root"):
        rebuild.preflight()
    with pytest.raises(StepFailed, match="install root"):
        rebuild.retire()
    assert (host / "source" / BUILD).is_dir()


def test_preflight_counts_the_old_builds_disks_as_space_it_will_get_back(host):
    old = host / "install" / "4.4.1.93"
    old.mkdir()
    (old / "nd-node1-disk2.qcow2").write_bytes(b"x" * 4096)
    runner = Runner(_virsh())

    with pytest.raises(StepFailed, match="free"):
        _rebuild(host, runner, free_bytes=lambda path: 10 * 2**30).preflight()
    _rebuild(host, runner, free_bytes=lambda path: 10 * 2**30, min_free_bytes=10 * 2**30 + 1).preflight()


# ---------------------------------------------------------------- retire


DOMAINS = "nd.4.3.1.175.node1\nnd.4.2.1.10.node1\nnd.4.3.1.44.node1\nnd.4.4.1.93.node1\nnd.4.4.1.93.node2\nxnd.4.4.1.9.node1\n" + f"nd.{BUILD}.node1\n\n"


def test_retire_shuts_down_undefines_and_deletes_only_other_4_4_builds(host):
    for name in ("4.4.1.93", BUILD, "4.3.1.175", "4.4.1.93.bak", "notes"):
        (host / "install" / name).mkdir()
        (host / "install" / name / "nd-node1-disk1.qcow2").write_text("disk")
    states = {"nd.4.4.1.93.node1": [Result(0, "running\n"), Result(0, "running\n"), Result(0, "shut off\n")]}
    runner = Runner(_virsh(DOMAINS, states=states))

    _rebuild(host, runner).retire()

    changes = [c.split("qemu:///system ")[1] for c in runner.calls if any(w in c for w in ("shutdown", "destroy", "undefine"))]
    assert changes == ["shutdown nd.4.4.1.93.node1", "undefine nd.4.4.1.93.node1"]
    assert sorted(p.name for p in (host / "install").iterdir()) == ["4.3.1.175", "4.4.1.200", "4.4.1.93.bak", "notes"]


def test_retire_forces_off_an_instance_that_does_not_shut_down(host):
    still_running = [Result(0, "running\n")] * 32  # the guard, the first look, then 30 polls
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": [*still_running, Result(0, "shut off\n")]}))
    rebuild = _rebuild(host, runner)

    rebuild.retire()

    changes = [c.split("qemu:///system ")[1] for c in runner.calls if any(w in c for w in ("shutdown", "destroy", "undefine"))]
    assert changes == ["shutdown nd.4.4.1.93.node1", "destroy nd.4.4.1.93.node1", "undefine nd.4.4.1.93.node1"]
    assert sum(rebuild.slept) == 300


def test_retire_leaves_the_disks_alone_when_the_instance_cannot_be_powered_off(host):
    (host / "install" / "4.4.1.93").mkdir()
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))

    with pytest.raises(StepFailed, match="still running"):
        _rebuild(host, runner).retire()

    assert not runner.matching("undefine") and (host / "install" / "4.4.1.93").is_dir()


def test_retire_deletes_nothing_when_virsh_cannot_list_the_domains(host):
    (host / "install" / "4.4.1.93").mkdir()
    runner = Runner([("list --all --name", Result(1, "error: failed to connect to the hypervisor")), *_virsh()])

    with pytest.raises(StepFailed, match="failed to connect"):
        _rebuild(host, runner).retire()

    assert (host / "install" / "4.4.1.93").is_dir()


def test_retire_run_alone_still_refuses_a_build_without_an_image_or_a_fabric_outside_the_baseline(host):
    (host / "install" / "4.4.1.93").mkdir()
    runner = Runner(_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "running"}))

    with pytest.raises(StepFailed, match="PROBE_NX"):
        _rebuild(host, runner, live_fabrics=lambda: ["SITE1", "PROBE_NX"]).retire()
    (host / "source" / BUILD / f"nd-dk9.{BUILD}.qcow2").unlink()
    with pytest.raises(StepFailed, match="base image"):
        _rebuild(host, runner).retire()

    assert not [c for c in runner.calls if any(w in c for w in ("shutdown", "destroy", "undefine"))]
    assert (host / "install" / "4.4.1.93").is_dir()


def test_retire_keeps_the_directory_of_a_build_whose_domain_it_did_not_remove(host):
    """A domain that is listed but not undefined by this run (here: the listing changed under us) keeps its disks."""
    (host / "install" / "4.4.1.93").mkdir()
    (host / "install" / "4.4.1.50").mkdir()
    runner = Runner([("undefine nd.4.4.1.93.node1", Result(1, "error: busy")), *_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "shut off"})])

    with pytest.raises(StepFailed, match="busy"):
        _rebuild(host, runner, discard_extra_fabrics=True).retire()

    assert sorted(p.name for p in (host / "install").iterdir()) == ["4.4.1.50", "4.4.1.93"]


def test_retire_with_nothing_left_to_retire_changes_nothing(host):
    (host / "install" / BUILD).mkdir()
    runner = Runner(_virsh("nd.4.3.1.175.node1\n"))

    _rebuild(host, runner).retire()

    assert [c for c in runner.calls if "list --all --name" not in c] == []
    assert (host / "install" / BUILD).is_dir()


def test_retire_deletes_a_leftover_directory_whose_domain_is_already_gone(host):
    (host / "install" / "4.4.1.93").mkdir()
    (host / "install" / "4.4.1.93" / "nd-node1-disk2.qcow2").write_text("disk")

    _rebuild(host, Runner(_virsh(""))).retire()

    assert list((host / "install").iterdir()) == []


def test_retire_stops_before_deleting_disks_when_undefine_fails(host):
    (host / "install" / "4.4.1.93").mkdir()
    runner = Runner([("undefine", Result(1, "error: cannot undefine")), *_virsh("nd.4.4.1.93.node1\n", states={"nd.4.4.1.93.node1": "shut off"})])

    with pytest.raises(StepFailed, match="cannot undefine"):
        _rebuild(host, runner, discard_extra_fabrics=True).retire()

    assert (host / "install" / "4.4.1.93").is_dir()


# ---------------------------------------------------------------- launch, bootstrap, wait, provision, restore


def test_launch_runs_the_launch_script_for_the_build(host):
    runner = Runner()

    _rebuild(host, runner).launch()

    assert runner.calls == [f"bash {Path(rebuild_nd44.__file__).parent / 'nd-4-4-node1.sh'} {BUILD}"]
    assert runner.envs == [{"ND_SOURCE_ROOT": str(host / "source"), "ND_INSTALL_ROOT": str(host / "install")}]
    with pytest.raises(StepFailed, match="already exist"):
        _rebuild(host, Runner([("nd-4-4-node1.sh", Result(1, "nd.x or its disks already exist"))])).launch()


def test_firstboot_answers_with_the_password_and_addresses_and_keeps_the_password_out_of_commands(host):
    seen = {}
    runner = Runner()

    _rebuild(host, runner, console=lambda domain, steps, log: seen.update(domain=domain, steps=steps)).firstboot()

    assert seen["domain"] == f"nd.{BUILD}.node1"
    replies = [reply for _marker, reply in seen["steps"]]
    assert replies.count(SECRET + "\r") == 2 and "10.10.20.10/16\r" in replies and "10.10.0.1\r" in replies
    assert seen["steps"][-1] == ("System UI online", None)
    assert runner.calls == []


def test_firstboot_is_skipped_when_the_ui_already_answers(host):
    def never(domain, steps, log):
        raise AssertionError("console driven")

    rebuild = _rebuild(host, Runner(), console=never, ui_online=lambda: True)

    rebuild.firstboot()

    assert any("already" in line for line in rebuild.said)


def test_a_failed_firstboot_says_to_finish_on_the_console_and_resume_at_bootstrap(host):
    def closes(domain, steps, log):
        raise ConsoleClosed("the console closed while waiting for 'Gateway:'")

    with pytest.raises(StepFailed, match=rf"(?s)Gateway.*virsh -c qemu:///system console nd\.{BUILD}\.node1.*--from bootstrap"):
        _rebuild(host, Runner(), console=closes).firstboot()


@pytest.mark.parametrize("line", ["Cluster bootstrap initiated successfully.", "Bootstrap configuration already sent. Returning."])
def test_bootstrap_succeeds_once_nd_accepted_the_config_even_if_the_poll_reports_failure(host, line):
    runner = Runner([("nd_bootstrap.py", Result(1, f"NdBootstrap.x: {line}\nstage Failed: Operation timed out\n"))])

    _rebuild(host, runner).bootstrap()

    assert runner.calls == ["uv run nd_bootstrap.py nd_bootstrap_4.4.vnode1.yaml --poll-status"]
    assert runner.envs[0] == {"ND_IP4": "10.10.20.10"}


def test_bootstrap_fails_when_nd_refused_the_config(host):
    refused = "NdBootstrap.x: Failed to bootstrap cluster. Status code: 500 : Current virtual profile is not allowed for fresh install"

    with pytest.raises(StepFailed, match="Current virtual profile is not allowed"):
        _rebuild(host, Runner([("nd_bootstrap.py", Result(0, refused))])).bootstrap()


def test_wait_repeats_the_fabrics_phase_while_nd_is_still_activating_services(host):
    busy = Result(1, "POST /fabrics -> HTTP 500: Telemetry Collection service not available")
    runner = Runner([("--phase fabrics", [Result(1, "HTTPSConnectionPool: Read timed out."), busy, busy, OK])])
    rebuild = _rebuild(host, runner)

    rebuild.wait()

    assert len(runner.matching("--phase fabrics")) == 4 and rebuild.slept == [120, 120, 120]
    assert "--topology config/nd/provision/topology_nd441.yaml --nd-ip 10.10.20.10 --replication-mode ingress --phase fabrics" in runner.calls[0]


def test_wait_recognises_the_login_answer_of_a_node_that_is_still_bootstrapping(host):
    booting = Result(1, "login: answered HTTP 200 but not JSON; the API is not ready (node still bootstrapping?)")
    runner = Runner([("--phase fabrics", [booting, Result(1, "('Connection aborted.', RemoteDisconnected('closed'))"), OK])])

    _rebuild(host, runner).wait()

    assert len(runner.calls) == 3


def test_wait_repeats_while_an_internal_service_nd_forwards_the_fabric_to_is_not_deployed_yet(host):
    undeployed = (
        'RuntimeError: PUT /fabrics/SITE1 -> HTTP 500: {"code":500,"description":"","message":"Failed to handle configurations: Failed to make request: '
        'Failed to send request to the internal service: Get \\"https://nae-configservice-svc.cisco-nir.svc.cluster.case.local:11443/api/telemetry/v2/config\\": '
        "dial tcp: lookup nae-configservice-svc.cisco-nir.svc.cluster.case.local on 100.80.0.2:53: no such host"
    )
    runner = Runner([("--phase fabrics", [Result(1, undeployed), OK])])

    _rebuild(host, runner).wait()

    assert len(runner.calls) == 2


def test_wait_judges_by_the_end_of_the_output_not_by_an_earlier_line(host):
    output = "read /fabrics failed (Read timed out.); treating as empty\n" + "log line\n" * 20 + "POST /fabrics -> HTTP 400: bad payload"
    runner = Runner([("--phase fabrics", Result(1, output))])

    with pytest.raises(StepFailed, match="bad payload"):
        _rebuild(host, runner).wait()

    assert len(runner.calls) == 1


def test_wait_stops_on_an_error_it_does_not_recognise(host):
    runner = Runner([("--phase fabrics", Result(1, "POST /fabrics -> HTTP 400: bad payload"))])

    with pytest.raises(StepFailed, match="bad payload"):
        _rebuild(host, runner).wait()

    assert len(runner.calls) == 1


def test_wait_gives_up_after_two_hours(host):
    runner = Runner([("--phase fabrics", Result(1, "Telemetry Collection service not available"))])
    rebuild = _rebuild(host, runner)

    with pytest.raises(StepFailed, match="still not accepting"):
        rebuild.wait()

    assert sum(rebuild.slept) == 7200


def test_provision_runs_the_remaining_phases_in_order_and_stops_at_the_first_failure(host):
    runner = Runner()
    _rebuild(host, runner).provision()
    assert [c.rsplit(" ", 1)[1] for c in runner.calls] == ["msd", "switches", "vpc", "tor", "isn", "overlay", "deploy"]

    failing = Runner([("--phase tor", Result(1, "tor: HTTP 500: boom"))])
    with pytest.raises(StepFailed, match=r"(?s)phase tor.*boom"):
        _rebuild(host, failing).provision()
    assert [c.rsplit(" ", 1)[1] for c in failing.calls] == ["msd", "switches", "vpc", "tor"]


def test_restore_succeeds_only_when_the_drift_check_is_clean(host):
    runner = Runner()
    _rebuild(host, runner).restore()
    assert [c.split("golden.py ")[1].split()[0] for c in runner.calls] == ["restore", "drift"]
    assert "--yes --extras skip" in runner.calls[0]

    with pytest.raises(StepFailed, match="drift"):
        _rebuild(host, Runner([("golden.py drift", Result(1, "2 drift item(s)"))])).restore()
    stopped = Runner([("golden.py restore", Result(4, "apply failed"))])
    with pytest.raises(StepFailed, match="apply failed"):
        _rebuild(host, stopped).restore()
    assert len(stopped.calls) == 1


# ---------------------------------------------------------------- the run and the command line


def test_a_failed_step_stops_the_run_and_names_the_resume_command(host):
    runner = Runner([("--phase vpc", Result(1, "boom")), *_virsh()])
    rebuild = _rebuild(host, runner)

    assert rebuild.execute(["wait", "provision", "restore"]) == 1

    assert not runner.matching("golden.py")
    assert any(f"rebuild_nd44.py {BUILD} --from provision" in line for line in rebuild.said)
    assert rebuild.execute(["launch"]) == 0


def test_an_unexpected_error_in_a_step_still_stops_cleanly_with_the_resume_command(host):
    rebuild = _rebuild(host, Runner(), env={})

    assert rebuild.execute(["firstboot", "bootstrap"]) == 1

    assert any("ND_PASSWORD" in line for line in rebuild.said) and any("--from firstboot" in line for line in rebuild.said)


def test_no_command_line_or_message_ever_carries_the_password(host):
    runner = Runner(_virsh())
    rebuild = _rebuild(host, runner)

    rebuild.execute(list(rebuild_nd44.STEPS))

    assert SECRET not in " ".join(runner.calls) and SECRET not in " ".join(rebuild.said)
    assert all(SECRET not in str(env) for env in runner.envs)


@pytest.mark.parametrize("argv", [[], ["4.3.1.175"], ["4.4.1"], ["4.4.1.93x"], ["4.4.1.93", "--from", "nonsense"], ["4.4.1.93", "--only", "nonsense"]])
def test_a_bad_command_line_is_rejected_before_anything_runs(argv, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(argv)

    assert stopped.value.code == 2


def test_from_and_only_select_the_steps():
    assert rebuild_nd44.select_steps(None, None) == list(rebuild_nd44.STEPS)
    assert rebuild_nd44.select_steps("wait", None) == ["wait", "provision", "restore"]
    assert rebuild_nd44.select_steps(None, "preflight") == ["preflight"]


# ---------------------------------------------------------------- the console


def _console(chunks):
    pending = list(chunks)
    written: list[str] = []
    return (lambda: pending.pop(0) if pending else ""), written.append, written


def test_console_prompts_are_answered_in_order_even_when_split_across_reads():
    read, write, written = _console(["boot...\nPress any key to run fir", "st-boot setup\n", "Admin Password:", " Reenter Admin Password:", "System UI online"])
    steps = [("Press any key to run first-boot", "\r"), ("Admin Password:", "pw\r"), ("Reenter Admin Password:", "pw\r"), ("System UI online", None)]

    answer_prompts(read, write, steps, timeout=60, clock=iter(range(1000)).__next__, pause=lambda seconds: None)

    assert written == ["\r", "pw\r", "pw\r"]


def test_console_timeout_names_the_prompt_and_hides_the_password():
    read, write, _written = _console([f"Admin Password: {SECRET} echoed back\n"])

    with pytest.raises(StepFailed) as failure:
        answer_prompts(read, write, [("Gateway:", "10.10.0.1\r")], timeout=5, clock=iter(range(1000)).__next__, pause=lambda seconds: None, secret=SECRET)

    assert "Gateway:" in str(failure.value) and SECRET not in str(failure.value) and "echoed back" in str(failure.value)


def test_console_that_closes_stops_at_once_naming_the_prompt():
    def read():
        raise ConsoleClosed("virsh console exited: error: The domain is not running")

    with pytest.raises(ConsoleClosed, match="domain is not running"):
        answer_prompts(read, lambda reply: None, [("Gateway:", "x")], timeout=5, clock=iter(range(1000)).__next__, pause=lambda seconds: None)


@pytest.mark.parametrize("pieces", [[f"typed {SECRET} ok"], ["typed s3c", "ret-Pw ok"], ["typed ", *SECRET, " ok"], [f"{SECRET}{SECRET[:4]}", f"{SECRET[4:]} end"]])
def test_the_console_log_never_holds_the_password_however_the_echo_is_split(pieces):
    redactor = Redactor(SECRET)

    written = "".join(redactor.feed(piece) for piece in pieces) + redactor.flush()

    assert SECRET not in written and "****" in written
    assert written.replace("****", SECRET) == "".join(pieces)


def test_redactor_without_a_secret_passes_text_through():
    redactor = Redactor("")

    assert redactor.feed("abc") + redactor.flush() == "abc"


# ---------------------------------------------------------------- the console driver on a real pty, against a stub virsh


def _stub_virsh(tmp_path, monkeypatch, body):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "virsh").write_text("#!/bin/sh\n" + body)
    (tmp_path / "bin" / "virsh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")


def test_the_console_driver_answers_a_prompt_and_logs_without_the_password(tmp_path, monkeypatch):
    echo_in_two_writes = 'printf "Admin Password:"; read typed; printf "you typed s3cret"; sleep 0.3; printf -- "-Pw ok\\nSystem UI online\\n"; sleep 5\n'
    _stub_virsh(tmp_path, monkeypatch, echo_in_two_writes)
    log = tmp_path / "logs" / "firstboot.log"

    rebuild_nd44.drive_console("nd.4.4.1.200.node1", [("Admin Password:", SECRET + "\r"), ("System UI online", None)], log, secret=SECRET, timeout=20)

    text = log.read_text()
    assert SECRET not in text and "you typed ****" in text and "System UI online" in text
    assert log.stat().st_mode & 0o777 == 0o600


def test_the_console_driver_stops_at_once_when_virsh_console_exits(tmp_path, monkeypatch):
    _stub_virsh(tmp_path, monkeypatch, 'echo "error: The domain is not running"; exit 1\n')
    started = rebuild_nd44.time.monotonic()

    with pytest.raises(ConsoleClosed, match="domain is not running"):
        rebuild_nd44.drive_console("nd.4.4.1.200.node1", [("Admin Password:", "x\r")], tmp_path / "firstboot.log", timeout=60)

    assert rebuild_nd44.time.monotonic() - started < 15
