# SPDX-License-Identifier: Apache-2.0
"""The live site is checked after every deploy, against the lock that was deployed.

Vera did this by hand after each re-pin: the live build.json must name this commit,
the publisher version just built and the content commit and manifest digest in
content.lock.json. The job calls the shared action of the organization .github
repository by a released tag, so a skipped or stale deploy cannot stay green.
"""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'docs.yml'


def job():
    return yaml.safe_load(WORKFLOW.read_text())['jobs']['post-deploy-check']


class PostDeployCheckTests(unittest.TestCase):
    def test_the_job_follows_the_deploy_on_every_published_main_push(self):
        spec = job()
        self.assertEqual(set(spec['needs']), {'build', 'release', 'deploy'})
        condition = ' '.join(spec['if'].split())
        self.assertTrue(condition.startswith('!cancelled() && '))
        self.assertIn("github.event_name == 'push'", condition)
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertIn("needs.release.outputs.published == 'true'", condition)

    def test_a_skipped_or_failed_deploy_fails_the_job(self):
        first = job()['steps'][0]
        self.assertEqual(first['run'], 'test "$DEPLOY_RESULT" = success')
        self.assertEqual(first['env']['DEPLOY_RESULT'], '${{ needs.deploy.result }}')

    def test_the_job_is_read_only_and_uses_no_secret(self):
        spec = job()
        self.assertEqual(spec['permissions'], {'contents': 'read'})
        self.assertNotIn('continue-on-error', spec)
        self.assertTrue(all('continue-on-error' not in step for step in spec['steps']))
        self.assertNotIn('secrets.', str(spec))

    def test_the_shared_action_is_called_by_a_released_tag_in_live_mode(self):
        step = job()['steps'][-1]
        self.assertRegex(step['uses'], r'^Living-Proof-Labs/\.github/actions/post-release-check@v[0-9]+\.[0-9]+\.[0-9]+$')
        self.assertEqual(step['with']['mode'], 'live')
        self.assertEqual(step['with']['commit'], '${{ github.sha }}')
        self.assertEqual(step['with']['manual-url'], 'https://docs.livingprooflabs.com/')

    def test_the_live_build_must_match_the_commit_version_and_content_lock(self):
        step = job()['steps'][-1]
        expected = dict(line.split('=', 1) for line in step['with']['expect'].split('\n') if line)
        self.assertEqual(
            expected,
            {
                'source_commit': '{commit}',
                'publisher.version': '${{ needs.build.outputs.artifact-version }}',
                'content.commit': '${{ steps.lock.outputs.commit }}',
                'content.locked_commit': '${{ steps.lock.outputs.commit }}',
                'content.manifest_sha256': '${{ steps.lock.outputs.manifest }}',
            },
        )

    def test_the_expected_pin_is_read_from_content_lock_json_at_the_deployed_commit(self):
        steps = job()['steps']
        checkout = next(step for step in steps if str(step.get('uses', '')).startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['ref'], '${{ github.sha }}')
        self.assertIs(checkout['with']['persist-credentials'], False)
        script = next(step for step in steps if step.get('id') == 'lock')['run']
        self.assertIn('jq -er .commit content.lock.json', script)
        self.assertIn('jq -er .manifest_sha256 content.lock.json', script)

    def test_the_content_lock_has_the_fields_the_check_reads(self):
        import json

        lock = json.loads((ROOT / 'content.lock.json').read_text())
        self.assertRegex(lock['commit'], r'^[0-9a-f]{40}$')
        self.assertRegex(lock['manifest_sha256'], r'^[0-9a-f]{64}$')

    def test_the_deploy_job_still_ends_at_the_deployment_so_this_job_is_what_checks_it(self):
        deploy = yaml.safe_load(WORKFLOW.read_text())['jobs']['deploy']
        self.assertEqual(deploy['steps'][-1]['uses'], './.github/actions/deploy-pages')
        action = yaml.safe_load((ROOT / '.github/actions/deploy-pages/action.yml').read_text())
        legacy_retry = next(step for step in action['runs']['steps'] if step.get('id') == 'deploy_retry')
        self.assertTrue(re.match(r'actions/deploy-pages@', legacy_retry['uses']))
        exact = next(step for step in action['runs']['steps'] if step.get('id') == 'artifact_deploy')
        self.assertEqual(exact['if'], "inputs.artifact_id != ''")
        self.assertIn('identity.py', exact['run'])

    def test_the_job_also_verifies_workflow_dispatch_delivery_retries(self):
        spec = job()
        condition = ' '.join(spec['if'].split())
        self.assertEqual(
            condition,
            "!cancelled() && github.ref == 'refs/heads/main' && "
            "((github.event_name == 'push' && needs.release.outputs.published == 'true') || "
            "(github.event_name == 'workflow_dispatch' && inputs.release_tag != ''))",
        )
        deploy_if = ' '.join(yaml.safe_load(WORKFLOW.read_text())['jobs']['deploy']['if'].split())
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.release_tag != ''", deploy_if)

    def test_release_action_pins_match_and_include_fetch_replay_fix(self):
        matches = re.findall(
            r'uses:\s+Living-Proof-Labs/release-action/[^\s@]+@([0-9a-f]{40})\s+#\s+v(\d+\.\d+\.\d+)',
            WORKFLOW.read_text(),
        )
        self.assertEqual(len(matches), 2)
        shas = {sha for sha, _ in matches}
        versions = {tuple(int(part) for part in ver.split('.')) for _, ver in matches}
        self.assertEqual(len(shas), 1)
        self.assertEqual(len(versions), 1)
        self.assertGreaterEqual(next(iter(versions)), (1, 5, 10))


if __name__ == '__main__':
    unittest.main()
