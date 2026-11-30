# SPDX-License-Identifier: Apache-2.0
"""Release-first parity and containment (#135, PR 137 verification).

The unversioned main `verify` job and the pull request `build` must run the same
verification, so a pull request still gets the checks that gate `release`. Only the
post-release `build` may produce the artifact that `deploy` publishes; the
development build in `verify` must never reach Pages.
"""
import json
from pathlib import Path
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'docs.yml'
REVIEW_ARTIFACT = 'root-documentation-review-${{ github.run_attempt }}'
SHARED_SETUP = (
    'Acquire and verify the reviewed content source',
    'Fetch the pinned docs brand and check its tag and sha256',
    'Build locked documentation environment',
)


def jobs():
    return yaml.safe_load(WORKFLOW.read_text())['jobs']


def needs(job):
    value = job.get('needs', [])
    return {value} if isinstance(value, str) else set(value)


def step(job, name):
    return next(s for s in job['steps'] if s.get('name') == name)


def task_verify(job):
    return next(s['run'] for s in job['steps'] if 'root-docs task verify' in s.get('run', ''))


class VerifyMatchesPullRequestBuild(unittest.TestCase):
    def test_setup_steps_are_identical(self):
        verify, build = jobs()['verify'], jobs()['build']
        for name in SHARED_SETUP:
            self.assertEqual(step(verify, name).get('run'), step(build, name).get('run'), name)
            self.assertEqual(step(verify, name).get('env'), step(build, name).get('env'), name)

    def test_task_verify_differs_only_in_the_version_label(self):
        verify, build = jobs()['verify'], jobs()['build']
        self.assertEqual(task_verify(verify).replace('-e PUBLISHER_BUILD', '-e PUBLISHER_VERSION'),
                         task_verify(build))

    def test_both_check_out_the_exact_commit_with_full_history(self):
        verify, build = jobs()['verify'], jobs()['build']
        checkout = [next(s for s in j['steps'] if 'actions/checkout' in s.get('uses', ''))
                    for j in (verify, build)]
        self.assertEqual(checkout[0]['uses'], checkout[1]['uses'])
        self.assertEqual(checkout[0]['with']['fetch-depth'], 0)
        self.assertEqual(checkout[0]['with']['ref'], '${{ github.sha }}')


class DevelopmentBuildNeverDeploys(unittest.TestCase):
    def test_only_build_uploads_the_review_artifact(self):
        uploaders = {name for name, job in jobs().items() for s in job.get('steps', [])
                     if 'actions/upload-artifact' in s.get('uses', '')
                     and s.get('with', {}).get('name') == REVIEW_ARTIFACT}
        self.assertEqual(uploaders, {'build'})

    def test_every_consumer_of_the_review_artifact_needs_build_not_verify(self):
        consumers = {name for name, job in jobs().items() for s in job.get('steps', [])
                     if 'actions/download-artifact' in s.get('uses', '')
                     and s.get('with', {}).get('name') == REVIEW_ARTIFACT}
        self.assertEqual(consumers, {'verify-transport', 'deploy'})
        for name in consumers:
            self.assertIn('build', needs(jobs()[name]), name)
            self.assertNotIn('verify', needs(jobs()[name]), name)

    def test_verify_exposes_no_outputs_and_deploy_reads_none_from_it(self):
        self.assertNotIn('outputs', jobs()['verify'])
        for name, job in jobs().items():
            self.assertNotIn('needs.verify.outputs', json.dumps(job), name)


if __name__ == '__main__':
    unittest.main()
