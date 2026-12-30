"""Publish a verified package set, resuming an interrupted draft if needed."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from versions import releases


def draft_for(tag, existing):
    for release in existing:
        if release['tag_name'] == tag:
            if not release['draft'] or release['name'] != tag:
                raise ValueError(f'Refusing to overwrite release {tag}')
            return release['id']
    return None


def check_upload(expected, assets):
    actual = {asset['name']: asset['digest'] for asset in assets}
    if actual != expected or any(asset['state'] != 'uploaded' for asset in assets):
        raise ValueError('Draft assets do not match the verified build')


def publish(tag):
    from build import verify

    directory = Path('dist')
    verify(directory, tag)
    files = sorted(directory.iterdir())
    expected = {}
    for path in files:
        with path.open('rb') as stream:
            expected[path.name] = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()

    draft = draft_for(tag, releases())
    target = os.environ['GITHUB_SHA']
    if draft is None:
        subprocess.run(['gh', 'release', 'create', tag, '--draft', '--target', target,
                        '--title', tag, '--notes-file', directory / 'provenance.txt'], check=True)
        draft = draft_for(tag, releases())
        if draft is None:
            raise RuntimeError('Created draft is not visible')
    subprocess.run(['gh', 'release', 'upload', tag, '--clobber', *files], check=True)
    endpoint = 'repos/{owner}/{repo}/releases/' + str(draft)
    release = json.loads(subprocess.check_output(['gh', 'api', endpoint]))
    if draft_for(tag, [release]) != draft:
        raise ValueError('Draft changed during upload')
    check_upload(expected, release['assets'])
    subprocess.run(['gh', 'api', '--silent', '-X', 'PATCH', endpoint, '-F', 'draft=false',
                    '-f', 'target_commitish=' + target, '-f', 'make_latest=true',
                    '-f', 'body=' + (directory / 'provenance.txt').read_text()], check=True)


if __name__ == '__main__':
    publish(sys.argv[1])
