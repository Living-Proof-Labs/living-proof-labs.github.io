# SPDX-License-Identifier: Apache-2.0
"""The built homepage directory matches the pinned .github content.

Run after task build, as task verify does. The page is read from the built
artifact, so a pin that loses or reverts a directory entry fails here instead of
after deployment. The deployed site itself is checked by .github's live manual check.

From .github v1.9.1 (Living-Proof-Labs/.github#239) the archived
verification-reports-action is no longer listed, and each new repository without
a published manual links its manual tracking issue instead of "Not yet published".
"""
import html
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / 'artifacts/site'
ARCHIVED = 'verification-reports-action'
PLANNED = {
    'livingproof-verifier': 24,
    'livingproof-reporter': 18,
    'livingproof-results': 33,
    'livingproof-results-github-actions': 18,
    'release-action': 16,
    'pypi-action': 3,
    'livingproof-robot': 10,
    'livingproof-sim': 7,
    'livingproof-health': 5,
}


def rows(page):
    """The homepage table rows as (cell text, hrefs) pairs."""
    found = []
    for row in re.findall(r'<tr>(.*?)</tr>', page, flags=re.S):
        cells = re.findall(r'<td>(.*?)</td>', row, flags=re.S)
        if cells:
            found.append(([' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', c)).split())
                           for c in cells], re.findall(r'href="([^"]+)"', row)))
    return found


class PublishedManuals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        index = SITE / 'index.html'
        if not index.is_file():
            raise AssertionError('Missing index.html; run task build and check the content manifest')
        cls.rows = rows(index.read_text())

    def test_the_archived_action_is_not_listed(self):
        for cells, hrefs in self.rows:
            self.assertNotIn(ARCHIVED, ' '.join(cells + hrefs))

    def test_new_repositories_link_their_manual_tracking_issue(self):
        for repository, number in PLANNED.items():
            with self.subTest(repository=repository):
                source = f'https://github.com/Living-Proof-Labs/{repository}'
                matching = [(cells, hrefs) for cells, hrefs in self.rows if source in hrefs]
                self.assertEqual(len(matching), 1, 'the repository must be listed exactly once')
                cells, hrefs = matching[0]
                self.assertEqual(hrefs, [source, f'{source}/issues/{number}'])
                self.assertEqual(cells[-1], f'Planned (#{number})')
                self.assertNotIn('Not yet published', cells)

    def test_homepage_lists_published_manual_and_verification_report(self):
        manual_url = 'https://docs.livingprooflabs.com/livingproof/'
        report_url = 'https://docs.livingprooflabs.com/livingproof/verification-report/'
        source = 'https://github.com/Living-Proof-Labs/livingproof'
        matching = [(cells, hrefs) for cells, hrefs in self.rows if source in hrefs]
        self.assertEqual(len(matching), 1, 'livingproof must be listed exactly once')
        cells, hrefs = matching[0]
        self.assertIn(manual_url, hrefs)
        self.assertIn('Manual', cells[-1])
        self.assertNotIn('Not yet published', cells[-1])
        self.assertIn(report_url, hrefs)
        self.assertIn('Integrated verification report (mock run)', cells[-1])

    def test_verify_and_report_actions_link_their_published_manuals(self):
        manuals = {
            'verify-action': 'https://docs.livingprooflabs.com/verify-action/',
            'report-action': 'https://docs.livingprooflabs.com/report-action/',
        }
        for repository, manual in manuals.items():
            with self.subTest(repository=repository):
                source = f'https://github.com/Living-Proof-Labs/{repository}'
                matching = [(cells, hrefs) for cells, hrefs in self.rows if source in hrefs]
                self.assertEqual(len(matching), 1, 'the repository must be listed exactly once')
                cells, hrefs = matching[0]
                self.assertEqual(hrefs, [source, manual])
                self.assertEqual(cells[-1], 'Manual')
                self.assertNotIn('Planned', cells[-1])

    def test_the_pinned_content_is_the_reviewed_documentation_payload(self):
        identity = json.loads((SITE / 'build.json').read_text())
        lock = json.loads((ROOT / 'content.lock.json').read_text())
        self.assertEqual(identity['content']['commit'], lock['commit'])
        self.assertEqual(identity['content']['manifest_sha256'], lock['manifest_sha256'])

    def test_homepage_drops_the_stale_live_report_sentence(self):
        # .github#248 replaced the longer sentence with the shorter one.
        stale = 'Current results are on the live report linked under the video.'
        current = ('One recorded comparison shows that loop on a single date: '
                   'the same hallway, two controllers, measured together. '
                   'The caption dates the recording.')
        page = (SITE / 'index.html').read_text()
        text = ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', page)).split())
        self.assertIn(current, text)
        self.assertNotIn(stale, text)


if __name__ == '__main__':
    unittest.main()
