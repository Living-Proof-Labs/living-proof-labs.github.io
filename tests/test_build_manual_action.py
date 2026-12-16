# SPDX-License-Identifier: Apache-2.0
"""Verify the shared build-manual composite action, static passthrough, and Node 24 pins."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PASSTHROUGH_PATH = ROOT / '.github/actions/build-manual/static_passthrough.py'
TEMPLATE_BUILD_PATH = ROOT / 'templates/repository-manual/build.py'


def _load_passthrough():
    spec = importlib.util.spec_from_file_location('static_passthrough', PASSTHROUGH_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NODE24_MIN_MAJOR = {
    'actions/checkout': 6,
    'actions/upload-artifact': 6,
    'actions/download-artifact': 7,
    'actions/upload-pages-artifact': 5,
    'actions/deploy-pages': 5,
    'astral-sh/setup-uv': 7,
    'actions/setup-node': 5,
    'go-task/setup-task': 2,
}
USES_RE = re.compile(
    r'^\s*-?\s*uses:\s*(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:/[^\s@]*)?@(?P<ref>[0-9a-f]{40})\s*#\s*v(?P<major>\d+)\.\d+\.\d+\s*$'
)


class BuildManualActionTests(unittest.TestCase):
    def test_shared_build_manual_action_covers_preview_and_release(self):
        action_path = ROOT / '.github/actions/build-manual/action.yml'
        self.assertTrue(action_path.is_file())
        action = yaml.safe_load(action_path.read_text())
        self.assertEqual(action['runs']['using'], 'composite')
        for required_input in (
            'mode',
            'version',
            'release-tag',
            'source-commit',
            'brand-destination',
            'static-dir',
            'static-destination',
        ):
            self.assertIn(required_input, action['inputs'])
        for required_output in ('brand-css', 'artifact-name', 'artifact-id', 'tar-sha256'):
            self.assertIn(required_output, action['outputs'])
        self.assertTrue((action_path.parent / '../../../brand/docs/brand.css').resolve().is_file())
        self.assertTrue(PASSTHROUGH_PATH.is_file())

        steps = action['runs']['steps']
        names = [step.get('name') for step in steps]
        self.assertLess(names.index('Resolve static asset passthrough'), names.index('Build repository manual'))
        self.assertLess(names.index('Build repository manual'), names.index('Copy static assets into built manual'))
        self.assertLess(names.index('Copy static assets into built manual'), names.index('Verify repository manual'))
        self.assertLess(names.index('Verify repository manual'), names.index('Upload pull request manual preview'))

        build_step = next(s for s in steps if s.get('name') == 'Build repository manual')
        self.assertEqual(
            build_step['env'].get('MANUAL_STATIC_DIRS'),
            '${{ steps.static-env.outputs.static_dirs }}',
        )

    def test_no_node20_third_party_action_pins_remain(self):
        files = sorted((ROOT / '.github').rglob('*.yml')) + sorted((ROOT / '.github').rglob('*.yaml'))
        self.assertTrue(files)
        checked = 0
        for path in files:
            for lineno, line in enumerate(path.read_text().splitlines(), 1):
                stripped = line.lstrip()
                if not (stripped.startswith('uses:') or stripped.startswith('- uses:')):
                    continue
                target = stripped.split('uses:', 1)[1].strip()
                if target.startswith(('./', '$/')):
                    continue
                if target.startswith('Living-Proof-Labs/living-proof-labs.github.io/'):
                    self.fail(f'{path.relative_to(ROOT)}:{lineno} must use same-repo $/ instead of self-pinning: {line!r}')
                if target.startswith('Living-Proof-Labs/'):
                    continue
                match = USES_RE.match(line)
                self.assertIsNotNone(
                    match,
                    f'{path.relative_to(ROOT)}:{lineno} must pin a full 40-char SHA with # vX.Y.Z: {line!r}',
                )
                repo = match.group('repo')
                major = int(match.group('major'))
                self.assertIn(repo, NODE24_MIN_MAJOR, f'Unclassified external action {repo} at {path}:{lineno}')
                self.assertGreaterEqual(
                    major,
                    NODE24_MIN_MAJOR[repo],
                    f'{path.relative_to(ROOT)}:{lineno} pins {repo} v{major}, below Node 24 minimum v{NODE24_MIN_MAJOR[repo]}',
                )
                checked += 1
        self.assertGreater(checked, 0)

    def test_static_passthrough_auto_defaults_and_external_dir(self):
        mod = _load_passthrough()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'repo'
            html = ws / 'artifacts/manual/html'
            html.mkdir(parents=True)
            (html / 'index.html').write_text('<h1>Manual</h1>')

            # Absent docs/static and empty inputs: no-op.
            self.assertEqual(mod.resolve_passthrough(ws), ([], []))
            self.assertEqual(mod.main(['copy', '--workspace', str(ws), '--html-dir', str(html)]), 0)

            # Auto-detected docs/static (including nested dirs and .nojekyll).
            (ws / 'docs/static/charts').mkdir(parents=True)
            (ws / 'docs/static/charts/summary.svg').write_bytes(b'<svg/>')
            (ws / 'docs/static/.nojekyll').write_bytes(b'')

            # External generated reports directory passed via static-dir + static-destination.
            ext = root / 'runner-temp/reports'
            (ext / 'runs/r1').mkdir(parents=True)
            (ext / 'index.html').write_text('<h1>Report</h1>')
            (ext / 'runs/r1/data.json').write_text('{"ok":true}')

            pairs, prefixes = mod.resolve_passthrough(
                ws, static_dir=str(ext), static_destination='docs/reports'
            )
            self.assertEqual(prefixes, ['docs/static', 'docs/reports'])
            self.assertEqual(len(pairs), 2)

            rc = mod.main([
                'copy',
                '--workspace', str(ws),
                '--html-dir', str(html),
                '--static-dir', str(ext),
                '--static-destination', 'docs/reports',
            ])
            self.assertEqual(rc, 0)
            self.assertEqual((html / 'docs/static/charts/summary.svg').read_bytes(), b'<svg/>')
            self.assertEqual((html / 'docs/static/.nojekyll').read_bytes(), b'')
            self.assertEqual((html / 'docs/reports/index.html').read_text(), '<h1>Report</h1>')
            self.assertEqual((html / 'docs/reports/runs/r1/data.json').read_text(), '{"ok":true}')

            # Repeating copy is idempotent.
            self.assertEqual(
                mod.main([
                    'copy',
                    '--workspace', str(ws),
                    '--html-dir', str(html),
                    '--static-dir', str(ext),
                    '--static-destination', 'docs/reports',
                ]),
                0,
            )

    def test_static_passthrough_rejects_symlinks_traversal_and_reserved_paths(self):
        mod = _load_passthrough()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'repo'
            (ws / 'docs/static').mkdir(parents=True)
            (ws / 'docs/static/ok.txt').write_text('ok')
            (root / 'secret.txt').write_text('secret')

            # External static-dir without static-destination fails.
            ext = root / 'ext'
            ext.mkdir()
            with self.assertRaisesRegex(ValueError, 'static-destination is required'):
                mod.resolve_passthrough(ws, static_dir=str(ext))

            # Missing explicit static-dir fails.
            with self.assertRaisesRegex(ValueError, 'does not exist'):
                mod.resolve_passthrough(ws, static_dir='docs/missing')

            # Reserved destinations and path traversal fail.
            for bad in (
                'pr',
                'pr/1',
                'PR/1',
                'assets',
                'assets/brand.css',
                'index.html',
                'build.json',
                '../escape',
                '/abs/path',
                '.hidden/dir',
                'docs/../reports',
            ):
                with self.subTest(dest=bad), self.assertRaises(ValueError):
                    mod.resolve_passthrough(ws, static_dir=str(ext), static_destination=bad)

            # Conflicting source for docs/static fails.
            with self.assertRaisesRegex(ValueError, 'Conflicting static sources'):
                mod.resolve_passthrough(ws, static_dir=str(ext), static_destination='docs/static')

            # Relative static-dir inside workspace defaults destination to its relative path.
            (ws / 'docs/reports').mkdir(parents=True)
            (ws / 'docs/reports/index.html').write_text('<h1>Reports</h1>')
            rel_pairs, rel_prefixes = mod.resolve_passthrough(ws, static_dir='docs/reports')
            self.assertEqual(rel_prefixes, ['docs/static', 'docs/reports'])
            self.assertEqual([d for _s, d in rel_pairs], ['docs/static', 'docs/reports'])

            # Colliding static destination with existing HTML file fails.
            html = ws / 'artifacts/manual/html'
            (html / 'docs').mkdir(parents=True)
            (html / 'docs/gallery.html').write_text('<h1>Gallery</h1>')
            with self.assertRaisesRegex(ValueError, 'collides with existing file'):
                mod.copy_static_tree(ext, html, 'docs/gallery.html')

            # Symlink inside static directory fails.
            link = ws / 'docs/static/leak.txt'
            link.symlink_to(root / 'secret.txt')
            with self.assertRaisesRegex(ValueError, 'symlink'):
                mod.resolve_passthrough(ws)
            link.unlink()

            # Symlinked docs/static itself fails.
            shutil.rmtree(ws / 'docs/static')
            (ws / 'docs/static').symlink_to(ext)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                mod.resolve_passthrough(ws)

    def test_repository_manual_template_builds_with_static_passthrough_and_markdown_links(self):
        self.assertTrue(TEMPLATE_BUILD_PATH.is_file())
        mod = _load_passthrough()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'demo-repo'
            (ws / 'tools/manual').mkdir(parents=True)
            (ws / 'docs/static/charts').mkdir(parents=True)
            (ws / 'docs/static/charts/plot.svg').write_bytes(b'<svg>ok</svg>')
            (ws / 'docs/static/summary.html').write_text('<h1>Static Summary</h1>')

            # External generated reports (not in workspace before build.py, configured via MANUAL_STATIC_DIRS).
            ext_reports = root / 'generated-reports'
            (ext_reports / 'runs/r1').mkdir(parents=True)
            (ext_reports / 'index.html').write_text('<h1>Generated Report</h1>')
            (ext_reports / 'runs/r1/detail.html').write_text('<h1>Run Detail</h1>')

            shutil.copy2(TEMPLATE_BUILD_PATH, ws / 'tools/manual/build.py')
            (ws / 'tools/manual/manual.json').write_text(
                json.dumps(
                    {
                        'repository': 'demo-repo',
                        'title': 'Demo Repo',
                        'kind': 'action',
                        'action': 'action.yml',
                        'contract_sections': ['Usage'],
                        'example_sections': ['Usage'],
                        'static_dirs': ['docs/reports'],
                        'related': [
                            {
                                'title': 'Root',
                                'url': 'https://docs.livingprooflabs.com/',
                                'scope': 'Organization root.',
                            }
                        ],
                    }
                )
            )
            (ws / 'tools/manual/mkdocs.yml').write_text(
                'site_name: Demo Repo\n'
                'site_url: https://docs.livingprooflabs.com/demo-repo/\n'
                'docs_dir: source\n'
                'site_dir: html\n'
                'use_directory_urls: false\n'
                'strict: true\n'
                'theme:\n  name: zensical\n  font: false\n'
                'extra_css:\n  - assets/brand.css\n'
            )
            (ws / 'action.yml').write_text(
                'name: Demo\n'
                'description: Demo action.\n'
                'inputs:\n  target:\n    description: Target\n    required: false\n    default: ""\n'
                'runs:\n  using: composite\n  steps:\n    - name: Run\n      shell: bash\n      run: echo ok\n'
            )
            (ws / 'LICENSE').write_text('Apache License 2.0\n')
            (ws / 'README.md').write_text(
                '# Demo Repo\n\n'
                '## Usage\n\n'
                '- [Report dir](docs/reports/)\n'
                '- [Static chart](docs/static/charts/plot.svg)\n'
                '- [Source mkdocs](tools/manual/mkdocs.yml)\n'
            )
            (ws / 'docs/index.md').write_text(
                '# Demo Repo\n\n'
                '- [Gallery](gallery.md)\n'
                '- [Direct report](reports/index.html)\n'
                '- [Direct static](static/summary.html)\n'
            )
            (ws / 'docs/gallery.md').write_text(
                '# Gallery\n\n'
                '- [Open assembled report](reports/index.html)\n'
                '- [Open report dir](reports/)\n'
                '- [Open static summary](static/summary.html)\n'
                '- [Chart](static/charts/plot.svg)\n'
                '- [Build script](../tools/manual/build.py)\n'
            )
            (ws / 'docs/contribute.md').write_text('# Contribute\n\nSee [Help](../help.md).\n')

            brand_dest = ws / 'artifacts/manual/brand.css'
            brand_dest.parent.mkdir(parents=True)
            brand_dest.write_bytes((ROOT / 'brand/docs/brand.css').read_bytes())

            git_env = dict(
                os.environ,
                GIT_AUTHOR_NAME='Test',
                GIT_AUTHOR_EMAIL='test@example.com',
                GIT_COMMITTER_NAME='Test',
                GIT_COMMITTER_EMAIL='test@example.com',
            )
            subprocess.run(['git', 'init', '-q'], cwd=ws, env=git_env, check=True)
            subprocess.run(['git', 'add', '.'], cwd=ws, env=git_env, check=True)
            subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=ws, env=git_env, check=True)
            commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ws, text=True).strip()

            env_json = subprocess.check_output(
                [
                    sys.executable,
                    str(PASSTHROUGH_PATH),
                    'env',
                    '--workspace', str(ws),
                    '--static-dir', str(ext_reports),
                    '--static-destination', 'docs/reports',
                ],
                text=True,
            ).strip()
            self.assertEqual(json.loads(env_json), ['docs/static', 'docs/reports'])

            build_env = dict(os.environ, MANUAL_STATIC_DIRS=env_json, SOURCE_COMMIT=commit)
            subprocess.run(
                [sys.executable, str(ws / 'tools/manual/build.py')],
                cwd=ws,
                env=build_env,
                check=True,
            )

            rc = mod.main([
                'copy',
                '--workspace', str(ws),
                '--html-dir', str(ws / 'artifacts/manual/html'),
                '--static-dir', str(ext_reports),
                '--static-destination', 'docs/reports',
            ])
            self.assertEqual(rc, 0)

            html = ws / 'artifacts/manual/html'
            self.assertEqual((html / 'docs/static/charts/plot.svg').read_bytes(), b'<svg>ok</svg>')
            self.assertEqual((html / 'docs/static/summary.html').read_text(), '<h1>Static Summary</h1>')
            self.assertEqual((html / 'docs/reports/index.html').read_text(), '<h1>Generated Report</h1>')
            self.assertEqual((html / 'docs/reports/runs/r1/detail.html').read_text(), '<h1>Run Detail</h1>')

            gallery_html = (html / 'docs/gallery.html').read_text()
            self.assertIn('href="reports/index.html"', gallery_html)
            self.assertIn('href="reports/"', gallery_html)
            self.assertIn('href="static/summary.html"', gallery_html)
            self.assertIn('href="static/charts/plot.svg"', gallery_html)
            self.assertIn(f'https://github.com/Living-Proof-Labs/demo-repo/blob/{commit}/tools/manual/build.py', gallery_html)

            index_html = (html / 'index.html').read_text()
            self.assertIn('href="docs/reports/index.html"', index_html)
            self.assertIn('href="docs/static/summary.html"', index_html)

            overview_html = (html / 'overview.html').read_text()
            self.assertIn('href="docs/reports/"', overview_html)
            self.assertIn('href="docs/static/charts/plot.svg"', overview_html)
            self.assertIn(f'https://github.com/Living-Proof-Labs/demo-repo/blob/{commit}/tools/manual/mkdocs.yml', overview_html)

            build_json = json.loads((html / 'build.json').read_text())
            self.assertEqual(build_json['static_dirs'], ['docs/static', 'docs/reports'])

            # Also verify standalone local build.py without static_dirs in manual.json or MANUAL_STATIC_DIRS.
            manual_cfg = json.loads((ws / 'tools/manual/manual.json').read_text())
            del manual_cfg['static_dirs']
            (ws / 'tools/manual/manual.json').write_text(json.dumps(manual_cfg))
            local_env = dict(os.environ, SOURCE_COMMIT=commit)
            local_env.pop('MANUAL_STATIC_DIRS', None)
            subprocess.run(
                [sys.executable, str(ws / 'tools/manual/build.py')],
                cwd=ws,
                env=local_env,
                check=True,
            )
            self.assertEqual((html / 'docs/static/summary.html').read_text(), '<h1>Static Summary</h1>')
            self.assertIn('href="static/summary.html"', (html / 'docs/gallery.html').read_text())
            local_build_json = json.loads((html / 'build.json').read_text())
            self.assertEqual(local_build_json['static_dirs'], ['docs/static'])


if __name__ == '__main__':
    unittest.main()
