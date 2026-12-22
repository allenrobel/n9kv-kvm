#!/usr/bin/env bash
#
# Planned shutdown of everything the lab runs on this host, so the host can be
# rebooted or upgraded and both testbeds restarted with their config intact.
#
# Run it on the lab host, as yourself, with the environment sourced:
#
#   source env_prod/env.sh
#   config/lab_shutdown.sh --dry-run     # show what would be stopped, change nothing
#   config/lab_shutdown.sh               # asks once, then shuts down
#
# Steps, in order. A step that fails stops the script before the next one; a
# rerun skips whatever is already down.
#
#   drift       golden.py drift against each running ND 4.4 / 4.3.1 controller.
#               Drift, or a controller that cannot answer, stops here: stopping
#               a testbed that is already off baseline (or mid-test) makes the
#               restart impossible to judge.           Skip with --skip-drift.
#   save        "copy running-config startup-config" on every Nexus 9000v and
#               "write memory" on every IOS-XE VM, over SSH. A device that
#               cannot be saved stops here.            Override with --force.
#   containers  virsh shutdown of every running libvirt-LXC container
#               (destroyed after a minute: they keep no state in memory).
#   domains     virsh shutdown of every running qemu:///system domain (the ND
#               controllers), then wait for "shut off". Never destroyed: if one
#               is still up after --nd-timeout, the script stops and says so.
#   switches    "quit" on the QEMU monitor of every raw-QEMU switch/router
#               (NX-OS and IOS-XE have no power-off; their config is on disk
#               after "save"). A VM that ignores it gets a TERM.
#
# It does not reboot the host and it starts nothing. To bring the lab back,
# relaunch with --reuse-disk (config/nexus9000v/README.md); a launch without
# it rebuilds every disk from the base image.
#
# Needs: NXOS_PASSWORD (and IOSXE_PASSWORD if it differs), virsh, sshpass,
# and uv for the drift step. No root, unless a VM ignores its monitor.
#
# Options:
#   -n, --dry-run        list what each step would do; change nothing
#   -y, --yes            do not ask for confirmation
#       --skip-drift     do not run golden.py drift first
#       --force          go on when a device's config could not be saved
#       --nd-timeout N   seconds to wait for the ND domains (default 900)
#   -h, --help           this text

set -u

REPO=$(cd "$(dirname "$0")/.." && pwd)
PROVISION="$REPO/config/nd/provision"
QEMU_URI=qemu:///system
LXC_URI=lxc:///
POLL=5

DRY_RUN=0
ASSUME_YES=0
SKIP_DRIFT=0
FORCE=0
ND_TIMEOUT=900

usage() { sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        -n|--dry-run) DRY_RUN=1 ;;
        -y|--yes) ASSUME_YES=1 ;;
        --skip-drift) SKIP_DRIFT=1 ;;
        --force) FORCE=1 ;;
        --nd-timeout)
            shift
            case "${1:-}" in ''|*[!0-9]*) echo "--nd-timeout needs a number of seconds" >&2; exit 2 ;; esac
            ND_TIMEOUT=$1
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

say() { echo "[lab_shutdown] $*"; }
die() { echo "[lab_shutdown] ERROR: $*" >&2; exit 1; }

# One line per raw-QEMU lab VM: "<pid> <name> <monitor port> <nxos|iosxe>".
# libvirt's own QEMU processes (-name guest=...) have no telnet monitor and are left to virsh.
raw_vms() {
    ps -eo pid=,args= | awk '
        $2 ~ /qemu-system-x86_64$/ {
            name = ""; port = ""
            for (i = 3; i <= NF; i++) {
                if ($i == "-name") name = $(i + 1)
                if ($i == "-monitor" && $(i + 1) ~ /^telnet:/) { split($(i + 1), m, "[:,]"); port = m[3] }
            }
            if (name == "" || port == "" || name ~ /^guest=/) next
            print $1, name, port, ($0 ~ /product=Nexus9000/ ? "nxos" : "iosxe")
        }' | sort -k2
}

# Running domains of a libvirt URI, one per line. virsh failing is an error, never "none are running".
running_domains() {
    local out
    out=$(virsh -c "$1" list --name --state-running) || die "virsh -c $1 list failed; cannot tell what is running"
    echo "$out" | sed '/^$/d'
}

# The management IP from the device's YAML, or nothing when it has none.
mgmt_ip() {
    local dir file
    for dir in nexus9000v 8000v cat9kv; do
        file="$REPO/config/$dir/$1.yaml"
        if [ -f "$file" ]; then
            awk '$1 == "mgmt_ip:" { sub(/\/.*/, "", $2); print $2; exit }' "$file"
            return
        fi
    done
}

count() { if [ -z "$1" ]; then echo 0; else echo "$1" | wc -l | tr -d ' '; fi; }

# Poll until "$@" prints nothing, at most $1 seconds. Prints what is left; fails if anything is, or if "$@" cannot say.
wait_until_empty() {
    local tries=$(( $1 / POLL + 1 )) left
    shift
    while :; do
        left=$("$@") || { echo "(could not check)"; return 1; }
        [ -z "$left" ] && return 0
        tries=$((tries - 1))
        [ "$tries" -le 0 ] && { echo "$left"; return 1; }
        sleep "$POLL"
    done
}

# ---------------------------------------------------------------- drift ----

step_drift() {
    local domains=$1 domain topology ip rc failed=0
    while read -r domain; do
        case "$domain" in
            nd.4.4.*) topology=topology_nd441.yaml; ip=10.10.20.10 ;;
            nd.4.3.1.*) topology=topology_nd431.yaml; ip=10.10.20.20 ;;
            *) continue ;;
        esac
        if [ "$DRY_RUN" -eq 1 ]; then
            say "drift: would run golden.py drift for $domain ($ip, $topology)"
            continue
        fi
        say "drift: $domain ($ip) against $topology"
        (cd "$REPO" && PATH="$HOME/.local/bin:$PATH" uv run "$PROVISION/golden.py" drift --topology "$PROVISION/$topology" --nd-ip "$ip")
        rc=$?
        if [ "$rc" -ne 0 ]; then
            say "drift: $domain is not at the golden baseline (golden.py drift exit $rc)"
            failed=1
        fi
    done <<EOF
$domains
EOF
    [ "$failed" -eq 0 ] || die "drift found. Repair it (golden.py restore), or rerun with --skip-drift to shut down as is. Nothing was stopped."
}

# ----------------------------------------------------------------- save ----

# Save one device's running config. Prints one result line; the status is the save's.
save_one() {
    local name=$1 kind=$2 ip command expect out
    ip=$(mgmt_ip "$name")
    [ -n "$ip" ] || { echo "$name: no YAML with a mgmt_ip under config/, cannot reach it"; return 1; }
    if [ "$kind" = nxos ]; then
        command="copy running-config startup-config"; expect="Copy complete"; SSHPASS=${NXOS_PASSWORD:-}
    else
        command="write memory"; expect="[OK]"; SSHPASS=${IOSXE_PASSWORD:-${NXOS_PASSWORD:-}}
    fi
    [ -n "$SSHPASS" ] || { echo "$name: no password in the environment (NXOS_PASSWORD / IOSXE_PASSWORD)"; return 1; }
    export SSHPASS
    out=$(sshpass -e ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10 \
        -o PubkeyAuthentication=no "admin@$ip" "$command" 2>&1 </dev/null)
    case "$out" in
        *"$expect"*) echo "$name ($ip): saved"; return 0 ;;
    esac
    echo "$name ($ip): '$command' did not report '$expect': $(echo "$out" | tr -d '\r' | sed '/^$/d' | tail -1)"
    return 1
}

step_save() {
    local vms=$1 results name kind failed
    if [ "$DRY_RUN" -eq 1 ]; then
        while read -r _ name _ kind; do say "save: would save $name ($kind, $(mgmt_ip "$name"))"; done <<EOF
$vms
EOF
        return
    fi
    results=$(mktemp -d) || die "mktemp failed"
    while read -r _ name _ kind; do
        ( save_one "$name" "$kind" > "$results/$name.out"; echo $? > "$results/$name.rc" ) &
    done <<EOF
$vms
EOF
    wait
    failed=""
    while read -r _ name _ kind; do
        say "save: $(cat "$results/$name.out")"
        [ "$(cat "$results/$name.rc")" = 0 ] || failed="$failed $name"
    done <<EOF
$vms
EOF
    rm -rf "$results"
    [ -z "$failed" ] && return
    [ "$FORCE" -eq 1 ] || die "config not saved on:$failed. Fix that, or rerun with --force to stop them anyway. Nothing was stopped."
    say "save: --force: going on although the config was not saved on:$failed"
}

# ----------------------------------------------------- libvirt domains ----

step_containers() {
    local containers=$1 name left
    while read -r name; do
        if [ "$DRY_RUN" -eq 1 ]; then say "containers: would shut down $name"; continue; fi
        say "containers: shutting down $name"
        virsh -c "$LXC_URI" shutdown "$name" >/dev/null || say "containers: virsh shutdown $name failed"
    done <<EOF
$containers
EOF
    [ "$DRY_RUN" -eq 1 ] && return
    left=$(wait_until_empty 60 running_domains "$LXC_URI") && return
    while read -r name; do
        say "containers: $name ignored the shutdown; destroying it"
        virsh -c "$LXC_URI" destroy "$name" >/dev/null
    done <<EOF
$left
EOF
    left=$(wait_until_empty 30 running_domains "$LXC_URI") || die "containers still running: $(echo $left)"
}

step_domains() {
    local domains=$1 name left
    while read -r name; do
        if [ "$DRY_RUN" -eq 1 ]; then say "domains: would shut down $name and wait up to ${ND_TIMEOUT}s"; continue; fi
        say "domains: shutting down $name"
        virsh -c "$QEMU_URI" shutdown "$name" >/dev/null || say "domains: virsh shutdown $name failed"
    done <<EOF
$domains
EOF
    [ "$DRY_RUN" -eq 1 ] && return
    say "domains: waiting up to ${ND_TIMEOUT}s for them to shut off"
    left=$(wait_until_empty "$ND_TIMEOUT" running_domains "$QEMU_URI") ||
        die "still running after ${ND_TIMEOUT}s: $(echo $left). Not destroyed. Look at its console (virsh console), then rerun; the switches were left running."
}

# ------------------------------------------------------------- switches ----

monitor_quit() {
    ( exec 3<>"/dev/tcp/localhost/$1" && printf 'quit\n' >&3 && sleep 1 ) 2>/dev/null
}

step_switches() {
    local vms=$1 pid name port left
    while read -r pid name port _; do
        if [ "$DRY_RUN" -eq 1 ]; then say "switches: would quit $name (pid $pid, monitor port $port)"; continue; fi
        monitor_quit "$port" || say "switches: $name: no answer on monitor port $port"
    done <<EOF
$vms
EOF
    [ "$DRY_RUN" -eq 1 ] && return
    say "switches: sent quit to $(count "$vms") QEMU monitors"
    left=$(wait_until_empty 30 raw_vms) && return
    while read -r pid name _; do
        say "switches: $name (pid $pid) ignored its monitor; sending TERM"
        if [ "$(id -u)" -eq 0 ]; then kill -TERM "$pid"; else sudo -n kill -TERM "$pid"; fi
    done <<EOF
$left
EOF
    left=$(wait_until_empty 30 raw_vms) ||
        die "still running: $(echo "$left" | awk '{ printf "%s(pid %s) ", $2, $1 }'). Stop them as root: kill -TERM <pid>"
}

# ----------------------------------------------------------------- main ----

for tool in virsh ps awk; do command -v "$tool" >/dev/null || die "$tool not found on PATH"; done

VMS=$(raw_vms)
DOMAINS=$(running_domains "$QEMU_URI") || exit 1
CONTAINERS=$(running_domains "$LXC_URI") || exit 1

say "running now: $(count "$VMS") switch/router VMs, $(count "$DOMAINS") libvirt domains, $(count "$CONTAINERS") containers"
if [ -z "$VMS$DOMAINS$CONTAINERS" ]; then
    say "nothing is running; the host can be rebooted"
    exit 0
fi
[ -n "$VMS" ] && say "  VMs:        $(echo "$VMS" | awk '{ printf "%s ", $2 }')"
[ -n "$DOMAINS" ] && say "  domains:    $(echo $DOMAINS)"
[ -n "$CONTAINERS" ] && say "  containers: $(echo $CONTAINERS)"

if [ "$DRY_RUN" -eq 0 ]; then
    if [ -n "$VMS" ]; then command -v sshpass >/dev/null || die "sshpass not found on PATH (needed to save the configs)"; fi
    if [ "$ASSUME_YES" -eq 0 ]; then
        [ -t 0 ] || die "not a terminal: pass --yes to shut down without asking"
        printf '[lab_shutdown] Shut all of this down? [y/N] '
        read -r answer
        case "$answer" in y|Y|yes) ;; *) say "nothing was stopped"; exit 1 ;; esac
    fi
fi

if [ "$SKIP_DRIFT" -eq 0 ] && [ -n "$DOMAINS" ]; then step_drift "$DOMAINS"; fi
[ -n "$VMS" ] && step_save "$VMS"
[ -n "$CONTAINERS" ] && step_containers "$CONTAINERS"
[ -n "$DOMAINS" ] && step_domains "$DOMAINS"
[ -n "$VMS" ] && step_switches "$VMS"

if [ "$DRY_RUN" -eq 1 ]; then
    say "dry run: nothing was changed"
    exit 0
fi
say "all down. The host can be rebooted. Relaunch the switches with --reuse-disk."
