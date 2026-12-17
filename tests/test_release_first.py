# SPDX-License-Identifier: Apache-2.0
"""Release-first on main (#135): verify gates `release`, then the versioned build follows it.

collaboration-guidelines docs/releases.md L99-103: verification gates `release`,
`release` tags `main` first, and every job that builds, packages, or deploys a
versioned artifact on `main` depends on `release` and receives its `version`,
`git-tag`, and `commit` outputs. A main push therefore runs an unversioned
`verify` (the development label, nothing sealed) before `release`, and `build`
and `deploy` run after it. Pull requests keep their candidate preview build.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import build_docs
from test_artifact import RUN, SHA
from test_publisher_release_identity import documentation_receipt

WORKFLOW = ROOT / '.github' / 'workflows' / 'docs.yml'
PUBLISHED_AT_THIS_COMMIT = (
    "needs.release.result == 'success'",
    "needs.release.outputs.published == 'true'",
    "needs.release.outputs.version != ''",
    "needs.release.outputs.git-tag == format('v{0}', needs.release.outputs.version)",
    'needs.release.outputs.commit == github.sha',
)


def jobs():
    return yaml.safe_load(WORKFLOW.read_text())['jobs']


def needs(job):
    value = job.get('needs', [])
    return {value} if isinstance(value, str) else set(value)


class ReleaseFirstGraph(unittest.TestCase):
    def test_main_push_verifies_without_a_version_and_seals_nothing(self):
        verify = jobs()['verify']
        self.assertIn("github.event_name == 'push'", verify['if'])
        self.assertIn("github.ref == 'refs/heads/main'", verify['if'])
        self.assertEqual(verify['env'], {'PUBLISHER_SHA': '${{ github.sha }}',
                                         'PUBLISHER_BUILD': 'development'})
        runs = [step.get('run', '') for step in verify['steps']]
        self.assertEqual(sum('task verify' in run for run in runs), 1)
        docker = next(run for run in runs if 'task verify' in run)
        self.assertRegex(
            docker,
            r'ghcr\.io/living-proof-labs/browser-development:(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)@sha256:[0-9a-f]{64}',
        )
        self.assertIn('-e PUBLISHER_BUILD', docker)
        self.assertIn('--network none', docker)
        text = json.dumps(verify)
        for term in ('PUBLISHER_VERSION', 'semver-version', 'needs.', 'check_artifact.py seal',
                     'upload-artifact'):
            self.assertNotIn(term, text)

    def test_verify_gates_the_release_and_the_build_does_not(self):
        release = jobs()['release']
        self.assertEqual(needs(release), {'verify'})
        self.assertIn("needs.verify.result == 'success'", release['if'])
        self.assertNotIn('needs.build', json.dumps(release))
        self.assertNotIn('needs.version', json.dumps(release))
        writer = next(s for s in release['steps'] if 'semantic-release@' in s.get('uses', ''))
        self.assertEqual(writer['with'], {'token': '${{ github.token }}'})

    def test_no_forecast_runs_on_a_main_push(self):
        # collaboration-guidelines docs/releases.md L176-180: no forecast before `release`.
        version = jobs()['version']
        self.assertEqual(version['if'],
                         "(github.event_name == 'pull_request' && github.base_ref == 'main') || "
                         "(github.ref == 'refs/heads/main' && github.event_name == 'workflow_dispatch')")
        build = jobs()['build']
        plan = next(s for s in build['steps'] if 'check-plan' in s.get('run', ''))
        # The plan exists only for pull requests and the workflow_dispatch replay.
        self.assertEqual(plan['if'], "github.event_name != 'push'")
        self.assertEqual(plan['env']['PLAN_RUN_ID'], '${{ needs.version.outputs.run-id }}')
        self.assertIn("(github.event_name != 'push' && needs.version.result == 'success')", build['if'])

    def test_the_versioned_build_follows_the_release_on_a_main_push(self):
        build = jobs()['build']
        self.assertEqual(needs(build), {'version', 'release'})
        for condition in PUBLISHED_AT_THIS_COMMIT:
            self.assertIn(condition, build['if'])
        self.assertEqual(build['env'], {
            'PUBLISHER_SHA': "${{ github.event_name == 'push' && needs.release.outputs.commit "
                             "|| needs.version.outputs.commit }}",
            'PUBLISHER_VERSION': "${{ github.event_name == 'push' && needs.release.outputs.version "
                                 "|| needs.version.outputs.semver-version }}",
        })

    def test_pull_request_transport_still_runs_although_release_is_skipped(self):
        # `build` needs `release`, which a pull request skips. Without a status function
        # the skip propagates and the gate sees verify-transport skipped.
        transport = jobs()['verify-transport']
        self.assertTrue(transport['if'].startswith("!cancelled() && needs.build.result == 'success'"))
        self.assertIn("github.event_name == 'pull_request'", transport['if'])

    def test_the_deploy_uses_the_build_made_after_the_release(self):
        deploy = jobs()['deploy']
        self.assertEqual(needs(deploy), {'version', 'build', 'release'})
        for condition in PUBLISHED_AT_THIS_COMMIT:
            self.assertIn(condition, deploy['if'])
        self.assertIn('needs.build.outputs.artifact-version == needs.release.outputs.version', deploy['if'])
        self.assertIn('needs.build.outputs.artifact-commit == needs.release.outputs.commit', deploy['if'])

    def test_the_gate_includes_verify_and_allows_the_expected_skips(self):
        gate = jobs()['verification-gate']
        self.assertIn('verify', needs(gate))
        allowed = json.loads(gate['env']['ALLOWED_SKIPS'])
        self.assertEqual(set(allowed['push']), {'version', 'build', 'verify-transport'})
        self.assertEqual(set(allowed['pull_request']), {'verify'})
        self.assertIn('verify', allowed['merge_group'])
        self.assertIn('verify', allowed['workflow_dispatch'])


class DevelopmentBuild(unittest.TestCase):
    """`PUBLISHER_BUILD=development` builds a CI site labelled development, with no version."""

    def build(self, work, env):
        content = work / 'content'
        (content / 'docs').mkdir(parents=True)
        (content / 'docs/index.md').write_text('# Docs\n')
        (content / 'docs/directory.json').write_text('{"manuals": [], "projects": []}')
        (content / 'docs/site.json').write_text(json.dumps({
            'pages': [{'source': 'docs/index.md', 'path': 'index.md', 'title': 'Docs',
                       'license': 'Apache-2.0'}],
            'directory': 'docs/directory.json',
        }))
        lock = json.loads((ROOT / 'content.lock.json').read_text())
        if lock.get('mode') == 'documentation-v1':
            pinned, receipt = documentation_receipt(lock)
            (content / '.docs-provenance.json').write_text(json.dumps(receipt) + '\n')
        else:
            pinned = dict(lock, locked_commit=lock['commit'], locked_tag=lock['tag'],
                          pinned=True, dirty=False)

        def command(*args, **_kwargs):
            return {('git', 'rev-parse', 'HEAD'): SHA,
                    ('git', 'status', '--porcelain', '--untracked-files=normal'): '',
                    ('git', 'tag', '--points-at', 'HEAD'): '',
                    ('task', '--list', '--json'): '{"tasks": []}'}[args]

        def render(_args, **_kwargs):
            stage = build_docs.STAGE
            (stage / 'site').mkdir()
            for path in (stage / 'source').iterdir():
                if path.suffix in {'.json', '.md'}:
                    dest = path.name if path.suffix == '.json' else f'{path.stem}.html'
                    (stage / 'site' / dest).write_bytes(path.read_bytes())

        site = work / 'artifact/site'
        base = {'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ID': RUN, 'GITHUB_RUN_ATTEMPT': '1',
                'PUBLISHER_SHA': SHA, 'PUBLISHER_VERSION': '', 'PUBLISHER_BUILD': ''}
        with patch.dict(os.environ, base | env), \
             patch.object(build_docs, 'STAGE', work / 'stage'), patch.object(build_docs, 'SITE', site), \
             patch.object(build_docs, 'content_identity', return_value=(content, dict(pinned))), \
             patch.object(build_docs, 'command', side_effect=command), \
             patch.object(build_docs, 'brand_css', return_value=b'/* fixture */'), \
             patch.object(build_docs, 'installed_zensical', return_value=('zensical', '0.1.1')), \
             patch.object(build_docs.subprocess, 'run', side_effect=render):
            build_docs.main()
        return site

    def test_development_build_in_ci_has_no_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = self.build(Path(tmp), {'PUBLISHER_BUILD': 'development'})
            built = json.loads((site / 'build.json').read_text())
            self.assertNotIn('version', built['publisher'])
            self.assertEqual(built['publisher']['commit'], SHA)
            self.assertIn('Docs: development', (site / 'index.html').read_text())

    def test_development_build_refuses_a_version(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            self.build(Path(tmp), {'PUBLISHER_BUILD': 'development', 'PUBLISHER_VERSION': '1.2.3'})

    def test_development_build_still_requires_the_exact_publisher_commit(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            self.build(Path(tmp), {'PUBLISHER_BUILD': 'development', 'PUBLISHER_SHA': 'e' * 40})

    def test_ci_without_a_version_or_development_mode_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            self.build(Path(tmp), {})

    def test_an_unknown_build_mode_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            self.build(Path(tmp), {'PUBLISHER_BUILD': 'preview'})


if __name__ == '__main__':
    unittest.main()
