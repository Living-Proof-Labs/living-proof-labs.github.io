# SPDX-License-Identifier: Apache-2.0
"""The built homepage directory matches the pinned .github content.

Run after task build, as task verify does. The page is read from the built
artifact, so a pin that loses or reverts the pinned payload fails here instead
of after deployment. Specific repository lists and directory entries are owned
and tested in Living-Proof-Labs/.github.
"""
import html
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / 'artifacts/site'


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

    def test_homepage_renders_published_manual_rows(self):
        self.assertGreater(len(self.rows), 0, 'homepage must render directory rows')
        manual_rows = [
            (cells, hrefs)
            for cells, hrefs in self.rows
            if 'Manual' in cells[-1]
            and any(href.startswith('https://docs.livingprooflabs.com/') for href in hrefs)
        ]
        self.assertGreater(len(manual_rows), 0, 'homepage must render at least one published Manual row')
        for cells, _ in self.rows:
            self.assertNotIn('Not yet published', cells)

    def test_the_pinned_content_is_the_reviewed_documentation_payload(self):
        identity = json.loads((SITE / 'build.json').read_text())
        lock = json.loads((ROOT / 'content.lock.json').read_text())
        self.assertEqual(identity['content']['commit'], lock['commit'])
        self.assertEqual(identity['content']['manifest_sha256'], lock['manifest_sha256'])


if __name__ == '__main__':
    unittest.main()
