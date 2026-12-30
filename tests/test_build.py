import hashlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
import build as buildmod  # noqa: E402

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
RELEASE_FILES = IPK_NAMES | {UNIFI_NAME, "SHA256SUMS", "provenance.txt"}


def make_elf(bits=64, endian=1, machine=183, marker=b"binary"):
    ident = b"\x7fELF" + bytes([1 if bits == 32 else 2, endian, 1]) + bytes(9)
    order = "<" if endian == 1 else ">"
    header = ident + struct.pack(order + "HHI", 2, machine, 1) + bytes(48)
    return header + marker


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "root"
        self.upstream = self.tmp / "upstream"
        self.dist = self.tmp / "dist"
        self.write_file(self.root / "config.toml.example", "instance_name = \"test\"\n")
        self.write_file(self.root / "LICENSE", "MIT test\n")
        self.write_file(self.root / "licenses/EasyTier-LICENSE", "LGPL test\n")
        self.write_file(self.root / "licenses/GPL-3.0", "GPL test\n")
        self.write_file(self.root / "licenses/NOTICE", "NOTICE test\n")
        self.write_file(self.root / "entware/data/opt/etc/init.d/S99easytier", "#!/bin/sh\n", 0o755)
        self.write_file(self.root / "entware/data/opt/share/easytier/service.sh", "#!/bin/sh\n")
        self.write_file(self.root / "entware/data/opt/etc/easytier/config.toml.example", "stale\n")
        self.write_file(self.root / "entware/control/postinst", "#!/bin/sh\nexit 0\n", 0o755)
        self.write_file(self.root / "entware/control/prerm", "#!/bin/sh\nexit 0\n", 0o755)
        self.write_file(self.root / "unifi/debian/easytier.service", "[Unit]\nDescription=Test unit\n")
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
            cli = make_elf(bits, endian, machine, f"cli-{arch}".encode())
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
        self.assertIn(f"license.EasyTier-LICENSE=sha256:{sha256(b'LGPL test\n')}", provenance)
        self.assertIn(f"license.GPL-3.0=sha256:{sha256(b'GPL test\n')}", provenance)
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
            self.assertEqual(files["./opt/etc/easytier/config.toml.example"][1], b'instance_name = "test"\n')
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
        doc = "./usr/share/doc/easytier-unifi"
        expected = {
            "./lib/systemd/system/easytier.service": b"[Unit]\nDescription=Test unit\n",
            "./usr/bin/easytier-core": self.binaries["aarch64"]["core"],
            "./usr/bin/easytier-cli": self.binaries["aarch64"]["cli"],
            f"{doc}/config.toml.example": b'instance_name = "test"\n',
            f"{doc}/EasyTier-LICENSE": b"LGPL test\n",
            f"{doc}/GPL-3.0": b"GPL test\n",
            f"{doc}/NOTICE": b"NOTICE test\n",
            f"{doc}/PACKAGER-LICENSE": b"MIT test\n",
            f"{doc}/provenance.txt": (out / "provenance.txt").read_bytes(),
        }
        with tarfile.open(fileobj=io.BytesIO(data_tar), mode="r:") as archive:
            files = {}
            for entry in archive:
                self.assertEqual((entry.uid, entry.gid), (0, 0), entry.name)
                mode = 0o755 if entry.isdir() or entry.name.startswith("./usr/bin/") else 0o644
                self.assertEqual(entry.mode, mode, entry.name)
                if not entry.isdir():
                    self.assertTrue(entry.isfile(), entry.name)
                    files[entry.name] = archive.extractfile(entry).read()
            self.assertEqual(files, expected)
        control = self.tmp / "control"
        subprocess.run(["dpkg-deb", "-e", package, control], check=True)
        self.assertEqual({p.name for p in control.iterdir()}, {"control"})
        fields = dict(line.split(": ", 1) for line in (control / "control").read_text().splitlines())
        self.assertEqual(fields["Package"], "easytier-unifi")
        self.assertEqual(fields["Version"], VERSION)
        self.assertEqual(fields["Architecture"], "arm64")
        self.assertEqual(fields["Depends"], "systemd")
        self.assertRegex(fields["Maintainer"], r".+ <[^ >]+@[^ >]+>")
        self.assertTrue(fields["Description"])

    def test_missing_debian_unit_cannot_publish(self):
        (self.root / "unifi/debian/easytier.service").unlink()
        with self.assertRaisesRegex(buildmod.BuildError, "missing regular service unit"):
            self.build()
        self.assertFalse(self.dist.exists())

    def test_rejects_elf_target_mismatch(self):
        self.write_upstream(override={"mipsel": {"core": make_elf(64, 1, 183, b"wrong")}})
        with self.assertRaisesRegex(buildmod.BuildError, "mipsel"):
            self.build()

    def test_rejects_upstream_checksum_mismatch(self):
        zpath = self.upstream / f"easytier-linux-mipsel-{UPSTREAM}.zip"
        zpath.write_bytes(zpath.read_bytes() + b"tampered")
        with self.assertRaisesRegex(buildmod.BuildError, "SHA-256|checksum|digest"):
            self.build()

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
        with self.assertRaisesRegex(buildmod.VerificationError, "dpkg-deb --ctrl-tarfile"):
            buildmod.verify(out, TAG)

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
        self.assertIsNone(buildmod.verify(cli_dist, TAG))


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
