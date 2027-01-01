# SPDX-License-Identifier: Apache-2.0
"""Deterministic tests for content-lock refresh, review reporting, and workflow diagnostics."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import docs_payload  # noqa: E402
from docs_source import PREFIX, latest_release_tag  # noqa: E402
import refresh_content_lock  # noqa: E402
from test_docs_payload import COMMIT, fixture, pin  # noqa: E402
from test_docs_source import api_fixture, evidence  # noqa: E402


def _add_release(objects, tag, commit, *, immutable=True, draft=False, prerelease=False, latest=False):
    release = {
        'tag_name': tag,
        'immutable': immutable,
        'draft': draft,
        'prerelease': prerelease,
        'published_at': '2027-01-01T00:00:00Z',
    }
    objects[PREFIX + '/releases/tags/' + tag] = release
    objects[PREFIX + '/git/ref/tags/' + tag] = {
        'ref': 'refs/tags/' + tag,
        'object': {'type': 'commit', 'sha': commit},
    }
    if latest:
        objects[PREFIX + '/releases/latest'] = release


def _make_root(tmpdir, lock, fixture_bytes=b'{"stale":true}\n'):
    root = Path(tmpdir)
    shutil.copy(ROOT / 'renovate.json', root / 'renovate.json')
    (root / 'content.lock.json').write_text(json.dumps(lock, indent=2) + '\n', encoding='utf-8')
    fix_path = root / 'tests/fixtures/documentation-v1-manifest.json'
    fix_path.parent.mkdir(parents=True, exist_ok=True)
    fix_path.write_bytes(fixture_bytes)
    return root


class RefreshContentLockTests(unittest.TestCase):
    def test_from_lock_refreshes_stale_manifest_and_fixture_in_renovate_order(self):
        _, blobs = fixture()
        tag = 'v1.16.28'
        proof = evidence()
        get, objects = api_fixture(blobs, proof)
        _add_release(objects, tag, COMMIT)
        expected_manifest = docs_payload.payload_manifest(COMMIT, blobs)
        expected_digest = hashlib.sha256(expected_manifest).hexdigest()
        stale_lock = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': COMMIT,
            'manifest_sha256': '0' * 64,
            'release_tag': tag,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, stale_lock)
            # --check reports stale (exit 1) without mutating files.
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(
                    ['--from-lock', '--check', '--root', str(root)], get=get
                )
            self.assertEqual(code, 1)
            self.assertIn(expected_digest, stdout.getvalue())
            self.assertIn(f'--target {tag}', stdout.getvalue())
            self.assertEqual(json.loads((root / 'content.lock.json').read_text())['manifest_sha256'], '0' * 64)

            # Write mode updates both lock and fixture atomically.
            report_path = root / 'artifacts/report.json'
            summary_path = root / 'artifacts/summary.md'
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(
                    [
                        '--from-lock',
                        '--root', str(root),
                        '--report-json', str(report_path),
                        '--summary-md', str(summary_path),
                    ],
                    get=get,
                )
            self.assertEqual(code, 0)
            updated_lock = json.loads((root / 'content.lock.json').read_text())
            self.assertEqual(
                list(updated_lock.keys()),
                ['mode', 'repository', 'commit', 'manifest_sha256', 'release_tag'],
            )
            self.assertEqual(updated_lock['manifest_sha256'], expected_digest)
            self.assertEqual((root / 'tests/fixtures/documentation-v1-manifest.json').read_bytes(), expected_manifest)
            report = json.loads(report_path.read_text())
            self.assertEqual(report['status'], 'updated')
            self.assertEqual(sorted(report['updated_files']), [
                'content.lock.json',
                'tests/fixtures/documentation-v1-manifest.json',
            ])
            self.assertNotIn('manifest_bytes', report)
            self.assertIn('`updated`', summary_path.read_text())

            # Re-running --check now exits 0 (synced).
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(
                    ['--from-lock', '--check', '--root', str(root)], get=get
                )
            self.assertEqual(code, 0)
            self.assertIn('`synced`', stdout.getvalue())

            # Re-running write mode makes no edits.
            code, report = refresh_content_lock.refresh_content_lock(tag, root=root, check=False, get=get)
            self.assertEqual(code, 0)
            self.assertEqual(report['status'], 'synced')
            self.assertEqual(report['updated_files'], [])

    def test_latest_resolves_immutable_release_and_rejects_draft_or_prerelease(self):
        _, blobs = fixture()
        tag = 'v1.16.29'
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, tag, COMMIT, latest=True)
        self.assertEqual(latest_release_tag(get), tag)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, {**pin(blobs), 'release_tag': 'v1.16.28'})
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(['--latest', '--root', str(root)], get=get)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads((root / 'content.lock.json').read_text())['release_tag'], tag)

        for field, bad_value in [('immutable', False), ('draft', True), ('prerelease', True), ('tag_name', 'v1.16.29-rc.1')]:
            objects[PREFIX + '/releases/latest'][field] = bad_value
            with self.subTest(field=field, bad_value=bad_value), self.assertRaises(ValueError):
                latest_release_tag(get)
            objects[PREFIX + '/releases/latest'][field] = (
                tag if field == 'tag_name' else (field == 'immutable')
            )

    def test_unapproved_page_reports_review_required_without_modifying_files(self):
        site, blobs = fixture()
        new_source = 'docs/new-guide.md'
        new_bytes = b'# New guide\n\nApproved prose only.\n'
        site['pages'].append({
            'source': new_source,
            'path': 'new-guide.md',
            'title': 'New guide | Details',
            'license': 'Apache-2.0',
        })
        blobs['docs/site.json'] = ('100644', json.dumps(site).encode())
        blobs[new_source] = ('100644', new_bytes)
        with self.assertRaisesRegex(ValueError, 'unapproved Markdown input'):
            docs_payload.validate_site(site)

        tag = 'v1.17.0'
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, tag, COMMIT)
        original_lock = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': 'b' * 40,
            'manifest_sha256': 'c' * 64,
            'release_tag': 'v1.16.27',
        }
        original_fixture = b'{"original":true}\n'
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, original_lock, original_fixture)
            payload_module = Path(docs_payload.__file__).read_bytes()
            summary_path = root / 'summary.md'
            summary_path.write_text('existing\n', encoding='utf-8')
            report_path = root / 'report.json'
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(
                    [
                        '--target', tag,
                        '--root', str(root),
                        '--append-summary',
                        '--summary-md', str(summary_path),
                        '--report-json', str(report_path),
                    ],
                    get=get,
                )
            self.assertEqual(code, 2)
            # No repository file was altered.
            self.assertEqual(json.loads((root / 'content.lock.json').read_text()), original_lock)
            self.assertEqual((root / 'tests/fixtures/documentation-v1-manifest.json').read_bytes(), original_fixture)
            self.assertEqual(Path(docs_payload.__file__).read_bytes(), payload_module)

            report = json.loads(report_path.read_text())
            self.assertEqual(report['status'], 'review_required')
            self.assertNotIn('proposed_lock', report)
            self.assertEqual(len(report['new_pages']), 1)
            new_page = report['new_pages'][0]
            self.assertEqual(new_page['source'], new_source)
            self.assertEqual(new_page['size'], len(new_bytes))
            self.assertEqual(new_page['sha256'], hashlib.sha256(new_bytes).hexdigest())
            self.assertEqual(
                new_page['git_sha'],
                hashlib.sha1(b'blob ' + str(len(new_bytes)).encode() + b'\0' + new_bytes).hexdigest(),
            )
            self.assertNotIn('validation_error', new_page)
            self.assertIn(new_source, report['proposed_approved_pages'])
            self.assertIn('docs/quickstart.md', report['removed_approved_pages'])

            summary = summary_path.read_text()
            self.assertTrue(summary.startswith('existing\n## Documentation content lock status'))
            self.assertIn('`docs/new-guide.md`', summary)
            self.assertIn('New guide \\| Details', summary)
            self.assertIn(new_page['sha256'], summary)
            self.assertIn(f"    '{new_source}',", summary)
            self.assertIn('`docs/quickstart.md`', summary)

    def test_unapproved_page_with_active_markup_reports_validation_error_and_omits_proposal(self):
        site, blobs = fixture()
        new_source = 'docs/bad-guide.md'
        site['pages'].append({
            'source': new_source,
            'path': 'bad-guide.md',
            'title': 'Bad guide',
            'license': 'Apache-2.0',
        })
        blobs['docs/site.json'] = ('100644', json.dumps(site).encode())
        blobs[new_source] = ('100644', b'<script>alert(1)</script>\n')
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, 'v1.17.1', COMMIT)

        prior_lock = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': 'b' * 40,
            'manifest_sha256': 'c' * 64,
            'release_tag': 'v1.16.27',
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, prior_lock)
            report_path = root / 'report.json'
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(
                    ['--target', 'v1.17.1', '--root', str(root), '--report-json', str(report_path)],
                    get=get,
                )
            self.assertEqual(code, 2)
            self.assertIn('active markup is not allowed', stdout.getvalue())
            self.assertNotIn(f"    '{new_source}',", stdout.getvalue())
            report = json.loads(report_path.read_text())
            self.assertNotIn(new_source, report['proposed_approved_pages'])

    def test_unapproved_page_edge_cases_never_fetch_oversized_blobs(self):
        cases = [
            ('symlink', 'docs/link.md', {'mode': '120000', 'type': 'blob', 'size': 6, 'sha': '1' * 40}, b'target', 'unsafe or missing'),
            ('missing', 'docs/missing.md', None, None, 'unsafe or missing'),
            ('invalid_utf8', 'docs/bad-utf8.md', None, b'\xff\xfe', 'codec'),
            ('nul', 'docs/nul.md', None, b'# Title\x00bad', 'NUL'),
            ('oversized', 'docs/huge.md', {'mode': '100644', 'type': 'blob', 'size': docs_payload.MAX_TEXT_BYTES + 1, 'sha': '2' * 40}, None, 'size limit'),
        ]
        for label, source, custom_entry, data, expected in cases:
            with self.subTest(case=label):
                site, blobs = fixture()
                site['pages'].append({
                    'source': source,
                    'path': f'{label}.md',
                    'title': f'Case {label}',
                    'license': 'Apache-2.0',
                })
                blobs['docs/site.json'] = ('100644', json.dumps(site).encode())
                if data is not None and custom_entry is None:
                    blobs[source] = ('100644', data)
                base_get, objects = api_fixture(blobs, evidence())
                _add_release(objects, 'v1.17.2', COMMIT)
                tree = objects[PREFIX + f'/git/trees/{COMMIT}?recursive=1']['tree']
                if custom_entry is not None:
                    tree.append({'path': source, **custom_entry})
                fetched = []

                def get(path, **kwargs):
                    fetched.append(path)
                    return base_get(path, **kwargs)

                with tempfile.TemporaryDirectory() as tmpdir:
                    root = _make_root(tmpdir, {
                        'mode': 'documentation-v1',
                        'repository': 'Living-Proof-Labs/.github',
                        'commit': 'b' * 40,
                        'manifest_sha256': 'c' * 64,
                        'release_tag': 'v1.16.27',
                    })
                    report_path = root / 'report.json'
                    with contextlib.redirect_stdout(io.StringIO()):
                        code = refresh_content_lock.main(
                            ['--target', 'v1.17.2', '--root', str(root), '--report-json', str(report_path)],
                            get=get,
                        )
                    self.assertEqual(code, 2)
                    report = json.loads(report_path.read_text())
                    self.assertNotIn(source, report['proposed_approved_pages'])
                    self.assertIn(expected, report['new_pages'][0]['validation_error'])
                    if custom_entry is not None:
                        self.assertNotIn(PREFIX + '/git/blobs/' + custom_entry['sha'], fetched)

    def test_bare_commit_target_and_commit_only_lock_and_legacy_rejection(self):
        _, blobs = fixture()
        get, _ = api_fixture(blobs, evidence())
        expected_manifest = docs_payload.payload_manifest(COMMIT, blobs)
        expected_digest = hashlib.sha256(expected_manifest).hexdigest()
        commit_only = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': COMMIT,
            'manifest_sha256': '0' * 64,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, commit_only)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(['--target', COMMIT, '--root', str(root)], get=get)
            self.assertEqual(code, 0)
            updated = json.loads((root / 'content.lock.json').read_text())
            self.assertNotIn('release_tag', updated)
            self.assertEqual(updated['manifest_sha256'], expected_digest)
            self.assertEqual((root / 'content.lock.json').stat().st_mode & 0o777, 0o644)
            self.assertEqual((root / 'tests/fixtures/documentation-v1-manifest.json').stat().st_mode & 0o777, 0o644)
            with contextlib.redirect_stdout(io.StringIO()):
                code = refresh_content_lock.main(['--from-lock', '--check', '--root', str(root)], get=get)
            self.assertEqual(code, 0)

            # Legacy tag-only lock fails cleanly in resolve_target.
            (root / 'content.lock.json').write_text(json.dumps({
                'repository': 'Living-Proof-Labs/.github',
                'tag': 'v1.0.0',
                'commit': COMMIT,
            }))
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = refresh_content_lock.main(['--from-lock', '--check', '--root', str(root)], get=get)
            self.assertEqual(code, 1)
            self.assertIn('documentation-v1', stderr.getvalue())

    def test_from_lock_reports_commit_mismatch_and_latest_synced(self):
        _, blobs = fixture()
        tag = 'v1.16.28'
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, tag, COMMIT, latest=True)
        mismatched_lock = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': 'b' * 40,
            'manifest_sha256': '0' * 64,
            'release_tag': tag,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, mismatched_lock)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(['--from-lock', '--check', '--root', str(root)], get=get)
            self.assertEqual(code, 1)
            self.assertIn('Current `commit`:** `' + 'b' * 40 + '`', stdout.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(refresh_content_lock.main(['--from-lock', '--root', str(root)], get=get), 0)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = refresh_content_lock.main(['--latest', '--root', str(root)], get=get)
            self.assertEqual(code, 0)
            self.assertIn('`synced`', stdout.getvalue())

    def test_latest_rejects_empty_published_at_and_non_dict_release(self):
        _, blobs = fixture()
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, 'v1.16.29', COMMIT, latest=True)
        for bad_release in (
            dict(objects[PREFIX + '/releases/latest'], published_at=''),
            dict(objects[PREFIX + '/releases/latest'], published_at='   '),
            dict(objects[PREFIX + '/releases/latest'], published_at=123),
            ['not-a-dict'],
        ):
            objects[PREFIX + '/releases/latest'] = bad_release
            with self.subTest(bad_release=bad_release), self.assertRaises(ValueError):
                latest_release_tag(get)

    def test_summary_escapes_untrusted_markdown_and_error_detail(self):
        site, blobs = fixture()
        new_source = 'docs/escaped.md'
        site['pages'].append({
            'source': new_source,
            'path': 'escaped.md',
            'title': r'A \| <b>bold</b> [x](https://example.org) `tick`',
            'license': 'Apache-2.0',
        })
        blobs['docs/site.json'] = ('100644', json.dumps(site).encode())
        blobs[new_source] = ('100644', b'# Safe\n')
        get, objects = api_fixture(blobs, evidence())
        _add_release(objects, 'v1.17.3', COMMIT)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, {
                'mode': 'documentation-v1',
                'repository': 'Living-Proof-Labs/.github',
                'commit': COMMIT,
                'manifest_sha256': 'bad`value\n## injected',
                'release_tag': 'v1.16.27',
            })
            summary = root / 'summary.md'
            with contextlib.redirect_stdout(io.StringIO()):
                code = refresh_content_lock.main(
                    ['--target', 'v1.17.3', '--root', str(root), '--summary-md', str(summary)],
                    get=get,
                )
            self.assertEqual(code, 2)
            text = summary.read_text()
            self.assertIn(r'A \\\| \<b\>bold\</b\> \[x\](https://example.org) \`tick\`', text)

            # Error path wraps newlines/backticks safely in a fenced code span.
            def boom(path, **kwargs):
                raise ValueError('bad key `x`\n## forged heading')

            with contextlib.redirect_stderr(io.StringIO()):
                code = refresh_content_lock.main(
                    ['--target', 'v1.17.3', '--root', str(root), '--summary-md', str(summary)],
                    get=boom,
                )
            self.assertEqual(code, 1)
            err_text = summary.read_text()
            self.assertIn('``bad key `x` ## forged heading``', err_text)
            self.assertNotIn('\n## forged heading', err_text)

    def test_failed_source_evidence_exits_one_and_writes_nothing(self):
        _, blobs = fixture()
        proof = evidence()
        proof['branch']['protected'] = False
        get, objects = api_fixture(blobs, proof)
        _add_release(objects, 'v1.16.30', COMMIT)
        original_lock = {
            'mode': 'documentation-v1',
            'repository': 'Living-Proof-Labs/.github',
            'commit': 'b' * 40,
            'manifest_sha256': 'c' * 64,
            'release_tag': 'v1.16.27',
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = _make_root(tmpdir, original_lock)
            stderr = io.StringIO()
            summary = root / 'summary.md'
            with contextlib.redirect_stderr(stderr):
                code = refresh_content_lock.main(
                    ['--target', 'v1.16.30', '--root', str(root), '--summary-md', str(summary)],
                    get=get,
                )
            self.assertEqual(code, 1)
            self.assertIn('protected', stderr.getvalue())
            self.assertIn('`error`', summary.read_text())
            self.assertEqual(json.loads((root / 'content.lock.json').read_text()), original_lock)

    def test_docs_workflow_diagnoses_acquire_failure_without_extra_permissions(self):
        workflow = (ROOT / '.github/workflows/docs.yml').read_text()
        self.assertIn('id: acquire-content', workflow)
        self.assertIn("if: failure() && steps.acquire-content.outcome == 'failure'", workflow)
        diag = workflow.split('Explain content lock mismatch or unapproved pages', 1)[1]
        diag = diag.split('\n      - name:', 1)[0]
        self.assertIn('DOCS_SOURCE_TOKEN: ${{ github.token }}', diag)
        self.assertIn('tools/refresh_content_lock.py --from-lock --check --append-summary --summary-md "$GITHUB_STEP_SUMMARY"', diag)
        self.assertNotIn('permissions:', diag)
        self.assertNotIn('GH_TOKEN', diag)
        self.assertNotIn('GITHUB_TOKEN', diag)


if __name__ == '__main__':
    unittest.main()
