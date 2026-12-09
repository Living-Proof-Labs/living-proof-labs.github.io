# SPDX-License-Identifier: Apache-2.0
"""Publish a separately versioned theme from the verified protected site release."""
import json
import os
import re
import subprocess


MARKER = 'brand/docs/VERSION'
ASSETS = {'action.yml', 'brand/docs/brand.css'}
SEMVER = re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)')


def version(value):
    if not SEMVER.fullmatch(value):
        raise ValueError(f'invalid theme version: {value!r}')
    return tuple(map(int, value.split('.')))


def candidate(changed, previous, current):
    number = version(current)
    if MARKER not in changed:
        if ASSETS & changed:
            raise ValueError('theme API or CSS changed without a version bump')
        return None
    if previous is not None and (number <= version(previous) or not ASSETS & changed):
        raise ValueError('a theme bump must increase its version and change the action or CSS')
    return 'docs-theme-v' + current


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def api(path, payload=None):
    cmd = ['gh', 'api', 'repos/' + os.environ['GITHUB_REPOSITORY'] + '/' + path]
    if payload is not None:
        cmd += ['--method', 'POST', '--input', '-']
    return json.loads(subprocess.check_output(cmd, text=True, input=json.dumps(payload) if payload else None))


def verify_release(tag, sha):
    release = api('releases/tags/' + tag)
    if (release['tag_name'] != tag or release['immutable'] is not True or release['draft']
            or release['prerelease'] or api('commits/' + tag)['sha'] != sha):
        raise ValueError(f'{tag} must be a stable immutable release at {sha}')


def publish(tag, sha, site_tag):
    if api('commits/main')['sha'] != sha:
        raise ValueError('protected main advanced before theme publication')
    verify_release(site_tag, sha)
    if api('releases/latest')['tag_name'] != site_tag:
        raise ValueError('site release is no longer latest')
    ref = 'refs/tags/' + tag
    matches = api('git/matching-refs/tags/' + tag)
    for item in matches:
        if item['ref'] == ref:
            if item['object']['type'] != 'commit' or item['object']['sha'] != sha:
                raise ValueError(f'{ref} already points elsewhere')
            verify_release(tag, sha)
            return
    # Reserve the exact commit before publishing. The create-only API rejects a race.
    api('git/refs', {'ref': ref, 'sha': sha})
    api('releases', {'tag_name': tag, 'target_commitish': sha, 'name': tag, 'make_latest': 'false'})
    verify_release(tag, sha)
    if api('releases/latest')['tag_name'] != site_tag:
        raise ValueError('latest release changed during theme publication')


def main():
    sha = os.environ['GITHUB_SHA']
    if git('rev-parse', 'HEAD') != sha:
        raise ValueError('checkout differs from the verified publisher commit')
    parent = sha + '^1'
    changed = set(git('diff', '--name-only', parent, sha).splitlines())
    previous = git('show', f'{parent}:{MARKER}') if git('ls-tree', parent, '--', MARKER) else None
    tag = candidate(changed, previous, git('show', f'{sha}:{MARKER}'))
    if tag:
        publish(tag, sha, os.environ['SITE_TAG'])
    else:
        print('Theme unchanged')


if __name__ == '__main__':
    main()
