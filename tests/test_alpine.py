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

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("apk") and shutil.which("openssl"),
                         "requires root, Alpine apk-tools 3 and openssl")
    def test_signed_build_requires_expected_key_and_installs_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = fixture_upstream(root)
            system = root / "system"
            keys = system / "etc/apk/keys"
            keys.mkdir(parents=True)

            def keypair(name):
                private = root / f"{name}.rsa"
                public = root / f"{name}.rsa.pub"
                subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-out", str(private)],
                               check=True, capture_output=True)
                subprocess.run(["openssl", "pkey", "-in", str(private), "-pubout", "-out", str(public)],
                               check=True, capture_output=True)
                return private, public

            private, public = keypair("signer")
            _, wrong = keypair("other")
            sign = ("--sign-key", str(private))
            trust = ("--sign-pubkey", str(public))

            def build_apk(dist, *options):
                return subprocess.run(
                    ["python3", str(build.ROOT / "alpine.py"), TAG, "--upstream", str(upstream),
                     "--dist", str(dist), *options], capture_output=True, text=True,
                )

            dist = root / "dist"
            signed = build_apk(dist, *sign, *trust)
            self.assertEqual(signed.returncode, 0, signed.stderr)
            name = "easytier-2.7.2-r1-x86_64.apk"
            package = dist / name
            self.assertEqual({entry.name for entry in dist.iterdir()}, {name, "SHA256SUMS", "provenance.txt"})
            subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=dist, check=True, capture_output=True)

            for label, options, diagnostic in (
                ("private-only", sign, "must be used together"),
                ("public-only", trust, "must be used together"),
                ("wrong-key", (*sign, "--sign-pubkey", str(wrong)), "apk verify failed"),
            ):
                with self.subTest(label=label):
                    rejected = root / label
                    result = build_apk(rejected, *options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(diagnostic, result.stderr)
                    self.assertFalse(rejected.exists())

            install = ["apk", "add", "--root", str(system), "--initdb", "--network=no", str(package)]
            untrusted = subprocess.run(install, capture_output=True, text=True)
            self.assertNotEqual(untrusted.returncode, 0)
            self.assertIn("UNTRUSTED", untrusted.stderr)
            self.assertFalse((system / "usr/bin/easytier-core").exists())
            shutil.copyfile(public, keys / public.name)
            trusted = subprocess.run(install, capture_output=True, text=True)
            self.assertEqual(trusted.returncode, 0, trusted.stderr)
            self.assertEqual((system / "usr/bin/easytier-core").read_bytes(), executable())
