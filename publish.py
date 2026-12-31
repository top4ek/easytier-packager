"""Publish a verified package set, resuming an interrupted draft if needed."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import alpine
import build
from versions import next_tag, releases


RELEASES_ENDPOINT = 'repos/{owner}/{repo}/releases'
DRAFT_VISIBILITY_TIMEOUT = 60


def _draft_id(tag, release):
    if release['tag_name'] != tag or release['draft'] is not True or release['name'] != tag:
        raise ValueError(f'Refusing to overwrite release {tag}')
    if release.get('prerelease') is not False:
        raise ValueError(f'Refusing to use draft {tag} for a stable release: prerelease must be false')
    draft = release['id']
    if type(draft) is not int or draft <= 0:
        raise ValueError(f'Invalid draft ID for {tag}')
    return draft


def draft_for(tag, existing):
    draft = None
    for release in existing:
        if release['tag_name'] == tag:
            if draft is not None:
                raise ValueError(f'Conflicting releases for {tag}')
            draft = _draft_id(tag, release)
    if next_tag(tag.rsplit('-', 1)[0], existing, rebuild=True) != tag:
        raise ValueError(f'Stale or out-of-order package revision: {tag}')
    return draft


def _uploaded_assets(expected, assets):
    if not isinstance(assets, list):
        raise ValueError('Malformed draft assets')
    uploaded = set()
    for asset in assets:
        name = asset['name']
        if (name in uploaded or name not in expected or
                asset['state'] != 'uploaded' or asset['digest'] != expected[name]):
            raise ValueError('Draft assets do not match the verified build')
        uploaded.add(name)
    return uploaded


def check_upload(expected, assets):
    if _uploaded_assets(expected, assets) != expected.keys():
        raise ValueError('Draft assets do not match the verified build')


def _wait_for_draft(tag, draft):
    started = time.monotonic()
    deadline = started + DRAFT_VISIBILITY_TIMEOUT
    delay = 1
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            visible = draft_for(tag, releases(timeout=remaining))
        except subprocess.TimeoutExpired:
            break
        if visible is not None and visible != draft:
            raise ValueError(f'Draft changed while waiting for {tag}')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if visible is not None:
            return
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 8)
    elapsed = time.monotonic() - started
    raise RuntimeError(f'Draft {tag} (ID {draft}) was not visible after {elapsed:.1f}s. '
                       'When that draft is visible, rerun the same publication to resume it.')


def _draft_assets(tag, draft, endpoint):
    release = json.loads(subprocess.check_output(['gh', 'api', endpoint]))
    if _draft_id(tag, release) != draft:
        raise ValueError(f'Draft changed for {tag}')
    return release['assets']


def _release_assets(tag: str, candidates: Path, apk_arches: tuple[str, ...], metadata: Path):
    upstream_tag, version = build.parse_tag(tag)
    _, ipks, deb = build.package_names(tag)
    alpine._check_arches(apk_arches)
    apk_version = alpine._apk_version(version)
    apk_names = {alpine._package_name(apk_version, arch) for arch in apk_arches}
    variants = {"ipk": set(ipks.values()), "apk": apk_names, "deb": {deb}}
    assets = {}
    provenance = {}
    shared_binaries = None
    for kind, names in variants.items():
        directory = candidates / f"packages-{kind}"
        if kind == "apk":
            sums = build._verify_artifact_set(directory, names)
            values = build._verify_provenance((directory / 'provenance.txt').read_bytes(),
                                              tag=tag, version=apk_version, upstream_tag=upstream_tag, arches=apk_arches)
        else:
            sums, values, shared_binaries = build._verify_target(
                directory, tag, target=kind, shared_binaries=shared_binaries)
        values['version'] = version
        for field in provenance.keys() & values.keys():
            if provenance[field] != values[field]:
                raise build.VerificationError(f"Package variants disagree on provenance {field}")
        provenance.update(values)
        assets.update({name: (directory / name, sums[name]) for name in names})

    build._check_output_dir(metadata)
    metadata.mkdir(parents=True, exist_ok=True)
    provenance_path = metadata / 'provenance.txt'
    provenance_path.write_text(''.join(f'{key}={value}\n' for key, value in sorted(provenance.items())))
    assets[provenance_path.name] = provenance_path, build._sha256_file(provenance_path)
    checksums = metadata / 'SHA256SUMS'
    checksums.write_text(''.join(f'{digest}  {name}\n' for name, (_, digest) in sorted(assets.items())))
    assets[checksums.name] = checksums, build._sha256_file(checksums)
    return assets


def publish(tag, candidates, apk_arches):
    directory = Path('dist')
    assets = _release_assets(tag, candidates, apk_arches, directory)
    expected = {name: f'sha256:{digest}' for name, (_, digest) in assets.items()}

    draft = draft_for(tag, releases())
    target = os.environ['GITHUB_SHA']
    if draft is None:
        created = json.loads(subprocess.check_output([
            'gh', 'api', '-X', 'POST', RELEASES_ENDPOINT,
            '-f', 'tag_name=' + tag, '-f', 'name=' + tag, '-f', 'target_commitish=' + target,
            '-F', 'draft=true', '-F', f'body=@{directory / "provenance.txt"}',
        ]))
        draft = _draft_id(tag, created)
        _wait_for_draft(tag, draft)
    endpoint = f'{RELEASES_ENDPOINT}/{draft}'
    uploaded = _uploaded_assets(expected, _draft_assets(tag, draft, endpoint))
    missing = [assets[name][0] for name in sorted(expected.keys() - uploaded)]
    if missing:
        subprocess.run(['gh', 'release', 'upload', tag, *missing], check=True)
    if draft_for(tag, releases()) != draft:
        raise ValueError('Draft changed during upload')
    check_upload(expected, _draft_assets(tag, draft, endpoint))
    subprocess.run(['gh', 'api', '--silent', '-X', 'PATCH', endpoint, '-F', 'draft=false',
                    '-f', 'target_commitish=' + target, '-f', 'make_latest=true',
                    '-f', 'body=' + (directory / 'provenance.txt').read_text()], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tag')
    parser.add_argument('--candidates', required=True, type=Path)
    parser.add_argument('--apk-arches', required=True, nargs='+')
    args = parser.parse_args()
    try:
        publish(args.tag, args.candidates, tuple(args.apk_arches))
    except (ValueError, build.BuildError, build.VerificationError, OSError) as exc:
        sys.exit(f'Publication failed: {exc}')
