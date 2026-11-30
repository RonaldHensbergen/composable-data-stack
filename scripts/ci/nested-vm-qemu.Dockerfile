# Controller image for scripts/ci/nested-vm.sh: runs qemu (KVM) for the nested
# VMs inside a docker=true Woodpecker agent host. Built once per host by
# scripts/ci/nested-vm-host.sh setup.
FROM debian:bookworm-slim
ARG KUBECTL_VERSION=v1.33.0
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends \
        qemu-system-x86 qemu-utils cloud-image-utils openssh-client \
        curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /usr/local/bin/kubectl "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && chmod +x /usr/local/bin/kubectl
