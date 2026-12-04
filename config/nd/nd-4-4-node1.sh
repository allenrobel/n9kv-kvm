#!/usr/bin/env bash
#
# Install a Nexus Dashboard (ND) 4.4 development build using QEMU/KVM.
#
# usage: nd-4-4-node1.sh <build>      e.g. nd-4-4-node1.sh 4.4.1.93
#
# 4.4 builds cannot be upgraded in place: each one is a new qcow2 under /iso1/nd/beta/<build>/ installed from scratch. Every build takes the
# same addresses (10.10.20.10; data on BR_ND_DATA_12, 192.168.12.0/24; persistent data IPs 192.168.12.20-.22, persistent mgmt 10.10.20.60-.62),
# so only one may run at a time. rebuild_nd44.py runs this script as its `launch` step.
ND_VERSION=$1
if [ $# -ne 1 ] || ! [[ "$ND_VERSION" =~ ^4\.4\.[0-9]+\.[0-9]+$ ]]; then
    echo "usage: $(basename "$0") <build>      e.g. $(basename "$0") 4.4.1.93"
    exit 2
fi
ND_NODE=node1
ND_SOURCE_DIR=${ND_SOURCE_ROOT:-/iso1/nd/beta}/$ND_VERSION
ND_IMAGE=nd-dk9.$ND_VERSION.qcow2
ND_NAME=nd.$ND_VERSION.$ND_NODE
ND_INSTALL_DIR=${ND_INSTALL_ROOT:-/iso2/nd}/$ND_VERSION
ND_MGMT_NET=outside
ND_DATA_NET=BR_ND_DATA_12
ND_DISK1_IMAGE=nd-$ND_NODE-disk1.qcow2
ND_DISK2_IMAGE=nd-$ND_NODE-disk2.qcow2
echo "ND_SOURCE_DIR: $ND_SOURCE_DIR"
echo "ND_IMAGE: $ND_IMAGE"
echo "ND_INSTALL_DIR: $ND_INSTALL_DIR"
if [ ! -f "$ND_SOURCE_DIR/$ND_IMAGE" ]; then
    echo "Base image $ND_SOURCE_DIR/$ND_IMAGE does not exist."
    exit 1
fi
# This instance takes over the addresses of the retired nd.4.2.1.10.node1 (10.10.20.10 and the persistent IPs): the two must never run together.
# Anything but "shut off" refuses, including a virsh that cannot answer.
ND_RETIRED=nd.4.2.1.10.node1
ND_RETIRED_STATE=$(virsh -c qemu:///system domstate $ND_RETIRED 2>&1)
if [ "$ND_RETIRED_STATE" != "shut off" ]; then
    echo "$ND_RETIRED shares 10.10.20.10 with $ND_NAME and is not shut off (state: $ND_RETIRED_STATE)."
    echo "Shut it down first: virsh -c qemu:///system shutdown $ND_RETIRED"
    exit 1
fi
# Another 4.4 build holds the same addresses too.
if ! ND_RUNNING=$(virsh -c qemu:///system list --name --state-running); then
    echo "virsh could not list the running domains; not launching."
    exit 1
fi
ND_OTHER_RUNNING=$(echo "$ND_RUNNING" | grep -E '^nd\.4\.4\.[0-9]+\.[0-9]+\.node1$' | grep -vx "$ND_NAME" | tr '\n' ' ')
if [ -n "$ND_OTHER_RUNNING" ]; then
    echo "Another ND 4.4 build is running and shares 10.10.20.10 with $ND_NAME: $ND_OTHER_RUNNING"
    echo "Retire it first (rebuild_nd44.py does this in its retire step)."
    exit 1
fi
# This script creates the instance from scratch. Never run it over an existing one: qemu-img create would replace its disks with empty images.
if virsh -c qemu:///system dominfo $ND_NAME >/dev/null 2>&1 || [ -e $ND_INSTALL_DIR/$ND_DISK1_IMAGE ] || [ -e $ND_INSTALL_DIR/$ND_DISK2_IMAGE ]; then
    echo "$ND_NAME or its disks in $ND_INSTALL_DIR already exist. To start it: config/nd/start-nd-4-4-node1 $ND_VERSION"
    echo "To rebuild it from scratch, first: virsh -c qemu:///system undefine $ND_NAME && rm -r $ND_INSTALL_DIR"
    exit 1
fi
# From here on a failure removes what this run created, so the launch can simply be repeated.
ND_CREATED_DIR=no
[ -d $ND_INSTALL_DIR ] || ND_CREATED_DIR=yes
give_up() {
    echo "$1 failed; removing the disks this run created."
    rm -f $ND_INSTALL_DIR/$ND_DISK1_IMAGE $ND_INSTALL_DIR/$ND_DISK2_IMAGE
    [ $ND_CREATED_DIR = yes ] && rmdir $ND_INSTALL_DIR
    exit 1
}
mkdir -p $ND_INSTALL_DIR || exit 1
qemu-img create -f qcow2 -F qcow2 -b $ND_SOURCE_DIR/$ND_IMAGE $ND_INSTALL_DIR/$ND_DISK1_IMAGE || give_up "qemu-img create (boot disk)"
# ND 4.4 refuses to bootstrap the "app" virtual profile (16 vCPU / 64 GB / 550 GB) that earlier scripts used:
# "Current virtual profile is not allowed for fresh install". This is the "data" profile: 32 vCPU / 128 GB / 3 TB.
# The data disk is sparse; the volume holding ND_INSTALL_DIR is smaller than 3 TB, so watch its free space.
qemu-img create -f qcow2 $ND_INSTALL_DIR/$ND_DISK2_IMAGE 3072G || give_up "qemu-img create (data disk)"
# No sudo: members of the libvirt group can define system domains, so the script can be run unattended.
virt-install --connect qemu:///system --name $ND_NAME \
    --vcpus 32 --ram 131072 --osinfo linux2020 \
    --graphics none \
    --disk path=$ND_INSTALL_DIR/$ND_DISK1_IMAGE \
    --disk path=$ND_INSTALL_DIR/$ND_DISK2_IMAGE \
    --network bridge:$ND_MGMT_NET,model=virtio,address.type=pci,address.domain=0,address.bus=0,address.slot=3 \
    --network bridge=$ND_DATA_NET,virtualport_type=openvswitch,model=virtio,address.type=pci,address.domain=0,address.bus=0,address.slot=4 \
    --noautoconsole --import || give_up "virt-install"

echo "Nexus Dashboard $ND_NAME installation started. Use 'virsh list' to check status."
echo "You will need to access the console to complete the setup."
echo "  'virsh console $ND_NAME'"
echo "Management network: $ND_MGMT_NET"
echo "Data network: $ND_DATA_NET"
echo "Image path: $ND_INSTALL_DIR/$ND_DISK1_IMAGE"
echo "Data disk path: $ND_INSTALL_DIR/$ND_DISK2_IMAGE"
echo "Installation may take some time. Monitor progress with 'virsh console $ND_NAME'."
