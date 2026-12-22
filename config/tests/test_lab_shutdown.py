"""lab_shutdown.sh against stub ps / virsh / sshpass / uv / sudo and a fake QEMU monitor: no test touches a lab."""

import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "lab_shutdown.sh"

PS = """#!/bin/sh
cat "$STUB/ps"
"""
VIRSH = """#!/bin/sh
echo "virsh $*" >> "$STUB/calls"
case "$2" in qemu*) state="$STUB/qemu_running";; *) state="$STUB/lxc_running";; esac
case "$3" in
  list) [ -e "$STUB/virsh_broken" ] && exit 1; cat "$state";;
  shutdown) [ -e "$STUB/ignores_shutdown_$4" ] || { grep -vx "$4" "$state" > "$state.new"; mv "$state.new" "$state"; };;
  destroy) grep -vx "$4" "$state" > "$state.new"; mv "$state.new" "$state";;
esac
exit 0
"""
SSHPASS = """#!/bin/sh
for last; do :; done
for arg; do case "$arg" in admin@*) ip=${arg#admin@};; esac; done
echo "save $ip $last" >> "$STUB/calls"
[ -e "$STUB/unreachable_$ip" ] && { echo "ssh: connect to host $ip port 22: No route to host"; exit 255; }
case "$last" in copy*) echo "Copy complete.";; write*) echo "Building configuration..."; echo "[OK]";; esac
"""
UV = """#!/bin/sh
for last; do :; done
echo "drift $last" >> "$STUB/calls"
[ -e "$STUB/drift_$last" ] && exit 1
exit 0
"""
SUDO = """#!/bin/sh
echo "sudo $*" >> "$STUB/calls"
for last; do :; done
grep -v "^$last " "$STUB/ps" > "$STUB/ps.new"; mv "$STUB/ps.new" "$STUB/ps"
"""
SLEEP = "#!/bin/sh\nexit 0\n"

N9KV = "{pid} qemu-system-x86_64 -smbios type=1,manufacturer=Cisco,product=Nexus9000,serial=1 -enable-kvm -monitor telnet:localhost:{port},server,nowait -name {name}"
IOSXE = "{pid} qemu-system-x86_64 -enable-kvm -machine type=pc,accel=kvm -monitor telnet:localhost:{port},server,nowait -name {name}"
LIBVIRT_ND = "900 /usr/bin/qemu-system-x86_64 -name guest=nd.4.4.1.111.node1,debug-threads=on -S -monitor unix:/run/x.sock"


class Monitors:
    """Fake QEMU monitors: a VM that is sent "quit" leaves the stub ps listing, as a real QEMU process exits."""

    def __init__(self, stub: Path):
        self.stub = stub
        self.servers: list[socket.socket] = []

    def listen(self) -> int:
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen()
        self.servers.append(server)
        port = server.getsockname()[1]
        threading.Thread(target=self._serve, args=(server, port), daemon=True).start()
        return port

    def _serve(self, server: socket.socket, port: int) -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            if b"quit" in conn.recv(64):
                with (self.stub / "calls").open("a") as calls:
                    calls.write(f"quit {port}\n")
                listing = self.stub / "ps"
                listing.write_text("".join(line for line in listing.read_text().splitlines(keepends=True) if f"localhost:{port}," not in line))

    def close(self) -> None:
        for server in self.servers:
            server.close()


@pytest.fixture
def monitors(tmp_path):
    """The fake QEMU monitors of the lab's VMs; closing them makes every VM ignore its monitor."""
    fakes = Monitors(tmp_path)
    yield fakes
    fakes.close()


@pytest.fixture
def lab(tmp_path, monitors):
    """A fake lab host with one Nexus switch, one router, one campus leaf, both ND domains and two containers running."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("ps", PS), ("virsh", VIRSH), ("sshpass", SSHPASS), ("uv", UV), ("sudo", SUDO), ("sleep", SLEEP)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    ports = {name: monitors.listen() for name in ("S1_LE1", "WAN1", "C1_LE1")}
    lines = [
        N9KV.format(pid=101, port=ports["S1_LE1"], name="S1_LE1"),
        IOSXE.format(pid=102, port=ports["WAN1"], name="WAN1"),
        IOSXE.format(pid=103, port=ports["C1_LE1"], name="C1_LE1"),
        LIBVIRT_ND,
        "950 bash -c ps -eo pid=,args= | grep qemu-system-x86_64 -monitor telnet:localhost:1,server -name DECOY",
    ]
    (tmp_path / "ps").write_text("\n".join(lines) + "\n")
    (tmp_path / "qemu_running").write_text("nd.4.4.1.111.node1\nnd.4.3.1.185.node1\n\n")
    (tmp_path / "lxc_running").write_text("S1_H1\nS3_H1\n\n")
    (tmp_path / "calls").write_text("")
    return tmp_path


def _run(lab, *args):
    env = {**os.environ, "PATH": f"{lab / 'bin'}:{os.environ['PATH']}", "STUB": str(lab), "NXOS_PASSWORD": "x", "HOME": str(lab)}
    env.pop("IOSXE_PASSWORD", None)
    done = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60, check=False, stdin=subprocess.DEVNULL)
    calls = [c for c in (lab / "calls").read_text().splitlines() if " list " not in c]
    return done, calls


def _still_running(lab):
    return [line.split(" -name ")[1] for line in (lab / "ps").read_text().splitlines() if "product=Nexus9000" in line or "type=pc" in line]


def test_a_shutdown_saves_then_stops_containers_then_nd_then_the_switches(lab):
    done, calls = _run(lab, "--yes")

    assert done.returncode == 0, done.stdout + done.stderr
    kinds = [c.split()[0] if not c.startswith("virsh") else f"virsh {c.split()[2].split(':')[0]} {c.split()[3]}" for c in calls]
    assert kinds == ["drift"] * 2 + ["save"] * 3 + ["virsh lxc shutdown"] * 2 + ["virsh qemu shutdown"] * 2 + ["quit"] * 3
    assert sorted(c for c in calls if c.startswith("save")) == [
        "save 192.168.12.112 write memory",
        "save 192.168.12.151 copy running-config startup-config",
        "save 192.168.12.181 write memory",
    ]
    assert _still_running(lab) == []
    assert "all down" in done.stdout


def test_drift_is_checked_against_each_controllers_own_address_and_topology(lab):
    _, calls = _run(lab, "--yes")

    assert [c for c in calls if c.startswith("drift")] == ["drift 10.10.20.10", "drift 10.10.20.20"]


def test_a_dry_run_changes_nothing(lab):
    done, calls = _run(lab, "--dry-run")

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == []
    assert _still_running(lab) == ["S1_LE1", "WAN1", "C1_LE1"]
    assert "would quit S1_LE1 (pid 101" in done.stdout and "would shut down nd.4.3.1.185.node1" in done.stdout
    assert "DECOY" not in done.stdout and "guest=" not in done.stdout


def test_drift_stops_the_shutdown_before_anything_is_touched(lab):
    (lab / "drift_10.10.20.20").write_text("")

    done, calls = _run(lab, "--yes")

    assert done.returncode == 1
    assert [c.split()[0] for c in calls] == ["drift", "drift"]
    assert "--skip-drift" in done.stderr


def test_skip_drift_shuts_down_without_asking_nd(lab):
    done, calls = _run(lab, "--yes", "--skip-drift")

    assert done.returncode == 0, done.stdout + done.stderr
    assert not [c for c in calls if c.startswith("drift")]
    assert _still_running(lab) == []


def test_a_device_that_cannot_be_saved_stops_the_shutdown_before_anything_is_stopped(lab):
    (lab / "unreachable_192.168.12.112").write_text("")

    done, calls = _run(lab, "--yes", "--skip-drift")

    assert done.returncode == 1
    assert "config not saved on: WAN1" in done.stderr
    assert not [c for c in calls if "shutdown" in c or c.startswith("quit")]
    assert _still_running(lab) == ["S1_LE1", "WAN1", "C1_LE1"]


def test_force_stops_a_device_whose_config_could_not_be_saved(lab):
    (lab / "unreachable_192.168.12.112").write_text("")

    done, _ = _run(lab, "--yes", "--skip-drift", "--force")

    assert done.returncode == 0, done.stdout + done.stderr
    assert _still_running(lab) == []


def test_an_nd_that_does_not_shut_off_is_never_destroyed_and_the_switches_stay_up(lab):
    (lab / "ignores_shutdown_nd.4.3.1.185.node1").write_text("")

    done, calls = _run(lab, "--yes", "--skip-drift", "--nd-timeout", "10")

    assert done.returncode == 1
    assert "nd.4.3.1.185.node1" in done.stderr and "Not destroyed" in done.stderr
    assert not [c for c in calls if "destroy nd." in c or c.startswith("quit")]
    assert _still_running(lab) == ["S1_LE1", "WAN1", "C1_LE1"]


def test_a_container_that_ignores_the_shutdown_is_destroyed(lab):
    (lab / "ignores_shutdown_S3_H1").write_text("")

    done, calls = _run(lab, "--yes", "--skip-drift")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "virsh -c lxc:/// destroy S3_H1" in calls and "virsh -c lxc:/// destroy S1_H1" not in calls


def test_a_vm_that_ignores_its_monitor_is_sent_term(lab, monitors):
    monitors.close()

    done, calls = _run(lab, "--yes", "--skip-drift")

    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(c for c in calls if c.startswith("sudo")) == ["sudo -n kill -TERM 101", "sudo -n kill -TERM 102", "sudo -n kill -TERM 103"]
    assert _still_running(lab) == []


def test_without_a_terminal_it_refuses_to_shut_down_unless_told_yes(lab):
    done, calls = _run(lab)

    assert done.returncode == 1
    assert "--yes" in done.stderr
    assert calls == []


def test_a_virsh_that_cannot_list_is_an_error_not_an_empty_lab(lab):
    (lab / "virsh_broken").write_text("")

    done, calls = _run(lab, "--yes")

    assert done.returncode == 1
    assert "cannot tell what is running" in done.stderr
    assert calls == []


def test_a_host_with_nothing_running_is_ready_to_reboot(lab):
    (lab / "ps").write_text("")
    (lab / "qemu_running").write_text("\n")
    (lab / "lxc_running").write_text("\n")

    done, calls = _run(lab, "--yes")

    assert done.returncode == 0
    assert "nothing is running" in done.stdout
    assert calls == []


@pytest.mark.parametrize("args", [["--bogus"], ["--nd-timeout"], ["--nd-timeout", "soon"]])
def test_a_bad_argument_is_a_usage_error(lab, args):
    done, calls = _run(lab, *args)

    assert done.returncode == 2
    assert calls == []
