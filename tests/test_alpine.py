import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import alpine
import build

TAG = "v2.7.2-1"
ASSET = "easytier-linux-x86_64-v2.7.2.zip"


def executable(*, machine=62, segment=1):
    start = 0x400000
    ident = b"\x7fELF\x02\x01\x01".ljust(16, b"\x00")
    header = struct.pack("<16sHHIQQQIHHHHHH", ident, 2, machine, 1, start, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    program = struct.pack("<IIQQQQQQ", segment, 5, 0, start, start, 120, 120, 4096)
    return header + program


def fixture_upstream(root):
    upstream = root / "upstream"
    upstream.mkdir()
    archive = upstream / ASSET
    with zipfile.ZipFile(archive, "w") as zf:
        for name in ("easytier-core", "easytier-cli"):
            zf.writestr(f"easytier-v2.7.2/{name}", executable())
    (upstream / "UPSTREAM_COMMIT").write_text("a" * 40 + "\n")
    (upstream / "SHA256SUMS").write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {ASSET}\n")
    return upstream


class TestAlpine(unittest.TestCase):
    def test_rejects_wrong_arch_loader_and_truncated_program_headers(self):
        for data, reason in (
            (executable(machine=183), "x86_64"),
            (executable(segment=3), "self-contained"),
            (executable(segment=2), "self-contained"),
            (executable()[:-1], "executable header"),
            (executable(segment=0), "entry point"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(build.BuildError, reason):
                alpine._check_static_elf(data, "fixture")

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("apk"), "requires root and Alpine apk-tools 3")
    def test_reproducible_package_and_invalid_upstream(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = fixture_upstream(root)
            archive = upstream / ASSET

            first = alpine.build(TAG, dist=root / "first", upstream=upstream)
            old_umask = os.umask(0o077)
            try:
                second = alpine.build(TAG, dist=root / "second", upstream=upstream)
            finally:
                os.umask(old_umask)
            name = "easytier-2.7.2-r1-x86_64.apk"
            for artifact in (name, "provenance.txt", "SHA256SUMS"):
                self.assertEqual((first / artifact).read_bytes(), (second / artifact).read_bytes())

            extract = root / "extract"
            extract.mkdir()
            subprocess.run(["apk", "extract", "--allow-untrusted", str(first / name)], cwd=extract, check=True)
            self.assertEqual((extract / "usr/bin/easytier-core").stat().st_mode & 0o777, 0o755)
            self.assertEqual((extract / "usr/bin/easytier-cli").read_bytes(), executable())
            self.assertEqual((extract / "etc/easytier/config.toml.example").read_bytes(),
                             (build.ROOT / "config.toml.example").read_bytes())
            self.assertFalse((extract / "etc/easytier/config.toml").exists())
            self.assertFalse((extract / "etc/runlevels").exists())
            licenses = extract / "usr/share/licenses/easytier"
            self.assertEqual((licenses / "provenance.txt").read_bytes(), (first / "provenance.txt").read_bytes())
            for license_name, source in build._LICENSE_INPUTS.items():
                self.assertEqual((licenses / license_name).read_bytes(), (build.ROOT / source).read_bytes())

            archive.write_bytes(b"corrupt")
            rejected = root / "rejected"
            with self.assertRaisesRegex(build.BuildError, "checksum mismatch"):
                alpine.build(TAG, dist=rejected, upstream=upstream)
            self.assertFalse(rejected.exists())

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("apk"), "requires root and Alpine apk-tools 3")
    def test_manual_install_upgrade_and_remove_without_a_key(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = fixture_upstream(root)
            system = root / "system"
            system.mkdir()
            apk = ["apk", "--root", str(system), "--network=no"]
            config = system / "etc/easytier/config.toml"
            runlevel = system / "etc/runlevels/default"
            enabled = runlevel / "easytier"
            installed_files = ("usr/bin/easytier-core", "usr/bin/easytier-cli", "etc/init.d/easytier",
                               "etc/easytier/config.toml.example")

            def package(revision):
                dist = alpine.build(f"v2.7.2-{revision}", dist=root / f"r{revision}", upstream=upstream)
                subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=dist, check=True)
                return str(dist / f"easytier-2.7.2-r{revision}-x86_64.apk")

            first = package(1)
            install = [*apk, "add", "--initdb"]
            untrusted = subprocess.run([*install, first], capture_output=True, text=True)
            self.assertNotEqual(untrusted.returncode, 0)
            self.assertIn("UNTRUSTED", untrusted.stderr)
            subprocess.run([*install, "--allow-untrusted", first], check=True)
            for name in installed_files:
                self.assertTrue((system / name).is_file(), name)
            self.assertFalse(config.exists())
            self.assertFalse(runlevel.exists())

            config.write_text('network_name = "local"\n')
            config.chmod(0o600)
            runlevel.mkdir(parents=True)
            enabled.symlink_to("../../init.d/easytier")

            subprocess.run([*apk, "add", "--allow-untrusted", package(2)], check=True)
            subprocess.run([*apk, "info", "--exists", "easytier=2.7.2-r2"], check=True)
            self.assertEqual(config.read_text(), 'network_name = "local"\n')
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual(os.readlink(enabled), "../../init.d/easytier")

            enabled.unlink()  # The administrator removes the runlevel entry before uninstalling.
            subprocess.run([*apk, "del", "easytier"], check=True)
            for name in installed_files:
                self.assertFalse((system / name).exists(), name)
            self.assertEqual(config.read_text(), 'network_name = "local"\n')
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
