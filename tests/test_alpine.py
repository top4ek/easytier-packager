import hashlib
import os
import platform
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from grp import getgrnam
from pathlib import Path
from pwd import getpwnam

import alpine
import build

TAG = "v2.7.2-1"
ARCH = platform.machine()
MACHINE = {"x86_64": 62, "aarch64": 183}
ASSET = f"easytier-linux-{ARCH}-v2.7.2.zip"


def executable(*, machine=62, segment=1):
    start = 0x400000
    ident = b"\x7fELF\x02\x01\x01".ljust(16, b"\x00")
    header = struct.pack("<16sHHIQQQIHHHHHH", ident, 2, machine, 1, start, 64, 0, 0, 64, 56, 1, 0, 0, 0)
    program = struct.pack("<IIQQQQQQ", segment, 5, 0, start, start, 120, 120, 4096)
    return header + program


def fixture_upstream(root, *, machine):
    upstream = root / "upstream"
    upstream.mkdir()
    archive = upstream / ASSET
    with zipfile.ZipFile(archive, "w") as zf:
        for name in ("easytier-core", "easytier-cli"):
            zf.writestr(f"easytier-v2.7.2/{name}", executable(machine=machine))
    (upstream / "UPSTREAM_COMMIT").write_text("a" * 40 + "\n")
    (upstream / "SHA256SUMS").write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {ASSET}\n")
    return upstream


class TestAlpine(unittest.TestCase):
    def test_candidate_verification_requires_exact_files_and_checksum_records(self):
        package = "easytier-2.7.2-r2-aarch64.apk"
        provenance = "provenance.txt"
        commit = "a" * 40
        digest = "sha256:" + "b" * 64
        asset = "asset.easytier-linux-aarch64-v2.7.2.zip"
        metadata = (
            "tag=v2.7.2-2\nversion=2.7.2-r2\nupstream_tag=v2.7.2\n"
            "upstream_repo=EasyTier/EasyTier\n"
            "upstream_release=https://github.com/EasyTier/EasyTier/releases/tag/v2.7.2\n"
            f"upstream_commit={commit}\nupstream_source=https://github.com/EasyTier/EasyTier/tree/{commit}\n"
            f"{asset}={digest}\nasset.SHA256SUMS={digest}\n"
            f"license.EasyTier-LICENSE={digest}\nlicense.GPL-3.0={digest}\n"
            f"license.NOTICE={digest}\nlicense.PACKAGER-LICENSE={digest}\n"
        ).encode()
        files = {package: b"APK fixture", provenance: metadata}

        def record(name, data):
            return f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode()

        records = {name: record(name, data) for name, data in files.items()}
        manifest = b"".join(records.values())
        cases = (
            ("valid", files, manifest, "v2.7.2-2", "aarch64", None),
            ("wrong revision", files, manifest, "v2.7.2-3", "aarch64", "unexpected release files"),
            ("wrong architecture", files, manifest, "v2.7.2-2", "x86_64", "unexpected release files"),
            ("missing provenance", {package: files[package]}, manifest, "v2.7.2-2", "aarch64", "missing="),
            ("extra file", files | {"extra": b""}, manifest, "v2.7.2-2", "aarch64", "extra="),
            ("symlink", files | {provenance: None}, manifest, "v2.7.2-2", "aarch64", "not a regular file"),
            ("incomplete manifest", files, records[package], "v2.7.2-2", "aarch64", "does not cover exactly"),
            ("duplicate record", files, manifest + records[package], "v2.7.2-2", "aarch64", "duplicate SHA256SUMS"),
            ("malformed record", files, manifest + b"bad\n", "v2.7.2-2", "aarch64", "malformed SHA256SUMS"),
            ("changed APK", files | {package: b"changed"}, manifest, "v2.7.2-2", "aarch64", f"mismatch for {package}"),
            ("changed provenance", files | {provenance: b"changed"}, manifest, "v2.7.2-2", "aarch64",
             f"mismatch for {provenance}"),
        )
        for case, changed, error in (
            ("stale tag", metadata.replace(b"tag=v2.7.2-2", b"tag=v2.7.2-1"), "provenance tag mismatch"),
            ("stale APK version", metadata.replace(b"2.7.2-r2", b"2.7.2-r1"), "provenance version mismatch"),
            ("wrong upstream archive", metadata.replace(b"linux-aarch64", b"linux-x86_64"),
             f"provenance missing digest for {asset}"),
            ("duplicate tag", metadata + b"tag=v2.7.2-2\n", "duplicate provenance key: tag"),
            ("unexpected field", metadata + b"extra=1\n", "unexpected provenance fields"),
            ("invalid UTF-8", metadata + b"\xff", "provenance.txt is not valid UTF-8"),
        ):
            sums = records[package] + record(provenance, changed)
            cases += ((case, files | {provenance: changed}, sums, "v2.7.2-2", "aarch64", error),)
        for case, entries, sums, tag, arch, error in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                for name, data in entries.items():
                    if data is None:
                        (root / name).symlink_to(package)
                    else:
                        (root / name).write_bytes(data)
                (root / "SHA256SUMS").write_bytes(sums)
                result = subprocess.run(
                    [sys.executable, str(build.ROOT / "alpine.py"), tag, "--arch", arch, "--dist", temp, "--verify"],
                    capture_output=True, text=True,
                )
                if error is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(error, result.stderr)

    def test_release_verification_requires_both_packages_and_combined_provenance(self):
        x86 = "easytier-2.7.2-r2-x86_64.apk"
        arm = "easytier-2.7.2-r2-aarch64.apk"
        provenance = "provenance.txt"
        commit = "a" * 40
        digest = "sha256:" + "b" * 64
        arm_asset = f"asset.easytier-linux-aarch64-v2.7.2.zip={digest}\n"
        metadata = (
            "tag=v2.7.2-2\nversion=2.7.2-r2\nupstream_tag=v2.7.2\n"
            "upstream_repo=EasyTier/EasyTier\n"
            "upstream_release=https://github.com/EasyTier/EasyTier/releases/tag/v2.7.2\n"
            f"upstream_commit={commit}\nupstream_source=https://github.com/EasyTier/EasyTier/tree/{commit}\n"
            f"asset.easytier-linux-x86_64-v2.7.2.zip={digest}\n{arm_asset}asset.SHA256SUMS={digest}\n"
            f"license.EasyTier-LICENSE={digest}\nlicense.GPL-3.0={digest}\n"
            f"license.NOTICE={digest}\nlicense.PACKAGER-LICENSE={digest}\n"
        )
        files = {x86: b"x86_64 fixture", arm: b"aarch64 fixture", provenance: metadata.encode()}
        for case, entries, changed, tag, error in (
            ("valid", files, None, "v2.7.2-2", None),
            ("wrong revision", files, None, "v2.7.2-3", "unexpected release files"),
            ("missing arm APK", {x86: files[x86], provenance: files[provenance]}, None, "v2.7.2-2", arm),
            ("extra asset", files | {"extra": b""}, None, "v2.7.2-2", "extra="),
            ("changed arm APK", files, arm, "v2.7.2-2", f"SHA-256 mismatch for {arm}"),
            ("per-arch provenance", files | {provenance: metadata.replace(arm_asset, "").encode()}, None,
             "v2.7.2-2", "provenance missing digest for asset.easytier-linux-aarch64-v2.7.2.zip"),
            ("stale provenance", files | {provenance: metadata.replace("tag=v2.7.2-2", "tag=v2.7.2-1").encode()},
             None, "v2.7.2-2", "provenance tag mismatch"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                for name, data in entries.items():
                    (root / name).write_bytes(data)
                (root / "SHA256SUMS").write_text("".join(
                    f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in entries.items()
                ))
                if changed:
                    (root / changed).write_bytes(b"changed")
                result = subprocess.run(
                    [sys.executable, str(build.ROOT / "alpine.py"), tag, "--verify", "--dist", temp,
                     "--arch", "x86_64", "aarch64"],
                    capture_output=True, text=True,
                )
                if error is None:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(error, result.stderr)

    def test_discovers_only_linux_cli_targets_and_rejects_unknown_targets(self):
        names = ["easytier-linux-mips-v2.7.2.zip", "easytier-linux-armv7hf-v2.7.2.zip",
                 "easytier-linux-armv7-v2.7.2.zip", "app-arm-release.apk", "SHA256SUMS",
                 "easytier-linux-i686-v2.7.1.zip"]
        self.assertEqual(alpine._manifest_arches(names, "v2.7.2"), ("armv7", "armv7hf", "mips"))
        with self.assertRaisesRegex(build.BuildError, "futurecpu"):
            alpine._manifest_arches(names + ["easytier-linux-futurecpu-v2.7.2.zip"], "v2.7.2")
        with self.assertRaises(build.BuildError):
            alpine._manifest_arches(names, "v2.8.0")

    def test_supports_big_endian_elf32_and_distinguishes_arm_float_abis(self):
        def elf32(endian, machine, flags=0):
            order = "<" if endian == 1 else ">"
            ident = (b"\x7fELF\x01" + bytes((endian, 1))).ljust(16, b"\x00")
            return (struct.pack(order + "16sHHIIIIIHHHHHH", ident, 2, machine, 1, 0x400000, 52, 0,
                                flags, 52, 32, 1, 0, 0, 0)
                    + struct.pack(order + "IIIIIIII", 1, 0, 0x400000, 0, 84, 84, 5, 4096))

        mips = elf32(2, 8)
        arm_hard_float = elf32(1, 40, 0x05000400)
        alpine._check_static_elf(mips, "MIPS fixture", arch="mips")
        alpine._check_static_elf(arm_hard_float, "ARM fixture", arch="armv7hf")
        with self.assertRaisesRegex(build.BuildError, "ELF32 mipsel"):
            alpine._check_static_elf(mips, "MIPS fixture", arch="mipsel")
        with self.assertRaisesRegex(build.BuildError, "float ABI"):
            alpine._check_static_elf(arm_hard_float, "ARM fixture", arch="armv7")

    def test_rejects_wrong_arch_loader_and_truncated_program_headers(self):
        for data, reason in (
            (executable(machine=183), "x86_64"),
            (executable(segment=3), "self-contained"),
            (executable(segment=2), "self-contained"),
            (executable()[:-1], "executable header"),
            (executable(segment=0), "entry point"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(build.BuildError, reason):
                alpine._check_static_elf(data, "fixture", arch="x86_64")

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("apk"), "requires root and Alpine apk-tools 3")
    def test_reproducible_package_and_invalid_upstream(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = fixture_upstream(root, machine=MACHINE[ARCH])
            archive = upstream / ASSET

            first = alpine.build(TAG, dist=root / "first", upstream=upstream, arch=ARCH)
            old_umask = os.umask(0o077)
            try:
                second = alpine.build(TAG, dist=root / "second", upstream=upstream, arch=ARCH)
            finally:
                os.umask(old_umask)
            name = f"easytier-2.7.2-r1-{ARCH}.apk"
            for artifact in (name, "provenance.txt", "SHA256SUMS"):
                self.assertEqual((first / artifact).read_bytes(), (second / artifact).read_bytes())

            extract = root / "extract"
            extract.mkdir()
            subprocess.run(["apk", "extract", "--allow-untrusted", str(first / name)], cwd=extract, check=True)
            self.assertEqual((extract / "usr/bin/easytier-core").stat().st_mode & 0o777, 0o755)
            self.assertEqual((extract / "usr/bin/easytier-cli").read_bytes(), executable(machine=MACHINE[ARCH]))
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
                alpine.build(TAG, dist=rejected, upstream=upstream, arch=ARCH)
            self.assertFalse(rejected.exists())

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("apk"), "requires root and Alpine apk-tools 3")
    def test_rejects_mislabeled_upstream_archive(self):
        wrong_machine = next(machine for arch, machine in MACHINE.items() if arch != ARCH)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            upstream = fixture_upstream(root, machine=wrong_machine)
            rejected = root / "rejected"
            with self.assertRaisesRegex(build.BuildError, f"ELF64 {ARCH}"):
                alpine.build(TAG, dist=rejected, upstream=upstream, arch=ARCH)
            self.assertFalse(rejected.exists())

    @unittest.skipUnless(os.environ.get("EASYTIER_ALPINE_UPSTREAM"), "requires a disposable Alpine OpenRC container")
    def test_unsigned_install_named_services_upgrade_and_remove(self):
        etc = Path("/etc/easytier")
        init = Path("/etc/init.d")
        beacon = "easytier.beacon"
        client = "easytier.client-1"
        tun = Path("/dev/net/tun")
        secret = "local-integration-test-secret"
        upstream = Path(os.environ["EASYTIER_ALPINE_UPSTREAM"])
        candidates = Path(os.environ["EASYTIER_ALPINE_PACKAGES"])
        upstream_tag, version = build.parse_tag(os.environ["EASYTIER_ALPINE_TAG"])
        base, _, revision = version.rpartition("-")

        def run(*args, check=True):
            result = subprocess.run(args, timeout=15, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if check and result.returncode:
                self.fail(f"{args} exited {result.returncode}:\n{result.stdout}")
            return result

        def rpc_available(port):
            return run("easytier-cli", "-p", f"127.0.0.1:{port}", "node", "info", check=False).returncode == 0

        def child(name):
            value = Path(f"/run/openrc/options/{name}/child_pid")
            return int(value.read_text())

        def eventually(description, predicate):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if predicate():
                    return
                time.sleep(0.1)
            self.fail(f"Timed out waiting for {description}")

        with tempfile.TemporaryDirectory() as temp:
            apk = ("apk", "--network=no")

            def reject_unsigned_install(path):
                result = run(*apk, "add", path, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("UNTRUSTED", result.stdout)

            def package(package_revision):
                name = f"easytier-{base}-r{package_revision}-{ARCH}.apk"
                if package_revision == revision:
                    return str(candidates / name)
                dist = Path(temp) / f"r{package_revision}"
                alpine.build(f"{upstream_tag}-{package_revision}", dist=dist, upstream=upstream, arch=ARCH)
                subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=dist, check=True)
                return str(dist / name)

            first = package("1")
            reject_unsigned_install(first)
            run(*apk, "add", "--allow-untrusted", first)
            user = getpwnam("easytier")
            group = getgrnam("easytier")
            self.assertNotEqual(user.pw_uid, 0)
            self.assertEqual(user.pw_gid, group.gr_gid)
            self.assertEqual((etc.stat().st_uid, etc.stat().st_gid, stat.S_IMODE(etc.stat().st_mode)),
                             (0, group.gr_gid, 0o750))
            self.assertEqual(list(etc.iterdir()), [etc / "config.toml.example"])
            self.assertFalse(any(Path("/etc/runlevels").glob("*/easytier*")))
            for binary in ("easytier-core", "easytier-cli"):
                self.assertIn(base, run(binary, "--version").stdout)
            self.assertEqual(run("getcap", "/usr/bin/easytier-core").stdout, "")

            def config(name, text):
                path = etc / f"{name.split('.', 1)[1]}.toml"
                path.write_text(text)
                path.chmod(0o640)
                os.chown(path, 0, group.gr_gid)
                return path

            def reject(name, diagnostic):
                result = run("rc-service", name, "start", check=False)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(diagnostic, result.stdout)
                self.assertNotIn(secret, result.stdout)

            for name in (beacon, client, "easytier.", "easytier.bad$name", "easytier..test"):
                (init / name).symlink_to("easytier")
            # Alpine excludes networking from automatic dependency startup in Docker.
            run("rc-service", "networking", "start")
            for name in ("easytier", "easytier.", "easytier.bad$name", "easytier..test"):
                reject(name, "named instance")
            reject(beacon, "Missing configuration")
            beacon_cfg = config(beacon, f'network_secret = "{secret}\n')
            reject(beacon, "Invalid configuration")

            self.assertFalse(tun.exists())
            beacon_text = (
                'instance_name = "beacon"\nrpc_portal = "127.0.0.1:15881"\n'
                'listeners = ["faketcp://127.0.0.1:11011"]\n'
                f'[network_identity]\nnetwork_name = "alpine-test"\nnetwork_secret = "{secret}"\n'
                '[flags]\nno_tun = true\n'
            )
            for uid, gid, mode in (
                (0, group.gr_gid, 0o644),
                (0, group.gr_gid, 0o660),
                (user.pw_uid, group.gr_gid, 0o640),
                (0, 0, 0o640),
            ):
                config(beacon, beacon_text)
                os.chown(beacon_cfg, uid, gid)
                beacon_cfg.chmod(mode)
                reject(beacon, "Configuration must be owned by root:easytier with mode 0640")

            config(beacon, beacon_text)
            run("rc-service", beacon, "start")
            eventually("beacon RPC", lambda: rpc_available(15881))
            beacon_pid = child(beacon)

            tun.parent.mkdir(exist_ok=True)
            os.mknod(tun, stat.S_IFCHR | 0o666, os.makedev(10, 200))
            tun.chmod(0o666)
            client_text = (
                'instance_name = "client"\nipv4 = "10.42.0.2/24"\ndhcp = false\n'
                'rpc_portal = "127.0.0.1:15882"\nlisteners = []\n'
                '[[peer]]\nuri = "faketcp://127.0.0.1:11011"\n'
                f'[network_identity]\nnetwork_name = "alpine-test"\nnetwork_secret = "{secret}"\n'
                '[flags]\ndev_name = "et-test"\n'
            )
            client_cfg = config(client, client_text)
            run("rc-service", client, "start")
            eventually("client RPC", lambda: rpc_available(15882))
            eventually("client TUN address", lambda: "10.42.0.2/24" in
                       run("ip", "-4", "addr", "show", "et-test", check=False).stdout)
            eventually("FakeTCP peer", lambda: "faketcp" in
                       run("easytier-cli", "-p", "127.0.0.1:15882", "peer", "list", check=False).stdout)
            for name in (beacon, client):
                status = dict(line.split(":\t", 1) for line in Path(f"/proc/{child(name)}/status").read_text().splitlines()
                              if ":\t" in line)
                self.assertEqual([int(uid) for uid in status["Uid"].split()], [user.pw_uid] * 4)
                for field in ("CapEff", "CapAmb"):
                    self.assertEqual(int(status[field], 16), (1 << 12) | (1 << 13))

            run("rc-update", "add", client, "default")
            enabled = Path("/etc/runlevels/default") / client
            run("rc-service", client, "stop")
            self.assertFalse(rpc_available(15882))
            self.assertEqual(child(beacon), beacon_pid)
            self.assertTrue(rpc_available(15881))
            run("openrc", "--no-stop", "default")
            eventually("client RPC after runlevel start", lambda: rpc_available(15882))
            previous_client = child(client)
            os.kill(previous_client, signal.SIGKILL)
            eventually("client RPC after supervised respawn", lambda: rpc_available(15882))
            self.assertNotEqual(child(client), previous_client)
            run("rc-service", client, "restart")
            eventually("client RPC after restart", lambda: rpc_available(15882))
            self.assertEqual(child(beacon), beacon_pid)
            self.assertTrue(rpc_available(15881))
            for name in (client, beacon):
                run("rc-service", name, "stop")

            upgrade_revision = revision if revision != "1" else "2"
            upgrade = package(upgrade_revision)
            reject_unsigned_install(upgrade)
            run(*apk, "info", "--exists", f"easytier={base}-r1")
            run(*apk, "add", "--allow-untrusted", upgrade)
            run(*apk, "info", "--exists", f"easytier={base}-r{upgrade_revision}")
            self.assertEqual(getpwnam("easytier").pw_uid, user.pw_uid)
            self.assertEqual((etc.stat().st_gid, stat.S_IMODE(etc.stat().st_mode)), (group.gr_gid, 0o750))
            self.assertTrue(enabled.is_symlink())
            for path, text in ((beacon_cfg, beacon_text), (client_cfg, client_text)):
                self.assertEqual(path.read_text(), text)
                self.assertEqual((path.stat().st_uid, path.stat().st_gid, stat.S_IMODE(path.stat().st_mode)),
                                 (0, group.gr_gid, 0o640))
            for name in (beacon, client):
                self.assertEqual(os.readlink(init / name), "easytier")
            for name, port in ((beacon, 15881), (client, 15882)):
                run("rc-service", name, "start")
                eventually(f"{name} RPC after upgrade", lambda: rpc_available(port))
            for name in (client, beacon):
                run("rc-service", name, "stop")
            run("rc-update", "del", client, "default")
            for path in init.glob("easytier.*"):
                path.unlink()
            run(*apk, "del", "easytier")
            self.assertFalse((init / "easytier").exists())
            self.assertFalse(Path("/usr/bin/easytier-core").exists())
            self.assertEqual(beacon_cfg.read_text(), beacon_text)
            self.assertEqual(client_cfg.read_text(), client_text)
