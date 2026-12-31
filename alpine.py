#!/usr/bin/env python3
"""Repackage verified EasyTier Linux executables as unsigned APKv3 packages."""

import argparse
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import build as router

# Upstream suffix -> (apk architecture, ELF class, byte order, machine).
# ARM alternatives are statically linked: the float ABI does not cross a shared-library boundary.
_TARGETS = {
    "aarch64": ("aarch64", 2, 1, 183),
    "arm": ("armhf", 1, 1, 40),
    "armhf": ("armhf", 1, 1, 40),
    "armv7": ("armv7", 1, 1, 40),
    "armv7hf": ("armv7", 1, 1, 40),
    "loongarch64": ("loongarch64", 2, 1, 258),
    "mips": ("mips", 1, 2, 8),
    "mipsel": ("mipsel", 1, 1, 8),
    "ppc64le": ("ppc64le", 2, 1, 21),
    "riscv64": ("riscv64", 2, 1, 243),
    "x86": ("x86", 1, 1, 3),
    "i686": ("x86", 1, 1, 3),
    "s390x": ("s390x", 2, 2, 22),
    "x86_64": ("x86_64", 2, 1, 62),
}


def _check_arches(arches: tuple[str, ...]) -> None:
    if not arches or len(set(arches)) != len(arches) or set(arches) - _TARGETS.keys():
        raise router.BuildError(f"missing, duplicate or unsupported upstream APK targets: {arches}")


def _manifest_arches(names, upstream_tag: str) -> tuple[str, ...]:
    pattern = re.compile(rf"easytier-linux-(.+)-{re.escape(upstream_tag)}\.zip")
    arches = tuple(sorted(match[1] for name in names if (match := pattern.fullmatch(name))))
    _check_arches(arches)
    return arches


def release_arches(tag: str) -> tuple[str, ...]:
    upstream_tag, _ = router.parse_tag(tag)
    release = router._gh_json(["api", f"repos/{router.UPSTREAM_REPO}/releases/tags/{upstream_tag}"])
    return _manifest_arches((asset["name"] for asset in release["assets"]), upstream_tag)


def _check_static_elf(data: bytes, label: str, *, arch: str) -> None:
    _, elf_class, endian, machine_id = _TARGETS[arch]
    order = "<" if endian == 1 else ">"
    header = struct.Struct(order + ("16sHHIIIIIHHHHHH" if elf_class == 1 else "16sHHIQQQIHHHHHH"))
    program = struct.Struct(order + ("IIIIIIII" if elf_class == 1 else "IIQQQQQQ"))
    if len(data) < header.size:
        raise router.BuildError(f"{label}: truncated ELF header")
    ident, kind, machine, version, entry, phoff, _, flags, ehsize, phsize, phnum, *_ = header.unpack_from(data)
    if ident[:7] != b"\x7fELF" + bytes((elf_class, endian, 1)) or machine != machine_id:
        raise router.BuildError(f"{label}: expected an ELF{32 if elf_class == 1 else 64} {arch} binary")
    if machine == 40 and flags & 0xFF000600 != (0x05000400 if arch.endswith("hf") else 0x05000200):
        raise router.BuildError(f"{label}: unexpected ARM EABI/float ABI for {arch}")
    if (kind not in (2, 3) or version != 1 or ehsize != header.size
            or phoff < ehsize or phsize != program.size or not phnum
            or phoff + phsize * phnum > len(data)):
        raise router.BuildError(f"{label}: invalid ELF executable header")
    executable_entry = False
    for pos in range(phoff, phoff + phsize * phnum, phsize):
        fields = program.unpack_from(data, pos)
        if elf_class == 1:
            kind, offset, vaddr, _, filesz, memsz, flags, _ = fields
        else:
            kind, flags, offset, vaddr, _, filesz, memsz, _ = fields
        if kind in (2, 3):  # PT_DYNAMIC or PT_INTERP
            raise router.BuildError(f"{label}: expected a self-contained executable without dynamic ELF segments")
        if kind == 1:  # PT_LOAD
            if filesz > memsz or offset + filesz > len(data):
                raise router.BuildError(f"{label}: invalid ELF load segment")
            executable_entry |= bool(flags & 1 and vaddr <= entry < vaddr + filesz)
    if not executable_entry:
        raise router.BuildError(f"{label}: ELF entry point is not in an executable load segment")


def _apk(*args: str) -> None:
    try:
        subprocess.run(["apk", "--network=no", *args], check=True, env=dict(os.environ, SOURCE_DATE_EPOCH="0"))
    except FileNotFoundError as exc:
        raise router.BuildError("apk-tools 3 is required to build APK packages") from exc
    except subprocess.CalledProcessError as exc:
        raise router.BuildError(f"apk {args[0]} failed (exit {exc.returncode})") from exc


def _write_payload(payload: Path, files: dict[str, tuple[bytes, int]]) -> None:
    for name, (data, mode) in sorted(files.items()):
        path = payload / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    for directory, _, _ in os.walk(payload):
        Path(directory).chmod(0o755)


def _apk_version(version: str) -> str:
    base, revision = version.rsplit("-", 1)
    return f"{base}-r{revision}"


def _package_name(version: str, arch: str) -> str:
    return f"easytier-{version}-{arch}.apk"


def build(tag: str, *, dist: Path, upstream: Path | None = None, arch: str = "x86_64") -> Path:
    return _build_set(tag, dist, upstream, (arch,))


def _build_set(tag: str, dist: Path, upstream: Path | None, arches: tuple[str, ...]) -> Path:
    _check_arches(arches)
    upstream_tag, version = router.parse_tag(tag)
    apk_version = _apk_version(version)
    router._check_output_dir(dist)
    if os.geteuid() != 0:
        raise router.BuildError("build as root in an isolated Alpine container so APK files have root ownership")

    with tempfile.TemporaryDirectory(prefix="easytier-apk-") as temp:
        work = Path(temp)
        if upstream is None:
            upstream = router.download_upstream(upstream_tag, work / "upstream", arches=arches)
        sums_path = upstream / "SHA256SUMS"
        sums = router._read_sha256sums(sums_path)
        commit = (upstream / "UPSTREAM_COMMIT").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise router.BuildError("invalid upstream commit in UPSTREAM_COMMIT")
        licenses = {name: (router.ROOT / path).read_bytes() for name, path in router._LICENSE_INPUTS.items()}
        license_digests = {name: router._sha256(data) for name, data in licenses.items()}
        assets = {arch: f"easytier-linux-{arch}-{upstream_tag}.zip" for arch in arches}
        sums_digest = router._sha256_file(sums_path)
        common = {
            **{f"usr/share/licenses/easytier/{name}": (data, 0o644) for name, data in licenses.items()},
            "etc/easytier/config.toml.example": ((router.ROOT / "config.toml.example").read_bytes(), 0o644),
            "etc/init.d/easytier": ((router.ROOT / "alpine/easytier.initd").read_bytes(), 0o755),
            "usr/libexec/easytier/run": ((router.ROOT / "alpine/easytier-run").read_bytes(), 0o755),
        }
        stage = work / "stage"
        stage.mkdir()
        payload = work / "payload"
        _write_payload(payload, common)
        install_script = router.ROOT / "alpine/easytier.post-install"
        asset_digests = {"SHA256SUMS": sums_digest}
        packages = []
        for arch, asset in assets.items():
            binaries, digest = router._read_upstream_archive(upstream, asset, sums)
            asset_digests[asset] = digest
            provenance = router._provenance(tag, apk_version, upstream_tag, commit,
                                            {asset: digest, "SHA256SUMS": sums_digest}, license_digests)
            files = {f"usr/bin/{tool}": (data, 0o755) for tool, data in binaries.items()}
            for tool, data in binaries.items():
                _check_static_elf(data, f"{asset}:{tool}", arch=arch)
            files["usr/share/licenses/easytier/provenance.txt"] = (provenance.encode(), 0o644)
            _write_payload(payload, files)
            package = stage / _package_name(apk_version, arch)
            packages.append(str(package))
            _apk("mkpkg", "--xattrs=no", "-F", str(payload), "-o", str(package),
                 "-I", "name:easytier", "-I", f"version:{apk_version}", "-I", f"arch:{_TARGETS[arch][0]}",
                 "-I", "description:EasyTier mesh VPN core and CLI", "-I", "license:LGPL-3.0-only",
                 "-I", f"url:https://github.com/{router.UPSTREAM_REPO}",
                 "-I", "depends:busybox openrc>=0.63.2 python3",
                 "-s", f"post-install:{install_script}", "-s", f"post-upgrade:{install_script}")
        _apk("verify", "--allow-untrusted", *packages)
        (stage / "provenance.txt").write_text(
            router._provenance(tag, apk_version, upstream_tag, commit, asset_digests, license_digests))
        router._write_checksums(stage)
        router._publish_stage(stage, dist)
    return dist


def _verify_set(directory: Path, tag: str, arches: tuple[str, ...]) -> None:
    _check_arches(arches)
    upstream_tag, version = router.parse_tag(tag)
    apk_version = _apk_version(version)
    router._verify_artifact_set(directory, {_package_name(apk_version, arch) for arch in arches})
    router._verify_provenance((directory / "provenance.txt").read_bytes(), tag=tag,
                              version=apk_version, upstream_tag=upstream_tag, arches=arches)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="packager tag (for example v2.7.2-3)")
    parser.add_argument("--arch", choices=_TARGETS, nargs="+", default=["x86_64"], help="upstream architecture suffixes")
    parser.add_argument("--dist", type=Path, required=True, help="output or extracted artifact directory")
    parser.add_argument("--upstream", type=Path, help="trusted local upstream assets and commit for an offline build")
    parser.add_argument("--verify", action="store_true", help="check the exact filenames, checksums and provenance offline")
    args = parser.parse_args()
    if args.verify and args.upstream is not None:
        parser.error("--upstream cannot be used with --verify")
    try:
        if args.verify:
            _verify_set(args.dist, args.tag, tuple(args.arch))
        else:
            print(_build_set(args.tag, args.dist, args.upstream, tuple(args.arch)))
    except (router.BuildError, router.VerificationError, OSError, UnicodeError) as exc:
        print(f"Alpine {'verification' if args.verify else 'build'} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
