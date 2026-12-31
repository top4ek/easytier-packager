import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from publish import draft_for, check_upload, publish


class Publication(unittest.TestCase):
    def test_only_our_unpublished_draft_can_be_resumed(self):
        tag = 'v2.7.2-1'
        self.assertIsNone(draft_for(tag, []))
        release = dict(tag_name=tag, draft=True, name=tag, id=17, prerelease=False)
        self.assertEqual(draft_for(tag, [release]), 17)
        with self.assertRaises(ValueError):
            draft_for(tag, [dict(release, draft=False)])
        newer = dict(tag_name='v2.7.3-1', draft=False, prerelease=False)
        with self.assertRaises(ValueError):
            draft_for(tag, [release, newer])

    def test_partial_corrupt_or_unexpected_upload_cannot_go_live(self):
        files = {'router.ipk': 'sha256:abc'}
        asset = dict(name='router.ipk', digest='sha256:abc', state='uploaded')
        check_upload(files, [asset])
        for assets in ([], [dict(asset, digest='sha256:bad')],
                       [dict(asset, state='starter')], [asset, dict(asset, name='old')]):
            with self.subTest(assets=assets), self.assertRaises(ValueError):
                check_upload(files, assets)


class PublishWorkflow(unittest.TestCase):
    tag = 'v2.7.2-2'
    sha = 'a' * 40
    draft = dict(tag_name=tag, draft=True, name=tag, id=17, prerelease=False)
    previous = dict(tag_name='v2.7.2-1', draft=False, name='v2.7.2-1', id=16,
                    prerelease=False)
    endpoint = 'repos/{owner}/{repo}/releases'

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root)
        Path('dist').mkdir()
        self.files = {'provenance.txt': b'build provenance\n', 'router.ipk': b'package'}
        for name, contents in self.files.items():
            (Path('dist') / name).write_bytes(contents)
        self.assets = [dict(name=name, digest='sha256:' + hashlib.sha256(contents).hexdigest(),
                            state='uploaded') for name, contents in self.files.items()]
        self.enterContext(patch.dict(os.environ, GITHUB_SHA=self.sha))
        paths = {name: (Path('dist') / name, hashlib.sha256(contents).hexdigest())
                 for name, contents in self.files.items()}
        self.verify = self.enterContext(patch('publish._release_assets', return_value=paths))
        self.time = self.enterContext(patch('publish.time', create=True))
        self.now = 0
        self.time.monotonic.side_effect = lambda: self.now
        self.time.sleep.side_effect = self.advance_clock
        self.cli = self.enterContext(patch('subprocess.run', side_effect=self.run_gh))
        self.operations = []
        self.reads = []
        self.lists = []
        self.details = []

    def advance_clock(self, seconds):
        self.now += seconds

    def run_gh(self, args, **kwargs):
        self.verify.assert_called_with(self.tag, Path('candidates'), ('x86_64',), Path('dist'))
        if args[1:3] == ['api', self.endpoint + '?per_page=100']:
            self.operations.append('list')
            self.reads.append((self.now, kwargs.get('timeout')))
            result = self.lists.pop(0)
            if isinstance(result, Exception):
                raise result
            if callable(result):
                return result(args, kwargs)
            if isinstance(result, bytes):
                return subprocess.CompletedProcess(args, 0, stdout=result)
            payload = [result]
        elif args[1:5] == ['api', '-X', 'POST', self.endpoint]:
            for field in ('tag_name=' + self.tag, 'name=' + self.tag,
                          'target_commitish=' + self.sha, 'draft=true', 'body=@dist/provenance.txt'):
                self.assertIn(field, args)
            self.operations.append('create')
            payload = self.draft
        elif args[1:3] == ['api', self.endpoint + '/17']:
            self.operations.append('get')
            payload = self.details.pop(0)
        elif args[1:3] == ['release', 'upload']:
            self.operations.append(('upload', *args[3:]))
            payload = None
        elif args[1:5] == ['api', '--silent', '-X', 'PATCH']:
            self.assertEqual(args[5], self.endpoint + '/17')
            self.assertIn('draft=false', args)
            self.operations.append('publish')
            payload = None
        else:
            self.fail(f'Unexpected command: {args}')
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload).encode())

    def visible(self):
        return [self.previous, self.draft]

    def detail(self, assets, **changes):
        return {**self.draft, 'assets': assets, **changes}

    def publish(self):
        publish(self.tag, Path('candidates'), ('x86_64',))

    def test_waits_for_draft_without_retrying_create(self):
        self.lists = [[self.previous]] * 4 + [self.visible()] * 2
        self.details = [self.detail([]), self.detail(self.assets)]

        self.publish()

        self.assertEqual(self.reads[:5], [(0, None), (0, 60), (1, 59), (3, 57), (7, 53)])
        self.assertEqual(self.operations, [
            'list', 'create', 'list', 'list', 'list', 'list', 'get',
            ('upload', self.tag, Path('dist/provenance.txt'), Path('dist/router.ipk')),
            'list', 'get', 'publish',
        ])

    def test_immediate_visibility_does_not_sleep(self):
        self.lists = [[self.previous], self.visible(), self.visible()]
        self.details = [self.detail([]), self.detail(self.assets)]

        self.publish()

        self.time.sleep.assert_not_called()
        self.assertEqual(self.operations.count('create'), 1)
        self.assertEqual(self.operations.count('publish'), 1)

    def test_resumes_partial_draft_without_waiting(self):
        self.lists = [self.visible()] * 2
        self.details = [self.detail(self.assets[:1]), self.detail(self.assets)]

        self.publish()

        self.time.sleep.assert_not_called()
        self.assertEqual(self.operations, [
            'list', 'get', ('upload', self.tag, Path('dist/router.ipk')),
            'list', 'get', 'publish',
        ])

    def test_prerelease_draft_blocks_upload_and_publication(self):
        self.lists = [[self.previous, dict(self.draft, prerelease=True)], self.visible()]
        self.details = [self.detail(self.assets[:1]), self.detail(self.assets)]

        with self.assertRaisesRegex(ValueError, 'prerelease'):
            self.publish()

        self.assertEqual(self.operations, ['list'])

    def test_prerelease_detail_blocks_upload(self):
        self.lists = [self.visible()] * 2
        self.details = [self.detail([], prerelease=True), self.detail(self.assets)]

        with self.assertRaisesRegex(ValueError, 'prerelease'):
            self.publish()

        self.assertEqual(self.operations, ['list', 'get'])

    def test_permanent_absence_stops_at_deadline_then_next_run_resumes(self):
        self.lists = [[self.previous]] * 11
        with self.assertRaisesRegex(RuntimeError, r'v2\.7\.2-2 .*60\.0s.*rerun'):
            self.publish()

        self.assertEqual(self.now, 60)
        self.assertEqual([at for at, _ in self.reads[1:]], [0, 1, 3, 7, 15, 23, 31, 39, 47, 55])
        self.assertTrue(all(at + timeout == 60 for at, timeout in self.reads[1:]))
        self.assertEqual(self.operations, ['list', 'create'] + ['list'] * 10)

        self.lists = [self.visible()] * 2
        self.details = [self.detail(self.assets), self.detail(self.assets)]
        self.publish()
        self.assertEqual(self.operations[-5:], ['list', 'get', 'list', 'get', 'publish'])

    def test_blocking_read_gets_only_remaining_budget(self):
        def block(args, kwargs):
            self.assertEqual(kwargs['timeout'], 59)
            self.advance_clock(kwargs['timeout'])
            raise subprocess.TimeoutExpired(args, kwargs['timeout'])

        self.lists = [[self.previous], [self.previous], block]
        with self.assertRaisesRegex(RuntimeError, r'60\.0s.*rerun'):
            self.publish()
        self.assertEqual(self.operations, ['list', 'create', 'list', 'list'])

    def test_ineligible_or_failed_read_is_not_visibility_lag(self):
        scenarios = [
            (subprocess.CalledProcessError(1, ['gh', 'api'], stderr=b'HTTP 401'),
             subprocess.CalledProcessError, 'non-zero exit'),
            ([dict(self.draft, draft=False)], ValueError, 'overwrite'),
            ([dict(self.draft, name='other')], ValueError, 'overwrite'),
            ([dict(self.draft, prerelease=True)], ValueError, 'prerelease'),
            ([dict(self.previous, tag_name='v2.7.3-1')], ValueError, 'Stale'),
            ([dict(self.draft, id=18)], ValueError, 'changed'),
            ([self.draft, dict(self.draft, id=18)], ValueError, 'Conflicting'),
            ([dict(self.draft, id=None)], ValueError, 'Malformed'),
            (b'not JSON', json.JSONDecodeError, 'Expecting value'),
        ]
        for result, error, message in scenarios:
            with self.subTest(message=message):
                self.operations.clear()
                self.lists = [[self.previous], [self.previous, *result]
                              if isinstance(result, list) else result]
                with self.assertRaisesRegex(error, message):
                    self.publish()
                self.assertEqual(self.operations, ['list', 'create', 'list'])
        self.time.sleep.assert_not_called()

    def test_changed_draft_after_upload_is_not_published(self):
        self.lists = [self.visible(), [self.previous, dict(self.draft, id=18)]]
        self.details = [self.detail([])]
        with self.assertRaisesRegex(ValueError, 'Draft changed during upload'):
            self.publish()
        self.assertEqual(self.operations[-1], 'list')
        self.assertNotIn('publish', self.operations)

    def test_detail_identity_is_rechecked_before_patch(self):
        self.lists = [self.visible()] * 2
        self.details = [self.detail(self.assets), self.detail(self.assets, id=18)]
        with self.assertRaisesRegex(ValueError, 'Draft changed'):
            self.publish()
        self.assertEqual(self.operations, ['list', 'get', 'list', 'get'])

    def test_prerelease_detail_after_upload_blocks_publication(self):
        self.lists = [self.visible()] * 2
        self.details = [self.detail(self.assets[:1]), self.detail(self.assets, prerelease=True)]

        with self.assertRaisesRegex(ValueError, 'prerelease'):
            self.publish()

        self.assertEqual(self.operations, [
            'list', 'get', ('upload', self.tag, Path('dist/router.ipk')), 'list', 'get',
        ])

    def test_bad_existing_asset_stops_before_upload(self):
        self.lists = [self.visible()]
        self.details = [self.detail([dict(self.assets[0], digest='sha256:wrong')])]
        with self.assertRaisesRegex(ValueError, 'assets do not match'):
            self.publish()
        self.assertEqual(self.operations, ['list', 'get'])

    def test_refuses_to_publish_unverified_asset_sets(self):
        first, second = self.assets
        for assets in ([first], [first, second, dict(second, name='extra')],
                       [first, dict(second, state='starter')], [first, first, second],
                       [first, dict(second, digest='sha256:wrong')]):
            with self.subTest(assets=assets):
                self.operations.clear()
                self.lists = [self.visible()] * 2
                self.details = [self.detail([first]), self.detail(assets)]
                with self.assertRaisesRegex(ValueError, 'assets do not match'):
                    self.publish()
                self.assertEqual(self.operations, [
                    'list', 'get', ('upload', self.tag, Path('dist/router.ipk')), 'list', 'get',
                ])

    def test_invalid_build_never_reaches_github(self):
        self.verify.side_effect = ValueError('Invalid build')
        with self.assertRaisesRegex(ValueError, 'Invalid build'):
            self.publish()
        self.cli.assert_not_called()
