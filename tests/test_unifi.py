"""Behavioral tests for the UniFi offline installer.

Every test runs install.sh against a temporary filesystem root with stub
systemctl command, so no host state is touched.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
UNIFI_DIR = REPO_ROOT / "unifi"

SYSTEMCTL_STUB = textwrap.dedent(
    """\
    #!/bin/sh
    printf '%s\\n' "$*" >> "$STUB_LOG"
    state="$STUB_STATE_DIR"
    action="$1"
    if [ "$action" = "is-active" ]; then
        [ -f "$state/active" ] && exit 0 || exit 3
    fi
    if [ "$action" = "is-enabled" ]; then
        [ -f "$state/enabled" ] && exit 0 || exit 1
    fi
    if [ -f "$state/fail-once" ] && [ "$(cat "$state/fail-once")" = "$action" ]; then
        rm -f "$state/fail-once"
        exit 1
    fi
    case "$action" in
        daemon-reload) exit 0 ;;
        enable) touch "$state/enabled"; exit 0 ;;
        disable) rm -f "$state/enabled"; exit 0 ;;
        start|restart) touch "$state/active"; exit 0 ;;
        stop) rm -f "$state/active"; exit 0 ;;
        status) [ -f "$state/active" ] && exit 0 || exit 3 ;;
        *) exit 0 ;;
    esac
    """
)

CONFIG_EXAMPLE = "# example config\n[network_identity]\nnetwork_name = \"REPLACE_ME\"\nnetwork_secret = \"REPLACE_ME\"\n"


class UnifiFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="unifi-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        (self.root / "dev" / "net").mkdir(parents=True)
        self.tun = self.root / "dev" / "net" / "tun"
        self.tun.symlink_to("/dev/null")

        self.stub_bin = self.tmp / "stub-bin"
        self.stub_bin.mkdir()
        stub = self.stub_bin / "systemctl"
        stub.write_text(SYSTEMCTL_STUB)
        stub.chmod(0o755)

        self.stub_state = self.tmp / "stub-state"
        self.stub_state.mkdir()
        self.stub_log = self.tmp / "systemctl.log"
        self.stub_log.write_text("")

        self.data = self.root / "data" / "easytier"
        self.unit = self.root / "etc" / "systemd" / "system" / "easytier.service"
        self.persistent_unit = self.data / "easytier.service"
        self.config = self.data / "config.toml"
        self.bin_dir = self.data / "bin"

    def make_archive(self, core="core-v1", cli="cli-v1", service=None):
        stage = Path(tempfile.mkdtemp(prefix="unifi-archive-", dir=self.tmp))
        if not (stage / "install.sh").exists():
            shutil.copy2(UNIFI_DIR / "install.sh", stage / "install.sh")
        shutil.copy2(UNIFI_DIR / "easytier.service", stage / "easytier.service")
        (stage / "bin").mkdir(exist_ok=True)
        core_script = (
            "#!/bin/sh\n"
            "if [ -n \"${EASYTIER_CORE_LOG:-}\" ]; then printf '%s\\n' \"$*\" >> \"$EASYTIER_CORE_LOG\"; fi\n"
            "if [ \"${1:-}\" = \"--check-config\" ] && [ \"${EASYTIER_FAIL_CHECK_CONFIG:-0}\" = \"1\" ]; then\n"
            "  echo 'secret-output-must-not-leak' >&2\n"
            "  exit 1\n"
            "fi\n"
            "echo " + core + "\n"
        )
        cli_script = "#!/bin/sh\necho " + cli + "\n"
        for name, content in (("easytier-core", core_script), ("easytier-cli", cli_script)):
            path = stage / "bin" / name
            path.write_text(content)
            path.chmod(0o755)
        (stage / "config.toml.example").write_text(CONFIG_EXAMPLE)
        if service is not None:
            (stage / "easytier.service").write_text(service)
        return stage

    def run_installer(self, archive, *args, **extra_env):
        env = os.environ.copy()
        env.update(
            {
                "EASYTIER_ROOT": str(self.root),
                "PATH": str(self.stub_bin) + os.pathsep + env.get("PATH", ""),
                "STUB_LOG": str(self.stub_log),
                "STUB_STATE_DIR": str(self.stub_state),
            }
        )
        env.update(extra_env)
        return subprocess.run(
            [str(archive / "install.sh"), *args],
            env=env,
            text=True,
            capture_output=True,
        )

    def commands(self):
        return [line.strip() for line in self.stub_log.read_text().splitlines() if line.strip()]

    def set_active(self, active):
        marker = self.stub_state / "active"
        if active:
            marker.touch()
        elif marker.exists():
            marker.unlink()

    def set_enabled(self, enabled):
        marker = self.stub_state / "enabled"
        if enabled:
            marker.touch()
        elif marker.exists():
            marker.unlink()

    def installed(self, core="core-v1"):
        archive = self.make_archive(core=core)
        result = self.run_installer(archive, "install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stub_log.write_text("")
        return archive


class InstallTests(UnifiFixture):
    def test_fresh_install_places_persistent_files_and_unit_without_enabling_or_starting(self):
        archive = self.make_archive(core="core-v1", cli="cli-v1")
        result = self.run_installer(archive, "install")

        self.assertEqual(result.returncode, 0, result.stderr)
        core = self.bin_dir / "easytier-core"
        cli = self.bin_dir / "easytier-cli"
        self.assertTrue(core.is_file())
        self.assertIn("core-v1", core.read_text())
        self.assertTrue(os.access(core, os.X_OK))
        self.assertTrue(cli.is_file())
        self.assertIn("cli-v1", cli.read_text())
        self.assertFalse(self.config.exists())
        self.assertTrue((self.data / "config.toml.example").is_file())
        self.assertEqual((self.data / "config.toml.example").read_text(), CONFIG_EXAMPLE)
        self.assertTrue(self.unit.is_file())
        unit_text = self.unit.read_text()
        self.assertIn(
            "ExecStartPre=/bin/sh -c 'exec /data/easytier/bin/easytier-core --check-config -c /data/easytier/config.toml >/dev/null 2>&1'",
            unit_text,
        )
        self.assertIn("ExecStart=/data/easytier/bin/easytier-core -c /data/easytier/config.toml", unit_text)
        self.assertIn("[Install]", unit_text)
        self.assertTrue(self.persistent_unit.is_file())

        commands = self.commands()
        self.assertIn("daemon-reload", commands)
        self.assertNotIn("enable easytier.service", commands)
        self.assertNotIn("start easytier.service", commands)
        self.assertNotIn("restart easytier.service", commands)
        self.assertFalse((self.stub_state / "enabled").exists())
        self.assertFalse((self.stub_state / "active").exists())
        self.assertEqual((self.data / "state" / "enabled").read_text().strip(), "disabled")

    def test_install_fails_cleanly_when_archive_is_incomplete(self):
        stage = self.make_archive()
        (stage / "bin" / "easytier-core").unlink()
        result = self.run_installer(stage, "install")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("easytier-core", result.stderr)
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.bin_dir.exists())


class UpgradeTests(UnifiFixture):
    def test_failed_file_replacement_restores_previous_binary(self):
        self.installed(core="core-v1")
        archive = self.make_archive(core="core-v2")
        copy = self.stub_bin / "cp"
        copy.write_text('#!/bin/sh\ncase "$1" in */bin/easytier-cli) exit 1;; esac\nexec /bin/cp "$@"\n')
        copy.chmod(0o755)
        result = self.run_installer(archive, "upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("core-v1", (self.bin_dir / "easytier-core").read_text())

    def test_upgrade_preserves_config_secrets_and_restarts_only_running_service(self):
        self.installed(core="core-v1")
        custom_config = "# my secret\n[network_identity]\nnetwork_name = \"prod\"\nnetwork_secret = \"top-secret\"\n"
        self.config.write_text(custom_config)
        self.run_installer(self.make_archive(), "enable")
        self.run_installer(self.make_archive(), "start")
        self.assertTrue((self.stub_state / "active").exists())
        self.stub_log.write_text("")

        new_archive = self.make_archive(core="core-v2", cli="cli-v2")
        result = self.run_installer(new_archive, "upgrade")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("core-v2", (self.bin_dir / "easytier-core").read_text())
        self.assertIn("cli-v2", (self.bin_dir / "easytier-cli").read_text())
        self.assertEqual(self.config.read_text(), custom_config)
        self.assertTrue((self.stub_state / "active").exists())
        self.assertTrue((self.stub_state / "enabled").exists())
        commands = self.commands()
        self.assertIn("restart easytier.service", commands)
        self.assertNotIn("disable easytier.service", commands)
        self.assertNotIn("enable easytier.service", commands)

    def test_upgrade_of_enabled_but_stopped_service_does_not_start_it(self):
        self.installed(core="core-v1")
        self.config.write_text("network_name = \"x\"\n")
        self.run_installer(self.make_archive(), "enable")
        self.assertFalse((self.stub_state / "active").exists())
        self.stub_log.write_text("")

        result = self.run_installer(self.make_archive(core="core-v2"), "upgrade")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("core-v2", (self.bin_dir / "easytier-core").read_text())
        self.assertTrue((self.stub_state / "enabled").exists())
        self.assertFalse((self.stub_state / "active").exists())
        commands = self.commands()
        self.assertNotIn("start easytier.service", commands)
        self.assertNotIn("restart easytier.service", commands)

    def test_failed_upgrade_rolls_back_binaries_and_unit_and_restores_running_state(self):
        self.installed(core="core-v1")
        custom_config = "network_secret = \"keep-me\"\n"
        self.config.write_text(custom_config)
        self.run_installer(self.make_archive(), "enable")
        self.run_installer(self.make_archive(), "start")
        old_unit = self.unit.read_text()
        self.stub_log.write_text("")
        (self.stub_state / "fail-once").write_text("restart")

        new_archive = self.make_archive(
            core="core-v2",
            service=old_unit + "# new-unit-marker\n",
        )
        result = self.run_installer(new_archive, "upgrade")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rollback", result.stderr.lower())
        self.assertIn("core-v1", (self.bin_dir / "easytier-core").read_text())
        self.assertNotIn("new-unit-marker", self.unit.read_text())
        self.assertEqual(self.unit.read_text(), old_unit)
        self.assertEqual(self.persistent_unit.read_text(), old_unit)
        self.assertEqual(self.config.read_text(), custom_config)
        self.assertTrue((self.stub_state / "active").exists())
        self.assertIn("restart easytier.service", self.commands())

    def test_upgrade_requires_existing_install(self):
        result = self.run_installer(self.make_archive(), "upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not installed", result.stderr.lower())
        self.assertFalse(self.unit.exists())

    def test_failed_validation_during_upgrade_rolls_back(self):
        self.installed(core="core-v1")
        self.config.write_text("network_secret = \"keep-me\"\n")
        self.run_installer(self.make_archive(), "enable")
        self.run_installer(self.make_archive(), "start")
        self.stub_log.write_text("")
        self.tun.unlink()

        result = self.run_installer(self.make_archive(core="core-v2"), "upgrade")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("core-v1", (self.bin_dir / "easytier-core").read_text())
        self.assertTrue((self.stub_state / "active").exists())


class ServiceControlTests(UnifiFixture):
    def test_failed_disable_keeps_boot_state(self):
        archive = self.installed()
        self.config.write_text("dhcp = true\n")
        self.run_installer(archive, "enable").check_returncode()
        (self.stub_state / "fail-once").write_text("disable")
        result = self.run_installer(archive, "disable")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.data / "state/enabled").read_text().strip(), "enabled")

    def test_start_requires_explicit_enablement(self):
        archive = self.installed()
        self.config.write_text("network_name = \"x\"\n")
        self.stub_log.write_text("")

        result = self.run_installer(archive, "start")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enable", result.stderr.lower())
        self.assertNotIn("start easytier.service", self.commands())
        self.assertFalse((self.stub_state / "active").exists())

        result = self.run_installer(archive, "restart")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("restart easytier.service", self.commands())

    def test_start_requires_config_and_tun_before_calling_systemctl(self):
        archive = self.installed()
        self.stub_log.write_text("")
        result = self.run_installer(archive, "enable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config", result.stderr.lower())
        self.assertNotIn("enable easytier.service", self.commands())

        self.config.write_text("network_name = \"x\"\n")
        result = self.run_installer(archive, "enable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stub_log.write_text("")

        self.config.unlink()
        result = self.run_installer(archive, "start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config", result.stderr.lower())
        self.assertNotIn("start easytier.service", self.commands())

        self.config.write_text("")
        result = self.run_installer(archive, "start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config", result.stderr.lower())
        self.assertNotIn("start easytier.service", self.commands())

        self.config.write_text("network_name = \"x\"\n")
        self.tun.unlink()
        result = self.run_installer(archive, "start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tun", result.stderr.lower())
        self.assertNotIn("start easytier.service", self.commands())

    def test_core_check_config_runs_before_start_without_leaking_output(self):
        archive = self.installed()
        self.config.write_text("network_secret = \"super-secret\"\n")
        result = self.run_installer(archive, "enable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.stub_log.write_text("")
        core_log = self.tmp / "core.log"

        result = self.run_installer(
            archive,
            "start",
            EASYTIER_CORE_LOG=str(core_log),
            EASYTIER_FAIL_CHECK_CONFIG="1",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("check", result.stderr.lower())
        self.assertNotIn("secret-output-must-not-leak", result.stdout + result.stderr)
        self.assertNotIn("start easytier.service", self.commands())
        self.assertIn("--check-config -c " + str(self.config), core_log.read_text())

    def test_start_stop_status_and_restart(self):
        archive = self.installed()
        self.config.write_text("network_name = \"x\"\n")
        self.assertEqual(self.run_installer(archive, "enable").returncode, 0)
        self.stub_log.write_text("")

        result = self.run_installer(archive, "start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.stub_state / "active").exists())
        self.assertIn("start easytier.service", self.commands())

        result = self.run_installer(archive, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("status easytier.service", self.commands())

        result = self.run_installer(archive, "restart")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("restart easytier.service", self.commands())

        result = self.run_installer(archive, "stop")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.stub_state / "active").exists())
        self.assertIn("stop easytier.service", self.commands())

    def test_restart_refuses_missing_config(self):
        archive = self.installed()
        self.config.write_text("network_name = \"x\"\n")
        self.assertEqual(self.run_installer(archive, "enable").returncode, 0)
        self.config.unlink()
        self.stub_log.write_text("")

        result = self.run_installer(archive, "restart")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("restart easytier.service", self.commands())

    def test_enable_and_disable_preserve_explicit_state(self):
        archive = self.installed()
        self.config.write_text("network_name = \"x\"\n")
        self.stub_log.write_text("")

        result = self.run_installer(archive, "enable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.stub_state / "enabled").exists())
        self.assertFalse((self.stub_state / "active").exists())
        self.assertIn("enable easytier.service", self.commands())
        self.assertEqual((self.data / "state" / "enabled").read_text().strip(), "enabled")

        result = self.run_installer(archive, "disable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.stub_state / "enabled").exists())
        self.assertIn("disable easytier.service", self.commands())
        self.assertEqual((self.data / "state" / "enabled").read_text().strip(), "disabled")


class RepairTests(UnifiFixture):
    def test_repair_restores_unit_and_re_enables_when_previously_enabled(self):
        self.installed()
        self.config.write_text("network_secret = \"keep-me\"\n")
        self.run_installer(self.make_archive(), "enable")
        saved_unit = self.persistent_unit.read_text()
        self.unit.unlink()
        (self.stub_state / "enabled").unlink()  # firmware wipe removed registration
        self.stub_log.write_text("")

        result = self.run_installer(self.make_archive(), "repair")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.unit.read_text(), saved_unit)
        self.assertEqual(self.config.read_text(), "network_secret = \"keep-me\"\n")
        commands = self.commands()
        self.assertIn("daemon-reload", commands)
        self.assertIn("enable easytier.service", commands)
        self.assertTrue((self.stub_state / "enabled").exists())
        self.assertFalse((self.stub_state / "active").exists())

    def test_repair_does_not_enable_service_that_was_never_enabled(self):
        self.installed()
        self.config.write_text("network_name = \"x\"\n")
        self.unit.unlink()
        self.stub_log.write_text("")

        result = self.run_installer(self.make_archive(), "repair")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.unit.is_file())
        self.assertIn("daemon-reload", self.commands())
        self.assertNotIn("enable easytier.service", self.commands())
        self.assertFalse((self.stub_state / "enabled").exists())


class UninstallTests(UnifiFixture):
    def test_uninstall_removes_service_and_programs_but_keeps_user_data(self):
        self.installed()
        self.config.write_text("network_secret = \"keep-me\"\n")
        extra = self.data / "secrets" / "private.key"
        extra.parent.mkdir(parents=True)
        extra.write_text("private")
        state = self.data / "state" / "identity"
        state.write_text("keep")
        self.run_installer(self.make_archive(), "enable")
        self.run_installer(self.make_archive(), "start")
        self.stub_log.write_text("")

        result = self.run_installer(self.make_archive(), "uninstall")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.bin_dir.exists())
        self.assertFalse(self.persistent_unit.exists())
        self.assertTrue(self.config.is_file())
        self.assertEqual(self.config.read_text(), "network_secret = \"keep-me\"\n")
        self.assertTrue(extra.is_file())
        self.assertEqual(extra.read_text(), "private")
        self.assertEqual(state.read_text(), "keep")
        self.assertFalse((self.stub_state / "active").exists())
        self.assertFalse((self.stub_state / "enabled").exists())
        commands = self.commands()
        self.assertIn("stop easytier.service", commands)
        self.assertIn("disable easytier.service", commands)
        self.assertIn("daemon-reload", commands)

    def test_uninstall_is_idempotent_and_keeps_config(self):
        self.installed()
        archive = self.make_archive()
        first = self.run_installer(archive, "uninstall")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.config.write_text("network_secret = \"still-here\"\n")

        second = self.run_installer(archive, "uninstall")

        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.config.read_text(), "network_secret = \"still-here\"\n")


class ArchiveContractTests(unittest.TestCase):
    def test_unifi_dir_contains_installer_unit_and_readme_without_live_config(self):
        self.assertTrue((UNIFI_DIR / "install.sh").is_file())
        self.assertTrue(os.access(UNIFI_DIR / "install.sh", os.X_OK))
        self.assertTrue((UNIFI_DIR / "easytier.service").is_file())
        self.assertTrue((UNIFI_DIR / "README.md").is_file())
        self.assertFalse((UNIFI_DIR / "config.toml").exists())

    def test_unit_uses_persistent_paths_and_hardened_systemd_fields(self):
        unit = (UNIFI_DIR / "easytier.service").read_text()
        self.assertIn("ExecStart=/data/easytier/bin/easytier-core -c /data/easytier/config.toml", unit)
        self.assertIn("WorkingDirectory=/data/easytier", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertNotIn("network_secret", unit)


if __name__ == "__main__":
    unittest.main()
