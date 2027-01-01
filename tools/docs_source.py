# SPDX-License-Identifier: Apache-2.0
"""Acquire a docs-only projection through the canonical GitHub API, never checkout/code.

Transport evidence comes only from TLS-authenticated api.github.com responses.
The offline receipt is reviewable evidence, not a signature or a replacement for
that acquisition step. CI always reacquires it before the offline build.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from docs_payload import (APPROVED_PAGES, MODE, REPOSITORY, MAX_FILES, MAX_FILE_BYTES, MAX_PAYLOAD_BYTES,
                          MAX_TEXT_BYTES, hex_digest, inspect_site, payload_manifest, read_json, require,
                          safe_path, validate_lock, validate_markdown, validate_site, verify_payload)

WORKFLOW = '.github/workflows/verify.yml'
REQUIRED_JOBS = ('Repository directory tests', 'Organization docs preview (publisher build and checks)')
RECEIPT = '.docs-provenance.json'
MANIFEST = '.docs-manifest.json'
PREFIX = f'repos/{REPOSITORY}'


# Literal API prefix. Do not derive it from CONTENT_URL or another config value.
SOURCE_API = 'https://api.github.com/repos/Living-Proof-Labs/.github/'


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib copies Authorization onto the next request, including a
        # same-host redirect to another repository. Never build that request.
        raise ValueError('source API redirect refused')

    def http_error_302(self, req, fp, code, msg, headers):
        raise ValueError('source API redirect refused')

    http_error_300 = http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def allows_source_credential(url):
    """True only for the canonical Living-Proof-Labs/.github HTTPS API."""
    if not isinstance(url, str) or any(ord(char) < 32 or char in '\\#' for char in url):
        return False
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != 'api.github.com' or parts.username
            or parts.password or parts.fragment):
        return False
    if not parts.path.startswith('/repos/Living-Proof-Labs/.github/'):
        return False
    if any(char in parts.path for char in '%\\@'):
        return False
    segments = parts.path.split('/')
    return segments[0] == '' and all(segment not in ('', '.', '..') for segment in segments[1:])


def source_api_url(path):
    """Build one source API URL. Config and relative URLs cannot retarget it."""
    require(REPOSITORY == 'Living-Proof-Labs/.github', 'unexpected source API origin')
    require(isinstance(path, str) and path.startswith(PREFIX + '/'), 'unexpected source API origin')
    require('://' not in path and not path.startswith(('//', '/')), 'unexpected source API origin')
    require(all(32 <= ord(char) < 127 and char not in '\\#@' for char in path),
            'unexpected source API origin')
    url = 'https://api.github.com/' + path
    require(allows_source_credential(url), 'unexpected source API origin')
    require(urlsplit(url).geturl() == url, 'unexpected source API origin')
    return url


def source_credential():
    """Return the workflow github.token, never a personal token stored as GH_TOKEN."""
    token = os.environ.get('DOCS_SOURCE_TOKEN') or os.environ.get('GITHUB_TOKEN') or ''
    if token == '':
        return None
    require(token == token.strip() and all(32 < ord(char) < 127 for char in token),
            'invalid source credential')
    return token


def api(path, limit=4 * 1024 * 1024):
    url = source_api_url(path)
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'Living-Proof-Labs-docs-publisher',
               'X-GitHub-Api-Version': '2022-11-28'}
    # Authenticated read of the public canonical source. The workflow's built-in
    # github.token already has contents: read; this is not a new secret, personal
    # access token, or app key. It is attached only to
    # https://api.github.com/repos/Living-Proof-Labs/.github/ so the protected
    # lookup is not left on the anonymous quota. CONTENT_URL and every other
    # repository, host, or redirect stay unauthenticated, and redirects are refused
    # because urllib would copy Authorization onto the next request.
    token = source_credential()
    if token is not None:
        require(allows_source_credential(url), 'refusing to send source credential')
        headers['Authorization'] = 'Bearer ' + token
    request = Request(url, headers=headers)
    require(request.full_url == url and request.type == 'https' and request.host == 'api.github.com',
            'unexpected source API origin')
    if request.get_header('Authorization'):
        require(allows_source_credential(request.full_url), 'refusing to send source credential')
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        require(response.geturl() == url, 'source API redirect refused')
        data = response.read(limit + 1)
    require(len(data) <= limit, 'source API response exceeds limit')
    return json.loads(data)


def positive(value):
    return type(value) is int and value > 0


def verify_evidence(commit, evidence):
    """Validate API evidence, including attempt identity, not aggregate conclusion."""
    require(isinstance(evidence, dict) and set(evidence) == {'branch', 'comparison', 'run', 'jobs'},
            'missing or unexpected source evidence')
    branch, comparison, run, jobs = (evidence[k] for k in ('branch', 'comparison', 'run', 'jobs'))
    require(branch.get('name') == 'main' and branch.get('protected') is True,
            'source main must be protected')
    main_sha = branch.get('commit', {}).get('sha')
    require(hex_digest(main_sha, 40), 'invalid protected-main identity')
    require(comparison.get('status') in {'ahead', 'identical'}
            and comparison.get('merge_base_commit', {}).get('sha') == commit
            and comparison.get('base_commit', {}).get('sha') == commit,
            'source commit is not an ancestor of protected main')
    require(run.get('head_sha') == commit and run.get('head_branch') == 'main'
            and run.get('event') == 'push' and run.get('path') == WORKFLOW
            and run.get('repository', {}).get('full_name') == REPOSITORY
            and run.get('head_repository', {}).get('full_name') == REPOSITORY,
            'source run must be the canonical exact-main push workflow')
    require(run.get('status') == 'completed' and positive(run.get('id'))
            and positive(run.get('run_attempt')), 'source run incomplete or missing attempt')
    require(run.get('html_url') == f'https://github.com/{REPOSITORY}/actions/runs/{run["id"]}',
            'unexpected source run URL')
    require(isinstance(jobs, list) and len(jobs) <= 100, 'invalid source job evidence')
    for name in REQUIRED_JOBS:
        matches = [job for job in jobs if job.get('name') == name]
        require(len(matches) == 1, f'missing or ambiguous required source job: {name}')
        job = matches[0]
        require(job.get('status') == 'completed' and job.get('conclusion') == 'success'
                and job.get('head_sha') == commit and job.get('run_id') == run['id']
                and job.get('run_attempt') == run['run_attempt'] and positive(job.get('id')),
                f'failed, stale or mismatched required source job: {name}')
    return {'workflow': WORKFLOW, 'run_id': run['id'], 'run_attempt': run['run_attempt'],
            'url': run['html_url'], 'head_sha': commit, 'protected_main': main_sha,
            'jobs': [{'name': name, 'id': next(j['id'] for j in jobs if j['name'] == name)}
                     for name in REQUIRED_JOBS]}


def source_evidence(commit, get=api):
    require(hex_digest(commit, 40), 'source commit must be a full lowercase SHA')
    branch = get(PREFIX + '/branches/main')
    main_sha = branch.get('commit', {}).get('sha')
    require(hex_digest(main_sha, 40), 'invalid protected-main identity')
    # Equality proves ancestry without asking GitHub to compare a commit to itself.
    # For an older pin the independent comparison remains mandatory.
    comparison = ({'status': 'identical', 'base_commit': {'sha': commit},
                   'merge_base_commit': {'sha': commit}} if main_sha == commit
                  else get(PREFIX + f'/compare/{commit}...{main_sha}'))
    query = urlencode({'head_sha': commit, 'event': 'push', 'branch': 'main', 'per_page': 100})
    listing = get(PREFIX + '/actions/workflows/verify.yml/runs?' + query)
    runs = listing.get('workflow_runs', [])
    require(0 < listing.get('total_count', 0) == len(runs) <= 100, 'missing or truncated source runs')
    require(all(positive(run.get('id')) for run in runs), 'invalid source run IDs')
    # A failed/incomplete newer run cannot be hidden by an older success.
    require(len({run['id'] for run in runs}) == len(runs), 'duplicate source run IDs')
    # The canonical workflow-runs listing already contains full run identity and
    # current attempt. Validate that response; do not fetch the same run twice.
    run = max(runs, key=lambda value: value['id'])
    run_id = run['id']
    attempt = run.get('run_attempt')
    require(positive(attempt), 'missing source run attempt')
    listing = get(PREFIX + f'/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    jobs = listing.get('jobs', [])
    require(listing.get('total_count') == len(jobs) <= 100, 'truncated source job evidence')
    evidence = {'branch': branch, 'comparison': comparison, 'run': run, 'jobs': jobs}
    verify_evidence(commit, evidence)
    return evidence


def _fetch_tree(commit, get=api):
    require(hex_digest(commit, 40), 'source commit must be a full lowercase SHA')
    tree = get(PREFIX + f'/git/trees/{commit}?recursive=1')
    require(tree.get('truncated') is False, 'truncated source tree')
    entries = tree.get('tree')
    require(isinstance(entries, list), 'missing source tree')
    index = {entry['path']: entry for entry in entries}
    require(len(index) == len(entries), 'duplicate source tree paths')
    require('docs/media' not in index or index['docs/media'].get('type') == 'tree',
            'media root must be a tree, not a link or submodule')
    return index


def _read_blob(index, path, get=api, *, max_bytes=MAX_FILE_BYTES):
    entry = index.get(path, {})
    require(entry.get('type') == 'blob' and entry.get('mode') == '100644'
            and type(entry.get('size')) is int and 0 <= entry['size'] <= max_bytes
            and hex_digest(entry.get('sha'), 40), 'unsafe or missing source blob: ' + path)
    blob = get(PREFIX + '/git/blobs/' + entry['sha'], limit=max_bytes * 2)
    require(blob.get('encoding') == 'base64' and blob.get('sha') == entry['sha'],
            'invalid source blob encoding or identity')
    data = base64.b64decode(''.join(blob['content'].split()), validate=True)
    require(len(data) == entry['size'], 'source blob size mismatch')
    git_hash = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
    require(git_hash == entry['sha'], 'source blob object mismatch')
    return ('100644', data), entry['sha']


def _fetch_blobs_from_tree(index, site, sources, get=api):
    paths = sources | {'docs/site.json', 'docs/directory.json'}
    # Include every media entry; invalid modes/extensions must fail, not disappear.
    paths |= {path for path, entry in index.items()
              if path.startswith('docs/media/') and entry.get('type') != 'tree'}
    require(len(paths) <= MAX_FILES, 'too many source payload files')
    require(sum(index.get(path, {}).get('size', MAX_PAYLOAD_BYTES + 1) for path in paths)
            <= MAX_PAYLOAD_BYTES, 'source payload exceeds size limit')
    blobs = {'docs/site.json': site}
    for path in sorted(paths - {'docs/site.json'}):
        require(safe_path(path), 'unsafe source path')
        blobs[path], _ = _read_blob(index, path, get)
    return blobs


def fetch_blobs(commit, get=api):
    index = _fetch_tree(commit, get)
    site, _ = _read_blob(index, 'docs/site.json', get)
    sources = validate_site(read_json(site[1]))
    return _fetch_blobs_from_tree(index, site, sources, get)


def _validate_stable_release(release, expected_tag=None):
    from check_content_pin import TAG_PATTERN
    require(isinstance(release, dict), 'expected a published immutable source release')
    tag = release.get('tag_name')
    require(isinstance(tag, str) and TAG_PATTERN.fullmatch(tag), 'invalid stable source release tag')
    if expected_tag is not None:
        require(tag == expected_tag, 'invalid stable source release tag')
    published_at = release.get('published_at')
    require(release.get('immutable') is True
            and release.get('draft') is False and release.get('prerelease') is False
            and isinstance(published_at, str) and bool(published_at.strip()),
            'expected a published immutable source release')
    return tag


def latest_release_tag(get=api):
    release = get(PREFIX + '/releases/latest')
    return _validate_stable_release(release)


def release_commit(tag, get=api):
    from check_content_pin import TAG_PATTERN
    require(isinstance(tag, str) and TAG_PATTERN.fullmatch(tag), 'invalid stable source release tag')
    release = get(PREFIX + '/releases/tags/' + tag)
    _validate_stable_release(release, expected_tag=tag)
    ref = get(PREFIX + '/git/ref/tags/' + tag)
    require(ref.get('ref') == 'refs/tags/' + tag, 'unexpected release ref')
    obj = ref['object']
    if obj.get('type') == 'tag' and hex_digest(obj.get('sha'), 40):
        obj = get(PREFIX + '/git/tags/' + obj['sha'])['object']
    require(obj.get('type') == 'commit' and hex_digest(obj.get('sha'), 40), 'invalid release target')
    return obj['sha']


def verify_release(lock, get=api):
    if 'release_tag' in lock:
        require(release_commit(lock['release_tag'], get) == lock['commit'], 'source release commit mismatch')


def acquire(lock, target, get=api):
    validate_lock(lock)
    require(not os.environ.get('CONTENT_URL') and not os.environ.get('CONTENT_MAIN_REF'),
            'source overrides are not supported in documentation mode')
    target = Path(target)
    require(not target.exists() and not target.is_symlink(),
            'documentation projection already exists; select a new empty destination')
    evidence = source_evidence(lock['commit'], get)
    verify_release(lock, get)
    blobs = fetch_blobs(lock['commit'], get)
    manifest = verify_payload(lock, blobs)
    # Recheck after payload retrieval: fail on a newly started attempt or run.
    require(source_evidence(lock['commit'], get) == evidence, 'source evidence changed during acquisition')
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.docs-payload-', dir=target.parent))
    try:
        for path, (_, data) in blobs.items():
            file = temporary / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        (temporary / MANIFEST).write_bytes(manifest)
        (temporary / RECEIPT).write_text(json.dumps({'lock': lock, 'evidence': evidence}, sort_keys=True) + '\n')
        temporary.rename(target)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def projection_identity(lock, target):
    """Revalidate the exact acquired projection for the offline trusted build."""
    validate_lock(lock)
    target = Path(target)
    require(target.is_dir() and not target.is_symlink(), 'missing or linked projection')
    blobs = {}
    total = 0
    for path in target.rglob('*'):
        require(not path.is_symlink(), 'linked projection entry')
        if path.is_dir():
            continue
        require(path.is_file(), 'non-regular projection entry')
        relative = path.relative_to(target).as_posix()
        require(path.stat().st_size <= MAX_FILE_BYTES, 'projection file exceeds limit')
        if relative in {MANIFEST, RECEIPT}:
            require(path.stat().st_size <= MAX_TEXT_BYTES, 'projection metadata exceeds limit')
            continue
        total += path.stat().st_size
        require(total <= MAX_PAYLOAD_BYTES and len(blobs) < MAX_FILES, 'projection exceeds size limit')
        require(path.stat().st_mode & 0o111 == 0, 'executable projection entry')
        blobs[relative] = ('100644', path.read_bytes())
    manifest = verify_payload(lock, blobs)
    require((target / MANIFEST).read_bytes() == manifest, 'stored manifest differs from payload')
    receipt = read_json((target / RECEIPT).read_bytes())
    require(set(receipt) == {'lock', 'evidence'} and receipt['lock'] == lock, 'receipt lock mismatch')
    checks = verify_evidence(lock['commit'], receipt['evidence'])
    return {'mode': MODE, 'repository': REPOSITORY, 'commit': lock['commit'],
            'locked_commit': lock['commit'], 'tag': lock.get('release_tag'), 'locked_tag': lock.get('release_tag'),
            'manifest_sha256': lock['manifest_sha256'], 'manifest': json.loads(manifest),
            'source_checks': checks, 'pinned': True, 'dirty': False}


def candidate(ref, get=api):
    """Produce review material only; never update the lock or publication state."""
    tag = None if hex_digest(ref, 40) else ref
    commit = release_commit(tag, get) if tag else ref
    evidence = source_evidence(commit, get)
    manifest = payload_manifest(commit, fetch_blobs(commit, get))
    require(source_evidence(commit, get) == evidence, 'source evidence changed during acquisition')
    lock = {'mode': MODE, 'repository': REPOSITORY, 'commit': commit,
            'manifest_sha256': hashlib.sha256(manifest).hexdigest()}
    if tag:
        lock['release_tag'] = tag
    return {'proposed_lock': lock, 'manifest': json.loads(manifest), 'evidence': evidence}


def inspect_candidate(ref, get=api):
    """Inspect a candidate release and report unapproved pages without accepting them."""
    tag = None if hex_digest(ref, 40) else ref
    commit = release_commit(tag, get) if tag else ref
    evidence = source_evidence(commit, get)
    checks = verify_evidence(commit, evidence)
    index = _fetch_tree(commit, get)
    site_blob, _ = _read_blob(index, 'docs/site.json', get)
    site = read_json(site_blob[1])
    declared_sources, unapproved = inspect_site(site)
    removed_approved = sorted(APPROVED_PAGES - declared_sources)
    if unapproved:
        new_pages = []
        total_bytes = 0
        for page in unapproved:
            entry = dict(page)
            try:
                meta = index.get(page['source'], {})
                if type(meta.get('size')) is int and meta['size'] > MAX_TEXT_BYTES:
                    raise ValueError('text input exceeds size limit')
                if type(meta.get('size')) is int and total_bytes + meta['size'] > MAX_PAYLOAD_BYTES:
                    raise ValueError('payload exceeds size limit')
                (_, data), git_sha = _read_blob(index, page['source'], get, max_bytes=MAX_TEXT_BYTES)
                total_bytes += len(data)
                entry['size'] = len(data)
                entry['git_sha'] = git_sha
                entry['sha256'] = hashlib.sha256(data).hexdigest()
                require(len(data) <= MAX_TEXT_BYTES, 'text input exceeds size limit')
                require('\x00' not in data.decode('utf-8'), 'NUL in text input')
                validate_markdown(data)
            except (UnicodeDecodeError, ValueError) as error:
                entry['validation_error'] = str(error)
            new_pages.append(entry)
        require(source_evidence(commit, get) == evidence, 'source evidence changed during acquisition')
        return {
            'status': 'review_required',
            'repository': REPOSITORY,
            'commit': commit,
            'release_tag': tag,
            'evidence': evidence,
            'source_checks': checks,
            'new_pages': new_pages,
            'removed_approved_pages': removed_approved,
            'proposed_approved_pages': sorted(
                APPROVED_PAGES | {page['source'] for page in new_pages if not page.get('validation_error')}
            ),
        }
    sources = validate_site(site)
    blobs = _fetch_blobs_from_tree(index, site_blob, sources, get)
    manifest = payload_manifest(commit, blobs)
    require(source_evidence(commit, get) == evidence, 'source evidence changed during acquisition')
    lock = {'mode': MODE, 'repository': REPOSITORY, 'commit': commit,
            'manifest_sha256': hashlib.sha256(manifest).hexdigest()}
    if tag:
        lock['release_tag'] = tag
    return {
        'status': 'ready',
        'repository': REPOSITORY,
        'commit': commit,
        'release_tag': tag,
        'proposed_lock': lock,
        'manifest': json.loads(manifest),
        'manifest_bytes': manifest,
        'evidence': evidence,
        'source_checks': checks,
        'new_pages': [],
        'removed_approved_pages': removed_approved,
    }


if __name__ == '__main__':
    require(len(sys.argv) == 2, 'usage: docs_source.py SOURCE_COMMIT_OR_RELEASE_TAG (prints review material only)')
    print(json.dumps(candidate(sys.argv[1]), indent=2, sort_keys=True))
