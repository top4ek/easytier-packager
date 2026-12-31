#!/usr/bin/env python3
"""Build verified EasyTier router release packages."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
import zlib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
UPSTREAM_REPO = "EasyTier/EasyTier"
TAG_RE = re.compile(r"v(\d+\.\d+\.\d+)-([1-9]\d*)")

# Entware architectures map to the upstream release zip architecture and ELF identity
# (class, endianness, e_machine): ELFCLASS32=1, ELFCLASS64=2, ELFDATA2LSB=1, ELFDATA2MSB=2,
# EM_MIPS=8, EM_AARCH64=183.
IPK_ARCHES = {
    "mipsel-3.4": ("mipsel", (1, 1, 8)),
    "mips-3.4": ("mips", (1, 2, 8)),
    "aarch64-3.10": ("aarch64", (2, 1, 183)),
}
UNIFI_ARCH = ("aarch64", (2, 1, 183))
UPSTREAM_ARCHES = ("mipsel", "mips", "aarch64")
TARGETS = ("ipk", "deb")

ELF_NAMES = {(1, 1, 8): "ELF32 little-endian MIPS", (1, 2, 8): "ELF32 big-endian MIPS",
             (2, 1, 183): "ELF64 little-endian AArch64"}

PACKAGE_NAME = "easytier"
UNIFI_PACKAGE_NAME = "easytier-unifi"
UNIFI_DEB_ARCH = "arm64"
UNIFI_DOC = f"usr/share/{UNIFI_PACKAGE_NAME}"
UNIFI_UNIT = "usr/lib/systemd/system/easytier.service"
_UNIFI_BOOT_TARGET = "easytierboot.target"
_UNIFI_POLICY_MOUNT = "etc-systemd-system-easytierboot.target.wants.mount"
_UNIFI_TRIGGER = "etc/systemd/system/easytier-unifi-recover.service"
_UNIFI_RESTORE = "etc/easytier-unifi/recover"
UNIFI_BINARIES = ("usr/bin/easytier-core", "usr/bin/easytier-cli")
_UNIFI_CHECK = "usr/lib/easytier-unifi/check-config"
_UNIFI_CACHE = "usr/lib/easytier-unifi/recovery-cache"
_UNIFI_RECOVERY_CONTROL = "usr/lib/easytier-unifi/recovery-control"
_UNIFI_RECOVERY_FILES = "usr/lib/easytier-unifi/recovery-files"
_UNIFI_SCRIPTS = ("postinst", "prerm", "postrm")
_UNIFI_SOURCES = {
    UNIFI_UNIT: "easytier.service",
    **{f"usr/lib/systemd/system/{unit}": unit for unit in (_UNIFI_BOOT_TARGET, _UNIFI_POLICY_MOUNT)},
    _UNIFI_TRIGGER: "easytier-unifi-recover.service",
    _UNIFI_RESTORE: "recover",
    _UNIFI_CHECK: "check-config",
    _UNIFI_CACHE: "recovery-cache",
    **{f"DEBIAN/{name}": name for name in _UNIFI_SCRIPTS},
}
_UNIFI_CONTROL_MODES = {"control": 0o644, **dict.fromkeys(_UNIFI_SCRIPTS, 0o755)}
_LICENSE_INPUTS = {
    "EasyTier-LICENSE": "licenses/EasyTier-LICENSE",
    "GPL-3.0": "licenses/GPL-3.0",
    "NOTICE": "licenses/NOTICE",
    "PACKAGER-LICENSE": "LICENSE",
}
UNIFI_FILE_MODES = {
    **dict.fromkeys(UNIFI_BINARIES, 0o755),
    UNIFI_UNIT: 0o644,
    **{f"usr/lib/systemd/system/{unit}": 0o644 for unit in (_UNIFI_BOOT_TARGET, _UNIFI_POLICY_MOUNT)},
    _UNIFI_TRIGGER: 0o644,
    _UNIFI_RESTORE: 0o644,
    _UNIFI_CHECK: 0o755,
    _UNIFI_CACHE: 0o755,
    _UNIFI_RECOVERY_CONTROL: 0o644,
    _UNIFI_RECOVERY_FILES: 0o644,
    **{f"{UNIFI_DOC}/{name}": 0o644 for name in (*_LICENSE_INPUTS, "config.toml.example", "provenance.txt")},
}


class BuildError(Exception):
    pass


class VerificationError(Exception):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_tag(tag: str) -> tuple[str, str]:
    match = TAG_RE.fullmatch(tag)
    if not match:
        raise BuildError(f"invalid release tag {tag!r}; expected vMAJOR.MINOR.PATCH-REVISION")
    upstream_tag = f"v{match.group(1)}"
    return upstream_tag, f"{match.group(1)}-{match.group(2)}"


def package_names(tag: str) -> tuple[set[str], dict[str, str], str]:
    _, version = parse_tag(tag)
    ipks = {arch: f"{PACKAGE_NAME}_{version}_{arch}.ipk" for arch in IPK_ARCHES}
    unifi = f"{UNIFI_PACKAGE_NAME}_{version}_{UNIFI_DEB_ARCH}.deb"
    return set(ipks.values()) | {unifi}, ipks, unifi


def _target_arches(target: str | None) -> tuple[str, ...]:
    return (UNIFI_ARCH[0],) if target == "deb" else UPSTREAM_ARCHES


_ELF_SPECS = {upstream: spec for _, (upstream, spec) in IPK_ARCHES.items()}
_ELF_SPECS.setdefault(UNIFI_ARCH[0], UNIFI_ARCH[1])


def _check_elf_arch(data: bytes, upstream_arch: str, label: str, error=BuildError) -> None:
    expected = _ELF_SPECS[upstream_arch]
    if len(data) < 24 or data[:4] != b"\x7fELF":
        raise error(f"{label}: not an ELF binary")
    elf_class, elf_data = data[4], data[5]
    if elf_class not in (1, 2) or elf_data not in (1, 2):
        raise error(f"{label}: unsupported ELF class/endianness")
    order = "<" if elf_data == 1 else ">"
    kind, machine, version = struct.unpack_from(order + "HHI", data, 16)
    actual = (elf_class, elf_data, machine)
    if actual != expected:
        want = ELF_NAMES.get(expected, str(expected))
        got = ELF_NAMES.get(actual, str(actual))
        raise error(f"ELF target mismatch in {label}: expected {want}, got {got}")
    header_size, size_offset = (52, 40) if elf_class == 1 else (64, 52)
    if len(data) < header_size:
        raise error(f"{label}: truncated ELF header")
    (declared_size,) = struct.unpack_from(order + "H", data, size_offset)
    # ET_EXEC and ET_DYN (used by position-independent executables).
    if kind not in (2, 3) or data[6] != 1 or version != 1 or declared_size != header_size:
        raise error(f"{label}: invalid ELF executable header")


def _is_readme(name: str) -> bool:
    return name.lower().startswith("readme")


def _collect_tree(base: Path) -> dict[str, tuple[str, bytes | str, int]]:
    if not base.is_dir():
        raise BuildError(f"missing platform directory: {base}")
    collected: dict[str, tuple[str, bytes | str, int]] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        filenames.sort()
        for filename in filenames:
            path = Path(dirpath) / filename
            if filename == "config.toml":
                raise BuildError(f"live config must not be shipped: {path}")
            if _is_readme(filename):
                continue
            rel = path.relative_to(base).as_posix()
            if path.is_symlink():
                collected[rel] = ("symlink", os.readlink(path), 0o777)
            elif path.is_file():
                mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                collected[rel] = ("file", path.read_bytes(), mode)
            else:
                raise BuildError(f"unsupported file type in source tree: {path}")
    return collected


def _with_dirs(files: dict[str, tuple[str, bytes | str, int]], prefix: str = "") -> list[tuple[str, str, bytes | str | None, int]]:
    entries: dict[str, tuple[str, str, bytes | str | None, int]] = {}
    for rel, (kind, payload, mode) in files.items():
        entries[rel] = (rel, kind, payload, mode)
        parts = rel.split("/")[:-1]
        for index in range(1, len(parts) + 1):
            dirname = "/".join(parts[:index]) + "/"
            if dirname not in entries:
                entries[dirname] = (dirname, "dir", None, 0o755)
    return [
        (prefix + name, kind, payload, mode)
        for name, (_, kind, payload, mode) in sorted(entries.items())
    ]


def _tar_gz(entries: list[tuple[str, str, bytes | str | None, int]]) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, kind, payload, mode in entries:
                info = tarfile.TarInfo(name)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                if kind == "dir":
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    archive.addfile(info)
                elif kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = str(payload)
                    info.mode = 0o777
                    info.size = 0
                    archive.addfile(info)
                else:
                    data = payload if isinstance(payload, bytes) else str(payload).encode()
                    info.type = tarfile.REGTYPE
                    info.mode = mode
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class _StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            if archive.fileobj.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
                raise tarfile.ReadError("missing second zero tar end block") from None
            raise
        except tarfile.HeaderError as exc:
            # TarFile.next can treat bad or missing headers after the first entry as EOF.
            raise tarfile.ReadError(f"invalid tar header: {exc}") from exc


def _read_tar_gz_bytes(data: bytes, label: str, error=BuildError) -> dict[str, tuple[bytes | None, int, bool, str]]:
    members: dict[str, tuple[bytes | None, int, bool, str]] = {}
    seen_paths: set[PurePosixPath] = set()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as stream:
            with tarfile.open(fileobj=stream, mode="r:", tarinfo=_StrictTarInfo) as archive:
                for info in archive:
                    path = PurePosixPath(info.name)
                    if path in seen_paths:
                        raise error(f"{label}: duplicate tar entry {info.name!r}")
                    seen_paths.add(path)
                    if info.uid != 0 or info.gid != 0 or info.uname or info.gname:
                        raise error(
                            f"{label}: unexpected tar ownership for {info.name!r}: "
                            f"uid={info.uid}, gid={info.gid}, uname={info.uname!r}, gname={info.gname!r}"
                        )
                    if info.isdir():
                        members[info.name] = (None, info.mode, True, "")
                    elif info.isfile():
                        with archive.extractfile(info) as handle:
                            members[info.name] = (handle.read(), info.mode, False, "")
                    elif info.issym():
                        members[info.name] = (None, info.mode, False, info.linkname)
                    else:
                        raise error(f"{label}: unsupported tar entry {info.name}")
            # Read through the gzip trailer, accepting only zero padding after the tar end marker.
            while chunk := stream.read(64 * 1024):
                if chunk.count(0) != len(chunk):
                    raise tarfile.ReadError("non-zero data after tar end blocks")
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        raise error(f"{label}: invalid gzip tar archive: {exc}") from exc
    return members


def _gh_stdout(args: list[str]) -> str:
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True)
    except OSError as exc:
        raise BuildError(f"failed to run gh: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _gh_json(args: list[str]):
    stdout = _gh_stdout(args)
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise BuildError(f"gh returned invalid JSON: {exc}") from exc


def _gh_upstream_commit(upstream_tag: str) -> str:
    commit = _gh_stdout([
        "api", f"repos/{UPSTREAM_REPO}/commits/{upstream_tag}", "--jq", ".sha",
    ]).strip().strip('"')
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise BuildError(f"could not resolve upstream commit for {upstream_tag}: {commit!r}")
    return commit


def _asset_sha256(asset: dict) -> str | None:
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:"):
        value = digest.split(":", 1)[1].lower()
        if re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    return None


def download_upstream(upstream_tag: str, dest: Path, *, arches: tuple[str, ...] = UPSTREAM_ARCHES) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    release = _gh_json(["api", f"repos/{UPSTREAM_REPO}/releases/tags/{upstream_tag}"])
    assets = {asset.get("name"): asset for asset in release.get("assets", [])}
    required = [f"easytier-linux-{arch}-{upstream_tag}.zip" for arch in arches]

    def fetch(names: list[str]) -> None:
        result = subprocess.run(
            ["gh", "release", "download", upstream_tag, "--repo", UPSTREAM_REPO,
             "--dir", str(dest), "--clobber", *(arg for name in names for arg in ("--pattern", name))],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise BuildError(f"failed to download from {upstream_tag}: {result.stderr.strip()}")

    for name in required + ["SHA256SUMS"]:
        if name not in assets:
            raise BuildError(f"upstream release {upstream_tag} has no asset named {name}")

    sums_path = dest / "SHA256SUMS"
    sums_digest = _asset_sha256(assets["SHA256SUMS"])
    if not sums_digest or not sums_path.is_file() or _sha256_file(sums_path) != sums_digest:
        fetch(["SHA256SUMS"])
        if sums_digest and _sha256_file(sums_path) != sums_digest:
            raise BuildError(f"SHA-256 mismatch for downloaded SHA256SUMS from {upstream_tag}")
    published_sums = _read_sha256sums(sums_path)

    for name in required:
        expected = published_sums.get(name)
        if expected is None:
            raise BuildError(f"upstream SHA256SUMS does not list {name}")
        github_digest = _asset_sha256(assets[name])
        if github_digest is not None and github_digest != expected:
            raise BuildError(f"upstream digest disagrees with SHA256SUMS for {name}")

    missing = [name for name in required
               if not (dest / name).is_file() or _sha256_file(dest / name) != published_sums[name]]
    if missing:
        fetch(missing)
    for name in missing:
        actual = _sha256_file(dest / name)
        if actual != published_sums[name]:
            raise BuildError(f"SHA-256 mismatch for downloaded {name}: expected {published_sums[name]}, got {actual}")

    (dest / "UPSTREAM_COMMIT").write_text(_gh_upstream_commit(upstream_tag) + "\n")
    return dest


def _read_sha256sums(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise BuildError(f"missing upstream SHA256SUMS: {path}")
    sums: dict[str, str] = {}
    line_re = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        match = line_re.fullmatch(line)
        if not match:
            raise BuildError(f"malformed SHA256SUMS line {line_number}: {line!r}")
        name = match.group(2)
        if name in sums:
            raise BuildError(f"duplicate SHA256SUMS entry: {name}")
        sums[name] = match.group(1).lower()
    return sums


def _read_upstream_archive(upstream_dir: Path, name: str, sums: dict[str, str]) -> tuple[dict[str, bytes], str]:
    expected = sums.get(name)
    if expected is None:
        raise BuildError(f"upstream SHA256SUMS does not list {name}")
    path = upstream_dir / name
    if not path.is_file():
        raise BuildError(f"missing upstream asset: {path}")
    actual = _sha256_file(path)
    if actual != expected:
        raise BuildError(f"SHA-256 checksum mismatch for {name}: expected {expected}, got {actual}")
    binaries: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            for tool in ("easytier-core", "easytier-cli"):
                members = [
                    member for member in archive.infolist()
                    if not member.is_dir() and PurePosixPath(member.filename).name == tool
                ]
                if len(members) != 1:
                    raise BuildError(f"{name}: expected exactly one {tool}, found {len(members)}")
                member = members[0]
                # Unix ZIP producers can omit the file type; reject only explicit non-regular types.
                file_type = stat.S_IFMT(member.external_attr >> 16) if member.create_system == 3 else 0
                if member.external_attr & 0x10 or file_type not in (0, stat.S_IFREG):
                    raise BuildError(f"{name}: {member.filename}: expected a regular file")
                binaries[tool] = archive.read(member)
    except zipfile.BadZipFile as exc:
        raise BuildError(f"{name}: invalid zip archive: {exc}") from exc
    return binaries, actual


def _load_upstream_binaries(upstream_dir: Path, upstream_tag: str, arches: tuple[str, ...]) -> tuple[dict[tuple[str, str], bytes], dict[str, str]]:
    sums = _read_sha256sums(upstream_dir / "SHA256SUMS")
    asset_digests: dict[str, str] = {}
    binaries: dict[tuple[str, str], bytes] = {}
    for upstream_arch in arches:
        name = f"easytier-linux-{upstream_arch}-{upstream_tag}.zip"
        tools, asset_digests[name] = _read_upstream_archive(upstream_dir, name, sums)
        for tool, data in tools.items():
            _check_elf_arch(data, upstream_arch, f"{name}:{tool}")
            binaries[(upstream_arch, tool)] = data
    sums_path = upstream_dir / "SHA256SUMS"
    asset_digests["SHA256SUMS"] = _sha256_file(sums_path)
    return binaries, asset_digests


def _provenance(tag: str, version: str, upstream_tag: str, upstream_commit: str,
                asset_digests: dict[str, str], license_digests: dict[str, str]) -> str:
    lines = [
        f"tag={tag}",
        f"version={version}",
        f"upstream_tag={upstream_tag}",
        f"upstream_commit={upstream_commit}",
        f"upstream_repo={UPSTREAM_REPO}",
        f"upstream_release=https://github.com/{UPSTREAM_REPO}/releases/tag/{upstream_tag}",
        f"upstream_source=https://github.com/{UPSTREAM_REPO}/tree/{upstream_commit}",
    ]
    for name in sorted(asset_digests):
        lines.append(f"asset.{name}=sha256:{asset_digests[name]}")
    for name in sorted(license_digests):
        lines.append(f"license.{name}=sha256:{license_digests[name]}")
    return "\n".join(lines) + "\n"


def _control_text(version: str, arch: str, payload_bytes: int) -> bytes:
    installed_size_kb = (payload_bytes + 1023) // 1024
    text = (
        f"Package: {PACKAGE_NAME}\n"
        f"Version: {version}\n"
        f"Architecture: {arch}\n"
        f"Section: net\n"
        f"Priority: optional\n"
        f"Source: https://github.com/{UPSTREAM_REPO}\n"
        f"SourceName: {PACKAGE_NAME}\n"
        f"License: LGPL-3.0-only\n"
        f"Maintainer: easytier-packager\n"
        f"Installed-Size: {installed_size_kb}\n"
        f"Description: EasyTier mesh VPN core and CLI\n"
    )
    return text.encode()


def _make_ipk(data_files: dict[str, tuple[str, bytes | str, int]], control_scripts: dict[str, tuple[str, bytes | str, int]],
              version: str, arch: str) -> bytes:
    payload_bytes = sum(len(payload) for kind, payload, _ in data_files.values() if kind == "file")
    control_bytes = _control_text(version, arch, payload_bytes)

    control_entries: list[tuple[str, str, bytes | str | None, int]] = [
        ("./control", "file", control_bytes, 0o644),
    ]
    for name, (kind, payload, mode) in sorted(control_scripts.items()):
        if "/" in name:
            raise BuildError(f"control file must be top-level: {name}")
        if name in ("preinst", "postinst", "prerm", "postrm") and kind == "file":
            mode = 0o755
        control_entries.append((f"./{name}", kind, payload, mode))
    control_tar = _tar_gz(control_entries)
    data_tar = _tar_gz(_with_dirs(data_files, "./"))
    return _tar_gz([
        ("./debian-binary", "file", b"2.0\n", 0o644),
        ("./control.tar.gz", "file", control_tar, 0o644),
        ("./data.tar.gz", "file", data_tar, 0o644),
    ])


def _dpkg_deb(*args: str | Path, error=BuildError, env=None) -> bytes:
    try:
        result = subprocess.run(["dpkg-deb", *args], capture_output=True, env=env)
    except OSError as exc:
        raise error(f"could not run dpkg-deb: {exc}") from exc
    if result.returncode:
        raise error(f"dpkg-deb {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _unifi_control(version: str) -> bytes:
    return (
        f"Package: {UNIFI_PACKAGE_NAME}\n"
        f"Version: {version}\n"
        f"Architecture: {UNIFI_DEB_ARCH}\n"
        "Section: net\n"
        "Priority: optional\n"
        "Maintainer: easytier-packager <top4ek@users.noreply.github.com>\n"
        "Depends: systemd, python3:any\n"
        "Description: EasyTier mesh VPN core and CLI for UniFi OS\n"
    ).encode()


def _unifi_recovery_manifest(files: dict[str, bytes]) -> bytes:
    modes = {**UNIFI_FILE_MODES, **{f"DEBIAN/{name}": mode for name, mode in _UNIFI_CONTROL_MODES.items()}}
    return "".join(
        f"{modes[name]:04o}  {_sha256(data)}  {name}\n"
        for name, data in sorted(files.items()) if name != _UNIFI_RECOVERY_FILES
    ).encode()


def _make_unifi(output: Path, version: str, files: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory(prefix="unifi-deb-") as work:
        tree = Path(work)
        control = _unifi_control(version)
        files = {"DEBIAN/control": control, **files, _UNIFI_RECOVERY_CONTROL: control}
        files[_UNIFI_RECOVERY_FILES] = _unifi_recovery_manifest(files)
        for name, data in files.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            mode = (_UNIFI_CONTROL_MODES[path.name] if path.parent == tree / "DEBIAN"
                    else UNIFI_FILE_MODES[name])
            path.chmod(mode)
        # mkdir respects the caller's umask; package directory modes must not.
        for directory, _, _ in os.walk(tree):
            os.chmod(directory, 0o755)
        env = dict(os.environ, SOURCE_DATE_EPOCH="0", DPKG_DEB_THREADS_MAX="1")
        _dpkg_deb("--build", "--root-owner-group", "--uniform-compression",
                  "-Zgzip", "-z6", tree, output, env=env)


def _verify_deb_envelope(package: Path) -> None:
    # dpkg-deb decodes the tar members but can ignore trailing ar members.
    # Reject anything outside the exact three-member envelope we produce.
    with package.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        if stream.read(8) != b"!<arch>\n":
            raise VerificationError(f"{package.name}: not a Debian ar archive")
        for expected in (b"debian-binary", b"control.tar.gz", b"data.tar.gz"):
            header = stream.read(60)
            name, length = header[:16].rstrip(b" ").removesuffix(b"/"), header[48:58].rstrip(b" ")
            if len(header) != 60 or header[58:] != b"`\n" or name != expected or not length.isdigit():
                raise VerificationError(f"{package.name}: invalid DEB member {expected.decode()}")
            size = int(length)
            if size == 0 or stream.tell() + size + size % 2 > end:
                raise VerificationError(f"{package.name}: invalid length for DEB member {expected.decode()}")
            if expected == b"debian-binary":
                if size != 4 or stream.read(4) != b"2.0\n":
                    raise VerificationError(f"{package.name}: bad debian-binary")
            else:
                stream.seek(size, os.SEEK_CUR)
            if size % 2 and stream.read(1) != b"\n":
                raise VerificationError(f"{package.name}: invalid DEB member padding")
        if stream.tell() != end:
            raise VerificationError(f"{package.name}: unexpected DEB archive data")


def _deb_files(package: Path, option: str, expected: dict[str, int]) -> dict[str, bytes]:
    directories = {str(parent) for name in expected for parent in PurePosixPath(name).parents}
    seen = set()
    files = {}
    raw_tar = _dpkg_deb(option, package, error=VerificationError)
    try:
        stream = io.BytesIO(raw_tar)
        with tarfile.open(fileobj=stream, mode="r:", tarinfo=_StrictTarInfo) as archive:
            for entry in archive:
                path = PurePosixPath(entry.name)
                name = str(path)
                if name in seen:
                    raise VerificationError(f"{package.name}: duplicate tar entry {entry.name!r}")
                seen.add(name)
                if (entry.uid, entry.gid, entry.uname, entry.gname) != (0, 0, "root", "root"):
                    raise VerificationError(f"{package.name}: unexpected tar ownership for {entry.name!r}")
                if entry.name not in (name, f"./{name}"):
                    raise VerificationError(f"{package.name}: unexpected archive entry {entry.name!r}")
                if entry.isdir() and name in directories:
                    _verify_mode(entry.name, entry.mode, 0o755, package.name)
                elif entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and name in expected:
                    _verify_mode(entry.name, entry.mode, expected[name], package.name)
                    with archive.extractfile(entry) as handle:
                        files[name] = handle.read()
                else:
                    raise VerificationError(f"{package.name}: unexpected archive entry {entry.name!r}")
        while chunk := stream.read(64 * 1024):
            if chunk.count(0) != len(chunk):
                raise tarfile.ReadError("non-zero data after tar end blocks")
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise VerificationError(f"{package.name}: invalid {option} archive: {exc}") from exc
    if missing := expected.keys() - files.keys():
        raise VerificationError(f"{package.name}: missing {', '.join(sorted(missing))}")
    return files


def _build_into(stage: Path, tag: str, root: Path, upstream_dir: Path, target: str | None) -> None:
    upstream_tag, version = parse_tag(tag)
    _, ipk_names, unifi_name = package_names(tag)
    binaries, asset_digests = _load_upstream_binaries(upstream_dir, upstream_tag, _target_arches(target))
    commit_file = upstream_dir / "UPSTREAM_COMMIT"
    if commit_file.is_file():
        upstream_commit = commit_file.read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", upstream_commit):
            raise BuildError(f"invalid upstream commit in {commit_file}: {upstream_commit!r}")
    else:
        upstream_commit = _gh_upstream_commit(upstream_tag)

    config_path = root / "config.toml.example"
    license_paths = {name: root / path for name, path in _LICENSE_INPUTS.items()}
    for path in (config_path, *license_paths.values()):
        if not path.is_file():
            raise BuildError(f"missing required repository input: {path}")
    config_bytes = config_path.read_bytes()
    licenses = {name: path.read_bytes() for name, path in license_paths.items()}
    license_digests = {name: _sha256(data) for name, data in licenses.items()}
    provenance_bytes = _provenance(
        tag, version, upstream_tag, upstream_commit, asset_digests, license_digests,
    ).encode()
    docs = {**licenses, "provenance.txt": provenance_bytes}
    if target != "deb":
        _build_ipks(stage, root, ipk_names, binaries, version, config_bytes, docs)
    if target != "ipk":
        files = {path: binaries[(UNIFI_ARCH[0], PurePosixPath(path).name)] for path in UNIFI_BINARIES}
        files.update(_unifi_sources(root, BuildError))
        files[f"{UNIFI_DOC}/config.toml.example"] = config_bytes
        files.update({f"{UNIFI_DOC}/{name}": data for name, data in docs.items()})
        _make_unifi(stage / unifi_name, version, files)

    (stage / "provenance.txt").write_bytes(provenance_bytes)
    _write_checksums(stage)


def _write_checksums(directory: Path) -> None:
    records = "".join(f"{_sha256_file(path)}  {path.name}\n" for path in sorted(directory.iterdir()))
    (directory / "SHA256SUMS").write_text(records)


def _build_ipks(stage, root, ipk_names, binaries, version, config_bytes, docs) -> None:
    entware_data = _collect_tree(root / "entware" / "data")
    control_scripts = _collect_tree(root / "entware" / "control")
    control_scripts.pop("control", None)
    for mandatory in ("postinst", "prerm"):
        if mandatory not in control_scripts:
            raise BuildError(f"missing entware/control/{mandatory}")
    for arch, (upstream_arch, _spec) in IPK_ARCHES.items():
        data_files = dict(entware_data)
        data_files.update({
            "opt/bin/easytier-core": ("file", binaries[(upstream_arch, "easytier-core")], 0o755),
            "opt/bin/easytier-cli": ("file", binaries[(upstream_arch, "easytier-cli")], 0o755),
            "opt/etc/easytier/config.toml.example": ("file", config_bytes, 0o644),
        })
        for name, data in docs.items():
            data_files[f"opt/share/licenses/easytier/{name}"] = ("file", data, 0o644)
        ipk_name = ipk_names[arch]
        data = _make_ipk(data_files, control_scripts, version, arch)
        (stage / ipk_name).write_bytes(data)


def _check_output_dir(dist: Path) -> None:
    if dist.is_symlink():
        raise BuildError(f"output path must not be a symlink: {dist}")
    if dist.exists():
        if not dist.is_dir():
            raise BuildError(f"output path is not a directory: {dist}")
        if any(dist.iterdir()):
            raise BuildError(f"output directory is not empty: {dist}")


def _publish_stage(stage: Path, dist: Path) -> None:
    dist.parent.mkdir(parents=True, exist_ok=True)
    replacement = Path(tempfile.mkdtemp(prefix=".dist-", dir=dist.parent))
    try:
        for artifact in stage.iterdir():
            shutil.copyfile(artifact, replacement / artifact.name)
        os.chmod(replacement, 0o755)
        _check_output_dir(dist)
        if dist.exists():
            dist.rmdir()
        os.replace(replacement, dist)
    except BaseException:
        shutil.rmtree(replacement, ignore_errors=True)
        raise


def build(tag: str, *, root: Path = ROOT, dist: Path | None = None, upstream: Path | None = None,
          target: str | None = None) -> Path:
    root = Path(root)
    upstream_tag, _ = parse_tag(tag)
    dist = Path(dist) if dist is not None else root / "dist"
    _check_output_dir(dist)
    with tempfile.TemporaryDirectory(prefix="easytier-build-") as work:
        work_path = Path(work)
        if upstream is None:
            upstream_dir = download_upstream(upstream_tag, work_path / "upstream", arches=_target_arches(target))
        else:
            upstream_dir = Path(upstream)
        stage = work_path / "stage"
        stage.mkdir()
        _build_into(stage, tag, root, upstream_dir, target)
        verify(stage, tag, root=root, target=target)
        _publish_stage(stage, dist)
    return dist


def _parse_provenance(text: str, error=VerificationError) -> dict[str, str]:
    values: dict[str, str] = {}
    for line_number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if "=" not in line:
            raise error(f"malformed provenance line {line_number}: {line!r}")
        key, value = line.split("=", 1)
        if key in values:
            raise error(f"duplicate provenance key: {key}")
        values[key] = value
    return values


def _verify_mode(path: str, mode: int, expected: int, label: str) -> None:
    if mode != expected:
        raise VerificationError(f"{label}: {path}: expected mode {expected:04o}, got {mode:04o}")


def _verify_archive_layout(members: dict[str, tuple[bytes | None, int, bool, str]],
                           files: tuple[str, ...], label: str, *,
                           executables: tuple[str, ...] = ()) -> None:
    for name, (data, mode, is_dir, _link) in members.items():
        if is_dir and any(path.startswith(name + "/") for path in files):
            _verify_mode(name, mode, 0o755, label)
        elif data is not None and name in files:
            _verify_mode(name, mode, 0o755 if name in executables else 0o644, label)
        else:
            raise VerificationError(f"{label}: unexpected archive entry {name!r}")
    for name in files:
        if name not in members:
            raise VerificationError(f"{label}: missing {name}")


def _require_file(members: dict[str, tuple[bytes | None, int, bool, str]], name: str, label: str) -> bytes:
    entry = members.get(name)
    if entry is None or entry[0] is None:
        raise VerificationError(f"{label}: missing {name}")
    return entry[0]


def _verify_bundled_licenses(members: dict[str, tuple[bytes | None, int, bool, str]],
                             prefix: str, label: str, provenance: bytes,
                             values: dict[str, str]) -> None:
    if _require_file(members, f"{prefix}/provenance.txt", label) != provenance:
        raise VerificationError(f"{label}: embedded provenance mismatch")
    for name in _LICENSE_INPUTS:
        path = f"{prefix}/{name}"
        data = _require_file(members, path, label)
        if f"sha256:{_sha256(data)}" != values[f"license.{name}"]:
            raise VerificationError(f"{label}: license digest mismatch: {path}")


def _read_source_files(root: Path, paths: tuple[str, ...]) -> dict[str, bytes]:
    try:
        return {path: (root / path).read_bytes() for path in paths}
    except OSError as exc:
        raise VerificationError(f"cannot read package source: {exc}") from exc


def _unifi_sources(root: Path, error: type[Exception]) -> dict[str, bytes]:
    sources = {}
    for package_path, name in _UNIFI_SOURCES.items():
        path = root / "unifi/debian" / name
        if not path.is_file() or path.is_symlink():
            raise error(f"missing regular UniFi lifecycle file: {path}")
        try:
            sources[package_path] = path.read_bytes()
        except OSError as exc:
            raise error(f"cannot read UniFi lifecycle file: {exc}") from exc
    return sources


def _verify_source_files(members: dict[str, tuple[bytes | None, int, bool, str]],
                         sources: dict[str, bytes], label: str) -> None:
    for path, expected in sources.items():
        if _require_file(members, path, label) != expected:
            raise VerificationError(f"{label}: {path} differs from source")


def _verify_artifact_set(directory: Path, names: set[str]) -> dict[str, str]:
    if not directory.is_dir():
        raise VerificationError(f"release directory does not exist: {directory}")
    expected = names | {"SHA256SUMS", "provenance.txt"}
    actual = {entry.name for entry in directory.iterdir()}
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise VerificationError(f"unexpected release files; missing={missing}, extra={extra}")
    for name in expected:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise VerificationError(f"release entry is not a regular file: {name}")

    # Unlike upstream manifests, our published records must use sha256sum's
    # format: digest, one space, a text/binary flag, then the exact filename.
    try:
        manifest = (directory / "SHA256SUMS").read_bytes().decode("ascii")
    except UnicodeDecodeError as exc:
        raise VerificationError("SHA256SUMS is not ASCII") from exc
    sums: dict[str, str] = {}
    for line_number, line in enumerate(manifest.removesuffix("\n").split("\n"), 1):
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if not match:
            raise VerificationError(f"malformed SHA256SUMS line {line_number}")
        digest, name = match.groups()
        if name in sums:
            raise VerificationError(f"duplicate SHA256SUMS entry: {name}")
        sums[name] = digest.lower()
    if set(sums) != names | {"provenance.txt"}:
        raise VerificationError("SHA256SUMS does not cover exactly the release packages and provenance.txt")
    for name, digest in sums.items():
        actual_digest = _sha256_file(directory / name)
        if actual_digest != digest:
            raise VerificationError(f"SHA-256 mismatch for {name}")
    return sums


def _verify_provenance(data: bytes, *, tag: str, version: str, upstream_tag: str,
                       arches: tuple[str, ...]) -> dict[str, str]:
    try:
        provenance = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerificationError("provenance.txt is not valid UTF-8") from exc
    values = _parse_provenance(provenance)
    expected_provenance = {
        "tag": tag,
        "version": version,
        "upstream_tag": upstream_tag,
        "upstream_repo": UPSTREAM_REPO,
        "upstream_release": f"https://github.com/{UPSTREAM_REPO}/releases/tag/{upstream_tag}",
    }
    for key, value in expected_provenance.items():
        if values.get(key) != value:
            raise VerificationError(f"provenance {key} mismatch")
    commit = values.get("upstream_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise VerificationError("provenance missing upstream_commit")
    if values.get("upstream_source") != f"https://github.com/{UPSTREAM_REPO}/tree/{commit}":
        raise VerificationError("provenance upstream_source mismatch")
    digest_keys = (
        "asset.SHA256SUMS",
        *(f"asset.easytier-linux-{arch}-{upstream_tag}.zip" for arch in arches),
        *(f"license.{name}" for name in _LICENSE_INPUTS),
    )
    for key in digest_keys:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", values.get(key, "")):
            raise VerificationError(f"provenance missing digest for {key}")
    unexpected = values.keys() - expected_provenance.keys() - {"upstream_commit", "upstream_source", *digest_keys}
    if unexpected:
        raise VerificationError(f"unexpected provenance fields: {sorted(unexpected)!r}")
    return values


def verify(directory: Path, tag: str, *, root: Path = ROOT, target: str | None = None) -> None:
    _verify_target(directory, tag, root=root, target=target)


def _verify_target(directory, tag, *, root=ROOT, target=None, shared_binaries=None):
    try:
        upstream_tag, version = parse_tag(tag)
    except BuildError as exc:
        raise VerificationError(str(exc)) from exc
    directory = Path(directory)
    names, ipk_names, unifi_name = package_names(tag)
    if target == "ipk":
        names = set(ipk_names.values())
    elif target == "deb":
        names = {unifi_name}
    sums = _verify_artifact_set(directory, names)
    provenance_bytes = (directory / "provenance.txt").read_bytes()
    values = _verify_provenance(provenance_bytes, tag=tag, version=version, upstream_tag=upstream_tag,
                                arches=_target_arches(target))

    license_sources = _read_source_files(root, tuple(_LICENSE_INPUTS.values()))
    for name, path in _LICENSE_INPUTS.items():
        if values[f"license.{name}"] != f"sha256:{_sha256(license_sources[path])}":
            raise VerificationError(f"license digest differs from source: {name}")

    config_example = _read_source_files(root, ("config.toml.example",))["config.toml.example"]
    try:
        tomllib.loads(config_example.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise VerificationError("source config.toml.example is not valid UTF-8 TOML") from exc

    if target != "deb":
        shared_binaries = _verify_ipks(directory, ipk_names, root, version, config_example, provenance_bytes, values)
    if target != "ipk":
        _verify_unifi(directory, unifi_name, root, version, config_example, provenance_bytes, values, shared_binaries)
    return sums, values, shared_binaries


def _verify_ipks(directory, ipk_names, root, version, config_example, provenance_bytes, values):
    control_sources = _read_source_files(root / "entware/control", ("./postinst", "./prerm"))
    entware_sources = _read_source_files(root / "entware/data", (
        "./opt/etc/init.d/S99easytier", "./opt/share/easytier/service.sh",
    ))
    shared_binaries = {}
    for arch, (upstream_arch, _spec) in IPK_ARCHES.items():
        name = ipk_names[arch]
        raw = (directory / name).read_bytes()
        if not raw.startswith(b"\x1f\x8b"):
            raise VerificationError(f"{name}: not a gzip tar IPK")
        outer = _read_tar_gz_bytes(raw, name, VerificationError)
        expected_outer = ["./debian-binary", "./control.tar.gz", "./data.tar.gz"]
        if sorted(outer) != sorted(expected_outer):
            raise VerificationError(f"{name}: unexpected outer entries {sorted(outer)}")
        for path in expected_outer:
            _verify_mode(path, outer[path][1], 0o644, name)
        if _require_file(outer, "./debian-binary", name) != b"2.0\n":
            raise VerificationError(f"{name}: bad debian-binary")
        control_label = f"{name}:control"
        control_members = _read_tar_gz_bytes(_require_file(outer, "./control.tar.gz", name), control_label, VerificationError)
        _verify_archive_layout(control_members, ("./control", *control_sources), control_label,
                               executables=tuple(control_sources))
        _verify_source_files(control_members, control_sources, control_label)
        data_label = f"{name}:data"
        data_members = _read_tar_gz_bytes(_require_file(outer, "./data.tar.gz", name), data_label, VerificationError)
        license_prefix = "./opt/share/licenses/easytier"
        _verify_archive_layout(data_members, (
            "./opt/bin/easytier-core", "./opt/bin/easytier-cli",
            *entware_sources,
            "./opt/etc/easytier/config.toml.example", f"{license_prefix}/provenance.txt",
            *(f"{license_prefix}/{license_name}" for license_name in _LICENSE_INPUTS),
        ), data_label, executables=(
            "./opt/bin/easytier-core", "./opt/bin/easytier-cli",
            *entware_sources,
        ))
        _verify_source_files(data_members, entware_sources, data_label)
        payload_bytes = sum(len(data) for data, _mode, _is_dir, _link in data_members.values() if data is not None)
        if _require_file(control_members, "./control", control_label) != _control_text(version, arch, payload_bytes):
            raise VerificationError(f"{name}: control metadata does not match the generated package metadata")
        if _require_file(data_members, "./opt/etc/easytier/config.toml.example", name) != config_example:
            raise VerificationError(f"{name}: config.toml.example differs from source")
        core = _require_file(data_members, "./opt/bin/easytier-core", name)
        cli = _require_file(data_members, "./opt/bin/easytier-cli", name)
        _check_elf_arch(core, upstream_arch, f"{name}:easytier-core", VerificationError)
        _check_elf_arch(cli, upstream_arch, f"{name}:easytier-cli", VerificationError)
        if upstream_arch == UNIFI_ARCH[0]:
            shared_binaries.update({"easytier-core": _sha256(core), "easytier-cli": _sha256(cli)})
        _verify_bundled_licenses(data_members, license_prefix, name, provenance_bytes, values)
    return shared_binaries


def _verify_unifi(directory, unifi_name, root, version, config_example, provenance_bytes, values, shared_binaries):
    package = directory / unifi_name
    _verify_deb_envelope(package)
    control = _deb_files(package, "--ctrl-tarfile", _UNIFI_CONTROL_MODES)
    if control["control"] != _unifi_control(version):
        raise VerificationError(f"{unifi_name}: control metadata does not match the generated package metadata")
    unifi = _deb_files(package, "--fsys-tarfile", UNIFI_FILE_MODES)
    for path, source in _unifi_sources(root, VerificationError).items():
        actual = control[path.removeprefix("DEBIAN/")] if path.startswith("DEBIAN/") else unifi[path]
        if actual != source:
            raise VerificationError(f"{unifi_name}: {path} differs from source")
    if unifi[f"{UNIFI_DOC}/config.toml.example"] != config_example:
        raise VerificationError(f"{unifi_name}: config.toml.example differs from source")
    for path in UNIFI_BINARIES:
        tool = PurePosixPath(path).name
        _check_elf_arch(unifi[path], UNIFI_ARCH[0], f"{unifi_name}:{tool}", VerificationError)
        if shared_binaries and _sha256(unifi[path]) != shared_binaries[tool]:
            raise VerificationError(f"{unifi_name}: {tool} differs from the Entware AArch64 package")
    if unifi[f"{UNIFI_DOC}/provenance.txt"] != provenance_bytes:
        raise VerificationError(f"{unifi_name}: embedded provenance mismatch")
    for name in _LICENSE_INPUTS:
        path = f"{UNIFI_DOC}/{name}"
        if f"sha256:{_sha256(unifi[path])}" != values[f"license.{name}"]:
            raise VerificationError(f"{unifi_name}: license digest mismatch: {path}")
    if unifi[_UNIFI_RECOVERY_CONTROL] != control["control"]:
        raise VerificationError(f"{unifi_name}: recovery control metadata mismatch")
    if unifi[_UNIFI_RECOVERY_FILES] != _unifi_recovery_manifest({
        **unifi, **{f"DEBIAN/{name}": data for name, data in control.items()},
    }):
        raise VerificationError(f"{unifi_name}: recovery file manifest mismatch")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build verified EasyTier router release packages")
    parser.add_argument("tag", help="release tag, e.g. v2.7.2-1")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent, help="repository/platform root")
    parser.add_argument("--dist", type=Path, default=None, help="output directory (default: <root>/dist)")
    parser.add_argument("--upstream-dir", type=Path, default=None, help="pre-downloaded upstream assets directory")
    parser.add_argument("--target", choices=TARGETS, help="build only one package format")
    args = parser.parse_args(argv)
    try:
        dist = build(args.tag, root=args.root, dist=args.dist, upstream=args.upstream_dir, target=args.target)
    except (BuildError, VerificationError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(dist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
