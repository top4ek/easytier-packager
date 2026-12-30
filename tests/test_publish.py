import unittest

from publish import draft_for, check_upload


class Publication(unittest.TestCase):
    def test_only_our_unpublished_draft_can_be_resumed(self):
        tag = 'v2.7.2-1'
        self.assertIsNone(draft_for(tag, []))
        release = dict(tag_name=tag, draft=True, name=tag, id=17)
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
