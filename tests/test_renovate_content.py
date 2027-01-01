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
        self.assertEqual(len(self.manager['matchStrings']), 3)
        # Python and RE2 share these patterns' syntax except named capture groups.
        self.patterns = [
            re.compile(pattern.replace('(?<', '(?P<'))
            for pattern in self.manager['matchStrings']
        ]
        rules = [r for r in config.get('packageRules', [])
                 if 'Living-Proof-Labs/.github' in r.get('matchPackageNames', [])]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].get('matchManagers'), ['custom.regex'])
        self.assertEqual(rules[0].get('groupName'), 'documentation content')
        self.assertEqual(rules[0].get('groupSlug'), 'documentation-content')
        self.assertIs(rules[0].get('automerge'), False)
        self.assertIs(rules[0].get('platformAutomerge'), False)
        allowed = rules[0].get('allowedVersions', '')
        self.assertTrue(allowed.startswith('/') and allowed.endswith('/'), allowed)
        self.allowed_versions = re.compile(allowed[1:-1])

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
        for text in (json.dumps(TYPED_TAGGED, indent=2),
                     json.dumps(TYPED_TAGGED, indent=2, sort_keys=True)):
            with self.subTest(text=text[:30]):
                self.assertEqual(self.extract(text).groupdict(), {
                    'depName': TYPED_TAGGED['repository'],
                    'currentValue': TYPED_TAGGED['release_tag'],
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
        samples = [
            (TYPED_TAGGED, 'release_tag', False),
            (TYPED_TAGGED, 'release_tag', True),
            (TAGGED, 'tag', False),
        ]
        for sample, tag_field, sort_keys in samples:
            with self.subTest(tag_field=tag_field, sort_keys=sort_keys):
                text = json.dumps(sample, indent=2, sort_keys=sort_keys)
                match = self.extract(text)
                # Renovate replaces the named currentValue/currentDigest captures.
                updates = [('currentValue', 'v1.12.0'), ('currentDigest', 'a' * 40)]
                for group, value in sorted(updates, key=lambda x: match.start(x[0]), reverse=True):
                    start, end = match.span(group)
                    text = text[:start] + value + text[end:]
                lock = json.loads(text)
                self.assertEqual(lock, {**sample, tag_field: 'v1.12.0', 'commit': 'a' * 40})
                for formatted in (text, json.dumps(lock, sort_keys=sort_keys)):
                    captures = self.extract(formatted).groupdict()
                    self.assertEqual(captures['currentValue'], 'v1.12.0')
                    self.assertEqual(captures['currentDigest'], 'a' * 40)

    def test_rejects_branch_short_digest_and_other_repository(self):
        cases = [
            (TYPED_TAGGED, 'release_tag', 'main'),
            (TYPED_TAGGED, 'release_tag', 'v01.2.3'),
            (TYPED_TAGGED, 'commit', '53f55dd'),
            (TYPED_TAGGED, 'manifest_sha256', 'deadbeef'),
            (TYPED_TAGGED, 'mode', 'documentation-v2'),
            (TYPED_TAGGED, 'repository', 'Living-Proof-Labs/other'),
            (TAGGED, 'tag', 'main'),
            (TAGGED, 'tag', 'v01.2.3'),
            (TAGGED, 'commit', '53f55dd'),
            (TAGGED, 'repository', 'Living-Proof-Labs/other'),
        ]
        for sample, field, value in cases:
            with self.subTest(sample=sample.get('mode', 'legacy'), field=field, value=value):
                self.assertIsNone(self.search(json.dumps({**sample, field: value})))
                self.assertIsNone(self.search(json.dumps({**sample, field: value}, sort_keys=True)))

    def test_allowed_versions_accepts_only_stable_semver_tags(self):
        for valid in ('v0.0.0', 'v1.16.27', 'v1.16.28', 'v2.0.1'):
            with self.subTest(valid=valid):
                self.assertIsNotNone(self.allowed_versions.fullmatch(valid))
        for invalid in ('main', '1.16.28', 'v01.2.3', 'v1.16.28-rc.1', 'v1.16', 'latest'):
            with self.subTest(invalid=invalid):
                self.assertIsNone(self.allowed_versions.fullmatch(invalid))


if __name__ == '__main__':
    unittest.main()
