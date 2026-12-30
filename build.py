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
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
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
ELF_NAMES = {(1, 1, 8): "ELF32 little-endian MIPS", (1, 2, 8): "ELF32 big-endian MIPS",
             (2, 1, 183): "ELF64 little-endian AArch64"}

PACKAGE_NAME = "easytier"
UNIFI_PACKAGE_NAME = "easytier-unifi"
UNIFI_DEB_ARCH = "arm64"
UNIFI_DOC = f"usr/share/doc/{UNIFI_PACKAGE_NAME}"
UNIFI_UNIT = "lib/systemd/system/easytier.service"
UNIFI_BINARIES = ("usr/bin/easytier-core", "usr/bin/easytier-cli")
UNIFI_LICENSES = ("EasyTier-LICENSE", "GPL-3.0", "NOTICE", "PACKAGER-LICENSE")
UNIFI_FILE_MODES = {
    **dict.fromkeys(UNIFI_BINARIES, 0o755),
    UNIFI_UNIT: 0o644,
    **{f"{UNIFI_DOC}/{name}": 0o644 for name in (*UNIFI_LICENSES, "config.toml.example", "provenance.txt")},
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


_ELF_SPECS = {upstream: spec for _, (upstream, spec) in IPK_ARCHES.items()}
_ELF_SPECS.setdefault(UNIFI_ARCH[0], UNIFI_ARCH[1])


def _check_elf_arch(data: bytes, upstream_arch: str, label: str, error=BuildError) -> None:
    expected = _ELF_SPECS[upstream_arch]
    if len(data) < 20 or data[:4] != b"\x7fELF":
        raise error(f"{label}: not an ELF binary")
    elf_class, elf_data = data[4], data[5]
    if elf_class not in (1, 2) or elf_data not in (1, 2):
        raise error(f"{label}: unsupported ELF class/endianness")
    order = "<" if elf_data == 1 else ">"
    machine = struct.unpack(order + "H", data[18:20])[0]
    actual = (elf_class, elf_data, machine)
    if actual != expected:
        want = ELF_NAMES.get(expected, str(expected))
        got = ELF_NAMES.get(actual, str(actual))
        raise error(f"ELF target mismatch in {label}: expected {want}, got {got}")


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


def _read_tar_gz_bytes(data: bytes, label: str, error=BuildError) -> dict[str, tuple[bytes | None, int, bool, str]]:
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise error(f"{label}: invalid gzip tar archive: {exc}") from exc
    members: dict[str, tuple[bytes | None, int, bool, str]] = {}
    with archive:
        for info in archive.getmembers():
            if info.isdir():
                members[info.name] = (None, info.mode, True, "")
            elif info.isfile():
                handle = archive.extractfile(info)
                members[info.name] = (handle.read() if handle else b"", info.mode, False, "")
            elif info.issym():
                members[info.name] = (None, info.mode, False, info.linkname)
            else:
                raise error(f"{label}: unsupported tar entry {info.name}")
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


def download_upstream(upstream_tag: str, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    release = _gh_json(["api", f"repos/{UPSTREAM_REPO}/releases/tags/{upstream_tag}"])
    assets = {asset.get("name"): asset for asset in release.get("assets", [])}
    required = [f"easytier-linux-{arch}-{upstream_tag}.zip" for arch in UPSTREAM_ARCHES]

    def fetch(name: str) -> Path:
        result = subprocess.run(
            ["gh", "release", "download", upstream_tag, "--repo", UPSTREAM_REPO,
             "--pattern", name, "--dir", str(dest), "--clobber"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise BuildError(f"failed to download {name} from {upstream_tag}: {result.stderr.strip()}")
        return dest / name

    for name in required + ["SHA256SUMS"]:
        if name not in assets:
            raise BuildError(f"upstream release {upstream_tag} has no asset named {name}")

    sums_path = dest / "SHA256SUMS"
    sums_digest = _asset_sha256(assets["SHA256SUMS"])
    if not sums_path.is_file() or (sums_digest and _sha256_file(sums_path) != sums_digest):
        fetch("SHA256SUMS")
    if sums_digest and _sha256_file(sums_path) != sums_digest:
        raise BuildError(f"SHA-256 mismatch for downloaded SHA256SUMS from {upstream_tag}")
    published_sums = _read_sha256sums(sums_path)

    for name in required:
        expected = _asset_sha256(assets[name]) or published_sums.get(name)
        if not expected:
            raise BuildError(f"upstream release {upstream_tag} has no sha256 digest for {name}")
        if name in published_sums and published_sums[name] != expected:
            raise BuildError(f"upstream digest disagrees with SHA256SUMS for {name}")
        target = dest / name
        if not target.is_file() or _sha256_file(target) != expected:
            fetch(name)
        actual = _sha256_file(target)
        if actual != expected:
            raise BuildError(f"SHA-256 mismatch for downloaded {name}: expected {expected}, got {actual}")

    (dest / "UPSTREAM_COMMIT").write_text(_gh_upstream_commit(upstream_tag) + "\n")
    return dest


def _read_sha256sums(path: Path, error=BuildError) -> dict[str, str]:
    if not path.is_file():
        raise error(f"missing upstream SHA256SUMS: {path}")
    sums: dict[str, str] = {}
    line_re = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        match = line_re.fullmatch(line)
        if not match:
            raise error(f"malformed SHA256SUMS line {line_number}: {line!r}")
        name = match.group(2)
        if name in sums:
            raise error(f"duplicate SHA256SUMS entry: {name}")
        sums[name] = match.group(1).lower()
    return sums


def _load_upstream_binaries(upstream_dir: Path, upstream_tag: str) -> tuple[dict[tuple[str, str], bytes], dict[str, str]]:
    sums = _read_sha256sums(upstream_dir / "SHA256SUMS")
    asset_digests: dict[str, str] = {}
    binaries: dict[tuple[str, str], bytes] = {}
    for upstream_arch in UPSTREAM_ARCHES:
        name = f"easytier-linux-{upstream_arch}-{upstream_tag}.zip"
        expected = sums.get(name)
        if expected is None:
            raise BuildError(f"upstream SHA256SUMS does not list {name}")
        zpath = upstream_dir / name
        if not zpath.is_file():
            raise BuildError(f"missing upstream asset: {zpath}")
        actual = _sha256_file(zpath)
        if actual != expected:
            raise BuildError(f"SHA-256 checksum mismatch for {name}: expected {expected}, got {actual}")
        asset_digests[name] = actual
        try:
            with zipfile.ZipFile(zpath) as archive:
                for tool in ("easytier-core", "easytier-cli"):
                    members = [
                        member for member in archive.namelist()
                        if not member.endswith("/") and PurePosixPath(member).name == tool
                    ]
                    if len(members) != 1:
                        raise BuildError(f"{name}: expected exactly one {tool}, found {len(members)}")
                    data = archive.read(members[0])
                    _check_elf_arch(data, upstream_arch, f"{name}:{tool}")
                    binaries[(upstream_arch, tool)] = data
        except zipfile.BadZipFile as exc:
            raise BuildError(f"{name}: invalid zip archive: {exc}") from exc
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


def _control_text(version: str, arch: str, installed_size_kb: int) -> bytes:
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
    regular_data = {name: entry for name, entry in data_files.items() if entry[0] == "file"}
    installed_size = (sum(len(payload) for _, payload, _ in regular_data.values()) + 1023) // 1024
    control_bytes = _control_text(version, arch, installed_size)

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


def _make_unifi(output: Path, version: str, files: dict[str, bytes]) -> None:
    control = (
        f"Package: {UNIFI_PACKAGE_NAME}\n"
        f"Version: {version}\n"
        f"Architecture: {UNIFI_DEB_ARCH}\n"
        "Section: net\n"
        "Priority: optional\n"
        "Maintainer: easytier-packager <top4ek@users.noreply.github.com>\n"
        "Depends: systemd\n"
        "Description: EasyTier mesh VPN core and CLI for UniFi OS\n"
    ).encode()
    with tempfile.TemporaryDirectory(prefix="unifi-deb-") as work:
        tree = Path(work)
        for name, data in {"DEBIAN/control": control, **files}.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(UNIFI_FILE_MODES.get(name, 0o644))
        # mkdir respects the caller's umask; package directory modes must not.
        for directory, _, _ in os.walk(tree):
            os.chmod(directory, 0o755)
        env = dict(os.environ, SOURCE_DATE_EPOCH="0")
        _dpkg_deb("--build", "--root-owner-group", "-Zgzip", "-z6", tree, output, env=env)


def _deb_files(package: Path, option: str, expected: dict[str, int]) -> dict[str, bytes]:
    directories = {str(parent) for name in expected for parent in PurePosixPath(name).parents}
    seen = set()
    files = {}
    raw_tar = _dpkg_deb(option, package, error=VerificationError)
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
            for entry in archive:
                name = entry.name.removeprefix("./")
                if name in seen:
                    raise VerificationError(f"{package.name}: duplicate {name}")
                seen.add(name)
                if entry.uid != 0 or entry.gid != 0:
                    raise VerificationError(f"{package.name}: {name} is not root-owned")
                if entry.isdir() and name in directories and entry.mode == 0o755:
                    continue
                if not entry.isfile() or name not in expected or entry.mode != expected[name]:
                    raise VerificationError(f"{package.name}: unexpected file or mode: {name}")
                with archive.extractfile(entry) as handle:
                    files[name] = handle.read()
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise VerificationError(f"{package.name}: invalid {option} archive: {exc}") from exc
    if missing := expected.keys() - files.keys():
        raise VerificationError(f"{package.name}: missing {', '.join(sorted(missing))}")
    return files


def _build_into(stage: Path, tag: str, root: Path, upstream_dir: Path) -> None:
    upstream_tag, version = parse_tag(tag)
    _, ipk_names, unifi_name = package_names(tag)
    binaries, asset_digests = _load_upstream_binaries(upstream_dir, upstream_tag)
    commit_file = upstream_dir / "UPSTREAM_COMMIT"
    if commit_file.is_file():
        upstream_commit = commit_file.read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}", upstream_commit):
            raise BuildError(f"invalid upstream commit in {commit_file}: {upstream_commit!r}")
    else:
        upstream_commit = _gh_upstream_commit(upstream_tag)

    config_path = root / "config.toml.example"
    license_path = root / "licenses" / "EasyTier-LICENSE"
    gpl_path = root / "licenses" / "GPL-3.0"
    notice_path = root / "licenses" / "NOTICE"
    packager_license_path = root / "LICENSE"
    for path in (config_path, license_path, gpl_path, notice_path, packager_license_path):
        if not path.is_file():
            raise BuildError(f"missing required repository input: {path}")
    config_bytes = config_path.read_bytes()
    license_bytes = license_path.read_bytes()
    gpl_bytes = gpl_path.read_bytes()
    notice_bytes = notice_path.read_bytes()
    packager_license_bytes = packager_license_path.read_bytes()
    license_digests = {
        "EasyTier-LICENSE": _sha256(license_bytes),
        "GPL-3.0": _sha256(gpl_bytes),
        "NOTICE": _sha256(notice_bytes),
        "PACKAGER-LICENSE": _sha256(packager_license_bytes),
    }
    provenance_bytes = _provenance(
        tag, version, upstream_tag, upstream_commit, asset_digests, license_digests,
    ).encode()

    # Entware inputs.
    entware_data = _collect_tree(root / "entware" / "data")
    control_scripts = _collect_tree(root / "entware" / "control")
    control_scripts.pop("control", None)
    for mandatory in ("postinst", "prerm"):
        if mandatory not in control_scripts:
            raise BuildError(f"missing entware/control/{mandatory}")

    unit = root / "unifi" / "debian" / "easytier.service"
    if not unit.is_file() or unit.is_symlink():
        raise BuildError(f"missing regular service unit: {unit}")

    docs = {
        "EasyTier-LICENSE": license_bytes,
        "GPL-3.0": gpl_bytes,
        "NOTICE": notice_bytes,
        "PACKAGER-LICENSE": packager_license_bytes,
        "provenance.txt": provenance_bytes,
    }

    checksums = {}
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
        checksums[ipk_name] = _sha256(data)

    files = {path: binaries[(UNIFI_ARCH[0], PurePosixPath(path).name)] for path in UNIFI_BINARIES}
    files[UNIFI_UNIT] = unit.read_bytes()
    files[f"{UNIFI_DOC}/config.toml.example"] = config_bytes
    files.update({f"{UNIFI_DOC}/{name}": data for name, data in docs.items()})
    unifi = stage / unifi_name
    _make_unifi(unifi, version, files)
    checksums[unifi_name] = _sha256_file(unifi)

    (stage / "provenance.txt").write_bytes(provenance_bytes)
    checksum_lines = [f"{digest}  {name}" for name, digest in sorted(checksums.items())]
    checksum_lines.append(f"{_sha256(provenance_bytes)}  provenance.txt")
    (stage / "SHA256SUMS").write_text("\n".join(checksum_lines) + "\n")


def _check_output_dir(dist: Path) -> None:
    if dist.is_symlink():
        raise BuildError(f"output path must not be a symlink: {dist}")
    if dist.exists():
        if not dist.is_dir():
            raise BuildError(f"output path is not a directory: {dist}")
        if any(dist.iterdir()):
            raise BuildError(f"output directory is not empty: {dist}")


def build(tag: str, *, root: Path = ROOT, dist: Path | None = None, upstream: Path | None = None) -> Path:
    root = Path(root)
    parse_tag(tag)
    dist = Path(dist) if dist is not None else root / "dist"
    _check_output_dir(dist)
    with tempfile.TemporaryDirectory(prefix="easytier-build-") as work:
        work_path = Path(work)
        if upstream is None:
            upstream_dir = download_upstream(parse_tag(tag)[0], work_path / "upstream")
        else:
            upstream_dir = Path(upstream)
        stage = work_path / "stage"
        stage.mkdir()
        _build_into(stage, tag, root, upstream_dir)
        verify(stage, tag)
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


def _verify_common_members(members: dict[str, tuple[bytes | None, int, bool, str]], label: str) -> None:
    for name, (data, _mode, is_dir, _link) in members.items():
        if is_dir:
            continue
        basename = PurePosixPath(name).name
        if basename == "config.toml":
            raise VerificationError(f"{label}: live config.toml shipped")
        if _is_readme(basename):
            raise VerificationError(f"{label}: README shipped: {name}")


def _require_file(members: dict[str, tuple[bytes | None, int, bool, str]], name: str, label: str) -> bytes:
    entry = members.get(name)
    if entry is None or entry[0] is None:
        raise VerificationError(f"{label}: missing {name}")
    return entry[0]


def verify(directory: Path, tag: str) -> None:
    try:
        upstream_tag, version = parse_tag(tag)
    except BuildError as exc:
        raise VerificationError(str(exc)) from exc
    directory = Path(directory)
    if not directory.is_dir():
        raise VerificationError(f"release directory does not exist: {directory}")
    names, ipk_names, unifi_name = package_names(tag)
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

    sums = _read_sha256sums(directory / "SHA256SUMS", VerificationError)
    if set(sums) != names | {"provenance.txt"}:
        raise VerificationError("SHA256SUMS does not cover exactly the release packages and provenance.txt")
    for name, digest in sums.items():
        actual_digest = _sha256_file(directory / name)
        if actual_digest != digest:
            raise VerificationError(f"SHA-256 mismatch for {name}")

    provenance = (directory / "provenance.txt").read_text()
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
    for upstream_arch in UPSTREAM_ARCHES:
        key = f"asset.easytier-linux-{upstream_arch}-{upstream_tag}.zip"
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", values.get(key, "")):
            raise VerificationError(f"provenance missing digest for {key}")
    for key in ("asset.SHA256SUMS", "license.EasyTier-LICENSE", "license.GPL-3.0",
                "license.NOTICE", "license.PACKAGER-LICENSE"):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", values.get(key, "")):
            raise VerificationError(f"provenance missing digest for {key}")
    provenance_bytes = provenance.encode()

    for arch, (upstream_arch, _spec) in IPK_ARCHES.items():
        name = ipk_names[arch]
        raw = (directory / name).read_bytes()
        if not raw.startswith(b"\x1f\x8b"):
            raise VerificationError(f"{name}: not a gzip tar IPK")
        outer = _read_tar_gz_bytes(raw, name, VerificationError)
        expected_outer = ["./debian-binary", "./control.tar.gz", "./data.tar.gz"]
        if sorted(outer) != sorted(expected_outer):
            raise VerificationError(f"{name}: unexpected outer entries {sorted(outer)}")
        if _require_file(outer, "./debian-binary", name) != b"2.0\n":
            raise VerificationError(f"{name}: bad debian-binary")
        control_members = _read_tar_gz_bytes(_require_file(outer, "./control.tar.gz", name), f"{name}:control", VerificationError)
        _verify_common_members(control_members, f"{name}:control")
        for script in ("./postinst", "./prerm"):
            _require_file(control_members, script, name)
            if not control_members[script][1] & 0o100:
                raise VerificationError(f"{name}: control script not executable: {script}")
        control_text = _require_file(control_members, "./control", name).decode()
        fields = {}
        for line in control_text.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
        if fields.get("Package") != PACKAGE_NAME or fields.get("Version") != version or fields.get("Architecture") != arch:
            raise VerificationError(f"{name}: control metadata mismatch")
        data_members = _read_tar_gz_bytes(_require_file(outer, "./data.tar.gz", name), f"{name}:data", VerificationError)
        _verify_common_members(data_members, f"{name}:data")
        for required in (
            "./opt/bin/easytier-core", "./opt/bin/easytier-cli",
            "./opt/etc/easytier/config.toml.example",
            "./opt/etc/init.d/S99easytier", "./opt/share/easytier/service.sh",
            "./opt/share/licenses/easytier/EasyTier-LICENSE",
            "./opt/share/licenses/easytier/GPL-3.0",
            "./opt/share/licenses/easytier/NOTICE",
            "./opt/share/licenses/easytier/PACKAGER-LICENSE",
            "./opt/share/licenses/easytier/provenance.txt",
        ):
            _require_file(data_members, required, name)
        core = _require_file(data_members, "./opt/bin/easytier-core", name)
        cli = _require_file(data_members, "./opt/bin/easytier-cli", name)
        _check_elf_arch(core, upstream_arch, f"{name}:easytier-core", VerificationError)
        _check_elf_arch(cli, upstream_arch, f"{name}:easytier-cli", VerificationError)
        if data_members["./opt/share/licenses/easytier/provenance.txt"][0] != provenance_bytes:
            raise VerificationError(f"{name}: embedded provenance mismatch")
        for path in ("./opt/bin/easytier-core", "./opt/bin/easytier-cli", "./opt/etc/init.d/S99easytier"):
            if not data_members[path][1] & 0o100:
                raise VerificationError(f"{name}: not executable: {path}")

    package = directory / unifi_name
    control = _deb_files(package, "--ctrl-tarfile", {"control": 0o644})["control"]
    for key, value in (("Package", UNIFI_PACKAGE_NAME), ("Version", version),
                       ("Architecture", UNIFI_DEB_ARCH), ("Depends", "systemd")):
        prefix = f"{key}:".encode()
        if [line for line in control.splitlines() if line.startswith(prefix)] != [
            f"{key}: {value}".encode(),
        ]:
            raise VerificationError(f"{unifi_name}: control {key} mismatch")
    unifi = _deb_files(package, "--fsys-tarfile", UNIFI_FILE_MODES)
    for path in UNIFI_BINARIES:
        _check_elf_arch(unifi[path], UNIFI_ARCH[0], f"{unifi_name}:{path}", VerificationError)
    if unifi[f"{UNIFI_DOC}/provenance.txt"] != provenance_bytes:
        raise VerificationError(f"{unifi_name}: embedded provenance mismatch")
    for name in UNIFI_LICENSES:
        digest = _sha256(unifi[f"{UNIFI_DOC}/{name}"])
        if f"sha256:{digest}" != values[f"license.{name}"]:
            raise VerificationError(f"{unifi_name}: embedded {name} digest mismatch")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build verified EasyTier router release packages")
    parser.add_argument("tag", help="release tag, e.g. v2.7.2-1")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent, help="repository/platform root")
    parser.add_argument("--dist", type=Path, default=None, help="output directory (default: <root>/dist)")
    parser.add_argument("--upstream-dir", type=Path, default=None, help="pre-downloaded upstream assets directory")
    args = parser.parse_args(argv)
    try:
        dist = build(args.tag, root=args.root, dist=args.dist, upstream=args.upstream_dir)
    except (BuildError, VerificationError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(dist)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
