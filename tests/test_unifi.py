"""Exercise installed maintainer scripts with real dpkg, fake core and systemctl.

Opt in as root in a disposable Linux container, or on CI: every dpkg and
systemctl operation targets a temporary chroot, never the outer system.
"""

import fcntl
import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import build

PACKAGE = "easytier-unifi"
UNIT = "easytier.service"
POLICY = "etc-systemd-system-easytierboot.target.wants.mount"
RECOVER = "easytier-unifi-recover.service"
CONFIG = b'network_secret = "test secret"\n'
SYSTEMCTL = b"""#!/bin/sh
set -eu
fail=
policy=etc-systemd-system-easytierboot.target.wants.mount
wants=/etc/systemd/system/easytierboot.target.wants
trigger=/etc/systemd/system/multi-user.target.wants/easytier-unifi-recover.service
if [ -f /run/fail ]; then read -r fail < /run/fail; fi
if [ "$fail" = "$1" ] && [ "$1" != try-restart ]; then exit 1; fi
case "$1" in
    daemon-reload) ;;
    show)
        if [ "${5:-}" = ubnt-dpkg-restore.service ] && [ -f /run/vendor-restoring ]; then
            printf 'activating\n'
            exit 0
        fi
        if [ -f /run/active ]; then printf 'active\n'; else printf 'inactive\n'; fi
        ;;
    start|try-restart)
        if [ "${2:-}" = "$policy" ]; then
            if [ ! -e /run/policy-mounted ]; then
                mkdir -p "$wants"
                mount --bind /data/easytier/boot-policy "$wants"
                : > /run/policy-mounted
            fi
            exit 0
        fi
        if [ "$1" = try-restart ]; then
            [ -f /run/active ] || exit 0
            rm /run/active
            [ "$fail" != try-restart ] || exit 1
        fi
        /usr/lib/easytier-unifi/check-config
        /usr/bin/easytier-core -c /data/easytier/config.toml
        : > /run/active
        ;;
    stop)
        if [ "${3:-}" = "$policy" ]; then
            [ "$fail" != mount-stop ] || exit 1
            if [ -e /run/policy-mounted ]; then
                umount -cn "$wants"
                rm -f /run/policy-mounted
            fi
        elif [ "$2" = easytier-unifi-recover.service ]; then
            if [ -f /run/boot-racing ]; then
                : > /run/active
                rm -f /run/boot-racing
            fi
        else
            rm -f /run/active
        fi
        ;;
    enable)
        ln -sf /usr/lib/systemd/system/easytier.service "$wants/easytier.service"
        ;;
    --root=/)
        if [ "$2" = enable ]; then
            [ "$3" = easytier-unifi-recover.service ]
            mkdir -p "${trigger%/*}"
            ln -sf /etc/systemd/system/easytier-unifi-recover.service "$trigger"
        else
            rm -f "$wants/easytier.service" "$trigger"
        fi
        ;;
    --no-reload) rm -f "$wants/easytier.service" "$trigger" ;;
    *) exit 99 ;;
esac
"""
CORE = b"""#!/bin/sh
if [ "$1" = --check-config ]; then
    if [ -f /run/invalid ]; then
        printf 'test secret on stdout\n'
        printf 'test secret on stderr\n' >&2
        exit 1
    fi
else
    printf '%s\n' VERSION >> /run/starts
fi
"""


@unittest.skipUnless(os.environ.get("EASYTIER_UNIFI_CHROOT_TEST") == "1", "requires opt-in chroot test")
class DebianLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError("EASYTIER_UNIFI_CHROOT_TEST requires root")
        cls.work = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        for version in ("1.0-1", "1.0-2"):
            payload = build._unifi_sources(build.ROOT, build.BuildError)
            payload["usr/bin/easytier-core"] = CORE.replace(b"VERSION", version.encode())
            payload[f"{build.UNIFI_DOC}/config.toml.example"] = (build.ROOT / "config.toml.example").read_bytes()
            build._make_unifi(cls.work / f"renamed-{version}.deb", version, payload)
        cls.programs = {}
        utilities = ("rm", "mkdir", "stat", "mktemp", "install", "dpkg-query", "dpkg-split", "chmod", "find",
                     "sha256sum", "dpkg-deb", "tar", "sync", "ln", "mv", "rmdir", "readlink", "mount", "umount")
        for destination, source in (
            ("/bin/sh", "/bin/sh"), ("/usr/bin/python3", "/usr/bin/python3"), ("/usr/bin/dpkg-real", shutil.which("dpkg")),
            *((f"/usr/bin/{name}", shutil.which(name)) for name in utilities),
        ):
            cls.programs[destination] = source
            libs = subprocess.check_output(["ldd", source], text=True)
            for library in re.findall(r"(?:=>\s+|^\s*)(/\S+)", libs, re.M):
                cls.programs[library] = library

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.work)))
        (self.root / "tmp").mkdir(mode=0o1777)
        proc = self.root / "proc"
        proc.mkdir()
        self.run_checked("mount", "-t", "proc", "-o", "ro,nosuid,nodev,noexec", "proc", proc)
        self.addCleanup(self.run_checked, "umount", proc)
        for destination, source in self.programs.items():
            target = self.root / destination.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        self.pkgdb = self.root / "var/lib/dpkg"
        self.pkgdb.mkdir(parents=True)
        (self.pkgdb / "status").touch()
        self.data = self.root / "data/easytier"
        self.data.mkdir(parents=True)
        self.config = self.data / "config.toml"
        self.run_dir = self.root / "run"
        self.manager = self.run_dir / "systemd/system"
        self.manager.mkdir(parents=True)
        self.enabled = self.root / "etc/systemd/system/easytierboot.target.wants" / UNIT
        self.policy = self.data / "boot-policy" / UNIT
        self.backup = self.data / "recovery/current"
        self.addCleanup(self.unmount_policy)
        self.unit = self.root / "usr/lib/systemd/system" / UNIT
        self.active = self.run_dir / "active"
        self.tun = self.root / "dev/net/tun"
        self.tun.parent.mkdir(parents=True)
        os.mknod(self.root / "dev/null", stat.S_IFCHR | 0o666, os.makedev(1, 3))
        self.tun.symlink_to("/dev/null")
        ctl = self.root / "usr/bin/systemctl"
        ctl.write_bytes(SYSTEMCTL)
        ctl.chmod(0o755)
        sync = self.root / "usr/bin/sync"
        real_sync = sync.parent / "fixture/sync"
        real_sync.parent.mkdir()
        sync.rename(real_sync)
        sync.write_text("""#!/bin/sh
if [ -f /run/fail-cache ]; then
    read -r fault < /run/fail-cache
    case "$fault:${2:-}" in
        staging:*/generation.*|commit:*/recovery)
            printf 'fixture: recovery filesystem write failed\\n' >&2
            exit 1
            ;;
        signal:*/recovery)
            printf 'fixture: recovery filesystem interrupted\\n' >&2
            read -r _ _ _ parent _ < /proc/self/stat
            kill -TERM "$parent"
            exit 0
            ;;
    esac
fi
exec /usr/bin/fixture/sync "$@"
""")
        sync.chmod(0o755)
        dpkg = self.root / "usr/bin/dpkg"
        dpkg.write_text('#!/bin/sh\nexec /usr/bin/dpkg-real --force-architecture,depends,bad-path "$@"\n')
        dpkg.chmod(0o755)
        self.trigger = self.root / "etc/systemd/system/multi-user.target.wants" / RECOVER

    def unmount_policy(self):
        marker = self.run_dir / "policy-mounted"
        if marker.exists():
            self.run_checked("umount", self.enabled.parent)
            marker.unlink()

    def run_checked(self, *args, ok=True):
        result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("test secret", result.stdout)
        return result.stdout

    def dpkg(self, *args, ok=True):
        # The fixture contains no native ARM binary and does not install systemd.
        return self.run_checked("dpkg", f"--root={self.root}", "--force-architecture,depends", *args, ok=ok)

    def install(self, version="1.0-1", *, ok=True):
        return self.dpkg("-i", self.work / f"renamed-{version}.deb", ok=ok)

    def chroot(self, *args, ok=True):
        return self.run_checked("chroot", self.root, *args, ok=ok)

    def enable(self):
        self.run_checked("systemctl", f"--root={self.root}", "enable", UNIT)

    def seed_config(self):
        self.config.write_bytes(CONFIG)
        self.config.chmod(0o600)

    def assert_config(self):
        self.assertEqual(self.config.read_bytes(), CONFIG)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def assert_backup_version(self, version):
        subprocess.run(["sha256sum", "--check", "--strict", "--status", "SHA256SUMS"], cwd=self.backup, check=True)
        actual = self.run_checked("dpkg-deb", "--field", self.backup / "package.deb", "Version")
        self.assertEqual(actual.strip(), version)

    def test_install_reconstructs_archive_after_local_input_is_deleted(self):
        source = self.root / "locally-renamed.deb"
        shutil.copyfile(self.work / "renamed-1.0-1.deb", source)
        parts = ("--ctrl-tarfile", "--fsys-tarfile")
        original = [subprocess.check_output(["dpkg-deb", part, source]) for part in parts]
        self.dpkg("--path-exclude=/usr/share/doc/*", "-i", source)
        source.unlink()

        cache = self.data / "recovery"
        current = cache / "current"
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)
        saved = current / "package.deb"
        sums = current / "SHA256SUMS"
        for path in (saved, sums):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual((path.stat().st_uid, path.stat().st_gid), (0, 0))
        subprocess.run(["sha256sum", "--check", "--strict", sums.name], cwd=current, check=True)
        restored = [subprocess.check_output(["dpkg-deb", part, saved]) for part in parts]
        self.assertEqual(restored, original)

    def test_write_failure_keeps_previous_generation_until_reconfigure(self):
        self.install()
        old = self.backup.resolve()
        fault = self.run_dir / "fail-cache"
        for phase in ("staging", "commit", "signal"):
            with self.subTest(phase=phase):
                fault.write_text(f"{phase}\n")
                message = "interrupted" if phase == "signal" else "write failed"
                self.assertIn(f"recovery filesystem {message}", self.install("1.0-2", ok=False))
                self.assertEqual(self.backup.resolve(), old)
                self.assert_backup_version("1.0-1")
                self.assertEqual(list(self.backup.parent.glob("generation.*")), [old])
        fault.unlink()
        self.dpkg("--configure", PACKAGE)
        self.assert_backup_version("1.0-2")
        self.assertFalse(old.exists())

    def test_refuses_untrusted_recovery_location(self):
        outside = self.data.with_name("unrelated")
        outside.mkdir()
        (self.data / "recovery").symlink_to("../unrelated", target_is_directory=True)
        self.assertIn("unsafe cache directory", self.install(ok=False))
        self.assertEqual(list(outside.iterdir()), [])

    def test_enable_disable_survives_recreating_volatile_wants(self):
        self.install()
        self.enable()
        self.assertTrue(self.policy.is_symlink())
        self.unmount_policy()
        self.assertFalse(self.enabled.is_symlink())
        self.enabled.parent.rmdir()
        self.chroot("/usr/bin/systemctl", "start", POLICY)
        self.assertEqual(self.run_checked("systemctl", f"--root={self.root}", "is-enabled", UNIT).strip(), "enabled")

        self.run_checked("systemctl", f"--root={self.root}", "disable", UNIT)
        self.assertFalse(self.policy.is_symlink())
        self.enable()
        self.assertTrue(self.policy.is_symlink())
        self.assertFalse(self.active.exists())

    def run_boot_trigger(self, *, ok=True):
        self.assertTrue(self.trigger.is_symlink())
        definition = self.root / self.trigger.readlink().relative_to("/")
        command = next(line.removeprefix("ExecStart=") for line in definition.read_text().splitlines()
                       if line.startswith("ExecStart="))
        stdlib = Path(subprocess.check_output(
            ["/usr/bin/python3", "-c", "import sysconfig; print(sysconfig.get_path('stdlib'))"], text=True).strip())
        target = self.root / stdlib.relative_to("/")
        if not target.exists():
            target.mkdir(parents=True)
            self.run_checked("mount", "--bind", stdlib, target)
            self.addCleanup(self.run_checked, "umount", target)
            self.run_checked("mount", "-o", "remount,bind,ro", target)
        return self.chroot(*shlex.split(command), ok=ok)

    def lose_package_files(self):
        self.unmount_policy()
        shutil.rmtree(self.pkgdb)
        self.pkgdb.mkdir()
        (self.pkgdb / "status").touch()
        for path in (self.unit, self.root / "usr/bin/easytier-core"):
            path.unlink()

    def test_boot_trigger_restores_missing_package_and_starts_enabled_service_once(self):
        self.install()
        self.seed_config()
        self.enable()
        old_cache = self.backup.resolve()
        self.lose_package_files()
        self.assertFalse(self.unit.exists())
        self.run_boot_trigger()
        self.assertTrue(self.unit.is_file())
        self.assert_config()
        self.assertEqual(self.backup.resolve(), old_cache)
        self.assertEqual((self.run_dir / "starts").read_text(), "1.0-1\n")
        self.run_boot_trigger()
        self.assertEqual((self.run_dir / "starts").read_text(), "1.0-1\n")

    def test_boot_accepts_root_owned_data_alias_and_rejects_writable_storage_parent(self):
        disk = self.root / "ssd1"
        disk.mkdir()
        self.data.parent.rename(disk / ".data")
        (self.root / "data").symlink_to("ssd1/.data")
        disk.chmod(0o777)
        self.assertIn("root-controlled /data", self.install(ok=False))
        disk.chmod(0o755)
        self.install()
        self.lose_package_files()
        disk.chmod(0o777)
        self.assertIn("unsafe recovery path", self.run_boot_trigger(ok=False))
        disk.chmod(0o755)
        self.run_boot_trigger()
        self.assertTrue(self.unit.is_file())

    def test_boot_is_quiet_when_installed_and_restores_disabled_without_starting(self):
        self.install()
        backup = self.backup / "package.deb"
        original = backup.read_bytes()
        backup.unlink()
        self.assertEqual(self.run_boot_trigger(), "")
        self.assertFalse(backup.exists())
        self.assertFalse(self.active.exists())

        backup.write_bytes(original)
        backup.chmod(0o600)
        (self.run_dir / "easytier-unifi-boot-ready").unlink()
        self.lose_package_files()
        self.assertEqual(self.run_boot_trigger(), "")
        self.assertTrue(self.unit.is_file())
        self.assertFalse(self.policy.is_symlink())
        self.assertFalse(self.active.exists())

    def test_installed_enabled_service_starts_even_while_dpkg_is_busy(self):
        self.install()
        self.seed_config()
        self.enable()
        with (self.pkgdb / "lock-frontend").open("ab") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_boot_trigger(), "")
        self.assertTrue(self.active.exists())

    def test_boot_rejects_missing_corrupt_wrong_version_and_wrong_architecture(self):
        self.install()
        package = self.backup / "package.deb"
        original = package.read_bytes()
        self.lose_package_files()
        package.unlink()
        self.assertIn("recovery input missing", self.run_boot_trigger(ok=False))
        package.write_bytes(b"corrupt")
        package.chmod(0o600)
        self.assertIn("backup checksum mismatch", self.run_boot_trigger(ok=False))
        package.write_bytes(original)
        version = self.backup / "version"
        version.write_text("1.0-2\n")
        self.assertIn("identity, architecture or version mismatch", self.run_boot_trigger(ok=False))
        version.write_text("1.0-1\n")

        tree = self.root / "wrong-arch"
        self.run_checked("dpkg-deb", "--raw-extract", package, tree)
        control = tree / "DEBIAN/control"
        control.write_text(control.read_text().replace("Architecture: arm64", "Architecture: amd64"))
        self.run_checked("dpkg-deb", "--build", tree, package)
        package.chmod(0o600)
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        (self.backup / "SHA256SUMS").write_text(f"{digest}  package.deb\n")
        self.assertIn("identity, architecture or version mismatch", self.run_boot_trigger(ok=False))
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.active.exists())

    def test_boot_defers_to_another_installer_and_rejects_half_configured_state(self):
        self.install()
        self.lose_package_files()
        with (self.pkgdb / "lock-frontend").open("ab") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("package manager is busy", self.run_boot_trigger(ok=False))
        vendor = self.run_dir / "vendor-restoring"
        vendor.touch()
        self.assertIn("UniFi package restoration is still active", self.run_boot_trigger(ok=False))
        vendor.unlink()
        self.assertFalse(self.unit.exists())

        self.dpkg("--unpack", self.work / "renamed-1.0-2.deb")
        self.assertIn("not fully configured", self.run_boot_trigger(ok=False))
        self.assertIn(b"1.0-2", (self.root / "usr/bin/easytier-core").read_bytes())

    def test_boot_reports_install_and_configuration_failures_without_secrets(self):
        self.install()
        self.seed_config()
        self.enable()
        self.lose_package_files()
        fault = self.run_dir / "fail"
        fault.write_text("daemon-reload\n")
        self.assertIn("offline dpkg installation failed", self.run_boot_trigger(ok=False))
        fault.unlink()
        self.dpkg("--configure", PACKAGE)
        (self.run_dir / "invalid").touch()
        self.assertIn("EasyTier did not start", self.run_boot_trigger(ok=False))
        self.assertFalse(self.active.exists())
        self.assert_config()

    def test_boot_reports_unavailable_storage(self):
        self.install()
        self.unmount_policy()
        self.data.parent.rename(self.root / "lost-storage")
        self.assertIn("recovery input missing", self.run_boot_trigger(ok=False))

    def test_fresh_repeated_install_and_offline_configuration(self):
        self.install()
        self.install()
        self.assertFalse(self.config.exists())
        self.assertTrue(self.unit.is_file())
        self.assertFalse(self.active.exists())
        self.assertFalse(self.enabled.is_symlink())
        self.seed_config()
        self.manager.rmdir()
        (self.run_dir / "fail").write_text("daemon-reload\n")
        self.install("1.0-2")
        self.assert_config()
        self.assertFalse(self.active.exists())
        self.assertFalse(self.enabled.is_symlink())

    def test_upgrade_reinstall_and_downgrade_preserve_activity_and_enablement(self):
        self.install()
        self.seed_config()
        for enabled, running in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(enabled=enabled, running=running):
                self.enabled.unlink(missing_ok=True)
                self.active.unlink(missing_ok=True)
                if enabled:
                    self.enable()
                if running:
                    self.chroot("/usr/bin/systemctl", "start", UNIT)
                starts = self.run_dir / "starts"
                starts.unlink(missing_ok=True)
                for version in ("1.0-2", "1.0-2", "1.0-1"):
                    self.install(version)
                    self.assert_backup_version(version)
                    self.assert_config()
                    self.assertEqual(self.active.exists(), running)
                    self.assertEqual(self.enabled.is_symlink(), enabled)
                if running:
                    self.assertEqual(starts.read_text().splitlines(), ["1.0-2", "1.0-2", "1.0-1"])
                else:
                    self.assertFalse(starts.exists())

    def test_failed_checks_preserve_live_process_and_abort_configuration(self):
        self.install()
        self.seed_config()
        self.enable()
        self.chroot("/usr/bin/systemctl", "start", UNIT)
        for fault in ("missing", "empty", "directory", "invalid", "no-tun", "wrong-tun"):
            with self.subTest(fault=fault):
                if fault == "missing":
                    self.config.unlink()
                elif fault == "empty":
                    self.config.write_bytes(b"")
                elif fault == "directory":
                    self.config.unlink()
                    self.config.mkdir()
                elif fault == "invalid":
                    (self.run_dir / "invalid").touch()
                else:
                    self.tun.unlink()
                    if fault == "wrong-tun":
                        self.tun.touch()
                expected = "TUN device" if fault.endswith("-tun") else "configuration"
                self.assertIn(expected, self.chroot("/usr/bin/systemctl", "start", UNIT, ok=False))
                self.assertIn(expected, self.install("1.0-2", ok=False))
                self.assert_backup_version("1.0-1")
                self.assertTrue(self.active.exists())
                self.assertTrue(self.enabled.is_symlink())
                self.assertEqual((self.run_dir / "starts").read_text(), "1.0-1\n")
                if fault == "directory":
                    self.config.rmdir()
                elif fault == "invalid":
                    (self.run_dir / "invalid").unlink()
                elif fault.endswith("-tun"):
                    self.tun.unlink(missing_ok=True)
                    self.tun.symlink_to("/dev/null")
                self.seed_config()
        self.dpkg("--configure", PACKAGE)
        self.assertEqual((self.run_dir / "starts").read_text().splitlines(), ["1.0-1", "1.0-2"])

    def test_failed_reload_and_restart_are_reported_without_rollback(self):
        self.install()
        self.seed_config()
        self.chroot("/usr/bin/systemctl", "start", UNIT)
        fail = self.run_dir / "fail"
        for action in ("daemon-reload", "try-restart"):
            with self.subTest(action=action):
                fail.write_text(f"{action}\n")
                self.install("1.0-2", ok=False)
                self.assertEqual(self.active.exists(), action == "daemon-reload")
                self.assert_config()
                self.assertEqual((self.run_dir / "starts").read_text(), "1.0-1\n")
                self.assertIn(b"1.0-2", (self.root / "usr/bin/easytier-core").read_bytes())
        fail.unlink()
        self.dpkg("--configure", PACKAGE)
        self.assertFalse(self.active.exists())
        self.chroot("/usr/bin/systemctl", "start", UNIT)
        self.assertEqual((self.run_dir / "starts").read_text().splitlines(), ["1.0-1", "1.0-2"])

    def test_failed_mount_stop_does_not_disarm_removal(self):
        self.install()
        self.enable()
        (self.run_dir / "fail").write_text("mount-stop\n")
        self.dpkg("--remove", PACKAGE, ok=False)
        self.assertTrue(self.unit.is_file())
        self.assertTrue(self.trigger.is_symlink())
        self.assertTrue(self.policy.is_symlink())
        self.assert_backup_version("1.0-1")

    def test_remove_blocks_boot_and_purge_only_removes_config(self):
        self.install()
        self.seed_config()
        self.enable()
        self.chroot("/usr/bin/systemctl", "start", UNIT)
        sentinel = self.data / "user.key"
        sentinel.write_bytes(b"keep")
        shared_hook = self.root / "data/on_boot.d/other.sh"
        shared_hook.parent.mkdir()
        shared_hook.write_bytes(b"unrelated")
        (self.run_dir / "boot-racing").touch()
        self.dpkg("--remove", PACKAGE)
        self.assert_config()
        self.assertFalse(self.active.exists())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.enabled.is_symlink())
        self.assertFalse(self.trigger.is_symlink())
        self.assertFalse(self.backup.parent.exists())
        self.assertFalse(self.policy.parent.exists())
        self.dpkg("--remove", PACKAGE)
        self.dpkg("--purge", PACKAGE)
        self.dpkg("--purge", PACKAGE)
        self.assertFalse(self.config.exists())
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(shared_hook.read_bytes(), b"unrelated")

    def test_abort_arguments_do_not_disarm_or_purge(self):
        self.install()
        self.seed_config()
        self.enable()
        self.chroot("/usr/bin/systemctl", "start", UNIT)
        fail = self.run_dir / "fail"
        fail.write_text("stop\n")
        self.dpkg("--remove", PACKAGE, ok=False)  # Invokes postinst abort-remove.
        scripts = "/var/lib/dpkg/info/easytier-unifi"
        for script, action in (("prerm", "failed-upgrade"), ("prerm", "deconfigure"),
                               ("postinst", "abort-upgrade"), ("postinst", "abort-deconfigure"),
                               ("postrm", "abort-install"), ("postrm", "abort-upgrade"),
                               ("postrm", "failed-upgrade"), ("postrm", "disappear")):
            self.chroot(f"{scripts}.{script}", action, "1.0-1", "1.0-2")
        self.assert_config()
        self.assertTrue(self.unit.is_file())
        self.assertTrue(self.active.exists())
        self.assertTrue(self.enabled.is_symlink())

    def test_purge_unlinks_config_symlink_without_touching_target(self):
        self.install()
        target = self.data / "other.toml"
        target.write_bytes(CONFIG)
        self.config.symlink_to(target.name)
        self.dpkg("--purge", PACKAGE)
        self.assertFalse(self.config.is_symlink())
        self.assertEqual(target.read_bytes(), CONFIG)

    def test_purge_refuses_symlinked_data_directory(self):
        self.install()
        self.seed_config()
        self.dpkg("--remove", PACKAGE)
        outside = self.data.with_name("unrelated")
        self.data.rename(outside)
        self.data.symlink_to(outside.name)
        self.assertIn("refusing to purge", self.dpkg("--purge", PACKAGE, ok=False))
        self.assertEqual((outside / self.config.name).read_bytes(), CONFIG)


if __name__ == "__main__":
    unittest.main()
