# SPDX-License-Identifier: Apache-2.0
import unittest
from unittest.mock import patch

from tools import release_theme as theme


class ReleaseTheme(unittest.TestCase):
    def test_only_bootstrap_or_versioned_theme_changes_publish(self):
        marker = theme.MARKER
        self.assertIsNone(theme.candidate({'content.lock.json'}, '1.0.0', '1.0.0'))
        self.assertEqual(theme.candidate({marker}, None, '1.0.0'), 'docs-theme-v1.0.0')
        self.assertEqual(theme.candidate({marker, 'action.yml'}, '1.0.0', '1.1.0'), 'docs-theme-v1.1.0')
        for paths, new in [({marker}, '1.1.0'), ({'action.yml'}, '1.0.0'),
                           ({marker, 'brand/docs/brand.css'}, '0.9.0')]:
            with self.subTest(paths=paths, new=new), self.assertRaises(ValueError):
                theme.candidate(paths, '1.0.0', new)

    def test_create_then_repeat_and_refuse_wrong_target(self):
        tag, site, sha = 'docs-theme-v1.0.0', 'v2.1.0', 'a' * 40
        refs = {site: sha, 'main': sha}
        releases = {site}
        writes = []

        def github(path, payload=None):
            if payload:
                writes.append(payload)
                if path == 'git/refs':
                    self.assertNotIn(tag, refs)
                    refs[tag] = payload['sha']
                else:
                    self.assertEqual(path, 'releases')
                    self.assertEqual(payload['make_latest'], 'false')
                    releases.add(payload['tag_name'])
                return {}
            if path == 'releases/latest':
                return {'tag_name': site}
            if path.startswith('git/matching-refs/'):
                return [{'ref': 'refs/tags/' + tag, 'object': {'type': 'commit', 'sha': refs[tag]}}] if tag in refs else []
            name = path.split('/')[-1]
            if path.startswith('commits/'):
                return {'sha': refs[name]}
            self.assertIn(name, releases)
            return dict(tag_name=name, immutable=True, draft=False, prerelease=False)

        with patch.object(theme, 'api', github):
            theme.publish(tag, sha, site)
            theme.publish(tag, sha, site)
            refs[tag] = 'b' * 40
            with self.assertRaises(ValueError):
                theme.publish(tag, sha, site)
        self.assertEqual(len(writes), 2)
