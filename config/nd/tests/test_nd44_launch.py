"""nd-4-4-node1.sh against stub virsh / qemu-img / virt-install: no test touches libvirt."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "nd-4-4-node1.sh"
BUILD = "4.4.1.200"

VIRSH = """#!/bin/sh
echo "virsh $*" >> "$STUB/calls"
case "$*" in
  *"domstate nd.4.2.1.10.node1"*) cat "$STUB/retired_state";;
  *"dominfo "*) for last; do :; done; [ -e "$STUB/defined_$last" ] || exit 1;;
  *"list --name --state-running"*) cat "$STUB/running";;
esac
"""
RECORDER = """#!/bin/sh
echo "$(basename "$0") $*" >> "$STUB/calls"
[ -e "$STUB/fail_$(basename "$0")" ] && exit 1
for arg; do case "$arg" in */install/*.qcow2) touch "$arg";; esac; done
exit 0
"""


@pytest.fixture
def host(tmp_path):
    """A fake lab host: stub binaries first on PATH, a base image for BUILD, the retired 4.2.1 shut off, nothing running."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("virsh", VIRSH), ("qemu-img", RECORDER), ("virt-install", RECORDER)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "source" / BUILD).mkdir(parents=True)
    (tmp_path / "source" / BUILD / f"nd-dk9.{BUILD}.qcow2").write_text("image")
    (tmp_path / "install").mkdir()
    (tmp_path / "retired_state").write_text("shut off\n")
    (tmp_path / "running").write_text("nd.4.3.1.175.node1\n\n")
    (tmp_path / "calls").write_text("")
    return tmp_path


def _run(host, *args):
    env = {
        **os.environ,
        "PATH": f"{host / 'bin'}:{os.environ['PATH']}",
        "STUB": str(host),
        "ND_SOURCE_ROOT": str(host / "source"),
        "ND_INSTALL_ROOT": str(host / "install"),
    }
    done = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30, check=False)
    calls = (host / "calls").read_text().splitlines()
    return done, [c for c in calls if c.startswith(("qemu-img", "virt-install"))]


def test_a_fresh_host_creates_both_disks_and_defines_the_domain_for_the_build(host):
    done, created = _run(host, BUILD)

    assert done.returncode == 0, done.stdout + done.stderr
    assert [c.split()[0] for c in created] == ["qemu-img", "qemu-img", "virt-install"]
    assert f"-b {host}/source/{BUILD}/nd-dk9.{BUILD}.qcow2 {host}/install/{BUILD}/nd-node1-disk1.qcow2" in created[0]
    assert created[1].endswith(f"{host}/install/{BUILD}/nd-node1-disk2.qcow2 3072G")
    assert f"--name nd.{BUILD}.node1 " in created[2] and "--vcpus 32 --ram 131072" in created[2] and "--connect qemu:///system" in created[2]


@pytest.mark.parametrize("args", [[], ["4.3.1.175"], ["4.4.1"], ["4.4.1.93; rm -rf x"], ["4.4.1.93", "extra"]])
def test_a_missing_or_malformed_build_is_a_usage_error(host, args):
    done, created = _run(host, *args)

    assert done.returncode == 2 and "usage:" in done.stdout + done.stderr
    assert created == []


def test_a_build_without_a_base_image_is_refused(host):
    done, created = _run(host, "4.4.1.201")

    assert done.returncode == 1 and "nd-dk9.4.4.1.201.qcow2" in done.stdout
    assert created == []


@pytest.mark.parametrize("state", ["running", "paused", "error: failed to connect to the hypervisor"])
def test_it_refuses_unless_the_retired_instance_is_exactly_shut_off(host, state):
    (host / "retired_state").write_text(state + "\n")

    done, created = _run(host, BUILD)

    assert done.returncode == 1 and "nd.4.2.1.10.node1" in done.stdout
    assert created == []


def test_it_refuses_while_another_4_4_build_is_running(host):
    (host / "running").write_text("nd.4.3.1.175.node1\nnd.4.4.1.93.node1\n")

    done, created = _run(host, BUILD)

    assert done.returncode == 1 and "nd.4.4.1.93.node1" in done.stdout
    assert created == []


def test_it_refuses_to_run_over_a_defined_domain(host):
    (host / f"defined_nd.{BUILD}.node1").write_text("")

    done, created = _run(host, BUILD)

    assert done.returncode == 1 and "already exist" in done.stdout
    assert created == []


@pytest.mark.parametrize("disk", ["nd-node1-disk1.qcow2", "nd-node1-disk2.qcow2"])
def test_it_refuses_to_run_over_existing_disks(host, disk):
    (host / "install" / BUILD).mkdir()
    (host / "install" / BUILD / disk).write_text("precious")

    done, created = _run(host, BUILD)

    assert done.returncode == 1 and created == []
    assert (host / "install" / BUILD / disk).read_text() == "precious"


@pytest.mark.parametrize("failing, ran", [("qemu-img", ["qemu-img"]), ("virt-install", ["qemu-img", "qemu-img", "virt-install"])])
def test_a_failed_create_leaves_nothing_behind_so_the_launch_can_be_repeated(host, failing, ran):
    (host / f"fail_{failing}").write_text("")

    done, created = _run(host, BUILD)

    assert done.returncode == 1 and [c.split()[0] for c in created] == ran
    assert not (host / "install" / BUILD).exists()
