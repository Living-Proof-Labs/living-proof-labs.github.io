# SPDX-License-Identifier: Apache-2.0
"""Exercise the committed Renovate pattern against real and future content locks."""
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
TAGGED = {'repository': 'Living-Proof-Labs/.github', 'tag': 'v1.1.0', 'commit': 'b' * 40}
TYPED = {'mode': 'documentation-v1', 'repository': 'Living-Proof-Labs/.github',
         'commit': 'c' * 40, 'manifest_sha256': 'd' * 64}
TYPED_TAGGED = {**TYPED, 'release_tag': 'v1.11.3'}


class RenovateContent(unittest.TestCase):
    def setUp(self):
        config = json.loads((ROOT / 'renovate.json').read_text())
        self.assertIn('custom.regex', config['enabledManagers'])
        managers = [m for m in config['customManagers']
                    if m.get('datasourceTemplate') == 'github-tags']
        self.assertEqual(len(managers), 1)
        self.manager = managers[0]
        self.assertEqual(self.manager['customType'], 'regex')
        self.assertEqual(self.manager['versioningTemplate'], 'semver')
        self.assertEqual(self.manager['managerFilePatterns'],
                         [r'/^content\.lock\.json$/'])
        self.assertEqual(len(self.manager['matchStrings']), 2)
        # Python and RE2 share these patterns' syntax except named capture groups.
        self.patterns = [
            re.compile(pattern.replace('(?<', '(?P<'))
            for pattern in self.manager['matchStrings']
        ]

    def search(self, text):
        for pattern in self.patterns:
            match = pattern.search(text)
            if match is not None:
                return match
        return None

    def extract(self, text):
        matches = [match for pattern in self.patterns for match in pattern.finditer(text)]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def test_extracts_release_tag_and_full_digest(self):
        self.assertEqual(self.extract(json.dumps(TYPED_TAGGED, indent=2)).groupdict(), {
            'depName': TYPED_TAGGED['repository'], 'currentValue': TYPED_TAGGED['release_tag'],
            'currentDigest': TYPED_TAGGED['commit'],
        })
        self.assertEqual(self.extract(json.dumps(TAGGED, indent=2)).groupdict(), {
            'depName': TAGGED['repository'], 'currentValue': TAGGED['tag'],
            'currentDigest': TAGGED['commit'],
        })

    def test_does_not_extract_a_documentation_only_lock(self):
        self.assertIsNone(self.search(json.dumps(TYPED, indent=2)))
        # A different key order must not turn docs-only mode into a tracked release.
        self.assertIsNone(self.search(json.dumps(TYPED, sort_keys=True)))

    def test_committed_lock_is_matched(self):
        text = (ROOT / 'content.lock.json').read_text()
        lock = json.loads(text)
        expected_tag = lock['release_tag'] if lock.get('mode') == 'documentation-v1' else lock['tag']
        self.assertEqual(self.extract(text).groupdict(), {
            'depName': lock['repository'], 'currentValue': expected_tag,
            'currentDigest': lock['commit'],
        })

    def test_next_release_updates_both_fields_and_is_detected_again(self):
        for sample, tag_field in [(TYPED_TAGGED, 'release_tag'), (TAGGED, 'tag')]:
            with self.subTest(tag_field=tag_field):
                text = json.dumps(sample, indent=2)
                match = self.extract(text)
                # Renovate replaces the named currentValue/currentDigest captures.
                updates = [('currentValue', 'v1.12.0'), ('currentDigest', 'a' * 40)]
                for group, value in sorted(updates, key=lambda x: match.start(x[0]), reverse=True):
                    start, end = match.span(group)
                    text = text[:start] + value + text[end:]
                lock = json.loads(text)
                self.assertEqual(lock, {**sample, tag_field: 'v1.12.0', 'commit': 'a' * 40})
                for formatted in (text, json.dumps(lock)):
                    captures = self.extract(formatted).groupdict()
                    self.assertEqual(captures['currentValue'], 'v1.12.0')
                    self.assertEqual(captures['currentDigest'], 'a' * 40)

    def test_rejects_branch_short_digest_and_other_repository(self):
        cases = [
            (TYPED_TAGGED, 'release_tag', 'main'),
            (TYPED_TAGGED, 'commit', '53f55dd'),
            (TYPED_TAGGED, 'manifest_sha256', 'deadbeef'),
            (TYPED_TAGGED, 'mode', 'documentation-v2'),
            (TYPED_TAGGED, 'repository', 'Living-Proof-Labs/other'),
            (TAGGED, 'tag', 'main'),
            (TAGGED, 'commit', '53f55dd'),
            (TAGGED, 'repository', 'Living-Proof-Labs/other'),
        ]
        for sample, field, value in cases:
            with self.subTest(sample=sample.get('mode', 'legacy'), field=field):
                self.assertIsNone(self.search(json.dumps({**sample, field: value})))


if __name__ == '__main__':
    unittest.main()
