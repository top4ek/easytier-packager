"""Select a package tag using GitHub Releases as the only state."""

import argparse
import json
import re
import subprocess


VERSION = r'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'


def next_tag(upstream, releases, rebuild=False):
    match = re.fullmatch(VERSION, upstream)
    if not match:
        raise ValueError(f'Unexpected stable release: {upstream}')
    target = tuple(map(int, match.groups()))
    revision = 0
    for release in releases:
        if release['draft'] or release['prerelease']:
            continue
        package = re.fullmatch(VERSION + r'-([1-9][0-9]*)', release['tag_name'])
        if not package:
            continue
        *version, number = map(int, package.groups())
        if tuple(version) > target:
            return None
        if tuple(version) == target:
            revision = max(revision, number)
    candidate = f'{upstream}-{revision + 1}'
    if not revision or rebuild or any(
        r['draft'] and not r['prerelease'] and r['tag_name'] == candidate and r.get('name') == candidate
        for r in releases
    ):
        return candidate
    return None


def releases(*, timeout=None):
    pages = json.loads(subprocess.check_output([
        'gh', 'api', 'repos/{owner}/{repo}/releases?per_page=100', '--paginate', '--slurp'
    ], timeout=timeout))
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError('Malformed GitHub release pages')
    result = []
    for page in pages:
        for release in page:
            if (not isinstance(release, dict) or type(release.get('id')) is not int or
                    release['id'] <= 0 or not isinstance(release.get('tag_name'), str) or
                    type(release.get('draft')) is not bool or
                    type(release.get('prerelease')) is not bool or
                    'name' not in release or (release['name'] is not None and
                                             not isinstance(release['name'], str))):
                raise ValueError('Malformed GitHub release entry')
            result.append(release)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rebuild', action='store_true')
    args = parser.parse_args()
    tag = subprocess.check_output([
        'gh', 'release', 'view', '--repo', 'EasyTier/EasyTier', '--json', 'tagName', '--jq', '.tagName'
    ], text=True).strip()
    print(next_tag(tag, releases(), args.rebuild) or '')
