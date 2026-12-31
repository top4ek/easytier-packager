#!/usr/bin/env python3
"""Build a standalone Alpine APK from verified EasyTier release binaries."""

import argparse
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import build as router

_ELF_MACHINES = {"x86_64": 62, "aarch64": 183}
_ELF_HEADER = struct.Struct("<16sHHIQQQIHHHHHH")
_PROGRAM_HEADER = struct.Struct("<IIQQQQQQ")


def _check_static_elf(data: bytes, label: str, *, arch: str) -> None:
    if len(data) < _ELF_HEADER.size:
        raise router.BuildError(f"{label}: truncated ELF header")
    ident, kind, machine, version, entry, phoff, _, _, ehsize, phsize, phnum, *_ = _ELF_HEADER.unpack_from(data)
    if ident[:7] != b"\x7fELF\x02\x01\x01" or machine != _ELF_MACHINES[arch]:
        raise router.BuildError(f"{label}: expected a little-endian ELF64 {arch} binary")
    if (kind not in (2, 3) or version != 1 or ehsize != _ELF_HEADER.size
            or phoff < ehsize or phsize != _PROGRAM_HEADER.size or not phnum
            or phoff + phsize * phnum > len(data)):
        raise router.BuildError(f"{label}: invalid ELF executable header")
    executable_entry = False
    for pos in range(phoff, phoff + phsize * phnum, phsize):
        kind, flags, offset, vaddr, _, filesz, memsz, _ = _PROGRAM_HEADER.unpack_from(data, pos)
        if kind in (2, 3):  # PT_DYNAMIC or PT_INTERP: do not ship a loader-dependent binary.
            raise router.BuildError(f"{label}: expected a self-contained executable without dynamic ELF segments")
        if kind == 1:  # PT_LOAD
            if filesz > memsz or offset + filesz > len(data):
                raise router.BuildError(f"{label}: invalid ELF load segment")
            executable_entry |= bool(flags & 1 and vaddr <= entry < vaddr + filesz)
    if not executable_entry:
        raise router.BuildError(f"{label}: ELF entry point is not in an executable load segment")


def _apk(*args: str) -> None:
    try:
        subprocess.run(["apk", *args], check=True)
    except FileNotFoundError as exc:
        raise router.BuildError("Alpine apk-tools 3 is required to build the APK") from exc
    except subprocess.CalledProcessError as exc:
        raise router.BuildError(f"apk {args[0]} failed (exit {exc.returncode})") from exc


def _write_payload(payload: Path, files: dict[str, tuple[bytes, int]]) -> None:
    for name, (data, mode) in sorted(files.items()):
        path = payload / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        os.utime(path, (0, 0))
    for directory, _, _ in os.walk(payload):
        Path(directory).chmod(0o755)


def _apk_version(version: str) -> str:
    base, revision = version.rsplit("-", 1)
    return f"{base}-r{revision}"


def _package_name(version: str, arch: str) -> str:
    return f"easytier-{version}-{arch}.apk"


def build(tag: str, *, dist: Path, upstream: Path | None = None, arch: str = "x86_64") -> Path:
    if arch not in _ELF_MACHINES:
        raise router.BuildError(f"unsupported Alpine architecture: {arch!r}")
    upstream_tag, version = router.parse_tag(tag)
    apk_version = _apk_version(version)
    router._check_output_dir(dist)
    if os.geteuid() != 0:
        raise router.BuildError("build as root in an isolated Alpine container so APK files have root ownership")

    with tempfile.TemporaryDirectory(prefix="easytier-apk-") as temp:
        work = Path(temp)
        if upstream is None:
            upstream = router.download_upstream(upstream_tag, work / "upstream", arches=(arch,))
        sums_path = upstream / "SHA256SUMS"
        asset = f"easytier-linux-{arch}-{upstream_tag}.zip"
        binaries, digest = router._read_upstream_archive(upstream, asset, router._read_sha256sums(sums_path))
        for tool, data in binaries.items():
            _check_static_elf(data, f"{asset}:{tool}", arch=arch)

        commit = (upstream / "UPSTREAM_COMMIT").read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise router.BuildError("invalid upstream commit in UPSTREAM_COMMIT")
        licenses = {name: (router.ROOT / path).read_bytes() for name, path in router._LICENSE_INPUTS.items()}
        provenance = router._provenance(
            tag, apk_version, upstream_tag, commit,
            {asset: digest, "SHA256SUMS": router._sha256_file(sums_path)},
            {name: router._sha256(data) for name, data in licenses.items()},
        ).encode()
        payload = work / "payload"
        _write_payload(payload, {
            **{f"usr/bin/{tool}": (data, 0o755) for tool, data in binaries.items()},
            **{f"usr/share/licenses/easytier/{name}": (data, 0o644) for name, data in licenses.items()},
            "usr/share/licenses/easytier/provenance.txt": (provenance, 0o644),
            "etc/easytier/config.toml.example": ((router.ROOT / "config.toml.example").read_bytes(), 0o644),
            "etc/init.d/easytier": ((router.ROOT / "alpine/easytier.initd").read_bytes(), 0o755),
            "usr/libexec/easytier/run": ((router.ROOT / "alpine/easytier-run").read_bytes(), 0o755),
        })

        stage = work / "stage"
        stage.mkdir()
        package = stage / _package_name(apk_version, arch)
        install_script = router.ROOT / "alpine/easytier.post-install"
        _apk("mkpkg", "--xattrs=no", "-F", str(payload), "-o", str(package),
             "-I", "name:easytier", "-I", f"version:{apk_version}", "-I", f"arch:{arch}",
             "-I", "description:EasyTier mesh VPN core and CLI", "-I", "license:LGPL-3.0-only",
             "-I", f"url:https://github.com/{router.UPSTREAM_REPO}",
             "-I", "depends:busybox openrc>=0.63.2 python3",
             "-s", f"post-install:{install_script}", "-s", f"post-upgrade:{install_script}")
        _apk("verify", "--allow-untrusted", str(package))
        (stage / "provenance.txt").write_bytes(provenance)
        (stage / "SHA256SUMS").write_text(
            f"{router._sha256_file(package)}  {package.name}\n"
            f"{router._sha256(provenance)}  provenance.txt\n"
        )
        router._publish_stage(stage, dist)
    return dist


def _verify_candidate(directory: Path, tag: str, arch: str) -> dict[str, str]:
    upstream_tag, version = router.parse_tag(tag)
    apk_version = _apk_version(version)
    router._verify_artifact_set(directory, {_package_name(apk_version, arch)})
    return router._verify_provenance((directory / "provenance.txt").read_bytes(), tag=tag,
                                     version=apk_version, upstream_tag=upstream_tag, arches=(arch,))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="packager tag (for example v2.7.2-1)")
    parser.add_argument("--arch", choices=_ELF_MACHINES, default="x86_64", help="target architecture (default: x86_64)")
    parser.add_argument("--dist", type=Path, required=True, help="output or extracted artifact directory")
    parser.add_argument("--upstream", type=Path, help="trusted local upstream assets and commit for an offline build")
    parser.add_argument("--verify", action="store_true", help="check the exact filenames, checksums and provenance offline")
    args = parser.parse_args()
    if args.verify and args.upstream is not None:
        parser.error("--upstream cannot be used with --verify")
    try:
        if args.verify:
            _verify_candidate(args.dist, args.tag, args.arch)
        else:
            print(build(args.tag, dist=args.dist, upstream=args.upstream, arch=args.arch))
    except (router.BuildError, router.VerificationError, OSError, UnicodeError) as exc:
        operation = "verification" if args.verify else "build"
        print(f"Alpine {operation} failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
