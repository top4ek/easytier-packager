#!/usr/bin/env python3
"""Prepare both Alpine APKs for an operator-approved release, without publishing."""

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import alpine
import build as router

_PUBLIC_KEY = "easytier-alpine.pub"


def _prepare(tag: str, candidates: Path, key: Path, dist: Path) -> str:
    _, version = router.parse_tag(tag)
    apk_version = alpine._apk_version(version)
    router._check_output_dir(dist)
    provenance: dict[str, str] = {}
    packages: list[Path] = []
    for arch in alpine._ELF_MACHINES:
        candidate = candidates / f"easytier-alpine-{arch}"
        values = alpine._verify_candidate(candidate, tag, arch)
        for field in provenance.keys() & values.keys():
            if provenance[field] != values[field]:
                raise router.VerificationError(f"Alpine candidates disagree on provenance {field}")
        provenance.update(values)
        packages.append(candidate / alpine._package_name(apk_version, arch))

    with tempfile.TemporaryDirectory(prefix="easytier-alpine-release-") as temp:
        work = Path(temp)
        trust = work / "keys"
        trust.mkdir()
        public_key = trust / _PUBLIC_KEY
        subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public_key], check=True)
        der = subprocess.check_output(["openssl", "pkey", "-pubin", "-in", public_key, "-outform", "DER"])
        fingerprint = router._sha256(der)

        stage = work / "stage"
        stage.mkdir()
        signed = []
        for package in packages:
            copy = stage / package.name
            shutil.copyfile(package, copy)
            alpine._apk("adbsign", "--allow-untrusted", "--reset-signatures", "--sign-key", str(key), str(copy))
            signed.append(str(copy))
        alpine._apk("--network=no", "--keys-dir", str(trust), "verify", *signed)
        shutil.copyfile(public_key, stage / _PUBLIC_KEY)
        (stage / "provenance.txt").write_text("".join(f"{field}={value}\n" for field, value in sorted(provenance.items())))
        checksums = "".join(f"{router._sha256_file(path)}  {path.name}\n" for path in sorted(stage.iterdir()))
        (stage / "SHA256SUMS").write_text(checksums)
        router._publish_stage(stage, dist)

    url = f"https://github.com/top4ek/easytier-packager/releases/download/alpine-v{apk_version}"
    links = "\n".join(f"{url}/{package.name}" for package in packages)
    return (f"Release tag: alpine-v{apk_version}\nPackage: easytier {apk_version} (Alpine 3.24/OpenRC)\n"
            f"{links}\n\n{checksums}\nSHA-256 of DER public key: {fingerprint}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="packager tag (for example v2.7.2-2)")
    parser.add_argument("--candidates", type=Path, required=True, help="directory of both artifacts from one trusted CI run")
    parser.add_argument("--sign-key", type=Path, required=True, help="operator's private key, kept off GitHub")
    parser.add_argument("--dist", type=Path, required=True, help="fresh output directory for the signed assets")
    args = parser.parse_args()
    try:
        print(_prepare(args.tag, args.candidates, args.sign_key, args.dist))
    except (router.BuildError, router.VerificationError, OSError, subprocess.CalledProcessError) as exc:
        print(f"Alpine release preparation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
