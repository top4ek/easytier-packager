import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENTWARE = REPO / "entware"
DATA = ENTWARE / "data"
INIT_SCRIPT = DATA / "opt/etc/init.d/S99easytier"
POSTINST = ENTWARE / "control/postinst"
PRERM = ENTWARE / "control/prerm"
README = ENTWARE / "README.md"


FAKE_CORE = """#!/bin/sh
printf '%s\\n' "$*" >> "$EASYTIER_TEST_CORE_LOG"
case "$1" in
    --check-config)
        printf 'SECRET_OUTPUT_SHOULD_BE_HIDDEN\\n'
        printf 'SECRET_ERROR_SHOULD_BE_HIDDEN\\n' >&2
        if [ "${EASYTIER_TEST_CHECK_FAIL:-0}" = "1" ]; then
            exit 1
        fi
        exit 0
        ;;
esac
trap 'exit 0' TERM INT
while :; do
    sleep 1 &
    wait $!
done
"""


class EntwareLifecycleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="easytier-entware-")
        self.root = Path(self._tmp.name)
        shutil.copytree(DATA, self.root, dirs_exist_ok=True)
        self.bin_dir = self.root / "opt/bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.core = self.bin_dir / "easytier-core"
        self._write_executable(self.core, FAKE_CORE)
        self.etc_dir = self.root / "opt/etc/easytier"
        self.etc_dir.mkdir(parents=True, exist_ok=True)
        self.config = self.etc_dir / "config.toml"
        self.enabled = self.etc_dir / "enabled"
        self.pidfile = self.root / "opt/var/run/easytier.pid"
        self.logfile = self.root / "opt/var/log/easytier.log"
        self.core_log = self.root / "core.log"

    def tearDown(self):
        if self.pidfile.exists():
            try:
                pid = int(self.pidfile.read_text().strip().splitlines()[0])
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        break
                    deadline = time.monotonic() + 1
                    while time.monotonic() < deadline:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.02)
            except (ValueError, IndexError, OSError):
                pass
        self._tmp.cleanup()

    @staticmethod
    def _write_executable(path, content):
        path.write_text(content)
        path.chmod(0o755)

    def _env(self, **overrides):
        env = os.environ.copy()
        env.update(
            {
                "EASYTIER_ROOT": str(self.root),
                "EASYTIER_TUN": "/dev/null",
                "EASYTIER_STOP_POLL": "0.05",
                "EASYTIER_STOP_TIMEOUT": "2",
                "EASYTIER_TEST_CORE_LOG": str(self.core_log),
            }
        )
        env.update(overrides)
        return env

    def _run(self, path, *args, env=None):
        return subprocess.run(
            ["/bin/sh", str(path), *args],
            env=env or self._env(),
            capture_output=True,
            text=True,
            timeout=20,
        )

    def _init(self, *args, env=None):
        return self._run(INIT_SCRIPT, *args, env=env)

    def _postinst(self, *args, env=None):
        return self._run(POSTINST, *args, env=env)

    def _prerm(self, *args, env=None):
        return self._run(PRERM, *args, env=env)

    def _sourced_init(self, action="start", env=None):
        script = (
            'init=$1\n'
            'set -- "$2"\n'
            '. "$init"\n'
            'rc=$?\n'
            'printf "SOURCED_RC=%s\\n" "$rc"\n'
        )
        return subprocess.run(
            ["/bin/sh", "-c", script, "sh", str(INIT_SCRIPT), action],
            env=env or self._env(),
            capture_output=True,
            text=True,
            timeout=20,
        )

    def _write_config(self, content='hostname = "router"\n'):
        self.config.write_text(content)

    def _enable(self, env=None):
        self._write_config()
        result = self._init("enable", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.enabled.exists())

    def _pid(self):
        self.assertTrue(self.pidfile.exists())
        return int(self.pidfile.read_text().strip().splitlines()[0])

    def _assert_running(self, env=None):
        result = self._init("status", env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("running", result.stdout)
        return self._pid()

    def _assert_stopped(self, env=None):
        result = self._init("status", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stopped", result.stdout)

    def _wait_dead(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        self.fail(f"process {pid} still alive")

    def test_layout_ships_init_scripts_and_usage_but_no_live_or_bundled_example_config(self):
        self.assertTrue(INIT_SCRIPT.is_file())
        self.assertTrue(os.access(INIT_SCRIPT, os.X_OK))
        self.assertTrue(POSTINST.is_file())
        self.assertTrue(PRERM.is_file())
        self.assertTrue(os.access(POSTINST, os.X_OK))
        self.assertTrue(os.access(PRERM, os.X_OK))
        self.assertTrue(README.is_file())
        self.assertFalse((DATA / "README.md").exists())
        self.assertFalse((DATA / "opt/etc/easytier/config.toml").exists())
        self.assertFalse((DATA / "opt/etc/easytier/config.toml.example").exists())

    def test_start_requires_explicit_enablement_and_secures_permissions(self):
        self._write_config()
        result = self._init("start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("enable", (result.stdout + result.stderr).lower())
        self.assertFalse(self.pidfile.exists())

        result = self._init("enable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.enabled.exists())
        self.assertEqual(stat.S_IMODE(self.enabled.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.etc_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_running()
        self.assertEqual(stat.S_IMODE(self.logfile.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertIn(f"--check-config -c {self.config}", self.core_log.read_text())

        result = self._init("stop")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_stopped()

        result = self._init("disable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.enabled.exists())
        self.assertNotEqual(self._init("start").returncode, 0)

    def test_enable_requires_a_config_and_start_validates_runtime_prerequisites(self):
        result = self._init("enable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config", result.stderr.lower())
        self.assertFalse(self.enabled.exists())

        self._enable()
        self.config.unlink()
        result = self._init("start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config", result.stderr.lower())
        self._assert_stopped()

        self._write_config()
        empty_env = self._env(EASYTIER_TUN=str(self.root / "no-tun"))
        result = self._init("start", env=empty_env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tun", result.stderr.lower())
        self._assert_stopped(env=empty_env)

        self.config.write_text("not a char device\n")
        not_char_env = self._env(EASYTIER_TUN=str(self.config))
        result = self._init("start", env=not_char_env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("character", result.stderr.lower())
        self._assert_stopped(env=not_char_env)

        self._write_config()
        self.core.unlink()
        result = self._init("start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("core", result.stderr.lower())
        self._assert_stopped()

    def test_sourced_init_never_exits_the_sourcing_shell(self):
        self._write_config()
        result = self._sourced_init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SOURCED_RC=1", result.stdout)
        self._assert_stopped()

        result = self._init("enable")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self._sourced_init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SOURCED_RC=0", result.stdout)
        self._assert_running()

        result = self._sourced_init("bogus-action")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SOURCED_RC=2", result.stdout)

        self._init("stop")
        unslung = (
            'for i in "$1"/opt/etc/init.d/S*; do\n'
            '  [ -x "$i" ] || continue\n'
            '  set -- start\n'
            '  . "$i"\n'
            'done\n'
            'echo RCDONE\n'
        )
        result = subprocess.run(
            ["/bin/sh", "-c", unslung, "rc.unslung", str(self.root)],
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RCDONE", result.stdout)
        self._assert_running()

    def test_core_config_check_runs_on_start_restart_upgrade_and_hides_output(self):
        self._enable()
        failing = self._env(EASYTIER_TEST_CHECK_FAIL="1")

        result = self._init("start", env=failing)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("validation", result.stderr.lower())
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        self._assert_stopped()

        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        pid = self._assert_running()
        self.assertIn(f"--check-config -c {self.config}", self.core_log.read_text())

        result = self._init("restart", env=failing)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("validation", result.stderr.lower())
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        self.assertEqual(self._assert_running(), pid)

        self.assertEqual(self._prerm("upgrade").returncode, 0)
        result = self._postinst("configure", env=failing)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("validation", result.stderr.lower())
        self.assertNotIn("SECRET", result.stdout + result.stderr)
        self.assertEqual(self._assert_running(), pid)

        result = self._postinst("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._assert_running(), pid)
        self._init("stop").check_returncode()

    def test_restart_replaces_running_process_and_refuses_invalid_config(self):
        self._enable()
        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid1 = self._assert_running()

        result = self._init("restart")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid2 = self._assert_running()
        self.assertNotEqual(pid1, pid2)
        self._wait_dead(pid1)

        self.config.write_text("")
        result = self._init("restart")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty", result.stderr.lower())
        self.assertEqual(self._assert_running(), pid2)

        result = self._init("stop")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_stopped()

    def test_upgrade_restarts_only_previously_running_service_and_preserves_user_data(self):
        self._enable()
        user_file = self.etc_dir / "secret.key"
        user_file.write_text("keep-this-secret\n")
        self._write_config('hostname = "router"\nsecret = "keep-me"\n')
        before_config = self.config.read_bytes()

        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid1 = self._assert_running()

        result = self._prerm("upgrade")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._assert_running(), pid1)
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual(user_file.read_text(), "keep-this-secret\n")
        self.assertTrue(self.enabled.exists())

        result = self._postinst("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid2 = self._assert_running()
        self.assertNotEqual(pid1, pid2)
        self._wait_dead(pid1)
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual(user_file.read_text(), "keep-this-secret\n")
        self.assertTrue(self.enabled.exists())
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.logfile.stat().st_mode), 0o600)

        self._init("stop")
        self._assert_stopped()
        self.assertEqual(self._prerm("upgrade").returncode, 0)
        result = self._postinst("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_stopped()

    def test_fresh_install_does_not_start_even_when_enabled(self):
        self._enable()
        result = self._postinst("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_stopped()

    def test_upgrade_reports_failure_when_validation_fails_and_does_not_leak_state(self):
        self._enable()
        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)

        result = self._prerm("upgrade")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = self._assert_running()

        self.config.write_text("")
        result = self._postinst("configure")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty", result.stderr.lower())
        self.assertIn("upgrade", result.stderr.lower())
        self.assertEqual(self._assert_running(), pid)

        self._write_config()
        result = self._postinst("configure")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._assert_running(), pid)
        self._init("stop").check_returncode()

    def test_failed_restart_validation_keeps_running_instance(self):
        self._enable()
        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = self._assert_running()

        result = self._init("restart", env=self._env(EASYTIER_TUN="/no/such/tun"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._assert_running(), pid)

    def test_stale_or_foreign_pid_is_never_signaled(self):
        self._enable()
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            self.pidfile.parent.mkdir(parents=True, exist_ok=True)
            self.pidfile.write_text(f"{sleeper.pid}\n")
            self._assert_stopped()
            result = self._init("stop")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(sleeper.poll())
            self.assertFalse(self.pidfile.exists())

            for bad_pid in ("0", "1"):
                self.pidfile.write_text(f"{bad_pid}\n")
                self._assert_stopped()
                result = self._init("stop")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(self.pidfile.exists())
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=5)

    def test_prerm_propagates_errors_without_stopping_service(self):
        self._enable()
        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_running()

        state = self.root / "opt/var/run/easytier.upgrade-running"
        state.mkdir(parents=True)
        result = self._prerm("upgrade")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("upgrade state", result.stderr.lower())
        self._assert_running()

    def test_removal_stops_service_but_keeps_user_data_and_enablement(self):
        self._enable()
        user_file = self.etc_dir / "secret.key"
        user_file.write_text("keep-this-secret\n")
        result = self._init("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        pid = self._assert_running()

        result = self._prerm("remove")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_stopped()
        self._wait_dead(pid)
        self.assertTrue(self.config.exists())
        self.assertTrue(self.enabled.exists())
        self.assertEqual(user_file.read_text(), "keep-this-secret\n")


if __name__ == "__main__":
    unittest.main()
