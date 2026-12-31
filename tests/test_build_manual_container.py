# SPDX-License-Identifier: Apache-2.0
"""Exercise the build-manual container runner against a fake Docker CLI."""
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / '.github/actions/build-manual/container_run.py'

FAKE_DOCKER = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['FAKE_DOCKER_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:1] == ['info'] and os.environ.get('FAKE_DOCKER_DOWN'):
    sys.exit(1)
'''


def load_runner():
    spec = importlib.util.spec_from_file_location('container_run', RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContainerRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.bin = base / 'bin'
        self.bin.mkdir()
        docker = self.bin / 'docker'
        docker.write_text(FAKE_DOCKER)
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        self.log = base / 'docker.log'
        self.workspace = base / 'workspace'
        self.workspace.mkdir()
        action = base / 'repo/.github/actions/build-manual'
        action.mkdir(parents=True)
        self.action = action
        self.runner_temp = base / 'temp'
        self.runner_temp.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra):
        env = dict(os.environ)
        env.update({
            'PATH': f"{self.bin}:{env['PATH']}",
            'FAKE_DOCKER_LOG': str(self.log),
            'GITHUB_WORKSPACE': str(self.workspace),
            'ACTION_PATH': str(self.action),
            'RUNNER_TEMP': str(self.runner_temp),
            'GITHUB_RUN_ID': '42',
            'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_JOB': 'publish',
        })
        env.update(extra)
        return env

    def calls(self):
        import json
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def runner(self, *args, **extra):
        return subprocess.run(
            [sys.executable, str(RUNNER), *args],
            env=self.env(**extra), capture_output=True, text=True,
        )

    def test_manual_steps_share_one_pinned_container_and_receive_step_env(self):
        self.assertEqual(self.runner('start').returncode, 0)
        started = [c for c in self.calls() if c[:2] == ['run', '-d']]
        self.assertEqual(len(started), 1)
        self.assertIn(load_runner().IMAGE, started[0])
        self.assertIn('@sha256:', load_runner().IMAGE)
        mounts = [started[0][i + 1] for i, a in enumerate(started[0]) if a == '-v']
        self.assertIn(f'{self.workspace}:{self.workspace}', mounts)

        result = self.runner('run', 'task', 'manual:verify', MANUAL_VERSION='1.2.3', SOURCE_COMMIT='abc')
        self.assertEqual(result.returncode, 0, result.stderr)
        execute = [c for c in self.calls() if c[0] == 'exec']
        safe = [c for c in execute if 'safe.directory' in c]
        self.assertEqual(len(safe), 1)
        self.assertEqual(safe[0][-1], str(self.workspace))
        execute = [c for c in execute if 'safe.directory' not in c]
        self.assertEqual(len(execute), 1)
        self.assertEqual(execute[0][execute[0].index('--name') + 1] if '--name' in execute[0] else started[0][started[0].index('--name') + 1],
                         'livingproof-build-manual-42-1-publish')
        self.assertIn('livingproof-build-manual-42-1-publish', execute[0])
        env_file = Path(execute[0][execute[0].index('--env-file') + 1])
        env_text = env_file.read_text()
        self.assertIn('MANUAL_VERSION=1.2.3\n', env_text)
        self.assertIn('SOURCE_COMMIT=abc\n', env_text)
        self.assertNotIn('\nPATH=', '\n' + env_text)
        self.assertEqual(execute[0][-3:-1], ['bash', '-c'])
        self.assertIn('task manual:verify', execute[0][-1])
        self.assertIn('MANUAL_BROWSER_PATH', execute[0][-1])

        self.assertEqual(self.runner('stop').returncode, 0)
        self.assertIn(['rm', '-f', 'livingproof-build-manual-42-1-publish'], self.calls())

    def test_run_before_start_fails(self):
        result = self.runner('run', 'task', 'manual:setup')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls() if c[0] == 'exec'])

    def test_missing_docker_fails_start_unless_the_job_is_already_containerised(self):
        empty = Path(self.tmp.name) / 'empty-bin'
        empty.mkdir()
        result = self.runner('start', PATH=str(empty))
        mode_file = self.runner_temp / 'livingproof-build-manual' / 'mode'
        if load_runner().inside_container():
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(mode_file.read_text().strip(), 'job-container')
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(mode_file.exists())


if __name__ == '__main__':
    unittest.main()
