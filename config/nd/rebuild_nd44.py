#!/usr/bin/env python3
"""Rebuild the ND 4.4 testbed (10.10.20.10) from a new development build.

ND 4.4 dev builds cannot be upgraded in place: each is a new qcow2 under /iso1/nd/beta/<build>/ that is installed from scratch. This runs
the whole sequence on the lab host, from "new image on disk" to "zero drift from topology_nd441.yaml":

    source env_prod/env.sh
    uv run config/nd/rebuild_nd44.py 4.4.1.NNN                      # every step
    uv run config/nd/rebuild_nd44.py 4.4.1.NNN --from provision     # resume at a step
    uv run config/nd/rebuild_nd44.py 4.4.1.NNN --only preflight     # one step

Steps: preflight, retire, launch, firstboot, bootstrap, wait, provision, restore. `retire` shuts down, undefines and DELETES THE DISKS of
every other ND 4.4 build (Allen's standing decision, 2026-12-04: the base image under /iso1/nd/beta/ is the way back). It never touches the
retired nd.4.2.1.10.node1, ND 4.3.1 or anything under /iso1. The admin password is read from $ND_PASSWORD and is never put on a command
line or in a log. Each step's output goes to a log file under ~/tmp/nd44-rebuild/<build>/; a failed step prints the command to resume.
"""

from __future__ import annotations

import argparse
import importlib
import os
import pty
import re
import select
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

import yaml

STEPS = ("preflight", "retire", "launch", "firstboot", "bootstrap", "wait", "provision", "restore")
PHASES_AFTER_FABRICS = ("msd", "switches", "vpc", "tor", "isn", "overlay", "deploy")
BUILD_RE = re.compile(r"4\.4\.\d+\.\d+")
DOMAIN_RE = re.compile(r"nd\.(4\.4\.\d+\.\d+)\.node1")
ND_IP = "10.10.20.10"  # every 4.4 build takes this management address (and 10.10.20.10/16, gateway 10.10.0.1, at first boot)
RETIRED = "nd.4.2.1.10.node1"  # shares 10.10.20.10 and the persistent IPs with every 4.4 build; must stay shut off
LIBVIRT = ("virsh", "-c", "qemu:///system")
BOOTSTRAP_CONFIG = "nd_bootstrap_4.4.vnode1.yaml"
# nd_bootstrap.py prints one of these once ND has taken the config. Its status poll can then still report "Failed" (the Kubernetes stage
# timed out at 900 s on 4.4.1.93 while the install carried on and completed), so the poll result is not what decides this step.
BOOTSTRAP_ACCEPTED = ("Cluster bootstrap initiated successfully.", "Bootstrap configuration already sent.")
# What `provision.py --phase fabrics` answers while a new install is still coming up or activating services (about 25 minutes on 4.4.1.93).
# Only the end of the output is searched: an earlier log line that mentions a timeout must not turn a real failure into a two-hour wait.
NOT_READY = (
    "Telemetry Collection service not available",
    # 4.4.1.111, minutes after the install completed: PUT /fabrics/<name> -> HTTP 500 "...Failed to send request to the internal service: Get
    # https://nae-configservice-svc...: no such host". The service ND forwards the fabric to is not deployed yet.
    "Failed to send request to the internal service",
    "the API is not ready",
    "timed out",
    "Connection refused",
    "Connection aborted",
    "Max retries exceeded",
    "HTTP 502",
    "HTTP 503",
    "HTTP 504",
)
NOT_READY_TAIL_LINES = 5
WAIT_SECONDS = 120
WAIT_TRIES = 61  # the first try plus 60 waits: two hours
SHUTDOWN_POLL_SECONDS = 10
SHUTDOWN_POLLS = 30
MIN_FREE_BYTES = 100 * 2**30  # 4.4.1.93's sparse 3 TB data disk held 36 GB once the testbed was provisioned
REQUIRED_ENV = ("ND_USERNAME", "ND_PASSWORD", "NXOS_PASSWORD", "IOSXE_PASSWORD")
PINGS = """Container pings need root on the lab host; run them to check the data plane:
  nsc() { init=$(pgrep -P "$(pgrep -f "libvirt_lxc --name $1" | head -1)" | head -1); nsenter -t "$init" -n "${@:2}"; }
  for c in S1_H1 S2_H1; do nsc $c ping -c3 -W2 192.0.1.1 | tail -1; done
  nsc S2_H1 ping -c4 -W2 192.0.1.171"""


class StepFailed(RuntimeError):
    """A step could not finish; the run stops and names the step to resume from."""


class ConsoleClosed(StepFailed):
    """The serial console ended (virsh console exited) before the prompts were all answered."""


class Redactor:
    """Hides a secret in text that arrives in pieces (a console echo can split it anywhere): `feed` returns what is safe to write now and
    holds back a tail that could still be the start of the secret; `flush` returns the rest."""

    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.held = ""

    def feed(self, text: str) -> str:
        if not self.secret:
            return text
        data = (self.held + text).replace(self.secret, "****")
        keep = next((n for n in range(min(len(self.secret) - 1, len(data)), 0, -1) if self.secret.startswith(data[-n:])), 0)
        self.held = data[len(data) - keep :]  # noqa: E203 (black)
        return data[: len(data) - keep]

    def flush(self) -> str:
        held, self.held = self.held, ""
        return held


@dataclass(frozen=True)
class Result:
    code: int
    out: str


class Runner(Protocol):
    def __call__(self, argv: list[str], cwd: Path | None = None, env: Mapping[str, str] | None = None, log: Path | None = None) -> Result: ...


Console = Callable[[str, list[tuple[str, str | None]], Path], None]


def _tail(text: str, lines: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def _tree_bytes(root: Path) -> int:
    """Disk space the files under `root` occupy (allocated blocks: the data disk is sparse)."""
    return sum(p.lstat().st_blocks * 512 for p in root.rglob("*") if p.is_file() and not p.is_symlink())


@dataclass
class Rebuild:
    build: str
    run: Runner
    env: Mapping[str, str]
    repo: Path
    bootstrap_dir: Path
    source_root: Path
    install_root: Path
    log_dir: Path
    live_fabrics: Callable[[], list[str]]
    console: Console
    ui_online: Callable[[], bool]
    sleep: Callable[[float], Any] = time.sleep
    say: Callable[[str], Any] = print
    free_bytes: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free
    min_free_bytes: int = MIN_FREE_BYTES
    nd_ip: str = ND_IP
    mgmt_cidr: str = "10.10.20.10/16"
    gateway: str = "10.10.0.1"
    topology: str = "config/nd/provision/topology_nd441.yaml"
    replication_mode: str = "ingress"
    discard_extra_fabrics: bool = False

    @property
    def domain(self) -> str:
        return f"nd.{self.build}.node1"

    # -- helpers -------------------------------------------------------------------------------------------
    def _log(self, name: str) -> Path:
        return self.log_dir / f"{name}.log"

    def _virsh(self, *args: str) -> Result:
        return self.run([*LIBVIRT, *args])

    def _state(self, domain: str) -> str:
        """The libvirt state of `domain`, or virsh's error text when it cannot say."""
        return self._virsh("domstate", domain).out.strip()

    def _defined(self) -> list[str]:
        """Every defined domain. A virsh that cannot answer is an error, never "there are none": disks are deleted on this answer."""
        listed = self._virsh("list", "--all", "--name")
        if listed.code != 0:
            raise StepFailed(f"virsh could not list the domains:\n{_tail(listed.out)}")
        return listed.out.split()

    def _other_builds(self) -> list[str]:
        """Defined domains of other ND 4.4 builds. The name must match exactly: nd.4.3.1.44.node1 or a node2 is never one of them."""
        return [name for name in self._defined() if DOMAIN_RE.fullmatch(name) and name != self.domain]

    def _other_build_dirs(self) -> list[Path]:
        if not self.install_root.is_dir():
            return []
        return sorted(p for p in self.install_root.iterdir() if p.is_dir() and not p.is_symlink() and BUILD_RE.fullmatch(p.name) and p.name != self.build)

    @property
    def _image(self) -> Path:
        return self.source_root / self.build / f"nd-dk9.{self.build}.qcow2"

    def _destruction_problems(self) -> list[str]:
        """Why the previous build must not be retired yet. Checked by preflight and again by retire itself, so that `--from retire` or
        `--only retire` cannot delete a working instance for a build that cannot be installed, or wipe someone else's fabrics."""
        problems: list[str] = []
        root, source = self.install_root, self.source_root
        if not root.is_absolute() or root == source or source in root.parents:
            problems.append(f"install root {root} must be an absolute path outside the image store {source}: retire deletes build directories under it")
        if not self._image.is_file():
            problems.append(f"base image {self._image} does not exist")
        if self.discard_extra_fabrics:
            return problems
        others = self._other_builds()
        running = [name for name in others if self._state(name) != "shut off"]
        stopped = [name for name in others if name not in running]
        if stopped:
            problems.append(f"{', '.join(stopped)} is not running, so its fabrics cannot be checked; pass --discard-extra-fabrics to delete it as it is")
        if running:
            problems.extend(self._extra_fabric_problems(running))
        return problems

    def _baseline_fabrics(self) -> set[str]:
        data = yaml.safe_load((self.repo / self.topology).read_text(encoding="utf-8"))
        return {entry["name"] for key in ("fabrics", "fabric_groups") for entry in data.get(key) or []}

    def _tool(self, script: str, *args: str, log: str) -> Result:
        argv = ["uv", "run", f"config/nd/provision/{script}", *args]
        return self.run(argv, cwd=self.repo, log=self._log(log))

    def _topology_args(self) -> list[str]:
        return ["--topology", self.topology, "--nd-ip", self.nd_ip]

    def _phase(self, phase: str) -> Result:
        return self._tool("provision.py", *self._topology_args(), "--replication-mode", self.replication_mode, "--phase", phase, log=f"provision-{phase}")

    # -- steps ---------------------------------------------------------------------------------------------
    def preflight(self) -> None:
        """Everything that would make a later step fail or destroy something it should not, reported together. Changes nothing."""
        problems = self._destruction_problems()
        if not (self.bootstrap_dir / BOOTSTRAP_CONFIG).is_file():
            problems.append(f"{self.bootstrap_dir / BOOTSTRAP_CONFIG} does not exist (pull the nd-bootstrap checkout, or pass --bootstrap-dir)")
        missing = [name for name in REQUIRED_ENV if not self.env.get(name)]
        if missing:
            problems.append(f"environment variable(s) not set: {', '.join(missing)} (source env_prod/env.sh first)")
        retired = self._state(RETIRED)
        if retired != "shut off":
            problems.append(f"{RETIRED} shares {self.nd_ip} with every 4.4 build and is not shut off (state: {retired})")
        if self.domain in self._defined():
            problems.append(f"{self.domain} is already defined: resume with --from firstboot (or a later step), or undefine it and delete its disks by hand")
        if self.install_root.is_dir():
            reclaim = sum(_tree_bytes(path) for path in self._other_build_dirs())
            free = self.free_bytes(self.install_root) + reclaim
            if free < self.min_free_bytes:
                problems.append(f"{self.install_root}: {free / 2**30:.0f} GiB free after retiring the old build, need {self.min_free_bytes / 2**30:.0f} GiB")
        else:
            problems.append(f"install root {self.install_root} is not a directory")
        if problems:
            raise StepFailed("\n".join(f"- {p}" for p in problems))
        self.say(f"preflight: ok ({self.domain} from {self._image})")

    def _extra_fabric_problems(self, running: list[str]) -> list[str]:
        """The rebuild deletes every fabric on the running instance. One that is not in the baseline belongs to someone else's work
        (a PROBE_* fabric of the ansible-nd session): stop unless told to go ahead."""
        try:
            extra = sorted(set(self.live_fabrics()) - self._baseline_fabrics())
        except (Exception, SystemExit) as exc:  # pylint: disable=broad-exception-caught  # any failure to ask (the client exits on a bad login) means unknown
            return [f"cannot list the fabrics on {', '.join(running)} ({type(exc).__name__}); pass --discard-extra-fabrics to rebuild anyway"]
        if not extra:
            return []
        return [f"{', '.join(running)} has fabric(s) that are not in the baseline: {', '.join(extra)}; pass --discard-extra-fabrics to delete them with it"]

    def retire(self) -> None:
        """Shut down, undefine and delete the disks of every other ND 4.4 build. Safe to repeat after a partial failure. A build's
        directory is deleted only when its domain is gone: never defined, or undefined by this run after it was seen shut off."""
        problems = self._destruction_problems()
        if problems:
            raise StepFailed("\n".join(f"- {p}" for p in problems))
        defined = self._defined()
        for domain in (name for name in defined if DOMAIN_RE.fullmatch(name) and name != self.domain):
            if self._state(domain) != "shut off":
                self.say(f"retire: shutting down {domain}")
                self._virsh("shutdown", domain)
                for _ in range(SHUTDOWN_POLLS):
                    self.sleep(SHUTDOWN_POLL_SECONDS)
                    if self._state(domain) == "shut off":
                        break
                else:
                    self.say(f"retire: {domain} did not shut down in {SHUTDOWN_POLLS * SHUTDOWN_POLL_SECONDS} s; powering it off (its disks are deleted next)")
                    self._virsh("destroy", domain)
                    state = self._state(domain)
                    if state != "shut off":
                        raise StepFailed(f"{domain} is still running after virsh destroy (state: {state}); it was not undefined and its disks were left alone")
            self.say(f"retire: undefining {domain}")
            undefined = self._virsh("undefine", domain)
            if undefined.code != 0:
                raise StepFailed(f"virsh undefine {domain} failed; its disks were left alone:\n{_tail(undefined.out)}")
        for path in self._other_build_dirs():
            self.say(f"retire: deleting {path}")
            shutil.rmtree(path)

    def launch(self) -> None:
        script = str(Path(__file__).resolve().parent / "nd-4-4-node1.sh")
        roots = {"ND_SOURCE_ROOT": str(self.source_root), "ND_INSTALL_ROOT": str(self.install_root)}
        launched = self.run(["bash", script, self.build], env=roots, log=self._log("launch"))
        if launched.code != 0:
            raise StepFailed(f"the launch script failed (it removes what it created, so launch can be repeated):\n{_tail(launched.out)}")

    def firstboot(self) -> None:
        """Answer the console's first-boot prompts. Takes 10-20 minutes: the node unpacks itself before the first prompt. The prompts
        appear once, so this step cannot be repeated blindly: it is skipped when the UI already answers, and a failure part-way says
        to finish on the console by hand."""
        if self.ui_online():
            self.say(f"firstboot: https://{self.nd_ip} already answers, so first boot was done; nothing to do")
            return
        password = self.env["ND_PASSWORD"]
        steps: list[tuple[str, str | None]] = [
            ("Press any key to run first-boot", "\r"),
            ("Press Enter to manually bootstrap", "\r"),
            ("Admin Password:", password + "\r"),
            ("Reenter Admin Password:", password + "\r"),
            ("IP Address/Mask:", self.mgmt_cidr + "\r"),
            ("Gateway:", self.gateway + "\r"),
            ("Is Cluster Leader?", "Y\r"),
            ("Re-enter config?", "N\r"),
            ("System UI online", None),
        ]
        try:
            self.console(self.domain, steps, self._log("firstboot"))
        except StepFailed as exc:
            by_hand = f"{' '.join(LIBVIRT)} console {self.domain}"
            raise StepFailed(
                f"{exc}\nThe first-boot prompts appear only once. Finish them by hand ({by_hand}; admin password, {self.mgmt_cidr}, gateway {self.gateway}, "
                f"cluster leader Y) until 'System UI online', then: uv run config/nd/rebuild_nd44.py {self.build} --from bootstrap"
            ) from exc

    def bootstrap(self) -> None:
        argv = ["uv", "run", "nd_bootstrap.py", BOOTSTRAP_CONFIG, "--poll-status"]
        done = self.run(argv, cwd=self.bootstrap_dir, env={"ND_IP4": self.nd_ip}, log=self._log("bootstrap"))
        if not any(marker in done.out for marker in BOOTSTRAP_ACCEPTED):
            raise StepFailed(f"ND did not accept the bootstrap configuration:\n{_tail(done.out)}")
        self.say("bootstrap: ND accepted the configuration" + ("" if done.code == 0 else " (the status poll did not end cleanly; the wait step decides)"))

    def wait(self) -> None:
        """Create the fabrics, repeating while ND is still installing or activating services."""
        for attempt in range(1, WAIT_TRIES + 1):
            tried = self._phase("fabrics")
            if tried.code == 0:
                return
            ending = _tail(tried.out, NOT_READY_TAIL_LINES)
            reason = next((text for text in NOT_READY if text in ending), None)
            if reason is None:
                raise StepFailed(f"phase fabrics failed for a reason that waiting will not fix:\n{_tail(tried.out)}")
            if attempt < WAIT_TRIES:
                self.say(f"wait: ND is not ready ({reason}); trying again in {WAIT_SECONDS} s ({attempt}/{WAIT_TRIES - 1})")
                self.sleep(WAIT_SECONDS)
        raise StepFailed(f"ND is still not accepting fabrics after {(WAIT_TRIES - 1) * WAIT_SECONDS // 60} minutes:\n{_tail(tried.out)}")

    def provision(self) -> None:
        for phase in PHASES_AFTER_FABRICS:
            self.say(f"provision: phase {phase}")
            done = self._phase(phase)
            if done.code != 0:
                raise StepFailed(f"phase {phase} failed (exit {done.code}):\n{_tail(done.out)}")

    def restore(self) -> None:
        restored = self._tool("golden.py", "restore", *self._topology_args(), "--yes", "--extras", "skip", log="restore")
        if restored.code != 0:
            raise StepFailed(f"golden.py restore failed (exit {restored.code}):\n{_tail(restored.out)}")
        drift = self._tool("golden.py", "drift", *self._topology_args(), log="drift")
        if drift.code != 0:
            raise StepFailed(f"the testbed still has drift from the baseline (golden.py drift exit {drift.code}):\n{_tail(drift.out, 30)}")
        self.say(f"restore: zero drift from {self.topology}")

    # -- the run -------------------------------------------------------------------------------------------
    def execute(self, steps: list[str]) -> int:
        for step in steps:
            self.say(f"=== {step} === (logs: {self.log_dir})")
            try:
                getattr(self, step)()
            except (StepFailed, OSError, KeyError) as exc:
                reason = exc if isinstance(exc, StepFailed) else f"{type(exc).__name__}: {exc}"
                self.say(f"{step} FAILED:\n{reason}")
                self.say(f"Once fixed, resume with: uv run config/nd/rebuild_nd44.py {self.build} --from {step}")
                return 1
        if steps and steps[-1] == "restore":
            self.say(f"ND {self.build} is rebuilt at zero drift. Tell the ansible-nd session the new build number.\n{PINGS}")
        return 0


# ---------------------------------------------------------------- the real host


def run_command(argv: list[str], cwd: Path | None = None, env: Mapping[str, str] | None = None, log: Path | None = None) -> Result:
    """Run a command to completion with stdout and stderr combined, appending them to `log` as they arrive."""
    sink = None
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        sink = log.open("a", encoding="utf-8")
        sink.write(f"\n$ {' '.join(argv)}\n")
    lines: list[str] = []
    try:
        with subprocess.Popen(argv, cwd=cwd, env={**os.environ, **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.append(line)
                if sink is not None:
                    sink.write(line)
                    sink.flush()
        return Result(proc.returncode, "".join(lines))
    except OSError as exc:
        return Result(127, f"{argv[0]}: {exc}")
    finally:
        if sink is not None:
            sink.close()


def answer_prompts(
    read: Callable[[], str],
    write: Callable[[str], Any],
    steps: list[tuple[str, str | None]],
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    pause: Callable[[float], Any] = time.sleep,
    secret: str = "",
    say: Callable[[str], Any] = lambda text: None,
) -> None:
    """Wait for each prompt in `steps` in turn and send its reply (None: just wait for the text). `read` returns the next console output,
    "" when there is none yet. One `timeout` covers the whole exchange; on timeout the last console text is reported with `secret` hidden."""
    deadline = clock() + timeout
    seen = ""
    for marker, reply in steps:
        while marker not in seen:
            if clock() > deadline:
                tail = seen[-600:].replace(secret, "****") if secret else seen[-600:]
                raise StepFailed(f"timed out waiting for the console prompt {marker!r}; last console output:\n{tail}")
            seen += read()
        seen = seen.split(marker, 1)[1]
        say(f"console: saw {marker!r}")
        if reply is not None:
            pause(1)
            write(reply)


def drive_console(domain: str, steps: list[tuple[str, str | None]], log: Path, secret: str = "", timeout: float = 2400) -> None:
    """Attach to the domain's serial console in a pty and answer the prompts. The console text goes to `log` (mode 0600) with `secret`
    hidden even when its echo arrives split across reads. A console that closes early is an error at once, not a wait for the timeout."""
    log.parent.mkdir(parents=True, exist_ok=True)
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execvp("virsh", [*LIBVIRT, "console", domain, "--force"])
        finally:
            os._exit(127)  # exec failed: never fall back into a second copy of this program
    redactor = Redactor(secret)
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as sink:
        recent = ""

        def read() -> str:
            nonlocal recent
            ready, _, _ = select.select([fd], [], [], 5)
            if not ready:
                return ""
            try:
                data = os.read(fd, 65536)
            except OSError:
                data = b""
            if not data:
                raise ConsoleClosed(f"virsh console {domain} closed; its last output:\n{_tail(Redactor(secret).feed(recent))}")
            text = data.decode(errors="replace")
            recent = (recent + text)[-2000:]
            sink.write(redactor.feed(text))
            sink.flush()
            return text

        try:
            answer_prompts(read, lambda reply: os.write(fd, reply.encode()), steps, timeout, secret=secret, say=print)
        finally:
            sink.write(redactor.flush())
            try:
                os.write(fd, b"\x1d")  # ^] leaves the console
            except OSError:
                pass
            os.close(fd)
            for _ in range(50):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, 15)
                os.waitpid(pid, 0)


def ui_answers(nd_ip: str) -> bool:
    """True when something answers HTTPS on the management address, which only happens once first boot has configured it."""
    try:
        with socket.create_connection((nd_ip, 443), timeout=5):
            return True
    except OSError:
        return False


def nd_fabrics(nd_ip: str) -> list[str]:
    """Names of the fabrics and fabric groups on the running ND."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "provision"))
    nd_client = importlib.import_module("nd_client")  # config/nd/provision is not a package; the path is added just above
    client = nd_client.NDClient(nd_client.NDCredentials.from_env(nd_ip))
    client.login()
    rows = client.paged("/fabrics", "fabrics") + client.paged("/fabrics", "fabrics", {"category": "fabricGroup"})
    return [row["name"] for row in rows if row.get("name")]


def select_steps(first: str | None, only: str | None) -> list[str]:
    if only is not None:
        return [only]
    return list(STEPS[STEPS.index(first) :]) if first is not None else list(STEPS)  # noqa: E203 (black)


def _build(value: str) -> str:
    if not BUILD_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not an ND 4.4 build number such as 4.4.1.93")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild the ND 4.4 testbed from a new development build.", epilog=f"Steps: {', '.join(STEPS)}")
    parser.add_argument("build", type=_build, help="the build to install, e.g. 4.4.1.93; its image must be in /iso1/nd/beta/<build>/")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--from", dest="first", choices=STEPS, help="resume at this step")
    which.add_argument("--only", choices=STEPS, help="run just this step")
    parser.add_argument("--discard-extra-fabrics", action="store_true", help="rebuild even if the running instance has fabrics that are not in the baseline")
    parser.add_argument("--bootstrap-dir", type=Path, default=Path.home() / "repos" / "nd-bootstrap", help="the nd-bootstrap checkout")
    args = parser.parse_args(argv)

    secret = os.environ.get("ND_PASSWORD", "")
    rebuild = Rebuild(
        build=args.build,
        run=run_command,
        env=os.environ,
        repo=Path(__file__).resolve().parents[2],
        bootstrap_dir=args.bootstrap_dir,
        source_root=Path("/iso1/nd/beta"),
        install_root=Path("/iso2/nd"),
        log_dir=Path.home() / "tmp" / "nd44-rebuild" / args.build,
        live_fabrics=lambda: nd_fabrics(ND_IP),
        console=lambda domain, steps, log: drive_console(domain, steps, log, secret=secret),
        ui_online=lambda: ui_answers(ND_IP),
        discard_extra_fabrics=args.discard_extra_fabrics,
    )
    return rebuild.execute(select_steps(args.first, args.only))


if __name__ == "__main__":
    sys.exit(main())
