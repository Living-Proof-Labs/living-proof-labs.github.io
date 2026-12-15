# SPDX-License-Identifier: Apache-2.0
"""The built homepage directory matches the pinned .github content.

Run after task build, as task verify does. The page is read from the built
artifact, so a pin that loses or reverts the pinned payload fails here instead
of after deployment. Specific repository lists and directory entries are owned
and tested in Living-Proof-Labs/.github.
"""
import json
import os
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / 'artifacts/site'


def directory_rows(page, markup):
    """Parse the artifact without executing its scripts or following its links."""
    return page.evaluate("""markup => {
        const doc = new DOMParser().parseFromString(markup, 'text/html');
        const heading = doc.querySelector('h2#project-directory');
        const tables = [];
        for (let el = heading?.nextElementSibling; el && !el.matches('h1,h2');
             el = el.nextElementSibling) {
            if (el.matches('table') && Array.from(el.tHead?.rows[0]?.cells ?? [],
                cell => cell.textContent.trim()).join('|') === 'Project|Description|Repository|Manual')
                tables.push(el);
        }
        if (tables.length === 1) {
            return Array.from(tables[0].tBodies).flatMap(body => Array.from(body.rows, row =>
                Array.from(row.cells, cell => ({
                    text: cell.textContent.trim(),
                    links: Array.from(cell.querySelectorAll('a'), a => a.getAttribute('href'))
                }))
            ));
        }
        const items = [];
        for (let el = heading?.nextElementSibling; el && !el.matches('h1,h2'); el = el.nextElementSibling) {
            if (el.matches('ul')) {
                for (const li of el.querySelectorAll('li')) {
                    const links = Array.from(li.querySelectorAll('a'), a => a.getAttribute('href'));
                    const gh = links.filter(h => /^https:\/\/github\.com\/Living-Proof-Labs\/[^/]+$/.test(h));
                    const docs = links.filter(h => !gh.includes(h));
                    items.push([
                        { text: li.textContent.trim(), links: [] },
                        { text: '', links: [] },
                        { text: '', links: gh },
                        { text: li.textContent.trim(), links: docs },
                    ]);
                }
            }
        }
        if (items.length === 0) throw Error('Expected project directory table or list');
        return items;
    }""", markup)


class PublishedManuals(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        browser = playwright.chromium.launch(
            executable_path=os.environ.get('CHROMIUM_PATH', '/usr/bin/chromium'),
            args=['--no-sandbox'])
        cls.addClassCleanup(browser.close)
        cls.page = browser.new_page()

    def assert_directory(self, markup, directory):
        rows = directory_rows(self.page, markup)
        self.assertEqual(len(rows), len(directory['projects']))
        by_url = {cells[2]['links'][0]: cells for cells in rows if len(cells) >= 3 and cells[2]['links']}
        for project in directory['projects']:
            repo = project['repository']
            url = 'https://github.com/Living-Proof-Labs/' + repo
            self.assertIn(url, by_url, repo)
            cells = by_url[url]
            self.assertEqual(len(cells), 4, repo)
            self.assertEqual(cells[2]['links'], [url])
            urls = [m['url'] for m in directory['manuals'] if m['repository'] == repo]
            if urls:
                self.assertEqual(cells[3]['links'], urls, repo)
            else:
                dest = project.get('documentation', {'label': 'Not yet published'})
                self.assertEqual(cells[3], {'text': dest['label'],
                                            'links': [dest['url']] if dest.get('url') else []}, repo)

    def test_homepage_renders_published_manual_rows(self):
        content = Path(os.environ.get('CONTENT_DIR') or ROOT / '.content')
        self.assert_directory((SITE / 'index.html').read_text(),
                              json.loads((content / 'docs/directory.json').read_text()))

    def test_missing_or_changed_directory_entries_are_detected(self):
        directory = {'projects': [{'repository': 'example'}], 'manuals': [
            {'repository': 'example', 'url': '/manual'}, {'repository': 'example', 'url': '/report'}]}
        header = '<thead><tr><th>Project</th><th>Description</th><th>Repository</th><th>Manual</th></tr></thead>'
        report = '<a href="/report">Report</a>'
        row = ('<tr><td>Example</td><td>Example project</td>'
               '<td><a href="https://github.com/Living-Proof-Labs/example">example</a></td>'
               '<td><a href="/manual">Manual</a> ' + report + '</td></tr>')

        def table(body):
            return '<table>' + header + '<tbody>' + body + '</tbody></table>'

        prefix = table(row) + '<h2 id="project-directory">Directory</h2>'
        suffix = '<h2>Elsewhere</h2>' + table(row)
        self.assert_directory(prefix + table(row) + suffix, directory)
        for reason, body in [('missing row', ''), ('missing link', row.replace(report, 'Report')),
                             ('changed target', row.replace('href="/report"', 'href="/wrong"'))]:
            with self.subTest(reason=reason), self.assertRaises(AssertionError):
                self.assert_directory(prefix + table(body) + suffix, directory)

    def test_the_pinned_content_is_the_reviewed_documentation_payload(self):
        identity = json.loads((SITE / 'build.json').read_text())
        lock = json.loads((ROOT / 'content.lock.json').read_text())
        self.assertEqual(identity['content']['commit'], lock['commit'])
        self.assertEqual(identity['content']['manifest_sha256'], lock['manifest_sha256'])


if __name__ == '__main__':
    unittest.main()
