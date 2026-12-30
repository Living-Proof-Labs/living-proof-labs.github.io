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
    'actions/attest': 4,  # v4.1.1 action.yml declares runs.using: node24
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
            'static-dirs',
            'static-dir',
            'static-destination',
        ):
            self.assertIn(required_input, action['inputs'])
        self.assertEqual(action['inputs']['static-dirs']['default'], 'docs/reports docs/static')
        self.assertEqual(action['inputs']['release-retention-days']['default'], '90')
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
        env_step = next(s for s in steps if s.get('name') == 'Resolve static asset passthrough')
        self.assertEqual(env_step['env'].get('INPUT_STATIC_DIRS'), '${{ inputs.static-dirs }}')
        self.assertIn('--static-dirs="${INPUT_STATIC_DIRS}"', env_step['run'])
        self.assertIn('--static-dir="${INPUT_STATIC_DIR}"', env_step['run'])
        self.assertIn('--static-destination="${INPUT_STATIC_DESTINATION}"', env_step['run'])
        copy_step = next(s for s in steps if s.get('name') == 'Copy static assets into built manual')
        self.assertEqual(copy_step['env'].get('INPUT_STATIC_DIRS'), '${{ inputs.static-dirs }}')
        self.assertIn('--static-dirs="${INPUT_STATIC_DIRS}"', copy_step['run'])

    def test_passthrough_and_template_constants_stay_in_parity(self):
        mod = _load_passthrough()
        text = TEMPLATE_BUILD_PATH.read_text(encoding='utf-8')
        match = re.search(
            r'RESERVED_STATIC_TOP_LEVEL\s*=\s*frozenset\(\s*(\{.*?\})\s*\)',
            text,
            re.S,
        )
        self.assertIsNotNone(match)
        template_reserved = set(eval(match.group(1), {'__builtins__': {}}))  # noqa: S307
        self.assertEqual(template_reserved, set(mod.RESERVED_TOP_LEVEL))
        self.assertIn(f'DEFAULT_STATIC_DIR = "{mod.DEFAULT_STATIC_DIR}"', text)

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

            # Repeating copy with identical bytes is idempotent.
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

            # Leading '-' argument works with '=' flag syntax as action.yml uses.
            dash_dir = ws / '-custom'
            dash_dir.mkdir()
            (dash_dir / 'ok.txt').write_text('dash')
            self.assertEqual(
                mod.main([
                    'copy',
                    f'--workspace={ws}',
                    f'--html-dir={html}',
                    '--static-dir=-custom',
                    '--static-destination=docs/dash',
                ]),
                0,
            )
            self.assertEqual((html / 'docs/dash/ok.txt').read_text(), 'dash')

            # static-dirs reserves prefixes before manual:build generates docs/reports and copies when present.
            ws2 = root / 'repo2'
            html2 = ws2 / 'artifacts/manual/html'
            html2.mkdir(parents=True)
            env_out = subprocess.check_output(
                [
                    sys.executable,
                    str(PASSTHROUGH_PATH),
                    'env',
                    f'--workspace={ws2}',
                    '--static-dirs=docs/reports docs/static',
                ],
                text=True,
            ).strip()
            self.assertEqual(json.loads(env_out), ['docs/reports', 'docs/static'])
            (ws2 / 'docs/reports').mkdir(parents=True)
            (ws2 / 'docs/reports/index.html').write_text('<h1>Generated during build</h1>')
            self.assertEqual(
                mod.main([
                    'copy',
                    f'--workspace={ws2}',
                    f'--html-dir={html2}',
                    '--static-dirs=docs/reports docs/static',
                ]),
                0,
            )
            self.assertEqual((html2 / 'docs/reports/index.html').read_text(), '<h1>Generated during build</h1>')
            self.assertFalse((html2 / 'docs/static').exists())

    def test_static_passthrough_rejects_symlinks_hardlinks_traversal_collisions_and_reserved(self):
        mod = _load_passthrough()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'repo'
            (ws / 'docs/static').mkdir(parents=True)
            (ws / 'docs/static/ok.txt').write_text('ok')
            secret = root / 'secret.txt'
            secret.write_text('secret')

            # Unsafe static-dirs tokens fail.
            for bad_dirs in (
                'docs/reports ../escape',
                'docs/reports /etc',
                'docs/reports pr/1',
                'docs/reports docs',
                'docs/reports\x00docs/static',
            ):
                with self.subTest(static_dirs=bad_dirs), self.assertRaises(ValueError):
                    mod.resolve_passthrough(ws, static_dirs=bad_dirs)

            # External static-dir without static-destination fails.
            ext = root / 'ext'
            ext.mkdir()
            (ext / 'a.txt').write_text('a')
            with self.assertRaisesRegex(ValueError, 'static-destination is required'):
                mod.resolve_passthrough(ws, static_dir=str(ext))

            # static-destination without static-dir fails.
            with self.assertRaisesRegex(ValueError, 'static-destination requires static-dir'):
                mod.resolve_passthrough(ws, static_destination='docs/reports')

            # Missing explicit static-dir and file static-dir fail.
            with self.assertRaisesRegex(ValueError, 'does not exist'):
                mod.resolve_passthrough(ws, static_dir='docs/missing')
            regular = ws / 'file.txt'
            regular.write_text('not a dir')
            with self.assertRaisesRegex(ValueError, 'not a directory'):
                mod.resolve_passthrough(ws, static_dir='file.txt')

            # '..' in relative or absolute static-dir fails.
            with self.assertRaisesRegex(ValueError, r'\.\.'):
                mod.resolve_passthrough(ws, static_dir='../ext', static_destination='docs/reports')
            with self.assertRaisesRegex(ValueError, r'\.\.'):
                mod.resolve_passthrough(ws, static_dir=f'{ws}/docs/../ext', static_destination='docs/reports')

            # Reserved destinations, control characters, and path traversal fail.
            for bad in (
                'pr',
                'pr/1',
                'PR/1',
                'docs',
                'DOCS/',
                'assets',
                'assets/brand.css',
                'index.html',
                'agents.html',
                'build.json',
                'sitemap.xml',
                'sitemap.xml.gz',
                '../escape',
                '/abs/path',
                '.hidden/dir',
                'docs/../reports',
                'docs/reports\nline',
                'docs/reports\rline',
                'docs/reports\tline',
                'docs/reports\x7f',
            ):
                with self.subTest(dest=bad), self.assertRaises(ValueError):
                    mod.resolve_passthrough(ws, static_dir=str(ext), static_destination=bad)

            # Control characters in static-dir fail.
            with self.assertRaises(ValueError):
                mod.resolve_passthrough(ws, static_dir='docs/reports\n', static_destination='docs/reports')

            # Conflicting source, overlapping prefix, and case collision fail.
            with self.assertRaisesRegex(ValueError, 'Conflicting static sources'):
                mod.resolve_passthrough(ws, static_dir=str(ext), static_destination='docs/static')
            with self.assertRaisesRegex(ValueError, 'Overlapping static destinations'):
                mod.resolve_passthrough(ws, static_dir=str(ext), static_destination='docs/static/sub')
            with self.assertRaisesRegex(ValueError, 'Case-colliding static destinations'):
                mod.resolve_passthrough(ws, static_dir=str(ext), static_destination='docs/Static')

            # Relative static-dir inside workspace defaults destination to its relative path.
            (ws / 'docs/reports').mkdir(parents=True)
            (ws / 'docs/reports/index.html').write_text('<h1>Reports</h1>')
            rel_pairs, rel_prefixes = mod.resolve_passthrough(ws, static_dir='docs/reports')
            self.assertEqual(rel_prefixes, ['docs/static', 'docs/reports'])
            self.assertEqual([d for _s, d in rel_pairs], ['docs/static', 'docs/reports'])

            # Absolute static-dir inside workspace still enforces ancestor symlink checks.
            outside_dir = root / 'outside'
            (outside_dir / 'nested').mkdir(parents=True)
            (outside_dir / 'nested/leak.txt').write_text('leak')
            (ws / 'docs/sym').symlink_to(outside_dir)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                mod.resolve_passthrough(
                    ws,
                    static_dir=str(ws / 'docs/sym/nested'),
                    static_destination='docs/reports',
                )
            (ws / 'docs/sym').unlink()

            # Colliding static destination with existing file or differing-byte file fails.
            html = ws / 'artifacts/manual/html'
            (html / 'docs').mkdir(parents=True)
            (html / 'docs/gallery.html').write_text('<h1>Gallery</h1>')
            with self.assertRaisesRegex(ValueError, 'collides with existing file'):
                mod.copy_static_tree(ext, html, 'docs/gallery.html', workspace=ws)

            (html / 'docs/other').mkdir(parents=True)
            (html / 'docs/other/a.txt').write_text('different-bytes')
            with self.assertRaisesRegex(ValueError, 'different bytes'):
                mod.copy_static_tree(ext, html, 'docs/other', workspace=ws)

            # Dangling symlink target inside dest_root fails without writing outside html_root.
            (html / 'docs/other/a.txt').unlink()
            outside_target = root / 'pwned.txt'
            (html / 'docs/other/a.txt').symlink_to(outside_target)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                mod.copy_static_tree(ext, html, 'docs/other', workspace=ws)
            self.assertFalse(outside_target.exists())

            # Symlinked html_root fails.
            sym_html = ws / 'artifacts/manual/sym-html'
            sym_html.symlink_to(outside_dir)
            with self.assertRaisesRegex(ValueError, 'symlink'):
                mod.copy_static_tree(ext, sym_html, 'docs/custom', workspace=ws)

            # Hard link inside static directory fails.
            hardlink = ws / 'docs/static/hardlink.txt'
            os.link(secret, hardlink)
            with self.assertRaisesRegex(ValueError, 'hard link'):
                mod.resolve_passthrough(ws)
            hardlink.unlink()

            # Special file (FIFO) inside static directory fails.
            fifo = ws / 'docs/static/pipe'
            os.mkfifo(fifo)
            with self.assertRaisesRegex(ValueError, 'unsupported file type'):
                mod.resolve_passthrough(ws)
            fifo.unlink()

            # Symlink inside static directory fails.
            link = ws / 'docs/static/leak.txt'
            link.symlink_to(secret)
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
            (ws / 'docs/static/notes.md').write_text('# Raw notes\n')

            # External generated reports (populated after build.py, configured via MANUAL_STATIC_DIRS).
            ext_reports = root / 'generated-reports'
            (ext_reports / 'runs/r1').mkdir(parents=True)
            (ext_reports / 'index.html').write_text('<h1>Generated Report</h1>')
            (ext_reports / 'runs/r1/detail.html').write_text('<h1>Run Detail</h1>')

            shutil.copy2(TEMPLATE_BUILD_PATH, ws / 'tools/manual/build.py')
            manual_cfg = {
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
            (ws / 'tools/manual/manual.json').write_text(json.dumps(manual_cfg))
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
                '- [Report with title](docs/reports/index.html "Fixture report")\n'
                '- ![Static chart](docs/static/charts/plot.svg)\n'
                '- [Source mkdocs](tools/manual/mkdocs.yml)\n'
            )
            (ws / 'docs/index.md').write_text(
                '# Demo Repo\n\n'
                '- [Gallery](gallery.md)\n'
                '- [Direct report](reports/index.html?view=summary#top)\n'
                '- [Direct static](static/summary.html)\n'
                '- ![Index chart](static/charts/plot.svg)\n'
            )
            (ws / 'docs/gallery.md').write_text(
                '# Gallery\n\n'
                '- [Open assembled report](reports/index.html)\n'
                '- [Open report dir](reports/)\n'
                '- [Open report with title](reports/index.html "Gallery")\n'
                '- [Open static summary](static/summary.html)\n'
                '- ![Chart](static/charts/plot.svg)\n'
                '- [Raw markdown stays blob](static/notes.md)\n'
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
                    f'--workspace={ws}',
                    f'--static-dir={ext_reports}',
                    '--static-destination=docs/reports',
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
                f'--workspace={ws}',
                f'--html-dir={ws / "artifacts/manual/html"}',
                f'--static-dir={ext_reports}',
                '--static-destination=docs/reports',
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
            self.assertIn('href="reports/index.html" title="Gallery"', gallery_html)
            self.assertIn('href="static/summary.html"', gallery_html)
            self.assertIn('src="static/charts/plot.svg"', gallery_html)
            self.assertIn(f'https://github.com/Living-Proof-Labs/demo-repo/blob/{commit}/docs/static/notes.md', gallery_html)
            self.assertIn(f'https://github.com/Living-Proof-Labs/demo-repo/blob/{commit}/tools/manual/build.py', gallery_html)

            index_html = (html / 'index.html').read_text()
            self.assertIn('href="docs/reports/index.html?view=summary#top"', index_html)
            self.assertIn('href="docs/static/summary.html"', index_html)
            self.assertIn('src="docs/static/charts/plot.svg"', index_html)

            search_json = (html / 'search.json').read_text()
            self.assertNotIn('Raw notes', search_json)
            self.assertNotIn('Static Summary', search_json)
            self.assertNotIn('Generated Report', search_json)

            for page_name in ('overview.html', 'contracts.html', 'inputs.html'):
                content = (html / page_name).read_text()
                self.assertIn('href="docs/reports/"', content, page_name)
                self.assertIn('href="docs/reports/index.html" title="Fixture report"', content, page_name)
                self.assertIn('src="docs/static/charts/plot.svg"', content, page_name)
                self.assertIn(
                    f'https://github.com/Living-Proof-Labs/demo-repo/blob/{commit}/tools/manual/mkdocs.yml',
                    content,
                    page_name,
                )

            build_json = json.loads((html / 'build.json').read_text())
            self.assertEqual(build_json['static_dirs'], ['docs/static', 'docs/reports'])

            # Verify local build.py with manual.json static_dirs WITHOUT MANUAL_STATIC_DIRS set.
            local_env = dict(os.environ, SOURCE_COMMIT=commit)
            local_env.pop('MANUAL_STATIC_DIRS', None)
            subprocess.run(
                [sys.executable, str(ws / 'tools/manual/build.py')],
                cwd=ws,
                env=local_env,
                check=True,
            )
            self.assertIn('href="reports/index.html"', (html / 'docs/gallery.html').read_text())

            # Verify invalid MANUAL_STATIC_DIRS fails loudly.
            bad_env = dict(local_env, MANUAL_STATIC_DIRS='["docs/static", "docs/Static"]')
            bad_run = subprocess.run(
                [sys.executable, str(ws / 'tools/manual/build.py')],
                cwd=ws,
                env=bad_env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_run.returncode, 0)
            self.assertIn('Case-colliding', bad_run.stderr)

            # Verify standalone local build.py without static_dirs in manual.json or MANUAL_STATIC_DIRS.
            del manual_cfg['static_dirs']
            (ws / 'tools/manual/manual.json').write_text(json.dumps(manual_cfg))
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
