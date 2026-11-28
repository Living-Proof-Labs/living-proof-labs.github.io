# SPDX-License-Identifier: Apache-2.0
"""The built homepage lists the verification-reports-action manual as published.

Run after task build, as task verify does. This replaces the hand check "open
https://docs.livingprooflabs.com/index.html#published-manuals and look for the manual"
for the pinned content: the page is read from the built artifact, so a pin that
loses the entry fails here instead of after deployment. The deployed site itself
is checked by .github's live manual check.
"""
import html
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / 'artifacts/site'
MANUAL = 'https://docs.livingprooflabs.com/verification-reports-action/'
REPOSITORY = 'https://github.com/Living-Proof-Labs/verification-reports-action'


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

    def test_the_action_row_links_its_repository_and_published_manual(self):
        matching = [(cells, hrefs) for cells, hrefs in self.rows
                    if cells[0] == 'Verification reports action']
        self.assertEqual(len(matching), 1, 'the action must be listed exactly once')
        cells, hrefs = matching[0]
        self.assertEqual(hrefs, [REPOSITORY, MANUAL])
        self.assertEqual(cells[-1], 'Manual')

    def test_the_action_is_not_listed_as_unpublished(self):
        for cells, _ in self.rows:
            if 'verification-reports-action' in ' '.join(cells) or cells[0] == 'Verification reports action':
                self.assertNotIn('Not yet published', cells)

    def test_the_pinned_content_is_the_reviewed_documentation_payload(self):
        identity = json.loads((SITE / 'build.json').read_text())
        lock = json.loads((ROOT / 'content.lock.json').read_text())
        self.assertEqual(identity['content']['commit'], lock['commit'])
        self.assertEqual(identity['content']['manifest_sha256'], lock['manifest_sha256'])


if __name__ == '__main__':
    unittest.main()
