import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TALOS_TF = (ROOT / "talos.tf").read_text()
COMMANDS_TFTPL = (ROOT / "templates" / "talosctl_commands.sh.tftpl").read_text()
SYNC_TFTPL = (ROOT / "templates" / "talos_synchronize_manifests.sh.tftpl").read_text()
TIME_SYNC_TFTPL = (ROOT / "templates" / "talos_time_sync.sh.tftpl").read_text()


class ManifestSynchronizationConfigurationTests(unittest.TestCase):
    def test_sync_is_not_gated_by_plan_time_cluster_state(self):
        sync_block = TALOS_TF.split(
            'resource "terraform_data" "synchronize_manifests" {', 1
        )[1].split(
            '###############################################################################', 1
        )[0]

        self.assertNotIn("cluster_initialized", sync_block)
        self.assertIn("talos_machine_bootstrap.this", sync_block)
        self.assertIn('sha1(jsonencode(local.talos_inline_manifests))', sync_block)
        self.assertIn('sha1(jsonencode(local.talos_manifests))', sync_block)

    def test_manifest_hashes_are_the_only_sync_replacement_inputs(self):
        sync_block = TALOS_TF.split(
            'resource "terraform_data" "synchronize_manifests" {', 1
        )[1].split(
            'provisioner "local-exec"', 1
        )[0]

        self.assertEqual(sync_block.count("triggers_replace"), 1)
        self.assertNotIn("timestamp(", sync_block)
        self.assertNotIn("uuid(", sync_block)

    def test_api_startup_failure_has_an_actionable_error(self):
        self.assertIn("Kubernetes API did not become available after", COMMANDS_TFTPL)
        self.assertIn("last HTTP status", COMMANDS_TFTPL)
        self.assertIn("until talos_upgrade_k8s; do", SYNC_TFTPL)
        self.assertIn("Kubernetes manifest synchronization failed after", SYNC_TFTPL)

    def test_bootstrap_waits_for_talos_time_synchronization(self):
        bootstrap_block = TALOS_TF.split(
            'resource "talos_machine_bootstrap" "this" {', 1
        )[1].split(
            '###############################################################################', 1
        )[0]

        self.assertIn("terraform_data.talos_time_sync", bootstrap_block)
        self.assertIn("talosctl get timestatus", COMMANDS_TFTPL)
        self.assertIn("Talos time synchronization did not become ready after", TIME_SYNC_TFTPL)


class KubernetesApiRetryTests(unittest.TestCase):
    def test_initially_unreachable_api_is_retried_until_available(self):
        result = self._run_wait_script(["000", "000", "200"], retries=3)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Kubernetes API is available", result.stdout)
        self.assertEqual(result.stdout.count("Waiting for Kubernetes API"), 2)

    def test_unreachable_api_returns_failure_after_retries(self):
        result = self._run_wait_script(["000", "000"], retries=1)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Kubernetes API did not become available after 1 retries", result.stderr)
        self.assertIn("last HTTP status: 000", result.stderr)

    def test_failed_manifest_sync_returns_clear_failure(self):
        script = (
            "talosctl_retries=1\n"
            "talos_upgrade_k8s() { return 1; }\n"
            "talos_retry_or_exit() { return 0; }\n"
            + SYNC_TFTPL.replace("${talosctl_retries}", "$talosctl_retries")
        )
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Kubernetes manifest synchronization failed after 1 retries", result.stderr)

    def _run_wait_script(self, statuses, retries):
        with tempfile.TemporaryDirectory() as directory:
            temp_dir = Path(directory)
            curl = temp_dir / "curl"
            sleep = temp_dir / "sleep"
            status_file = temp_dir / "status"
            curl.write_text(
                "#!/bin/sh\n"
                "n=0\n"
                "[ -f \"$STATUS_FILE\" ] && n=$(cat \"$STATUS_FILE\")\n"
                "n=$((n + 1))\n"
                "printf '%s' \"$n\" > \"$STATUS_FILE\"\n"
                'sed -n "${n}p" "$STATUS_VALUES"\n'
            )
            status_values = temp_dir / "status-values"
            status_values.write_text("\n".join(statuses) + "\n")
            sleep.write_text("#!/bin/sh\nexit 0\n")
            curl.chmod(0o755)
            sleep.chmod(0o755)

            function = COMMANDS_TFTPL.split("kube_api_wait_for_ready() {", 1)[1].split(
                "\n}\n\ntalos_upgrade", 1
            )[0]
            script = (
                "kube_api_url='https://127.0.0.1:6443'\n"
                f"talosctl_retries={retries}\n"
                "kube_api_wait_for_ready() {"
                + function.replace("${kube_api_url}", "$kube_api_url")
                .replace("${talosctl_retries}", "$talosctl_retries")
                .replace("%%{http_code}", "%{http_code}")
                + "\n}\n"
                "kube_api_wait_for_ready\n"
            )
            return subprocess.run(
                ["sh", "-c", script],
                env={**os.environ, "PATH": f"{temp_dir}:{os.environ['PATH']}",
                     "STATUS_FILE": str(status_file),
                     "STATUS_VALUES": str(status_values)},
                capture_output=True,
                text=True,
            )


if __name__ == "__main__":
    unittest.main()
