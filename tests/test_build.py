from copy import copy
import gzip
import hashlib
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import build as buildmod  # noqa: E402
from publish import _release_assets  # noqa: E402

TAG = "v2.7.2-2"
VERSION = "2.7.2-2"
UPSTREAM = "v2.7.2"
COMMIT = "0123456789abcdef0123456789abcdef01234567"

TARGETS = {
    "mipsel-3.4": ("mipsel", 32, 1, 8),
    "mips-3.4": ("mips", 32, 2, 8),
    "aarch64-3.10": ("aarch64", 64, 1, 183),
}

IPK_NAMES = {f"easytier_{VERSION}_{arch}.ipk" for arch in TARGETS}
UNIFI_NAME = f"easytier-unifi_{VERSION}_arm64.deb"
UNIFI_DOC = "./usr/share/easytier-unifi"
UNIFI_UNIT = "./usr/lib/systemd/system/easytier.service"
UNIFI_CHECK = "./usr/lib/easytier-unifi/check-config"
RELEASE_FILES = IPK_NAMES | {UNIFI_NAME, "SHA256SUMS", "provenance.txt"}


def make_elf(bits=64, endian=1, machine=183, marker=b"binary", *, kind=2):
    ident = b"\x7fELF" + bytes([1 if bits == 32 else 2, endian, 1]) + bytes(9)
    order = "<" if endian == 1 else ">"
    layout = "HHIIIIIHHHHHH" if bits == 32 else "HHIQQQIHHHHHH"
    header = ident + struct.pack(
        order + layout, kind, machine, 1, 0, 0, 0, 0, 52 if bits == 32 else 64, 0, 0, 0, 0, 0)
    return header + marker


def invalid_elf_headers(binary, header_size):
    byteorder = "big" if binary[5] == 2 else "little"
    size_offset = 40 if header_size == 52 else 52
    return {
        "truncated after machine": binary[:20],
        "truncated": binary[:header_size - 1],
        "relocatable": binary[:16] + (1).to_bytes(2, byteorder) + binary[18:],
        "bad ident version": binary[:6] + b"\x00" + binary[7:],
        "bad header version": binary[:20] + bytes(4) + binary[24:],
        "bad declared size": binary[:size_offset] + bytes(2) + binary[size_offset + 2:],
    }


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "root"
        self.upstream = self.tmp / "upstream"
        self.dist = self.tmp / "dist"
        self.example = (REPO / "config.toml.example").read_bytes()
        self.write_file(self.root / "config.toml.example", self.example)
        for path in (
            "LICENSE", "licenses/EasyTier-LICENSE", "licenses/GPL-3.0", "licenses/NOTICE",
            "entware/data/opt/etc/init.d/S99easytier",
            "entware/data/opt/share/easytier/service.sh",
            "entware/control/postinst", "entware/control/prerm",
            "unifi/debian/easytier.service",
            "unifi/debian/check-config",
            "unifi/debian/recovery-cache",
            "unifi/debian/easytierboot.target",
            "unifi/debian/etc-systemd-system-easytierboot.target.wants.mount",
            "unifi/debian/easytier-unifi-recover.service", "unifi/debian/recover",
            "unifi/debian/postinst", "unifi/debian/prerm", "unifi/debian/postrm",
        ):
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / path, target)
        self.write_file(self.root / "entware/data/opt/etc/easytier/config.toml.example", "stale\n")
        self.binaries = {}
        self.write_upstream()

    def write_file(self, path, text, mode=0o644):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode() if isinstance(text, str) else text)
        path.chmod(mode)

    def write_upstream(self, override=None):
        upstream = Path(self.upstream)
        upstream.mkdir(parents=True, exist_ok=True)
        for arch, (zip_arch, bits, endian, machine) in TARGETS.items():
            core = make_elf(bits, endian, machine, f"core-{arch}".encode())
            cli = make_elf(bits, endian, machine, f"cli-{arch}".encode(), kind=3)
            if override and zip_arch in override:
                core = override[zip_arch].get("core", core)
                cli = override[zip_arch].get("cli", cli)
            self.binaries[zip_arch] = {"core": core, "cli": cli}
            zpath = upstream / f"easytier-linux-{zip_arch}-{UPSTREAM}.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(f"easytier-linux-{zip_arch}/easytier-core", core)
                zf.writestr(f"easytier-linux-{zip_arch}/easytier-cli", cli)
                zf.writestr(f"easytier-linux-{zip_arch}/easytier-web", b"unused")
        sums = []
        for zpath in sorted(upstream.glob("easytier-linux-*.zip")):
            sums.append(f"{sha256(zpath.read_bytes())}  {zpath.name}")
        (upstream / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        (upstream / "UPSTREAM_COMMIT").write_text(COMMIT + "\n")

    def build(self, tag=TAG, dist=None):
        return buildmod.build(tag, root=self.root, dist=dist or self.dist, upstream=self.upstream)

    def read_tar(self, data):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            return {m.name: (m, tf.extractfile(m).read() if m.isfile() else None) for m in tf.getmembers()}

    def replace_tar_member(self, raw, name, replace=None, **metadata):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for member, (info, data) in self.read_tar(raw).items():
                if member == name:
                    if replace is not None:
                        data = replace(data)
                        info.size = len(data)
                    for field, value in metadata.items():
                        setattr(info, field, value)
                archive.addfile(info, io.BytesIO(data) if data is not None else None)
        return buffer.getvalue()

    def replace_deb_member(self, raw, layer, change):
        # Mutate a genuine DEB without letting dpkg-deb normalize the malformed fixture.
        with tempfile.TemporaryDirectory(dir=self.tmp) as work:
            package = Path(work) / "package.deb"
            package.write_bytes(raw)
            member = Path(work) / layer
            member.write_bytes(change(subprocess.check_output(["ar", "p", package, layer])))
            subprocess.run(["ar", "r", package, member], check=True)
            return package.read_bytes()

    def change_package_tar(self, raw, package, layer, change):
        if package == UNIFI_NAME:
            return self.replace_deb_member(raw, layer, change)
        if layer is not None:
            return self.replace_tar_member(raw, layer, change)
        return change(raw)

    def test_incomplete_service_cannot_be_published(self):
        (self.root / "entware/data/opt/share/easytier/service.sh").unlink()
        with self.assertRaises(buildmod.VerificationError):
            self.build()
        self.assertFalse(self.dist.exists())

    def test_builds_exact_release_file_set_and_verifies(self):
        out = self.build()
        self.assertEqual({p.name for p in out.iterdir()}, RELEASE_FILES)
        self.assertIsNone(buildmod.verify(out, TAG))

        lines = (out / "SHA256SUMS").read_text().splitlines()
        sum_names = [line.split("  ", 1)[1] for line in lines]
        self.assertEqual(set(sum_names), IPK_NAMES | {UNIFI_NAME, "provenance.txt"})
        for line in lines:
            digest, name = line.split("  ", 1)
            self.assertEqual(digest, sha256((out / name).read_bytes()))

        provenance = (out / "provenance.txt").read_text()
        self.assertIn(f"tag={TAG}\n", provenance)
        self.assertIn(f"version={VERSION}\n", provenance)
        self.assertIn(f"upstream_tag={UPSTREAM}\n", provenance)
        self.assertIn(f"upstream_commit={COMMIT}\n", provenance)
        self.assertIn(f"upstream_source=https://github.com/EasyTier/EasyTier/tree/{COMMIT}\n", provenance)
        for arch, (zip_arch, *_rest) in TARGETS.items():
            zname = f"easytier-linux-{zip_arch}-{UPSTREAM}.zip"
            self.assertIn(f"asset.{zname}=sha256:{sha256((self.upstream / zname).read_bytes())}", provenance)
        self.assertIn(f"asset.SHA256SUMS=sha256:{sha256((self.upstream / 'SHA256SUMS').read_bytes())}", provenance)
        for name in ("EasyTier-LICENSE", "GPL-3.0"):
            digest = sha256((REPO / "licenses" / name).read_bytes())
            self.assertIn(f"license.{name}=sha256:{digest}", provenance)
        for name in IPK_NAMES | {UNIFI_NAME}:
            self.assertNotIn(f"package.{name}=", provenance)

    def test_entware_ipk_is_gzip_tar_with_expected_contents(self):
        out = self.build()
        for arch, (zip_arch, *_rest) in TARGETS.items():
            ipk = out / f"easytier_{VERSION}_{arch}.ipk"
            raw = ipk.read_bytes()
            self.assertTrue(raw.startswith(b"\x1f\x8b"), arch)
            self.assertFalse(raw.startswith(b"!<arch>\n"), arch)
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as outer:
                outer_names = [m.name for m in outer.getmembers()]
                self.assertEqual(outer_names, ["./debian-binary", "./control.tar.gz", "./data.tar.gz"])
                self.assertEqual(outer.extractfile("./debian-binary").read(), b"2.0\n")
                control = self.read_tar(outer.extractfile("./control.tar.gz").read())
                data = self.read_tar(outer.extractfile("./data.tar.gz").read())
            self.assertEqual(set(control), {"./control", "./postinst", "./prerm"})
            control_text = control["./control"][1].decode()
            self.assertIn("Package: easytier\n", control_text)
            self.assertIn(f"Version: {VERSION}\n", control_text)
            self.assertIn(f"Architecture: {arch}\n", control_text)
            self.assertTrue(control["./postinst"][0].mode & 0o100)
            self.assertTrue(control["./prerm"][0].mode & 0o100)

            files = {name: value for name, value in data.items() if not value[0].isdir()}
            expected_files = {
                "./opt/bin/easytier-core",
                "./opt/bin/easytier-cli",
                "./opt/etc/easytier/config.toml.example",
                "./opt/etc/init.d/S99easytier",
                "./opt/share/easytier/service.sh",
                "./opt/share/licenses/easytier/EasyTier-LICENSE",
                "./opt/share/licenses/easytier/GPL-3.0",
                "./opt/share/licenses/easytier/NOTICE",
                "./opt/share/licenses/easytier/PACKAGER-LICENSE",
                "./opt/share/licenses/easytier/provenance.txt",
            }
            self.assertEqual(set(files), expected_files)
            self.assertEqual(files["./opt/bin/easytier-core"][1], self.binaries[zip_arch]["core"])
            self.assertEqual(files["./opt/bin/easytier-cli"][1], self.binaries[zip_arch]["cli"])
            self.assertEqual(files["./opt/bin/easytier-core"][0].mode & 0o777, 0o755)
            self.assertEqual(files["./opt/bin/easytier-cli"][0].mode & 0o777, 0o755)
            self.assertEqual(files["./opt/etc/easytier/config.toml.example"][1], self.example)
            self.assertEqual(files["./opt/etc/easytier/config.toml.example"][0].mode & 0o777, 0o644)
            self.assertEqual(files["./opt/share/licenses/easytier/provenance.txt"][1], (out / "provenance.txt").read_bytes())
            for name in data:
                self.assertFalse(name.endswith("config.toml"), name)
                self.assertNotIn("readme", name.lower())

    def test_unifi_deb_contains_only_expected_payload_and_control(self):
        self.write_file(self.root / "unifi/sub/README.md", "nested readme\n")
        self.write_file(self.root / "unifi/install.sh", "#!/bin/sh\nexit 1\n", 0o755)
        self.write_file(self.root / "unifi/debian/config.toml", "secret = 1\n")
        out = self.build()
        package = out / UNIFI_NAME
        data_tar = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", package])
        expected = {
            UNIFI_UNIT: (self.root / "unifi/debian/easytier.service").read_bytes(),
            UNIFI_CHECK: (self.root / "unifi/debian/check-config").read_bytes(),
            "./usr/lib/easytier-unifi/recovery-cache": (self.root / "unifi/debian/recovery-cache").read_bytes(),
            **{f"./usr/lib/systemd/system/{unit}": (self.root / "unifi/debian" / unit).read_bytes()
               for unit in ("easytierboot.target", "etc-systemd-system-easytierboot.target.wants.mount")},
            "./etc/systemd/system/easytier-unifi-recover.service": (
                self.root / "unifi/debian/easytier-unifi-recover.service").read_bytes(),
            "./etc/easytier-unifi/recover": (self.root / "unifi/debian/recover").read_bytes(),
            "./usr/bin/easytier-core": self.binaries["aarch64"]["core"],
            "./usr/bin/easytier-cli": self.binaries["aarch64"]["cli"],
            f"{UNIFI_DOC}/config.toml.example": self.example,
            f"{UNIFI_DOC}/EasyTier-LICENSE": (self.root / "licenses/EasyTier-LICENSE").read_bytes(),
            f"{UNIFI_DOC}/GPL-3.0": (self.root / "licenses/GPL-3.0").read_bytes(),
            f"{UNIFI_DOC}/NOTICE": (self.root / "licenses/NOTICE").read_bytes(),
            f"{UNIFI_DOC}/PACKAGER-LICENSE": (self.root / "LICENSE").read_bytes(),
            f"{UNIFI_DOC}/provenance.txt": (out / "provenance.txt").read_bytes(),
        }
        with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r:") as archive:
            files = {}
            for entry in archive:
                self.assertEqual((entry.uid, entry.gid), (0, 0), entry.name)
                executable = (entry.isdir() or entry.name.startswith("./usr/bin/") or
                              entry.name in (UNIFI_CHECK, "./usr/lib/easytier-unifi/recovery-cache"))
                mode = 0o755 if executable else 0o644
                self.assertEqual(entry.mode, mode, entry.name)
                if not entry.isdir():
                    self.assertTrue(entry.isfile(), entry.name)
                    files[entry.name] = archive.extractfile(entry).read()
            manifest = files.pop("./usr/lib/easytier-unifi/recovery-files")
            recovery_control = files.pop("./usr/lib/easytier-unifi/recovery-control")
            self.assertEqual(files, expected)
        control = self.tmp / "control"
        subprocess.run(["dpkg-deb", "-e", package, control], check=True)
        self.assertEqual({p.name for p in control.iterdir()}, {"control", "postinst", "prerm", "postrm"})
        self.assertEqual(recovery_control, (control / "control").read_bytes())
        self.assertIn(f"0755  {sha256(expected['./usr/bin/easytier-core'])}  usr/bin/easytier-core\n".encode(), manifest)
        for name in ("postinst", "prerm", "postrm"):
            self.assertEqual(stat.S_IMODE((control / name).stat().st_mode), 0o755, name)
        fields = dict(line.split(": ", 1) for line in (control / "control").read_text().splitlines())
        self.assertEqual(fields["Package"], "easytier-unifi")
        self.assertEqual(fields["Version"], VERSION)
        self.assertEqual(fields["Architecture"], "arm64")
        self.assertEqual(fields["Depends"], "systemd, python3:any")
        self.assertRegex(fields["Maintainer"], r".+ <[^ >]+@[^ >]+>")
        self.assertTrue(fields["Description"])

    def test_missing_debian_lifecycle_file_blocks_build(self):
        for name in ("easytier.service", "check-config", "postinst", "prerm", "postrm"):
            with self.subTest(name=name):
                path = self.root / "unifi/debian" / name
                path.unlink()
                try:
                    with self.assertRaisesRegex(buildmod.BuildError, f"missing regular UniFi lifecycle file: .*{name}"):
                        self.build()
                    self.assertFalse(self.dist.exists())
                finally:
                    shutil.copy2(REPO / "unifi/debian" / name, path)

    def test_rejects_elf_target_mismatch(self):
        self.write_upstream(override={"mipsel": {"core": make_elf(64, 1, 183, b"wrong")}})
        with self.assertRaisesRegex(buildmod.BuildError, "mipsel"):
            self.build()

    def test_build_rejects_invalid_executable_elf_headers(self):
        for case, binary in invalid_elf_headers(make_elf(), 64).items():
            with self.subTest(case=case):
                self.write_upstream(override={"aarch64": {"core": binary}})
                out = self.tmp / case
                with self.assertRaisesRegex(buildmod.BuildError, "easytier-core.*ELF"):
                    self.build(dist=out)
                self.assertFalse(out.exists())

    def test_rejects_upstream_checksum_mismatch(self):
        zpath = self.upstream / f"easytier-linux-mipsel-{UPSTREAM}.zip"
        zpath.write_bytes(zpath.read_bytes() + b"tampered")
        with self.assertRaisesRegex(buildmod.BuildError, "SHA-256|checksum|digest"):
            self.build()

    def test_rejects_non_regular_upstream_binaries(self):
        zpath = self.upstream / f"easytier-linux-aarch64-{UPSTREAM}.zip"
        sums = self.upstream / "SHA256SUMS"
        original_sums = sums.read_text()
        original_digest = sha256(zpath.read_bytes())
        for tool, creator, attrs in (
            ("core", 3, stat.S_IFLNK << 16),
            ("cli", 3, stat.S_IFIFO << 16),
            ("core", 0, 0x10),
        ):
            with self.subTest(tool=tool, creator=creator, attrs=attrs):
                with zipfile.ZipFile(zpath, "w") as archive:
                    for executable, binary in self.binaries["aarch64"].items():
                        member = zipfile.ZipInfo(f"easytier-linux-aarch64/easytier-{executable}")
                        if tool == executable:
                            member.create_system, member.external_attr = creator, attrs
                        archive.writestr(member, binary)
                sums.write_text(original_sums.replace(original_digest, sha256(zpath.read_bytes())))
                with self.assertRaisesRegex(buildmod.BuildError, f"easytier-{tool}: expected a regular file"):
                    self.build()
                self.assertFalse(self.dist.exists())

    def test_rejects_live_config_in_entware_sources(self):
        self.write_file(self.root / "entware/data/opt/etc/easytier/config.toml", "secret = 1\n")
        with self.assertRaisesRegex(buildmod.BuildError, "config.toml"):
            self.build()

    def test_excludes_entware_platform_readme(self):
        self.write_file(self.root / "entware/data/opt/README.md", "docs\n")
        out = self.build()
        ipk = out / f"easytier_{VERSION}_mipsel-3.4.ipk"
        with tarfile.open(ipk, "r:gz") as outer:
            data = self.read_tar(outer.extractfile("./data.tar.gz").read())
        self.assertNotIn("./opt/README.md", data)

    def test_verify_rejects_missing_extra_tampered_and_wrong_tag(self):
        out = self.build()
        buildmod.verify(out, TAG)

        with self.assertRaises(buildmod.VerificationError):
            buildmod.verify(out, "v2.7.2-3")

        legacy = out / f"easytier-unifi_{VERSION}_arm64.tar.gz"
        legacy.write_bytes(b"old format")
        with self.assertRaisesRegex(buildmod.VerificationError, "unexpected"):
            buildmod.verify(out, TAG)
        legacy.unlink()

        extra = out / "unexpected.txt"
        extra.write_text("extra\n")
        with self.assertRaises(buildmod.VerificationError):
            buildmod.verify(out, TAG)
        extra.unlink()

        package = out / f"easytier_{VERSION}_mips-3.4.ipk"
        original = package.read_bytes()
        package.write_bytes(original + b"x")
        with self.assertRaises(buildmod.VerificationError):
            buildmod.verify(out, TAG)
        package.write_bytes(original)

        provenance = out / "provenance.txt"
        provenance.write_text(f"tag={TAG}\nversion={VERSION}\nupstream_tag={UPSTREAM}\n")
        # Recompute the sum for the tampered provenance; structural checks still fail.
        lines = []
        for line in (out / "SHA256SUMS").read_text().splitlines():
            _, name = line.split("  ", 1)
            lines.append(f"{sha256((out / name).read_bytes())}  {name}")
        (out / "SHA256SUMS").write_text("\n".join(lines) + "\n")
        with self.assertRaises(buildmod.VerificationError):
            buildmod.verify(out, TAG)

        provenance.unlink()
        with self.assertRaises(buildmod.VerificationError):
            buildmod.verify(out, TAG)

    def test_verify_rejects_tarball_renamed_to_deb_even_with_matching_checksum(self):
        out = self.build()
        archive = (out / f"easytier_{VERSION}_aarch64-3.10.ipk").read_bytes()
        package = out / UNIFI_NAME
        sums = out / "SHA256SUMS"
        sums.write_text(sums.read_text().replace(sha256(package.read_bytes()), sha256(archive)))
        package.write_bytes(archive)
        with self.assertRaisesRegex(buildmod.VerificationError, "not a Debian ar archive"):
            buildmod.verify(out, TAG)

    def test_publisher_rejects_extra_duplicate_and_partial_deb_members(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        package = out / UNIFI_NAME
        sums = out / "SHA256SUMS"
        original, manifest = package.read_bytes(), sums.read_text()
        extra = self.tmp / "_ignored"
        extra.write_bytes(b"unverified ar member\n")
        for case in ("extra", "duplicate", "partial"):
            with self.subTest(case=case):
                package.write_bytes(original)
                if case == "duplicate":
                    extra = self.tmp / "data.tar.gz"
                    extra.write_bytes(subprocess.check_output(["ar", "p", package, extra.name]))
                if case == "partial":
                    package.write_bytes(original + b"partial ar header")
                else:
                    subprocess.run(["ar", "q", package, extra], check=True)
                sums.write_text(manifest.replace(sha256(original), sha256(package.read_bytes())))
                with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, "unexpected DEB archive data"):
                        buildmod.verify(out, TAG)

    def test_release_assembly_requires_each_verified_variant_and_matching_provenance(self):
        arches = ("aarch64", "mips")
        candidates = self.tmp / "candidates"
        ipk = candidates / "packages-ipk"
        deb = candidates / "packages-deb"
        apk = candidates / "packages-apk"
        buildmod.build(TAG, root=self.root, upstream=self.upstream, dist=ipk, target="ipk")
        buildmod.build(TAG, root=self.root, upstream=self.upstream, dist=deb, target="deb")
        apk.mkdir()
        apk_names = {f"easytier-2.7.2-r2-{arch}.apk" for arch in arches}
        for name in apk_names:
            (apk / name).write_bytes(name.encode())
        provenance = "\n".join(line for line in (ipk / "provenance.txt").read_text().splitlines()
                               if "easytier-linux-mipsel" not in line).replace(VERSION, "2.7.2-r2") \
            .replace("tag=v2.7.2-r2", f"tag={TAG}") + "\n"
        (apk / "provenance.txt").write_text(provenance)
        buildmod._write_checksums(apk)
        metadata = self.tmp / "metadata"
        assets = _release_assets(TAG, candidates, arches, metadata)
        self.assertEqual(set(assets), RELEASE_FILES | apk_names)
        checksums = dict(line.split("  ", 1)[::-1] for line in (metadata / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(checksums, {name: sha256(path.read_bytes()) for name, (path, _) in assets.items()
                                    if name != "SHA256SUMS"})

        for directory in (ipk, deb, apk):
            with self.subTest(missing=directory.name):
                renamed = directory.with_suffix(".missing")
                directory.rename(renamed)
                try:
                    with self.assertRaisesRegex(buildmod.VerificationError, directory.name):
                        _release_assets(TAG, candidates, arches, self.tmp / "rejected")
                finally:
                    renamed.rename(directory)
        path = apk / next(iter(sorted(apk_names)))
        path.unlink()
        with self.assertRaisesRegex(buildmod.VerificationError, path.name):
            _release_assets(TAG, candidates, arches, self.tmp / "rejected")
        path.write_bytes(path.name.encode())
        other_commit = "f" * 40
        (apk / "provenance.txt").write_text(provenance.replace(COMMIT, other_commit))
        (apk / "SHA256SUMS").unlink()
        buildmod._write_checksums(apk)
        with self.assertRaisesRegex(buildmod.VerificationError, "disagree on provenance"):
            _release_assets(TAG, candidates, arches, self.tmp / "rejected")

    def test_verify_rejects_duplicate_tar_members_even_with_valid_checksums(self):
        out = self.build()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text().splitlines()

        def append_duplicate(raw, member, alias):
            entries = self.read_tar(raw)
            entries[alias] = entries[member]
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                for name, (info, payload) in entries.items():
                    info = copy(info)
                    info.name = name
                    if payload is not None:
                        info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload) if payload is not None else None)
                    if name == member == alias:
                        archive.addfile(info, io.BytesIO(payload))
            return buffer.getvalue()

        for package, layer, member, alias in (
            (ipk_name, None, "./debian-binary", "./debian-binary"),
            (ipk_name, "./control.tar.gz", "./control", "./control"),
            (ipk_name, "./data.tar.gz", "./opt/etc/easytier/config.toml.example",
             "opt/etc/easytier/config.toml.example"),
            (UNIFI_NAME, "data.tar.gz", f"{UNIFI_DOC}/config.toml.example",
             f"{UNIFI_DOC}/config.toml.example"),
        ):
            with self.subTest(package=package, layer=layer):
                path = out / package
                original = path.read_bytes()
                mutated = self.change_package_tar(
                    original, package, layer, lambda raw: append_duplicate(raw, member, alias))
                path.write_bytes(mutated)
                sums.write_text("\n".join(
                    f"{sha256(mutated)}  {package}" if line.split("  ", 1)[1] == package else line
                    for line in original_sums
                ) + "\n")
                try:
                    with self.assertRaisesRegex(buildmod.VerificationError, "duplicate tar entry"):
                        buildmod.verify(out, TAG)
                finally:
                    path.write_bytes(original)

    def test_publisher_rejects_unexpected_archive_entries_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        def append_entry(raw, name, is_dir):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                for info, payload in self.read_tar(raw).values():
                    archive.addfile(info, io.BytesIO(payload) if payload is not None else None)
                info = tarfile.TarInfo(name)
                if package == UNIFI_NAME:
                    info.uname = info.gname = "root"
                if is_dir:
                    info.type = tarfile.DIRTYPE
                    archive.addfile(info)
                else:
                    payload = b"unexpected packaging notes\n"
                    info.size = len(payload)
                    archive.addfile(info, io.BytesIO(payload))
            return buffer.getvalue()

        for package, layer, name, is_dir in (
            (ipk_name, "./control.tar.gz", "./notes.txt", False),
            (ipk_name, "./data.tar.gz", "./opt/share/easytier/notes.txt", False),
            (ipk_name, "./data.tar.gz", "./opt/share/easytier-extra", True),
            (UNIFI_NAME, "control.tar.gz", "./preinst", False),
            (UNIFI_NAME, "data.tar.gz", "./extras", True),
            (UNIFI_NAME, "data.tar.gz", "./data/easytier/config.toml", False),
        ):
            with self.subTest(package=package, layer=layer, name=name):
                path = out / package
                original = path.read_bytes()
                changed = self.change_package_tar(original, package, layer,
                                                  lambda raw: append_entry(raw, name, is_dir))
                path.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                try:
                    with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                        with self.assertRaisesRegex(buildmod.VerificationError, "unexpected archive entry") as error:
                            buildmod.verify(out, TAG)
                    self.assertIn(name, str(error.exception))
                finally:
                    path.write_bytes(original)
                    sums.write_text(original_sums)

    def test_publisher_rejects_unexpected_archive_modes_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        for package, layer, member, mode, expected in (
            (ipk_name, None, "./debian-binary", 0o600, "0644"),
            (ipk_name, "./control.tar.gz", "./control", 0o664, "0644"),
            (ipk_name, "./control.tar.gz", "./postinst", 0o4755, "0755"),
            (ipk_name, "./control.tar.gz", "./prerm", 0o6755, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/bin", 0o777, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/bin/easytier-core", 0o775, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/bin/easytier-cli", 0o700, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/etc/init.d/S99easytier", 0o777, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/share/easytier/service.sh", 0o775, "0755"),
            (ipk_name, "./data.tar.gz", "./opt/etc/easytier/config.toml.example", 0o600, "0644"),
            (UNIFI_NAME, "control.tar.gz", "./control", 0o4777, "0644"),
            (UNIFI_NAME, "control.tar.gz", "./postinst", 0o644, "0755"),
            (UNIFI_NAME, "data.tar.gz", "./usr/bin/easytier-core", 0o644, "0755"),
            (UNIFI_NAME, "data.tar.gz", "./usr/bin/easytier-cli", 0o644, "0755"),
            (UNIFI_NAME, "data.tar.gz", UNIFI_DOC, 0o644, "0755"),
            (UNIFI_NAME, "data.tar.gz", f"{UNIFI_DOC}/NOTICE", 0o755, "0644"),
            (UNIFI_NAME, "data.tar.gz", f"{UNIFI_DOC}/provenance.txt", 0o666, "0644"),
            (UNIFI_NAME, "data.tar.gz", UNIFI_UNIT, 0o666, "0644"),
        ):
            with self.subTest(package=package, member=member, mode=oct(mode)):
                path = out / package
                original = path.read_bytes()
                changed = self.change_package_tar(original, package, layer,
                                                  lambda raw: self.replace_tar_member(raw, member, mode=mode))
                path.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                try:
                    with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                        with self.assertRaisesRegex(buildmod.VerificationError, f"expected mode {expected}") as error:
                            buildmod.verify(out, TAG)
                    self.assertIn(member, str(error.exception))
                finally:
                    path.write_bytes(original)
                    sums.write_text(original_sums)

    def test_publisher_rejects_unexpected_archive_owners_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        for package, layer, member in (
            (ipk_name, None, "./debian-binary"),
            (ipk_name, "./control.tar.gz", "./postinst"),
            (ipk_name, "./data.tar.gz", "./opt/bin"),
            (UNIFI_NAME, "data.tar.gz", UNIFI_UNIT),
        ):
            path = out / package
            original = path.read_bytes()
            for field, value in (("uid", 1000), ("gid", 1000), ("uname", "builder"), ("gname", "builder")):
                with self.subTest(package=package, layer=layer, member=member, field=field):
                    changed = self.change_package_tar(
                        original, package, layer,
                        lambda raw: self.replace_tar_member(raw, member, **{field: value}))
                    path.write_bytes(changed)
                    sums.write_text(original_sums.replace(
                        f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                    try:
                        with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                            with self.assertRaisesRegex(buildmod.VerificationError, "unexpected tar ownership") as error:
                                buildmod.verify(out, TAG)
                        self.assertIn(member, str(error.exception))
                    finally:
                        path.write_bytes(original)
                        sums.write_text(original_sums)

    def test_publisher_rejects_damaged_gzip_trailers_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        def corrupt_crc(raw):
            return raw[:-8] + bytes([raw[-8] ^ 1]) + raw[-7:]

        for package, layer in (
            (ipk_name, None),
            (ipk_name, "./control.tar.gz"),
            (ipk_name, "./data.tar.gz"),
            (UNIFI_NAME, "data.tar.gz"),
        ):
            path = out / package
            original = path.read_bytes()
            label = f"{package}:{layer.removeprefix('./').removesuffix('.tar.gz')}" if layer and package != UNIFI_NAME else package
            error_fragment = "dpkg-deb --fsys-tarfile failed" if package == UNIFI_NAME else "invalid gzip tar archive"
            for damage, mutate in (("bad CRC", corrupt_crc), ("missing trailer", lambda raw: raw[:-8])):
                with self.subTest(package=package, layer=layer, damage=damage):
                    changed = self.change_package_tar(original, package, layer, mutate)
                    path.write_bytes(changed)
                    sums.write_text(original_sums.replace(
                        f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                    try:
                        with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                            with self.assertRaisesRegex(buildmod.VerificationError, error_fragment) as error:
                                buildmod.verify(out, TAG)
                        if package != UNIFI_NAME:
                            self.assertTrue(str(error.exception).startswith(f"{label}:"))
                    finally:
                        path.write_bytes(original)
                        sums.write_text(original_sums)

    def test_publisher_rejects_malformed_tar_endings_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        def mutate(raw, ending):
            payload = gzip.decompress(raw)
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
                archive.getmembers()
                end = archive.offset
            return gzip.compress(payload[:end] + ending, mtime=0)

        zero_block = bytes(tarfile.BLOCKSIZE)
        for package, layer, label in (
            (ipk_name, None, ipk_name),
            (ipk_name, "./control.tar.gz", f"{ipk_name}:control"),
            (ipk_name, "./data.tar.gz", f"{ipk_name}:data"),
            (UNIFI_NAME, "data.tar.gz", UNIFI_NAME),
        ):
            path = out / package
            original = path.read_bytes()
            for ending, message in (
                (b"", "invalid tar header"),
                (zero_block, "missing second zero tar end block"),
                (b"X" + zero_block[1:] + zero_block, "invalid tar header"),
                (zero_block + b"X" + zero_block[1:], "missing second zero tar end block"),
                (zero_block * 3 + b"X", "non-zero data after tar end blocks"),
            ):
                with self.subTest(package=package, layer=layer, message=message, size=len(ending)):
                    changed = self.change_package_tar(original, package, layer, lambda raw: mutate(raw, ending))
                    path.write_bytes(changed)
                    sums.write_text(original_sums.replace(
                        f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                    try:
                        with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                            with self.assertRaisesRegex(buildmod.VerificationError, message) as error:
                                buildmod.verify(out, TAG)
                        self.assertTrue(str(error.exception).startswith(f"{label}:"))
                    finally:
                        path.write_bytes(original)
                        sums.write_text(original_sums)

    def test_publisher_rejects_mismatched_or_non_utf8_provenance(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        provenance = out / "provenance.txt"
        sums = out / "SHA256SUMS"
        original = provenance.read_bytes()
        original_sums = sums.read_text()

        for changed, error in (
            (original.replace(b"\n", b"\r\n"), "embedded provenance mismatch"),
            (original + b"note=\xff\n", "provenance.txt is not valid UTF-8"),
        ):
            with self.subTest(error=error):
                provenance.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  provenance.txt", f"{sha256(changed)}  provenance.txt"))
                with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, error):
                        buildmod.verify(out, TAG)

    def test_publisher_rejects_unexpected_provenance_records(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        provenance = out / "provenance.txt"
        original = provenance.read_bytes()
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        digest = b"sha256:" + b"a" * 64

        for key, value in (
            (b"asset.easytier-linux-x86_64-v2.7.2.zip", digest),
            (b"license.EXTRA", digest),
            (b"upstream_Release", b"https://example.invalid/release"),
            (b"notes", b"unrecognized release metadata"),
        ):
            with self.subTest(key=key):
                changed = original + key + b"=" + value + b"\n"
                provenance.write_bytes(changed)
                sums.write_text(original_sums.replace(sha256(original), sha256(changed)))

                with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, "unexpected provenance") as rejected:
                        buildmod.verify(out, TAG)
                self.assertIn(key.decode(), str(rejected.exception))

    def test_publisher_rejects_noncanonical_ipk_control_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        package = out / f"easytier_{VERSION}_mipsel-3.4.ipk"
        sums = out / "SHA256SUMS"
        original = package.read_bytes()
        original_sums = sums.read_text()

        for case, change in (
            ("duplicate version", lambda data: b"Version: 0.0.0-1\n" + data),
            ("case-insensitive duplicate", lambda data: data + b"pAcKaGe: other\n"),
            ("second paragraph", lambda data: data + b"\nPackage: easytier\n"),
            ("malformed line", lambda data: data + b"not a field\n"),
            ("space before colon", lambda data: data.replace(b"Architecture:", b"Architecture :")),
            ("NUL", lambda data: data + b"Notes: hidden\x00data\n"),
            ("invalid UTF-8", lambda data: data + b"Notes: \xff\n"),
            ("unexpected dependency", lambda data: data + b"Depends: unrelated-package\n"),
            ("unexpected conflict", lambda data: data + b"Conflicts: unrelated-package\n"),
            ("missing field", lambda data: data.replace(b"Section: net\n", b"")),
            ("changed field", lambda data: data.replace(b"Section: net\n", b"Section: games\n")),
            ("wrong installed size", lambda data: b"\n".join(
                b"Installed-Size: 0" if line.startswith(b"Installed-Size: ") else line
                for line in data.split(b"\n"))),
        ):
            with self.subTest(case=case):
                changed = self.replace_tar_member(
                    original, "./control.tar.gz", lambda data: self.replace_tar_member(data, "./control", change))
                package.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {package.name}", f"{sha256(changed)}  {package.name}"))
                with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, "control metadata does not match") as rejected:
                        buildmod.verify(out, TAG)
                self.assertIn(package.name, str(rejected.exception))

    def test_publisher_rejects_malformed_release_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original = sums.read_bytes()
        first, rest = original.split(b"\n", 1)
        digest, name = first.split(b"  ", 1)

        for case, changed, error in (
            ("tab separator", digest + b"\t" + name + b"\n" + rest, "malformed SHA256SUMS line 1"),
            ("trailing space", first + b" \n" + rest, "malformed SHA256SUMS line 1"),
            ("blank line", b"\n" + original, "malformed SHA256SUMS line 1"),
            ("non-ASCII", first + b"\xff\n" + rest, "SHA256SUMS is not ASCII"),
            ("duplicate", original + digest + b" *" + name + b"\n", "duplicate SHA256SUMS entry"),
            ("missing", rest, "does not cover exactly"),
            ("unexpected", original + digest + b"  extra.ipk\n", "does not cover exactly"),
        ):
            with self.subTest(case=case):
                sums.write_bytes(changed)
                with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, error):
                        buildmod.verify(out, TAG)

        sums.write_bytes(digest.upper() + b" *" + name + b"\n" + rest)
        buildmod.verify(out, TAG)

    def test_verify_rejects_bundled_license_that_disagrees_with_provenance(self):
        out = self.build()
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text().splitlines()

        def previous_revision(data):
            return bytes([data[0] ^ 1]) + data[1:]

        for package in sorted(IPK_NAMES | {UNIFI_NAME}):
            path = out / package
            original = path.read_bytes()
            for license_name in ("EasyTier-LICENSE", "GPL-3.0", "NOTICE", "PACKAGER-LICENSE"):
                with self.subTest(package=package, license=license_name):
                    layer, prefix = ("data.tar.gz", UNIFI_DOC) if package == UNIFI_NAME else (
                        "./data.tar.gz", "./opt/share/licenses/easytier")
                    changed = self.change_package_tar(original, package, layer, lambda data: self.replace_tar_member(
                        data, f"{prefix}/{license_name}", previous_revision))
                    path.write_bytes(changed)
                    sums.write_text("\n".join(
                        f"{sha256(changed)}  {package}" if line.split("  ", 1)[1] == package else line
                        for line in original_sums
                    ) + "\n")
                    try:
                        with self.assertRaisesRegex(buildmod.VerificationError,
                                                    f"license digest mismatch: .*{license_name}"):
                            buildmod.verify(out, TAG)
                    finally:
                        path.write_bytes(original)
                        sums.write_text("\n".join(original_sums) + "\n")

    def test_publisher_rejects_licenses_from_a_different_checkout(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.tmp)

        for name, source in (
            ("EasyTier-LICENSE", "licenses/EasyTier-LICENSE"),
            ("GPL-3.0", "licenses/GPL-3.0"),
            ("NOTICE", "licenses/NOTICE"),
            ("PACKAGER-LICENSE", "LICENSE"),
        ):
            with self.subTest(license=name):
                path = self.root / source
                original = path.read_bytes()
                path.write_bytes(b"Previous revision\n" + original)
                try:
                    out = self.build()
                finally:
                    path.write_bytes(original)
                try:
                    with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                        with self.assertRaisesRegex(buildmod.VerificationError,
                                                    f"license digest differs from source: {name}"):
                            buildmod.verify(out, TAG)
                finally:
                    shutil.rmtree(out)

    def test_build_rejects_invalid_shared_config_example(self):
        for index, example in enumerate((b"instance_name = [\n", b'instance_name = "\xff"\n')):
            with self.subTest(example=example):
                self.write_file(self.root / "config.toml.example", example)
                out = self.tmp / f"invalid-example-{index}"
                with self.assertRaisesRegex(buildmod.VerificationError, "not valid UTF-8 TOML"):
                    self.build(dist=out)
                self.assertFalse(out.exists())

    def test_verify_rejects_inconsistent_config_examples_even_with_valid_checksums(self):
        out = self.build()
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()

        def different_example(_):
            return b'instance_name = "another-router"\n'.ljust(len(self.example))

        for package in sorted(IPK_NAMES | {UNIFI_NAME}):
            with self.subTest(package=package):
                path = out / package
                original = path.read_bytes()
                layer, path_name = ("data.tar.gz", f"{UNIFI_DOC}/config.toml.example") if package == UNIFI_NAME else (
                    "./data.tar.gz", "./opt/etc/easytier/config.toml.example")
                changed = self.change_package_tar(original, package, layer, lambda data: self.replace_tar_member(
                    data, path_name, different_example))
                path.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                try:
                    with self.assertRaisesRegex(buildmod.VerificationError, "config.toml.example differs"):
                        buildmod.verify(out, TAG)
                finally:
                    path.write_bytes(original)
                    sums.write_text(original_sums)

    def test_publisher_rejects_replaced_config_examples_before_github_calls(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"

        def different_example(data):
            return b'instance_name = "other-router"\n'.ljust(len(data))

        updated_sums = []
        for line in sums.read_text().splitlines():
            _, package = line.split("  ", 1)
            path = out / package
            if package in IPK_NAMES:
                path.write_bytes(self.replace_tar_member(
                    path.read_bytes(), "./data.tar.gz", lambda data: self.replace_tar_member(
                        data, "./opt/etc/easytier/config.toml.example", different_example)))
            elif package == UNIFI_NAME:
                path.write_bytes(self.replace_deb_member(
                    path.read_bytes(), "data.tar.gz", lambda data: self.replace_tar_member(
                        data, f"{UNIFI_DOC}/config.toml.example", different_example)))
            updated_sums.append(f"{sha256(path.read_bytes())}  {package}")
        sums.write_text("\n".join(updated_sums) + "\n")

        with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
            with self.assertRaisesRegex(buildmod.VerificationError, "config.toml.example differs from source"):
                buildmod.verify(out, TAG)

    def test_publisher_rejects_mismatched_aarch64_binaries_before_github_calls(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        aarch64_ipk = f"easytier_{VERSION}_aarch64-3.10.ipk"

        def different_binary(data):
            return data + b"different build"

        for package in (aarch64_ipk, UNIFI_NAME):
            for tool in ("easytier-core", "easytier-cli"):
                with self.subTest(package=package, tool=tool):
                    path = out / package
                    original = path.read_bytes()
                    layer, prefix = ("data.tar.gz", "./usr/bin") if package == UNIFI_NAME else (
                        "./data.tar.gz", "./opt/bin")
                    changed = self.change_package_tar(original, package, layer, lambda data: self.replace_tar_member(
                        data, f"{prefix}/{tool}", different_binary))
                    path.write_bytes(changed)
                    sums.write_text(original_sums.replace(
                        f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                    try:
                        with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                            with self.assertRaisesRegex(buildmod.VerificationError, f"{tool} differs"):
                                buildmod.verify(out, TAG)
                    finally:
                        path.write_bytes(original)
                        sums.write_text(original_sums)

    def test_publisher_rejects_invalid_executable_elf_headers_before_github_calls(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        name = f"easytier_{VERSION}_mips-3.4.ipk"
        package = out / name
        sums = out / "SHA256SUMS"
        original = package.read_bytes()
        original_sums = sums.read_text()
        for case, binary in invalid_elf_headers(self.binaries["mips"]["cli"], 52).items():
            with self.subTest(case=case):
                changed = self.replace_tar_member(
                    original, "./data.tar.gz", lambda data: self.replace_tar_member(
                        data, "./opt/bin/easytier-cli", lambda _: binary))
                package.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {name}", f"{sha256(changed)}  {name}"))
                with patch("subprocess.run", side_effect=AssertionError("unexpected GitHub call")):
                    with self.assertRaisesRegex(buildmod.VerificationError, "easytier-cli.*ELF"):
                        buildmod.verify(out, TAG)

    def test_publisher_rejects_modified_lifecycle_files_with_valid_checksums(self):
        out = self.build()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(out.parent)
        sums = out / "SHA256SUMS"
        original_sums = sums.read_text()
        ipk_name = f"easytier_{VERSION}_mips-3.4.ipk"

        # Keep Installed-Size unchanged for the IPK data members.
        def change_bytes(data):
            return b"!" + data[1:]

        for package, layer, member in (
            (ipk_name, "./control.tar.gz", "./postinst"),
            (ipk_name, "./control.tar.gz", "./prerm"),
            (ipk_name, "./data.tar.gz", "./opt/etc/init.d/S99easytier"),
            (ipk_name, "./data.tar.gz", "./opt/share/easytier/service.sh"),
            (UNIFI_NAME, "data.tar.gz", UNIFI_UNIT),
            (UNIFI_NAME, "data.tar.gz", UNIFI_CHECK),
            *((UNIFI_NAME, "control.tar.gz", f"./{name}") for name in ("postinst", "prerm", "postrm")),
        ):
            with self.subTest(package=package, member=member):
                path = out / package
                original = path.read_bytes()
                changed = self.change_package_tar(original, package, layer, lambda data: self.replace_tar_member(
                    data, member, change_bytes))
                path.write_bytes(changed)
                sums.write_text(original_sums.replace(
                    f"{sha256(original)}  {package}", f"{sha256(changed)}  {package}"))
                try:
                    with patch("publish.releases", side_effect=AssertionError("unexpected GitHub call")):
                        with self.assertRaisesRegex(buildmod.VerificationError, "differs from source") as error:
                            buildmod.verify(out, TAG)
                    self.assertIn(member.removeprefix("./"), str(error.exception))
                finally:
                    path.write_bytes(original)
                    sums.write_text(original_sums)

    def test_build_is_deterministic(self):
        first = self.build(dist=self.tmp / "dist1")
        second = self.build(dist=self.tmp / "dist2")
        for name in RELEASE_FILES:
            self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_invalid_tag_rejected(self):
        for tag in ("2.7.2-2", "v2.7.2", "v2.7-2", "v2.7.2-0", "v2.7.2-2-extra"):
            with self.subTest(tag=tag), self.assertRaises(buildmod.BuildError):
                self.build(tag=tag)

    def test_refuses_nonempty_or_symlink_dist_without_deleting(self):
        occupied = self.tmp / "occupied"
        occupied.mkdir()
        marker = occupied / "keep.txt"
        marker.write_text("keep\n")
        with self.assertRaisesRegex(buildmod.BuildError, "not empty"):
            self.build(dist=occupied)
        self.assertEqual(marker.read_text(), "keep\n")

        target = self.tmp / "real-target"
        target.mkdir()
        link = self.tmp / "link-dist"
        link.symlink_to(target)
        with self.assertRaisesRegex(buildmod.BuildError, "symlink"):
            self.build(dist=link)
        self.assertTrue(link.is_symlink())
        self.assertEqual(list(target.iterdir()), [])

    def test_cli_builds_to_requested_dist(self):
        self.write_file(self.root / "unifi/debian/easytier.service", "[Unit]\nDescription=Custom fixture\n")
        cli_dist = self.tmp / "cli-dist"
        result = subprocess.run(
            [
                sys.executable,
                str(REPO / "build.py"),
                TAG,
                "--root", str(self.root),
                "--upstream-dir", str(self.upstream),
                "--dist", str(cli_dist),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in cli_dist.iterdir()}, RELEASE_FILES)
        buildmod.verify(cli_dist, TAG, root=self.root)
        with self.assertRaisesRegex(buildmod.VerificationError, "easytier.service differs from source"):
            buildmod.verify(cli_dist, TAG)


class UpstreamDownloadTests(unittest.TestCase):
    def test_validate_manifest_before_downloading_any_archive(self):
        arches = ("x86_64", "aarch64")
        first, second = (f"easytier-linux-{arch}-{UPSTREAM}.zip" for arch in arches)
        archives = {first: b"x86_64 archive", second: b"aarch64 archive"}
        records = {name: f"{sha256(data)}  {name}\n" for name, data in archives.items()}
        manifest = "".join(records.values())
        cases = (
            ("missing record", records[first], sha256(archives[second]), True, None,
             f"SHA256SUMS does not list {second}"),
            ("conflicting digest", manifest, "0" * 64, True, None, "digest disagrees with SHA256SUMS"),
            ("untrusted cached manifest", manifest, None, False, records[first], None),
            ("verified cached manifest", manifest, sha256(archives[second]), True, manifest, None),
        )
        for case, sums, second_digest, verify_sums, cached_sums, error in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                dest = Path(temp)
                files = {"SHA256SUMS": sums.encode(), **archives}
                digests = {
                    "SHA256SUMS": sha256(files["SHA256SUMS"]) if verify_sums else None,
                    first: sha256(archives[first]),
                    second: second_digest,
                }
                release = {"assets": [
                    {"name": name, "digest": f"sha256:{digest}" if digest else None}
                    for name, digest in digests.items()
                ]}
                fetched = []

                def gh(args, **_):
                    if args[1] == "api":
                        stdout = json.dumps(release) if "/releases/tags/" in args[2] else COMMIT
                    elif args[1:3] == ["release", "download"]:
                        names = [name for flag, name in zip(args, args[1:]) if flag == "--pattern"]
                        fetched.extend(names)
                        for name in names:
                            (dest / name).write_bytes(files[name])
                        stdout = ""
                    else:
                        self.fail(f"unexpected gh command: {args}")
                    return subprocess.CompletedProcess(args, 0, stdout, "")

                if cached_sums is not None:
                    (dest / "SHA256SUMS").write_text(cached_sums)
                with patch("build.subprocess.run", side_effect=gh):
                    if error:
                        with self.assertRaisesRegex(buildmod.BuildError, error):
                            buildmod.download_upstream(UPSTREAM, dest, arches=arches)
                        self.assertEqual(fetched, ["SHA256SUMS"])
                        self.assertFalse((dest / "UPSTREAM_COMMIT").exists())
                    else:
                        buildmod.download_upstream(UPSTREAM, dest, arches=arches)
                        expected_fetches = [] if cached_sums is not None and verify_sums else ["SHA256SUMS"]
                        self.assertEqual(fetched, [*expected_fetches, first, second])
                        for name, data in files.items():
                            self.assertEqual((dest / name).read_bytes(), data)
                        self.assertEqual((dest / "UPSTREAM_COMMIT").read_text(), COMMIT + "\n")


class RepositoryAssetTests(unittest.TestCase):
    def test_example_config_has_no_active_peers_or_credentials(self):
        text = (REPO / "config.toml.example").read_text()
        active = [line.strip() for line in text.splitlines()
                  if line.strip() and not line.lstrip().startswith("#")]
        self.assertNotIn("[[peer]]", active)
        self.assertFalse(any(line.startswith("uri ") or line.startswith("uri=") for line in active))
        self.assertIn('network_secret = "REPLACE_WITH_NETWORK_SECRET"', active)
        self.assertTrue((REPO / "licenses/EasyTier-LICENSE").is_file())
        self.assertIn("Lesser General Public License", (REPO / "licenses/EasyTier-LICENSE").read_text())
        self.assertIn("GNU GENERAL PUBLIC LICENSE", (REPO / "licenses/GPL-3.0").read_text())
        self.assertIn("Version 3, 29 June 2007", (REPO / "licenses/GPL-3.0").read_text())

    def test_example_config_contains_no_live_config_path_filename_only_example(self):
        self.assertFalse((REPO / "config.toml").exists())


if __name__ == "__main__":
    unittest.main()
