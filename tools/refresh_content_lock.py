#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check or refresh content.lock.json and documentation-v1-manifest.json.

Uses only the canonical read-only GitHub API helpers in tools/docs_source.py.
Never modifies APPROVED_PAGES in tools/docs_payload.py: when a source release
declares pages that are not yet approved, this tool reports them for review
and exits 2 without editing any file.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_REL = Path('tests/fixtures/documentation-v1-manifest.json')
LOCK_REL = Path('content.lock.json')
RENOVATE_REL = Path('renovate.json')
# Keep Renovate's documented field order so custom.regex continues to match.
LOCK_FIELD_ORDER = ('mode', 'repository', 'commit', 'manifest_sha256', 'release_tag')


def format_lock(lock):
    ordered = {key: lock[key] for key in LOCK_FIELD_ORDER if key in lock}
    extras = sorted(set(lock) - set(LOCK_FIELD_ORDER))
    for key in extras:
        ordered[key] = lock[key]
    return (json.dumps(ordered, indent=2) + '\n').encode('ascii')


def verify_renovate_match(lock_text, lock, renovate_path):
    """Fail if the formatted lock does not match renovate.json expectations."""
    if not renovate_path.is_file():
        return
    config = json.loads(renovate_path.read_text(encoding='utf-8'))
    managers = [
        manager for manager in config.get('customManagers', [])
        if manager.get('datasourceTemplate') == 'github-tags'
        and manager.get('managerFilePatterns') == [r'/^content\.lock\.json$/']
    ]
    if len(managers) != 1:
        raise ValueError('expected exactly one content.lock.json github-tags customManager in renovate.json')
    matches = [
        match
        for raw in managers[0]['matchStrings']
        for match in re.finditer(raw.replace('(?<', '(?P<'), lock_text)
    ]
    expected_tag = lock.get('release_tag')
    if expected_tag is None:
        if matches:
            raise ValueError(
                f'expected documentation-v1 lock without release_tag not to match renovate.json, got {len(matches)}'
            )
        return
    if len(matches) != 1:
        raise ValueError(f'expected content.lock.json to match renovate.json exactly once, got {len(matches)}')
    captured = matches[0].groupdict()
    if (captured.get('depName') != lock['repository']
            or captured.get('currentValue') != expected_tag
            or captured.get('currentDigest') != lock['commit']):
        raise ValueError('renovate.json captures do not match formatted content.lock.json')


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _single_line(value):
    return str(value).replace('\r', ' ').replace('\n', ' ')


def _md_cell(value):
    text = _single_line(value)
    for char in ('\\', '|', '<', '>', '[', ']', '`'):
        text = text.replace(char, '\\' + char)
    return text


def _md_code(value):
    text = _single_line(value)
    longest = max((len(match.group(0)) for match in re.finditer(r'`+', text)), default=0)
    fence = '`' * (longest + 1)
    if text.startswith(('`', ' ')) or text.endswith(('`', ' ')):
        return f'{fence} {text} {fence}'
    return f'{fence}{text}{fence}'


def render_summary(result):
    tag = result.get('release_tag') or '(commit)'
    commit = result['commit']
    refresh_ref = result.get('release_tag') or commit
    checks = result.get('source_checks', {})
    run_url = checks.get('url', 'unavailable')
    job_ids = ', '.join(f"{job['name']} (`{job['id']}`)" for job in checks.get('jobs', []))
    lines = ['## Documentation content lock status', '']
    lines.append(f"- **Source:** {_md_code(result['repository'])} {_md_code(tag)} ({_md_code(commit)})")
    lines.append(f"- **Source verification run:** {run_url}")
    if job_ids:
        lines.append(f"- **Verified required jobs:** {job_ids}")
    lines.append(f"- **Status:** {_md_code(result['status'])}")
    lines.append('')

    if result['status'] == 'review_required':
        lines.append('### Unapproved pages require review (`APPROVED_PAGES`)')
        lines.append('')
        lines.append(
            'Unreviewed pages remain rejected by default. Review the source content and '
            'license in `Living-Proof-Labs/.github` before adding approved entries to '
            '`APPROVED_PAGES` in `tools/docs_payload.py`.'
        )
        lines.append('')
        lines.append('| Source | Output path | Title | License | Size (bytes) | SHA-256 | Git SHA-1 | Validation |')
        lines.append('| --- | --- | --- | --- | --- | --- | --- | --- |')
        for page in result['new_pages']:
            size = page.get('size', 'n/a')
            sha256 = _md_code(page['sha256']) if page.get('sha256') else 'n/a'
            git_sha = _md_code(page['git_sha']) if page.get('git_sha') else 'n/a'
            validation = _md_cell(page.get('validation_error') or 'ok')
            lines.append(
                f"| {_md_code(page['source'])} | {_md_code(page['path'])} | {_md_cell(page.get('title', ''))} | "
                f"{_md_code(page['license'])} | {size} | {sha256} | {git_sha} | {validation} |"
            )
        lines.append('')
        lines.append('Proposed `APPROVED_PAGES` additions (review before applying):')
        lines.append('')
        lines.append('```python')
        for page in result['new_pages']:
            if not page.get('validation_error'):
                lines.append(f"    {page['source']!r},")
        lines.append('```')
        if result.get('removed_approved_pages'):
            lines.append('')
            lines.append('Approved pages not declared in this source release (not auto-removed):')
            for source in result['removed_approved_pages']:
                lines.append(f"- {_md_code(source)}")
        lines.append('')
        lines.append('Next step after reviewing and approving the page(s) in `tools/docs_payload.py`:')
        lines.append('')
        lines.append(f"```sh\npython3 tools/refresh_content_lock.py --target {refresh_ref}\n```")
        return '\n'.join(lines) + '\n'

    lock = result['proposed_lock']
    if result.get('current_commit') and result['current_commit'] != lock['commit']:
        lines.append(f"- **Current `commit`:** {_md_code(result['current_commit'])}")
    lines.append(f"- **Expected `manifest_sha256`:** {_md_code(lock['manifest_sha256'])}")
    if result.get('current_manifest_sha256') is not None:
        lines.append(f"- **Current `manifest_sha256`:** {_md_code(result['current_manifest_sha256'])}")
    if result.get('stale_files'):
        lines.append(f"- **Out-of-sync files:** {', '.join(_md_code(name) for name in result['stale_files'])}")
    if result.get('updated_files'):
        lines.append(f"- **Updated files:** {', '.join(_md_code(name) for name in result['updated_files'])}")
    if result.get('removed_approved_pages'):
        lines.append(
            '- **Approved pages not declared in this source release (not auto-removed):** '
            + ', '.join(_md_code(source) for source in result['removed_approved_pages'])
        )
    if result['status'] == 'stale':
        lines.append('')
        lines.append('Refresh `content.lock.json` and the manifest fixture together:')
        lines.append('')
        lines.append(f"```sh\npython3 tools/refresh_content_lock.py --target {refresh_ref}\n```")
    elif result['status'] == 'updated':
        lines.append('')
        lines.append('Next steps: run `task content`, `task content:pin`, and `task verify`.')
    return '\n'.join(lines) + '\n'


def write_text_output(path_str, content, *, append=False):
    path = Path(path_str)
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a' if append else 'w'
    with path.open(mode, encoding='utf-8') as handle:
        handle.write(content)


def refresh_content_lock(ref, *, root=ROOT, check=False, get=None):
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import docs_source

    getter = get or docs_source.api
    inspection = docs_source.inspect_candidate(ref, get=getter)
    if inspection['status'] == 'review_required':
        return 2, inspection

    lock = inspection['proposed_lock']
    manifest_bytes = inspection['manifest_bytes']
    if hashlib.sha256(manifest_bytes).hexdigest() != lock['manifest_sha256']:
        raise ValueError('computed manifest digest does not match proposed lock')

    lock_bytes = format_lock(lock)
    verify_renovate_match(lock_bytes.decode('ascii'), lock, root / RENOVATE_REL)

    lock_path = root / LOCK_REL
    fixture_path = root / FIXTURE_REL
    current_lock_bytes = lock_path.read_bytes() if lock_path.is_file() else None
    current_fixture_bytes = fixture_path.read_bytes() if fixture_path.is_file() else None
    current_manifest_sha = None
    current_commit = None
    if current_lock_bytes is not None:
        try:
            current_lock = json.loads(current_lock_bytes.decode('utf-8'))
            if isinstance(current_lock, dict):
                current_manifest_sha = current_lock.get('manifest_sha256')
                current_commit = current_lock.get('commit')
        except (UnicodeDecodeError, json.JSONDecodeError):
            current_manifest_sha = None
            current_commit = None

    stale_files = []
    if current_lock_bytes != lock_bytes:
        stale_files.append(str(LOCK_REL))
    if current_fixture_bytes != manifest_bytes:
        stale_files.append(FIXTURE_REL.as_posix())

    report = {key: value for key, value in inspection.items() if key != 'manifest_bytes'}
    report['current_manifest_sha256'] = current_manifest_sha
    report['current_commit'] = current_commit
    report['stale_files'] = stale_files
    report['updated_files'] = []

    if not stale_files:
        report['status'] = 'synced'
        return 0, report
    if check:
        report['status'] = 'stale'
        return 1, report

    if str(LOCK_REL) in stale_files:
        atomic_write(lock_path, lock_bytes)
        report['updated_files'].append(str(LOCK_REL))
    if FIXTURE_REL.as_posix() in stale_files:
        atomic_write(fixture_path, manifest_bytes)
        report['updated_files'].append(FIXTURE_REL.as_posix())
    report['status'] = 'updated'
    return 0, report


def resolve_target(args, root, get=None):
    tools_dir = str(Path(__file__).resolve().parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import docs_source

    getter = get or docs_source.api
    if args.target:
        return args.target
    if args.latest:
        return docs_source.latest_release_tag(get=getter)
    lock_path = root / LOCK_REL
    if not lock_path.is_file():
        raise ValueError(f'missing {LOCK_REL}; pass --target vX.Y.Z or --latest')
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    if not isinstance(lock, dict) or lock.get('mode') != 'documentation-v1':
        raise ValueError(f'{LOCK_REL} is not a documentation-v1 lock; pass --target vX.Y.Z or --latest')
    target = lock.get('release_tag') or lock.get('commit')
    if not target:
        raise ValueError(f'{LOCK_REL} has neither release_tag nor commit; pass --target vX.Y.Z')
    return target


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=(
            'Check or refresh content.lock.json and tests/fixtures/documentation-v1-manifest.json '
            'from a verified immutable Living-Proof-Labs/.github release.'
        )
    )
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument('--from-lock', action='store_true',
                          help='Read release_tag (or commit) from content.lock.json.')
    selector.add_argument('--latest', action='store_true',
                          help='Use the latest published immutable Living-Proof-Labs/.github release.')
    selector.add_argument('--target', metavar='TAG_OR_COMMIT',
                          help='Use an explicit stable release tag (vX.Y.Z) or full commit SHA.')
    parser.add_argument('--check', action='store_true',
                        help='Verify without modifying files (exit 0 synced, 1 stale/error, 2 review required).')
    parser.add_argument('--root', default=str(ROOT),
                        help='Repository root directory (default: publisher root).')
    parser.add_argument('--report-json', metavar='PATH',
                        help='Write the structured JSON report to PATH.')
    parser.add_argument('--summary-md', metavar='PATH',
                        help='Write a human-readable Markdown summary to PATH.')
    parser.add_argument('--append-summary', action='store_true',
                        help='Append to --summary-md instead of overwriting it.')
    return parser.parse_args(argv)


def main(argv=None, get=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    root = Path(args.root).resolve()
    try:
        ref = resolve_target(args, root, get=get)
        code, report = refresh_content_lock(ref, root=root, check=args.check, get=get)
    except Exception as error:
        message = f'ERROR: {error}\nNext step: pass --target vX.Y.Z for a published immutable Living-Proof-Labs/.github release.\n'
        sys.stderr.write(message)
        if args.summary_md:
            write_text_output(
                args.summary_md,
                f'## Documentation content lock status\n\n- **Status:** `error`\n- **Detail:** {_md_code(error)}\n',
                append=args.append_summary,
            )
        return 1

    summary = render_summary(report)
    if args.report_json:
        write_text_output(args.report_json, json.dumps(report, indent=2, sort_keys=True) + '\n')
    if args.summary_md:
        write_text_output(args.summary_md, summary, append=args.append_summary)
    sys.stdout.write(summary)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
