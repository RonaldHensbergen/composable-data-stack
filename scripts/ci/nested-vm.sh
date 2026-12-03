#!/bin/sh
# nested-vm.sh — OPTIONAL nested VMs (qemu) running a small k3s cluster on
# real VMs, started directly inside a Woodpecker step container since #1379
# (no host docker socket, no controller container, no volumes trust): the
# step image installs qemu-system-x86 via apt and runs this script directly.
# KVM (/dev/kvm) is used when present; otherwise qemu falls back to TCG
# software emulation, so the pipeline works on any agent.
#
# All state (disks, seeds, ssh key, pidfiles, kubeconfig) stays under
# --state-dir, which is inside the workflow's own workspace, so parallel
# workflows never collide. Node-to-node traffic uses a shared qemu mcast
# socket network (eth1, static 192.168.127.11+); the step container reaches
# node0's ssh/6443 via user-net hostfwd on 127.0.0.1 ports derived from a
# hash of the state dir (collision-free across workflows).
#
# usage:
#   nested-vm.sh check [--kvm-device /dev/kvm] [--cpuinfo /proc/cpuinfo]
#   nested-vm.sh accel [--kvm-device /dev/kvm] [--cpuinfo /proc/cpuinfo]
#   nested-vm.sh up --state-dir DIR [--nodes 3] [--cpus 2] [--memory 8192]
#                  [--k3s-version v1.33.5+k3s1] [--timeout 600] [--docker]
#                  [--require-kvm]
#                  [--image-url URL --image-sha256 SHA256]
#                  [--kvm-device /dev/kvm] [--cpuinfo /proc/cpuinfo]
#   nested-vm.sh down --state-dir DIR [--purge]
#   nested-vm.sh status --state-dir DIR
#   nested-vm.sh node-ssh --state-dir DIR --node 0   (prints the ssh command)
#
# exit: 0 ok, 2 usage, 3 KVM unavailable (check; up only with --require-kvm),
#       1 other failure
set -u

KVM_DEVICE="/dev/kvm"
CPUINFO="/proc/cpuinfo"
NODES=3
CPUS=2
MEMORY=8192
K3S_VERSION="v1.33.5+k3s1"
TIMEOUT=600
WITH_DOCKER=0
REQUIRE_KVM=0
NODE=0
IMAGE_URL="https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"
# sha256 of the pinned noble-server-cloudimg-amd64.img (2026-11); rotate together with IMAGE_URL
IMAGE_SHA256="0000000000000000000000000000000000000000000000000000000000000000"
STATE_DIR=""
PURGE=0
CMD=""

have_virt_ext() { grep -qE '\b(vmx|svm)\b' "$CPUINFO" 2>/dev/null; }
have_kvm() { [ -e "$KVM_DEVICE" ] && [ -r "$KVM_DEVICE" ] && [ -w "$KVM_DEVICE" ]; }

# accel mode: "kvm" when the device is usable, else "tcg" (software
# emulation — slower, but needs no privileges, so it works in any step
# container; that is what makes the VM pipelines trust-flag-free, #1379)
accel_mode() {
    if have_virt_ext && have_kvm; then echo "kvm"; else echo "tcg"; fi
}

check() {
    if ! have_virt_ext; then
        echo "nested-vm: no vmx/svm in $CPUINFO — nested virt not exposed on this host" >&2
        return 3
    fi
    if ! have_kvm; then
        echo "nested-vm: $KVM_DEVICE missing or not rw — run scripts/ci/nested-vm-host.sh setup on the agent host" >&2
        return 3
    fi
    echo "nested-vm: KVM usable ($KVM_DEVICE)"
    return 0
}

port_base() {
    # deterministic per state dir so parallel workflows get distinct host ports
    h="$(printf '%s' "$(readlink -f "$STATE_DIR" 2>/dev/null || echo "$STATE_DIR")" | sha256sum | cut -c1-8)"
    dec=$((16#$h))
    echo $((22000 + (dec % 2000) * 10))
}

write_seed() {
    # $1 = node dir, $2 = node index, $3 = ssh port
    nd="$1"; i="$2"; sshp="$3"
    ip="192.168.127.$((11 + i))"
    role="agent"
    extra=""
    if [ "$i" -eq 0 ]; then
        role="server"
        extra="--node-ip $ip --flannel-iface eth1 --tls-san $ip"
    else
        extra="--node-ip $ip --flannel-iface eth1"
    fi
    docker_runcmd=""
    if [ "$WITH_DOCKER" -eq 1 ]; then
        # dockerd inside the VM for the compose runtime smoke (the VM is the
        # isolation boundary, so a rootful daemon in the guest is fine)
        docker_runcmd="  - curl -fsSL https://get.docker.com | sh
  - mkdir -p /usr/local/lib/docker/cli-plugins
  - (dockerd > /var/log/dockerd.log 2>&1 &)
  - curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-x86_64
  - chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
  - for i in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done"
    fi
    cat > "$nd/user-data" <<EOF
#cloud-config
hostname: cds-vm-$i
ssh_authorized_keys:
  - $(cat "$STATE_DIR/sshkey.pub")
runcmd:
  - curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION=$K3S_VERSION K3S_TOKEN=$(cat "$STATE_DIR/token") sh -s - $role $extra
$docker_runcmd
EOF
    cat > "$nd/meta-data" <<EOF
instance-id: cds-vm-$i
local-hostname: cds-vm-$i
EOF
    cat > "$nd/network-config" <<EOF
version: 2
ethernets:
  eth0:
    dhcp4: true
  eth1:
    addresses: [$ip/24]
EOF
    cloud-localds "$nd/seed.iso" "$nd/user-data" "$nd/meta-data" "$nd/network-config"
}

up() {
    mode="$(accel_mode)"
    if [ "$mode" = "tcg" ]; then
        if [ "$REQUIRE_KVM" -eq 1 ]; then
            check || return 3
        fi
        echo "nested-vm: KVM unavailable — using TCG software emulation (slower)"
    else
        echo "nested-vm: using KVM ($KVM_DEVICE)"
    fi
    mkdir -p "$STATE_DIR"
    if [ ! -s "$STATE_DIR/sshkey" ]; then
        ssh-keygen -q -t ed25519 -N "" -f "$STATE_DIR/sshkey"
    fi
    base="$(port_base)"
    api_port=$((base + 100))
    token_file="$STATE_DIR/token"
    if [ ! -s "$token_file" ]; then
        if command -v openssl >/dev/null 2>&1; then
            openssl rand -hex 16 > "$token_file"
        else
            od -An -tx1 -N16 /dev/urandom | tr -d ' \n' > "$token_file"; echo >> "$token_file"
        fi
        chmod 600 "$token_file"
    fi
    img="$STATE_DIR/base.img"
    if [ ! -s "$img" ]; then
        echo "nested-vm: downloading base image $IMAGE_URL"
        curl -fSL --retry 3 -o "$img" "$IMAGE_URL" || return 1
    fi
    if [ "$IMAGE_SHA256" != "0000000000000000000000000000000000000000000000000000000000000000" ]; then
        echo "$IMAGE_SHA256  $img" | sha256sum -c - || { echo "nested-vm: base image checksum mismatch" >&2; return 1; }
    else
        echo "nested-vm: WARNING IMAGE_SHA256 is the placeholder; pin it before relying on the image" >&2
    fi
    i=0
    while [ "$i" -lt "$NODES" ]; do
        nd="$STATE_DIR/node$i"
        mkdir -p "$nd"
        [ -s "$nd/disk.qcow2" ] || qemu-img create -f qcow2 -b "$img" -F qcow2 "$nd/disk.qcow2" || return 1
        ssh_port=$((base + i))
        write_seed "$nd" "$i" "$ssh_port" || return 1
        fwd="-netdev user,id=eth0,hostfwd=tcp:127.0.0.1:$ssh_port-:22"
        [ "$i" -eq 0 ] && fwd="$fwd,hostfwd=tcp:127.0.0.1:$api_port-:6443"
        if [ "$mode" = "kvm" ]; then
            accel="-enable-kvm -cpu host"
        else
            accel="-accel tcg,thread=multi -cpu max"
        fi
        # shellcheck disable=SC2086
        qemu-system-x86_64 $accel -machine q35 \
            -smp "$CPUS" -m "$MEMORY" \
            -drive file="$nd/disk.qcow2",if=virtio -cdrom "$nd/seed.iso" \
            $fwd \
            -netdev socket,id=eth1,mcast=239.192.1.1:12345 \
            -device virtio-net-pci,netdev=eth0 -device virtio-net-pci,netdev=eth1 \
            -display none -daemonize -pidfile "$nd/pid" || { echo "nested-vm: qemu failed for node$i" >&2; return 1; }
        echo "nested-vm: node$i up (ssh 127.0.0.1:$ssh_port$( [ "$i" -eq 0 ] && echo ", api 127.0.0.1:$api_port" ))"
        i=$((i + 1))
    done
    # write kubeconfig for node0's API via hostfwd
    cat > "$STATE_DIR/kubeconfig" <<EOF
apiVersion: v1
kind: Config
clusters:
- cluster: {server: "https://127.0.0.1:$api_port", insecure-skip-tls-verify: true}
  name: cds-nested-vm
contexts:
- context: {cluster: cds-nested-vm, user: cds-nested-vm}
  name: cds-nested-vm
current-context: cds-nested-vm
users:
- name: cds-nested-vm
  user: {token: "$(cat "$token_file")"}
EOF
    # wait for the API server
    echo "nested-vm: waiting for k3s API on 127.0.0.1:$api_port (timeout ${TIMEOUT}s)"
    waited=0
    while [ "$waited" -lt "$TIMEOUT" ]; do
        if curl -skf "https://127.0.0.1:$api_port/version" >/dev/null 2>&1; then
            echo "nested-vm: k3s API ready after ${waited}s; kubeconfig at $STATE_DIR/kubeconfig"
            return 0
        fi
        sleep 5; waited=$((waited + 5))
    done
    echo "nested-vm: k3s API did not become ready in ${TIMEOUT}s" >&2
    return 1
}

down() {
    [ -d "$STATE_DIR" ] || { echo "nested-vm: no state dir $STATE_DIR (nothing to do)"; return 0; }
    for pidfile in "$STATE_DIR"/node*/pid; do
        [ -e "$pidfile" ] || continue
        pid="$(cat "$pidfile")"
        kill "$pid" 2>/dev/null && echo "nested-vm: stopped node pid $pid" || true
    done
    if [ "$PURGE" -eq 1 ]; then
        rm -rf "$STATE_DIR"
        echo "nested-vm: purged $STATE_DIR"
    fi
    return 0
}

status() {
    [ -d "$STATE_DIR" ] || { echo "nested-vm: no state dir $STATE_DIR"; return 3; }
    for pidfile in "$STATE_DIR"/node*/pid; do
        [ -e "$pidfile" ] || continue
        pid="$(cat "$pidfile")"
        if kill -0 "$pid" 2>/dev/null; then echo "nested-vm: node $pidfile running (pid $pid)"; else echo "nested-vm: node $pidfile dead (pid $pid)"; fi
    done
    [ -s "$STATE_DIR/kubeconfig" ] && echo "nested-vm: kubeconfig present at $STATE_DIR/kubeconfig"
    return 0
}

node_ssh() {
    # print the ssh command line reaching a node over the user-net hostfwd
    [ -n "$STATE_DIR" ] || { echo "nested-vm: node-ssh needs --state-dir" >&2; exit 2; }
    base="$(port_base)"
    echo "ssh -i $STATE_DIR/sshkey -p $((base + NODE)) -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null ubuntu@127.0.0.1"
}

while [ $# -gt 0 ]; do
    case "$1" in
        check|accel|up|down|status|node-ssh) CMD="$1"; shift; break ;;
        *) echo "nested-vm: unknown command: $1" >&2; sed -n '2,20p' "$0" >&2; exit 2 ;;
    esac
done
[ -n "$CMD" ] || { sed -n '2,20p' "$0" >&2; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --kvm-device) KVM_DEVICE="$2"; shift 2 ;;
        --cpuinfo) CPUINFO="$2"; shift 2 ;;
        --state-dir) STATE_DIR="$2"; shift 2 ;;
        --nodes) NODES="$2"; shift 2 ;;
        --cpus) CPUS="$2"; shift 2 ;;
        --memory) MEMORY="$2"; shift 2 ;;
        --k3s-version) K3S_VERSION="$2"; shift 2 ;;
        --timeout) TIMEOUT="$2"; shift 2 ;;
        --image-url) IMAGE_URL="$2"; shift 2 ;;
        --image-sha256) IMAGE_SHA256="$2"; shift 2 ;;
        --node) NODE="$2"; shift 2 ;;
        --docker) WITH_DOCKER=1; shift ;;
        --require-kvm) REQUIRE_KVM=1; shift ;;
        --purge) PURGE=1; shift ;;
        *) echo "nested-vm: unknown argument: $1" >&2; exit 2 ;;
    esac
done

case "$CMD" in
    check) check ;;
    accel) accel_mode ;;
    up) [ -n "$STATE_DIR" ] || { echo "nested-vm: up needs --state-dir" >&2; exit 2; }; up ;;
    down) [ -n "$STATE_DIR" ] || { echo "nested-vm: down needs --state-dir" >&2; exit 2; }; down ;;
    status) [ -n "$STATE_DIR" ] || { echo "nested-vm: status needs --state-dir" >&2; exit 2; }; status ;;
    node-ssh) node_ssh ;;
esac
