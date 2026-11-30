#!/bin/sh
# nested-vm-host.sh — OPTIONAL one-time bootstrap of nested virtualization
# (KVM/qemu) on a self-hosted Woodpecker docker=true agent host such as
# hetzner-dev, so pipelines can run real VMs inside the agent VM
# (see docs/ci-codeberg.md, "Optional nested VMs (KVM) inside a docker=true
# agent"). Everything here is optional: when the host does not expose
# virtualization extensions (e.g. cloud vCPUs without nested virt), `check`
# exits 3 and the VM pipelines skip cleanly — nothing else on the host
# changes behavior.
#
# Run as root on the agent host:
#   sudo scripts/ci/nested-vm-host.sh setup   # enable KVM + build cds-ci-qemu
#   scripts/ci/nested-vm-host.sh check         # 0 = usable, 3 = unavailable
#
# exit: 0 ok, 2 usage, 3 nested virt unavailable (fail-soft)
set -u

KVM_DEVICE="${KVM_DEVICE:-/dev/kvm}"
CPUINFO="${CPUINFO:-/proc/cpuinfo}"
QEMU_IMAGE="${QEMU_IMAGE:-cds-ci-qemu:latest}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

have_virt_ext() {
    grep -qE '\b(vmx|svm)\b' "$CPUINFO" 2>/dev/null
}

have_kvm() {
    [ -e "$KVM_DEVICE" ] && [ -r "$KVM_DEVICE" ] && [ -w "$KVM_DEVICE" ]
}

check() {
    if ! have_virt_ext; then
        echo "nested-vm-host: no vmx/svm CPU flag in $CPUINFO — host does not expose virtualization extensions"
        return 3
    fi
    if ! have_kvm; then
        echo "nested-vm-host: $KVM_DEVICE missing or not read/writable"
        return 3
    fi
    echo "nested-vm-host: KVM usable ($KVM_DEVICE)"
    return 0
}

setup() {
    if ! have_kvm; then
        # bare metal: plain modprobe; VM without nested=1: retry with nested
        modprobe kvm_intel 2>/dev/null || modprobe kvm_amd 2>/dev/null || true
        if ! have_kvm; then
            echo "nested-vm-host: retrying with nested=1 (host is itself a VM)"
            modprobe -r kvm_intel 2>/dev/null; modprobe -r kvm_amd 2>/dev/null
            modprobe kvm_intel nested=1 2>/dev/null || modprobe kvm_amd nested=1 2>/dev/null || true
        fi
    fi
    check || {
        echo "nested-vm-host: nested virtualization unavailable on this host;"
        echo "  optional VM pipelines (k8s-e2e-vm) will skip. Nothing else is affected."
        return 3
    }
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -qq
        apt-get install -y -qq qemu-system-x86 qemu-utils cloud-image-utils openssh-client curl ca-certificates
    fi
    if command -v docker >/dev/null 2>&1; then
        if ! docker image inspect "$QEMU_IMAGE" >/dev/null 2>&1; then
            echo "nested-vm-host: building $QEMU_IMAGE"
            docker build -t "$QEMU_IMAGE" -f "$SCRIPT_DIR/nested-vm-qemu.Dockerfile" "$SCRIPT_DIR"
        fi
    else
        echo "nested-vm-host: docker CLI not found; cannot build $QEMU_IMAGE (run on the agent host)"
        return 3
    fi
    check
}

case "${1:-}" in
    check) check ;;
    setup) setup ;;
    *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac
