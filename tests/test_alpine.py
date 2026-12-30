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
            upstream = root / "upstream"
            upstream.mkdir()
            archive = upstream / ASSET
            with zipfile.ZipFile(archive, "w") as zf:
                for name in ("easytier-core", "easytier-cli"):
                    zf.writestr(f"easytier-v2.7.2/{name}", executable())
            (upstream / "UPSTREAM_COMMIT").write_text("a" * 40 + "\n")
            (upstream / "SHA256SUMS").write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {ASSET}\n")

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
