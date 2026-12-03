"""Tests for the optional nested-VM (KVM/qemu) support:
scripts/ci/nested-vm.sh CLI contract, scripts/ci/nested-vm-host.sh check, and
the .woodpecker/k8s-e2e-vm.yml opt-in guard (manual/cron only, never PR-gating).
No real KVM or docker is needed."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
NESTED_VM = REPO_ROOT / "scripts" / "ci" / "nested-vm.sh"
HOST_BOOT = REPO_ROOT / "scripts" / "ci" / "nested-vm-host.sh"
VM_WORKFLOW = REPO_ROOT / ".woodpecker" / "k8s-e2e-vm.yml"


def run(script, *args, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["sh", str(script), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )


class NestedVmScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.kvm = root / "kvm"
        self.kvm.write_text("")  # stands in for /dev/kvm (rw regular file)
        self.cpu_vmx = root / "cpuinfo-vmx"
        self.cpu_vmx.write_text("processor: 0\nflags: fpu vmx ht\n")
        self.cpu_none = root / "cpuinfo-none"
        self.cpu_none.write_text("processor: 0\nflags: fpu mmx\n")

    def test_usage_exit_2(self):
        r = run(NESTED_VM)
        self.assertEqual(r.returncode, 2)
        r = run(NESTED_VM, "bogus")
        self.assertEqual(r.returncode, 2)

    def test_check_ok(self):
        r = run(NESTED_VM, "check", "--kvm-device", str(self.kvm),
                "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("KVM usable", r.stdout)

    def test_check_no_virt_ext(self):
        r = run(NESTED_VM, "check", "--kvm-device", str(self.kvm),
                "--cpuinfo", str(self.cpu_none))
        self.assertEqual(r.returncode, 3)
        self.assertIn("vmx/svm", r.stderr)

    def test_check_no_kvm_device(self):
        r = run(NESTED_VM, "check", "--kvm-device", str(self.kvm.parent / "nope"),
                "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 3)
        self.assertIn("missing or not rw", r.stderr + r.stdout)

    def test_up_refuses_without_kvm_only_with_require_kvm(self):
        # Since #1379 up falls back to TCG software emulation without KVM, so
        # the VM pipelines need no device/volumes trust; --require-kvm keeps
        # the old fail-loud behavior available.
        state = Path(self.tmp.name) / "state"
        r = run(NESTED_VM, "up", "--state-dir", str(state), "--require-kvm",
                "--kvm-device", str(self.kvm.parent / "nope"),
                "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 3)
        self.assertFalse(state.exists())

    def test_accel_kvm_and_tcg_fallback(self):
        r = run(NESTED_VM, "accel", "--kvm-device", str(self.kvm),
                "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "kvm")
        r = run(NESTED_VM, "accel", "--kvm-device", str(self.kvm.parent / "nope"),
                "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "tcg")
        r = run(NESTED_VM, "accel", "--kvm-device", str(self.kvm),
                "--cpuinfo", str(self.cpu_none))
        self.assertEqual(r.stdout.strip(), "tcg")

    def test_up_requires_state_dir(self):
        r = run(NESTED_VM, "up", "--kvm-device", str(self.kvm), "--cpuinfo", str(self.cpu_vmx))
        self.assertEqual(r.returncode, 2)

    def test_down_idempotent_on_missing_state(self):
        r = run(NESTED_VM, "down", "--state-dir", str(self.kvm.parent / "no-state"))
        self.assertEqual(r.returncode, 0)
        self.assertIn("nothing to do", r.stdout)

    def test_status_missing_state_exit_3(self):
        r = run(NESTED_VM, "status", "--state-dir", str(self.kvm.parent / "no-state"))
        self.assertEqual(r.returncode, 3)

    def test_down_stops_recorded_pids(self):
        state = Path(self.tmp.name) / "state" / "node0"
        state.mkdir(parents=True)
        sleeper = subprocess.Popen(["sleep", "300"])
        self.addCleanup(sleeper.kill)
        (state / "pid").write_text(str(sleeper.pid))
        r = run(NESTED_VM, "down", "--state-dir", str(state.parent))
        self.assertEqual(r.returncode, 0, r.stderr)
        sleeper.wait(timeout=10)
        self.assertIsNotNone(sleeper.returncode)  # terminated by down
        self.assertIn("stopped node pid", r.stdout)


class NestedVmHostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.kvm = root / "kvm"
        self.kvm.write_text("")
        self.cpu_vmx = root / "cpuinfo-vmx"
        self.cpu_vmx.write_text("flags: vmx\n")
        self.cpu_none = root / "cpuinfo-none"
        self.cpu_none.write_text("flags: mmx\n")

    def test_check_ok_and_unavailable(self):
        env = {"KVM_DEVICE": str(self.kvm), "CPUINFO": str(self.cpu_vmx)}
        r = run(HOST_BOOT, "check", env_extra=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        env = {"KVM_DEVICE": str(self.kvm), "CPUINFO": str(self.cpu_none)}
        r = run(HOST_BOOT, "check", env_extra=env)
        self.assertEqual(r.returncode, 3)

    def test_usage_exit_2(self):
        r = run(HOST_BOOT)
        self.assertEqual(r.returncode, 2)


class VmWorkflowGuardTest(unittest.TestCase):
    def test_workflow_is_opt_in_only(self):
        doc = yaml.safe_load(VM_WORKFLOW.read_text())
        when = doc["when"]
        events = set()
        crons = []
        for entry in when:
            if isinstance(entry, str):
                events.add(entry)
            else:
                events.add(entry["event"])
                if entry["event"] == "cron":
                    crons.append(entry["cron"])
        # never gated on push/PR; only manual + the weekly cron
        self.assertNotIn("push", events)
        self.assertNotIn("pull_request", events)
        self.assertEqual(events, {"manual", "cron"})
        self.assertIn("k8s-e2e-vm-weekly", crons)
        # routed to the self-hosted agent for resources, but daemonless since
        # #1379: no host socket mount, qemu runs directly in the step
        self.assertEqual(doc["labels"]["docker"], "true")
        self.assertNotIn("volumes", doc)
        self.assertNotIn("/var/run/docker.sock", VM_WORKFLOW.read_text())
        steps = {s["name"] for s in doc["steps"]}
        self.assertEqual(steps, {"setup-tools", "build-images", "vm-e2e"})
        # the vm-e2e step owns the whole VM lifecycle (qemu hostfwd ports are
        # bound to that container's loopback) and tears down via an EXIT trap
        vm_e2e = next(s for s in doc["steps"] if s["name"] == "vm-e2e")
        commands = "\n".join(vm_e2e["commands"])
        self.assertIn("nested-vm.sh up", commands)
        self.assertIn("trap cleanup EXIT", commands)
        self.assertIn("nested-vm.sh down", commands)
        self.assertIn("vm-compose-smoke.sh", commands)
        self.assertIn("make k3d-e2e", commands)


if __name__ == "__main__":
    unittest.main()
