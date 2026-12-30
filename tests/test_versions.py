import unittest

from versions import next_tag


class ReleaseSelection(unittest.TestCase):
    def test_schedule_only_advances_stable_upstream(self):
        releases = [dict(tag_name='v2.7.2-2', draft=False, prerelease=False),
                    dict(tag_name='v2.8.0-1', draft=True, prerelease=False),
                    dict(tag_name='v3.0.0-1', draft=False, prerelease=True)]
        self.assertEqual(next_tag('v2.7.2', []), 'v2.7.2-1')
        self.assertIsNone(next_tag('v2.7.2', releases))
        self.assertIsNone(next_tag('v2.7.1', releases, rebuild=True))
        self.assertEqual(next_tag('v2.7.10', releases), 'v2.7.10-1')
        self.assertEqual(next_tag('v2.7.2', releases, rebuild=True), 'v2.7.2-3')
        releases.append(dict(tag_name='v2.7.2-3', name='v2.7.2-3', draft=True, prerelease=False))
        self.assertEqual(next_tag('v2.7.2', releases), 'v2.7.2-3')

    def test_prerelease_draft_does_not_resume_a_stable_revision(self):
        published = dict(tag_name='v2.7.2-1', draft=False, prerelease=False)
        draft = dict(tag_name='v2.7.2-2', name='v2.7.2-2', draft=True, prerelease=True)
        self.assertIsNone(next_tag('v2.7.2', [published, draft]))
        self.assertEqual(next_tag('v2.7.2', [published, draft], rebuild=True), 'v2.7.2-2')
