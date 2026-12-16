#!/usr/bin/env bash
#
# Install a Nexus Dashboard (ND) 4.3.1.185 instance using QEMU/KVM.
#
# 4.3.1.185 replaced 4.3.1.175 on the ND 4.3.1 testbed (10.10.20.20) on 2026-12-16. It was installed from scratch from the qcow2 (an in-place
# upgrade from .175 is supported, but needs the upgrade ISO, which was not on the lab host), then provisioned from topology_nd431.yaml.
# It took the addresses .175 had; nd.4.3.1.175.node1 and its disks were deleted once this one was verified.
ND_VERSION=4.3.1.185
ND_NODE=node1
ND_SOURCE_DIR=${ND_SOURCE_ROOT:-/iso1/nd/prod}/$ND_VERSION
ND_IMAGE=nd-dk9.$ND_VERSION.qcow2
ND_NAME=nd.$ND_VERSION.$ND_NODE
ND_INSTALL_DIR=${ND_INSTALL_ROOT:-/iso2/nd}/$ND_VERSION
ND_MGMT_NET=outside
# ND 4.3.1 testbed: mgmt 10.10.20.20/16; data on Vlan14 (192.168.14.14/24); persistent data IPs 192.168.14.30-.32, persistent mgmt 10.10.20.60-.62
ND_DATA_NET=BR_ND_DATA_14
ND_DISK1_IMAGE=nd-$ND_NODE-disk1.qcow2
ND_DISK2_IMAGE=nd-$ND_NODE-disk2.qcow2
echo "ND_SOURCE_DIR: $ND_SOURCE_DIR"
echo "ND_IMAGE: $ND_IMAGE"
echo "ND_INSTALL_DIR: $ND_INSTALL_DIR"
if [ ! -f "$ND_SOURCE_DIR/$ND_IMAGE" ]; then
    echo "Base image $ND_SOURCE_DIR/$ND_IMAGE does not exist."
    exit 1
fi
# Every ND 4.3.1 build takes 10.10.20.20 and the same persistent IPs: refuse while another one runs, or when virsh cannot say.
if ! ND_RUNNING=$(virsh -c qemu:///system list --name --state-running); then
    echo "virsh could not list the running domains; not launching."
    exit 1
fi
ND_OTHER_RUNNING=$(echo "$ND_RUNNING" | grep -E '^nd\.4\.3\.1\.[0-9]+\.node1$' | grep -vx "$ND_NAME" | tr '\n' ' ')
if [ -n "$ND_OTHER_RUNNING" ]; then
    echo "Another ND 4.3.1 build is running and shares 10.10.20.20 with $ND_NAME: $ND_OTHER_RUNNING"
    echo "Shut it down first: virsh -c qemu:///system shutdown <name>"
    exit 1
fi
# This script creates the instance from scratch. Never run it over an existing one: qemu-img create would replace its disks with empty images.
if virsh -c qemu:///system dominfo $ND_NAME >/dev/null 2>&1 || [ -e $ND_INSTALL_DIR/$ND_DISK1_IMAGE ] || [ -e $ND_INSTALL_DIR/$ND_DISK2_IMAGE ]; then
    echo "$ND_NAME or its disks in $ND_INSTALL_DIR already exist. To start it: config/nd/start-nd-4-3-1-185-node1"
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
qemu-img create -f qcow2 $ND_INSTALL_DIR/$ND_DISK2_IMAGE 500G || give_up "qemu-img create (data disk)"
# Same sizing as 4.3.1.175 (16 vCPU / 96 GB / 500 GB). No sudo: members of the libvirt group can define system domains.
virt-install --connect qemu:///system --name $ND_NAME \
    --vcpus 16 --ram 96000 --osinfo linux2020 \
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
