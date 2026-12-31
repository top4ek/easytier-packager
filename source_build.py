#!/usr/bin/env python3
"""Compile the two packaged EasyTier executables from the reviewed source pin."""

import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

UPSTREAM_REPO = "EasyTier/EasyTier"
PINS = {
    "v2.7.2": ("2d5d1c9ee8538dbed4e3111f4f19e73a279a7d3c",
               "940d6b6d83bd71faeccec2668328b90995810abe33686853ea8a4a1b1ffba2a2"),
}
RUST = "1.95.0"
TOOLS = ("easytier-core", "easytier-cli")
MIPS_TOOLCHAINS = {
    "mips": "cc87dcaeed29f970bddb4b572c40a4074b9ac3997ba254725e8a89e05485538a",
    "mipsel": "36d8b864b3f6d27558d3f19695a4a39b79a873086edc60bebf733777df2b8359",
}
PROTOC_ASSETS = {
    "x86_64": ("x86_64", "6930ebf62bd4ea607b98fff052596c6ee564b9835b4ce172c75a3f53ae9d91b7"),
    "aarch64": ("aarch_64", "01bf9d08808c7f96678b63f4bd8efa559bb4f83d5a7a270d5edaf507f9d5d9cf"),
}
ARCHES = (*PROTOC_ASSETS, *MIPS_TOOLCHAINS)


class BuildError(Exception):
    pass


def pin(tag, error=BuildError):
    if tag not in PINS:
        raise error(f"no reviewed EasyTier source pin for {tag}; update source_build.py")
    return PINS[tag]


def binary_digests(directory, tag, arch):
    """Validate the exact handoff from a trusted source builder."""
    commit, lock = pin(tag)
    files = (*TOOLS, "SOURCE", "SHA256SUMS")
    if directory.is_symlink() or not directory.is_dir() or {p.name for p in directory.iterdir()} != set(files):
        raise BuildError(f"{arch}: expected source build outputs {', '.join(files)} in {directory}")
    for name in files:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise BuildError(f"{arch}: {name}: expected a regular file")
    if (directory / "SOURCE").read_bytes() != f"{commit}\n{lock}\n{arch}\n".encode():
        raise BuildError(f"{arch}: source commit, Cargo.lock or architecture does not match the reviewed pin")
    manifest = (directory / "SHA256SUMS").read_bytes().splitlines()
    if len(manifest) != len(TOOLS):
        raise BuildError(f"{arch}: expected exactly two binary checksum records")
    digests = {}
    for name, line in zip(TOOLS, manifest, strict=True):
        if not re.fullmatch(rb"[0-9a-f]{64}  " + re.escape(name.encode()), line):
            raise BuildError(f"{arch}: malformed checksum record for {name}")
        digests[name] = line[:64].decode("ascii")
    return digests


def _digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _run(*command, **kwargs):
    return subprocess.run(command, check=True, **kwargs).stdout


def _download(path, url, expected):
    _run("curl", "--fail", "--silent", "--show-error", "--location", "--retry", "3",
         "--output", path, url)
    if _digest(path) != expected:
        raise BuildError(f"SHA-256 mismatch for {path.name}")


def _protoc(work, host):
    asset_arch, digest = PROTOC_ASSETS[host]
    archive = work / f"protoc-35.1-linux-{asset_arch}.zip"
    _download(archive, f"https://github.com/protocolbuffers/protobuf/releases/download/v35.1/{archive.name}", digest)
    directory = work / "protoc"
    with zipfile.ZipFile(archive) as protoc:
        protoc.extractall(directory)
    executable = directory / "bin/protoc"
    executable.chmod(0o755)
    return executable


def _mips_env(source, arch, target, env):
    _run("rustup", "component", "add", "--toolchain", RUST, "rust-src")
    compiler = f"{target}sf"
    directory = source / "musl_gcc"
    directory.mkdir()
    archive = directory / f"{compiler}.tar.xz"
    _download(archive, f"https://github.com/cross-tools/musl-cross/releases/download/20250520/{archive.name}",
              MIPS_TOOLCHAINS[arch])
    _run("tar", "-xf", archive, "-C", directory)
    prefix = directory / compiler
    gcc_lib = prefix / "lib/gcc" / compiler / "15.1.0"
    gcc_lib.chmod(0o755)
    # The toolchain ships read-only archives and libunwind may be a symlink.
    for generated in ("libunwind.a", "libctz.a"):
        (gcc_lib / generated).unlink(missing_ok=True)
    shutil.copyfile(gcc_lib / "libgcc_eh.a", gcc_lib / "libunwind.a")
    objects = ("_ctzsi2.o", "_clz.o", "_bswapsi2.o")
    _run("ar", "x", "libgcc.a", *objects, cwd=gcc_lib)
    _run("ar", "rcs", "libctz.a", *objects, cwd=gcc_lib)
    env.update({
        "PATH": f"{prefix / 'bin'}:{env['PATH']}",
        f"CC_{target.replace('-', '_')}": str(prefix / "bin" / f"{compiler}-gcc"),
        f"AR_{target.replace('-', '_')}": str(prefix / "bin" / f"{compiler}-ar"),
        "BINDGEN_EXTRA_CLANG_ARGS": f"--sysroot={prefix / compiler / 'sysroot'}",
        "RUSTC_BOOTSTRAP": "1",
    })


def compile_binaries(tag, arch, output):
    commit, lock = pin(tag)
    host = platform.machine()
    cross = arch in MIPS_TOOLCHAINS
    if platform.system() != "Linux" or host != ("x86_64" if cross else arch):
        raise BuildError(f"building for {arch} requires a Linux {'x86_64' if cross else arch} host")
    if output.exists() or output.is_symlink():
        raise BuildError(f"source output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="easytier-source-", dir=output.parent) as temp:
        work = Path(temp).resolve()
        source = work / "upstream"
        source.mkdir()
        _run("git", "init", "--quiet", cwd=source)
        _run("git", "fetch", "--quiet", "--depth", "1", f"https://github.com/{UPSTREAM_REPO}.git", commit, cwd=source)
        if _run("git", "rev-parse", "FETCH_HEAD", cwd=source, text=True, capture_output=True).strip() != commit:
            raise BuildError("fetched EasyTier commit does not match the reviewed pin")
        _run("git", "checkout", "--quiet", "--detach", commit, cwd=source)
        if _digest(source / "Cargo.lock") != lock:
            raise BuildError("EasyTier Cargo.lock does not match the reviewed pin")
        if (source / "LICENSE").read_bytes() != (Path(__file__).parent / "licenses/EasyTier-LICENSE").read_bytes():
            raise BuildError("upstream LICENSE differs from the bundled notice")
        _run("rustup", "toolchain", "install", RUST, "--profile", "minimal")
        target = f"{arch}-unknown-linux-musl"
        env = dict(os.environ, PROTOC=str(_protoc(work, host)), CARGO_NET_GIT_FETCH_WITH_CLI="true",
                   CARGO_TARGET_DIR=str(work / "target"), TZ="UTC")
        std = ()
        if cross:
            _mips_env(source, arch, target, env)
            std = ("-Z", "build-std=std,panic_abort")
        else:
            _run("rustup", "target", "add", "--toolchain", RUST, target)
        allocator = "mimalloc" if arch == "aarch64" else "jemalloc"
        _run("cargo", f"+{RUST}", "build", "--locked", "--release", "--target", target,
             "--package", "easytier", "--features", allocator, *std,
             "--bin", TOOLS[0], "--bin", TOOLS[1], cwd=source, env=env)
        stage = work / "out"
        stage.mkdir()
        checksums = []
        for name in TOOLS:
            binary = work / "target" / target / "release" / name
            if not cross:
                version = _run(binary, "--version", text=True, capture_output=True, timeout=15)
                if not re.search(rf"\b{re.escape(tag[1:])}\b", version):
                    raise BuildError(f"{name} reported unexpected version: {version.strip()}")
                print(version.strip(), flush=True)
            path = stage / name
            shutil.move(binary, path)
            checksums.append(f"{_digest(path)}  {name}\n")
        (stage / "SOURCE").write_text(f"{commit}\n{lock}\n{arch}\n")
        (stage / "SHA256SUMS").write_text("".join(checksums))
        stage.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="reviewed upstream tag, e.g. v2.7.2")
    parser.add_argument("--arch", required=True, choices=ARCHES)
    parser.add_argument("--output", required=True, type=Path, help="fresh output directory for this architecture")
    args = parser.parse_args()
    try:
        compile_binaries(args.tag, args.arch, args.output)
    except (BuildError, OSError, subprocess.SubprocessError) as exc:
        print(f"source build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
