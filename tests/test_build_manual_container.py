# SPDX-License-Identifier: Apache-2.0
"""Exercise the build-manual container runner against a fake Docker CLI."""
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ACTION_YML = ROOT / '.github/actions/build-manual/action.yml'
RUNNER = ROOT / '.github/actions/build-manual/container_run.py'

FAKE_DOCKER = '''#!/usr/bin/env python3
import json, os, stat, sys
from pathlib import Path
args = sys.argv[1:]
entry = {'args': args}
if '--env-file' in args:
    env_path = Path(args[args.index('--env-file') + 1])
    entry['env_file'] = str(env_path)
    entry['env_mode'] = oct(stat.S_IMODE(env_path.lstat().st_mode))
    entry['state_mode'] = oct(stat.S_IMODE(env_path.parent.lstat().st_mode))
    entry['env_text'] = env_path.read_text(encoding='utf-8')
with open(os.environ['FAKE_DOCKER_LOG'], 'a', encoding='utf-8') as log:
    log.write(json.dumps(entry) + '\\n')
if args[:1] == ['info'] and os.environ.get('FAKE_DOCKER_DOWN'):
    sys.exit(1)
if args[:2] == ['run', '-d'] and os.environ.get('FAKE_DOCKER_RUN_FAIL'):
    sys.exit(125)
if args[:1] == ['exec'] and 'safe.directory' in args and os.environ.get('FAKE_DOCKER_SAFE_DIR_FAIL'):
    sys.exit(128)
if args[:1] == ['exec'] and args[2:4] == ['python3', '-c'] and len(args) > 4 and 'os.chown' in args[4] and os.environ.get('FAKE_DOCKER_RECLAIM_FAIL'):
    sys.exit(int(os.environ['FAKE_DOCKER_RECLAIM_FAIL']))
if args[:1] == ['exec'] and '--env-file' in args and os.environ.get('FAKE_DOCKER_EXEC_FAIL'):
    sys.exit(int(os.environ['FAKE_DOCKER_EXEC_FAIL']))
'''


def load_runner():
    spec = importlib.util.spec_from_file_location('container_run', RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def is_reclaim_call(args):
    return args[:1] == ['exec'] and args[2:4] == ['python3', '-c'] and len(args) > 4 and 'os.chown' in args[4]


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
        self.state_dir = self.runner_temp / 'livingproof-build-manual'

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

    def entries(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]

    def calls(self):
        return [entry['args'] for entry in self.entries()]

    def runner(self, *args, **extra):
        return subprocess.run(
            [sys.executable, str(RUNNER), *args],
            env=self.env(**extra), capture_output=True, text=True,
        )

    def synthetic_secrets(self):
        return {
            'SYNTHETIC_SECRET_SENTINEL': 'synthetic-not-a-real-secret-value',
            'GH_TOKEN': 'synthetic-gh-token-placeholder',
            'GITHUB_TOKEN': 'synthetic-github-token-placeholder',
            'ACTIONS_RUNTIME_TOKEN': 'synthetic-runtime-token-placeholder',
            'AWS_SECRET_ACCESS_KEY': 'synthetic-aws-secret-placeholder',
        }

    def test_manual_steps_share_one_pinned_container_with_allowlisted_private_env(self):
        self.assertEqual(self.runner('start').returncode, 0)
        self.assertEqual(oct(stat.S_IMODE(self.state_dir.lstat().st_mode)), '0o700')
        mode_file = self.state_dir / 'mode'
        self.assertEqual(oct(stat.S_IMODE(mode_file.lstat().st_mode)), '0o600')

        started = [c for c in self.calls() if c[:2] == ['run', '-d']]
        self.assertEqual(len(started), 1)
        self.assertIn(load_runner().IMAGE, started[0])
        self.assertIn('@sha256:', load_runner().IMAGE)
        mounts = [started[0][i + 1] for i, a in enumerate(started[0]) if a == '-v']
        action_root = self.action.resolve().parents[2]
        self.assertEqual(mounts, [f'{self.workspace}:{self.workspace}', f'{action_root}:{action_root}:ro'])
        self.assertFalse(any(str(self.runner_temp) in mount for mount in mounts))

        result = self.runner(
            'run', 'task', 'manual:verify',
            MANUAL_VERSION='1.2.3',
            SOURCE_COMMIT='abc',
            MANUAL_STATIC_DIRS='["docs/reports"]',
            MANUAL_BRAND_STAGED='/tmp/brand.css',
            **self.synthetic_secrets(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        exec_entries = [e for e in self.entries() if e['args'][0] == 'exec']
        safe = [e['args'] for e in exec_entries if 'safe.directory' in e['args']]
        self.assertEqual(len(safe), 1)
        self.assertEqual(safe[0][-1], str(self.workspace))
        run_entries = [e for e in exec_entries if '--env-file' in e['args']]
        self.assertEqual(len(run_entries), 1)
        reclaim_entries = [e for e in exec_entries if is_reclaim_call(e['args'])]
        if os.getuid() == 0:
            self.assertEqual(len(reclaim_entries), 0)
        else:
            self.assertEqual(len(reclaim_entries), 1)
            self.assertEqual(reclaim_entries[0]['args'][-2:], [str(self.workspace), str(os.getuid())])
            self.assertEqual(reclaim_entries[0]['args'][2:4], ['python3', '-c'])

        entry = run_entries[0]
        self.assertIn('livingproof-build-manual-42-1-publish', entry['args'])
        self.assertEqual(entry['state_mode'], '0o700')
        self.assertEqual(entry['env_mode'], '0o600')

        env_text = entry['env_text']
        env_map = dict(line.split('=', 1) for line in env_text.splitlines() if line)
        self.assertLessEqual(set(env_map), load_runner().ALLOWED_ENV_VARS)
        self.assertEqual(env_map['MANUAL_VERSION'], '1.2.3')
        self.assertEqual(env_map['SOURCE_COMMIT'], 'abc')
        self.assertEqual(env_map['MANUAL_STATIC_DIRS'], '["docs/reports"]')
        self.assertEqual(env_map['MANUAL_BRAND_STAGED'], '/tmp/brand.css')
        self.assertEqual(env_map['GITHUB_RUN_ID'], '42')
        self.assertEqual(env_map['GITHUB_RUN_ATTEMPT'], '1')
        self.assertEqual(env_map['GITHUB_JOB'], 'publish')
        self.assertEqual(env_map['GITHUB_WORKSPACE'], str(self.workspace))

        for forbidden in (
            'PATH', 'HOME', 'ACTION_PATH', 'RUNNER_TEMP', 'FAKE_DOCKER_LOG',
            *self.synthetic_secrets().keys(),
        ):
            self.assertNotIn(forbidden, env_map)
        for sentinel in self.synthetic_secrets().values():
            self.assertNotIn(sentinel, env_text)
            self.assertNotIn(sentinel, env_map.values())

        self.assertFalse(Path(entry['env_file']).exists())
        self.assertEqual(list(self.state_dir.glob('step*.env')), [])
        self.assertEqual(entry['args'][-3:-1], ['bash', '-c'])
        self.assertIn('task manual:verify', entry['args'][-1])
        self.assertIn('MANUAL_BROWSER_PATH', entry['args'][-1])

        stale = self.state_dir / 'step-stale.env'
        stale.write_text('LEFTOVER=1\n', encoding='utf-8')
        self.assertEqual(self.runner('stop').returncode, 0)
        calls = self.calls()
        rm_target = ['rm', '-f', 'livingproof-build-manual-42-1-publish']
        rm_idx = len(calls) - 1 - calls[::-1].index(rm_target)
        if os.getuid() != 0:
            stop_reclaim = [i for i, c in enumerate(calls) if is_reclaim_call(c)]
            self.assertEqual(len(stop_reclaim), 2)
            self.assertLess(stop_reclaim[-1], rm_idx)
        self.assertFalse(self.state_dir.exists())

    def test_forward_env_forwards_only_explicitly_named_variables_in_docker_mode(self):
        self.assertEqual(self.runner('start').returncode, 0)
        result = self.runner(
            'run', 'task', 'manual:build',
            MANUAL_VERSION='1.2.3',
            SOURCE_COMMIT='abc',
            MANUAL_FORWARD_ENV='GH_TOKEN\n  QUALIFICATION_HISTORY   UNSET_OPTIONAL_VAR',
            QUALIFICATION_HISTORY='required',
            **self.synthetic_secrets(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_entries = [e for e in self.entries() if '--env-file' in e['args']]
        self.assertEqual(len(run_entries), 1)
        env_map = dict(line.split('=', 1) for line in run_entries[0]['env_text'].splitlines() if line)
        self.assertEqual(env_map['GH_TOKEN'], 'synthetic-gh-token-placeholder')
        self.assertEqual(env_map['QUALIFICATION_HISTORY'], 'required')
        self.assertNotIn('UNSET_OPTIONAL_VAR', env_map)
        self.assertNotIn('MANUAL_FORWARD_ENV', env_map)
        for blocked in ('GITHUB_TOKEN', 'SYNTHETIC_SECRET_SENTINEL', 'ACTIONS_RUNTIME_TOKEN', 'AWS_SECRET_ACCESS_KEY'):
            self.assertNotIn(blocked, env_map)
        self.assertFalse(Path(run_entries[0]['env_file']).exists())

    def test_forward_env_forwards_only_explicitly_named_variables_in_job_container_mode(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state_dir / 'mode').write_text('job-container\n', encoding='utf-8')
        probe = 'import json, os; print(json.dumps(dict(os.environ)))'
        result = self.runner(
            'run', sys.executable, '-c', probe,
            MANUAL_VERSION='1.2.3',
            MANUAL_FORWARD_ENV='GH_TOKEN QUALIFICATION_HISTORY',
            QUALIFICATION_HISTORY='required',
            **self.synthetic_secrets(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        env_map = json.loads(result.stdout)
        self.assertEqual(env_map['GH_TOKEN'], 'synthetic-gh-token-placeholder')
        self.assertEqual(env_map['QUALIFICATION_HISTORY'], 'required')
        self.assertNotIn('MANUAL_FORWARD_ENV', env_map)
        for blocked in ('GITHUB_TOKEN', 'SYNTHETIC_SECRET_SENTINEL', 'ACTIONS_RUNTIME_TOKEN', 'AWS_SECRET_ACCESS_KEY'):
            self.assertNotIn(blocked, env_map)

    def test_forward_env_rejects_invalid_and_reserved_names(self):
        self.assertEqual(self.runner('start').returncode, 0)
        bad_specs = (
            'GH_TOKEN,QUALIFICATION_HISTORY',
            '1BAD',
            'FOO=bar',
            'PATH',
            'HOME',
            'LD_PRELOAD',
            'DYLD_INSERT_LIBRARIES',
            'DOCKER_HOST',
            'INPUT_MODE',
            'ACTIONS_RUNTIME_TOKEN',
            'ACTIONS_ID_TOKEN_REQUEST_TOKEN',
            'ACTIONS_CACHE_URL',
            'GITHUB_ACTION_PATH',
            'GITHUB_OUTPUT',
            'GITHUB_ENV',
            'RUNNER_TEMP',
            'MANUAL_FORWARD_ENV',
            'SHELLOPTS',
            'BASHOPTS',
            'NODE_OPTIONS',
            'PYTHONPATH',
            'PYTHONSTARTUP',
            'SSH_AUTH_SOCK',
        )
        for spec in bad_specs:
            with self.subTest(spec=spec):
                val_res = self.runner('validate-env', MANUAL_FORWARD_ENV=spec)
                self.assertEqual(val_res.returncode, 2, spec)
                run_res = self.runner('run', 'task', 'manual:build', MANUAL_FORWARD_ENV=spec)
                self.assertEqual(run_res.returncode, 2, spec)
        secret_like = 'not-a-valid-name-secret-value'
        leak_res = self.runner('validate-env', MANUAL_FORWARD_ENV=secret_like)
        self.assertEqual(leak_res.returncode, 2)
        self.assertNotIn(secret_like, leak_res.stderr)
        runner = load_runner()
        with self.assertRaises(ValueError):
            runner.parse_forward_env('GH_TOKEN\x00QUALIFICATION_HISTORY')
        self.assertIsNone(runner.NAME_RE.match('VALID_NAME\n'))
        self.assertEqual(runner.parse_forward_env(''), frozenset())
        self.assertEqual(runner.parse_forward_env('   \n\t '), frozenset())
        self.assertEqual(
            runner.parse_forward_env('GH_TOKEN QUALIFICATION_HISTORY GH_TOKEN'),
            frozenset({'GH_TOKEN', 'QUALIFICATION_HISTORY'}),
        )
        self.assertEqual(self.runner('validate-env', MANUAL_FORWARD_ENV='GH_TOKEN QUALIFICATION_HISTORY').returncode, 0)
        self.assertFalse([c for c in self.calls() if '--env-file' in c])

    def test_control_character_in_forwarded_env_value_is_rejected(self):
        self.assertEqual(self.runner('start').returncode, 0)
        for bad_value in ('ok\nINJECTED=1', 'ok\rINJECTED=1'):
            with self.subTest(bad_value=bad_value):
                result = self.runner(
                    'run', 'task', 'manual:build',
                    MANUAL_FORWARD_ENV='QUALIFICATION_HISTORY',
                    QUALIFICATION_HISTORY=bad_value,
                )
                self.assertEqual(result.returncode, 2)
        self.assertFalse([c for c in self.calls() if '--env-file' in c])
        self.assertEqual(list(self.state_dir.glob('step*.env')), [])

    def test_reclaim_ownership_failure_preserves_command_exit_and_fails_on_zero_exit(self):
        self.assertEqual(self.runner('start').returncode, 0)
        if os.getuid() == 0:
            self.skipTest('ownership reclaim is skipped when host uid is 0')
        res_ok_cmd = self.runner('run', 'task', 'manual:build', FAKE_DOCKER_RECLAIM_FAIL='9')
        self.assertEqual(res_ok_cmd.returncode, 9)
        self.assertIn('Warning: failed to restore runner ownership', res_ok_cmd.stderr)
        res_bad_cmd = self.runner(
            'run', 'task', 'manual:build',
            FAKE_DOCKER_EXEC_FAIL='17',
            FAKE_DOCKER_RECLAIM_FAIL='9',
        )
        self.assertEqual(res_bad_cmd.returncode, 17)
        self.assertIn('Warning: failed to restore runner ownership', res_bad_cmd.stderr)
        # stop() stays exit 0 and still removes the container/state dir even if reclaim fails.
        res_stop = self.runner('stop', FAKE_DOCKER_RECLAIM_FAIL='9')
        self.assertEqual(res_stop.returncode, 0)
        self.assertIn(['rm', '-f', 'livingproof-build-manual-42-1-publish'], self.calls())
        self.assertFalse(self.state_dir.exists())

    def test_reclaim_ownership_skips_host_root_uid(self):
        runner = load_runner()
        with mock.patch('os.getuid', return_value=0), mock.patch('subprocess.run') as run_mock:
            self.assertEqual(runner.reclaim_workspace_ownership(str(self.workspace), 'ctr'), 0)
            run_mock.assert_not_called()

    def test_reclaim_ownership_script_handles_root_entries_symlinks_and_uid_mismatch(self):
        runner = load_runner()
        nested = self.workspace / 'artifacts/manual/html/reports'
        nested.mkdir(parents=True)
        owned_file = nested / 'index.html'
        owned_file.write_text('ok', encoding='utf-8')
        overlay_file = nested / 'overlay.html'
        overlay_file.write_text('overlay', encoding='utf-8')
        outside_dir = Path(self.tmp.name) / 'outside'
        outside_dir.mkdir()
        outside_file = outside_dir / 'keep.txt'
        outside_file.write_text('keep', encoding='utf-8')
        link = nested / 'link-out'
        link.symlink_to(outside_file)
        dir_link = nested / 'dir-out'
        dir_link.symlink_to(outside_dir)

        mount_dir = nested / 'mounted'
        mount_dir.mkdir()
        mount_child = mount_dir / 'inside-mount.txt'
        mount_child.write_text('leave', encoding='utf-8')
        ws_stat = os.stat(self.workspace)
        root_ino = ws_stat.st_ino
        mount_dir_ino = os.lstat(mount_dir).st_ino
        mount_child_ino = os.lstat(mount_child).st_ino
        overlay_file_ino = os.lstat(overlay_file).st_ino
        outside_file_ino = os.lstat(outside_file).st_ino
        dir_link_ino = os.lstat(dir_link).st_ino
        root_owned_inos = {
            os.lstat(nested).st_ino,
            os.lstat(owned_file).st_ino,
            overlay_file_ino,
            os.lstat(link).st_ino,
            dir_link_ino,
        }
        chowned = []
        real_stat = os.stat
        real_fstat = os.fstat

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if st.st_ino in (mount_dir_ino, mount_child_ino):
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev + 99, st.st_nlink,
                    0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            if st.st_ino == overlay_file_ino:
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev + 1, st.st_nlink,
                    0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            if st.st_ino in root_owned_inos or st.st_ino == outside_file_ino:
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                    0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            return os.stat_result((
                st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                1001, 127, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
            ))

        def fake_fstat(fd):
            st = real_fstat(fd)
            if st.st_ino == root_ino:
                return os.stat_result((
                    st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                    1001, 127, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                ))
            return st

        def fake_chown(path, uid, gid, *args, dir_fd=None, follow_symlinks=True):
            self.assertFalse(follow_symlinks)
            chowned.append((path, uid, gid, real_stat(path, dir_fd=dir_fd, follow_symlinks=False).st_ino))

        with (
            mock.patch.object(sys, 'argv', ['-c', str(self.workspace), '1001']),
            mock.patch('os.stat', side_effect=fake_stat),
            mock.patch('os.fstat', side_effect=fake_fstat),
            mock.patch('os.chown', side_effect=fake_chown),
        ):
            exec(compile(runner.RECLAIM_OWNERSHIP_SCRIPT, 'reclaim.py', 'exec'), {})
        chowned_inos = {ino for _p, _u, _g, ino in chowned}
        self.assertEqual(chowned_inos, root_owned_inos)
        self.assertTrue(all((u, g) == (1001, 127) for _p, u, g, _ino in chowned))
        self.assertNotIn(outside_file_ino, chowned_inos)
        self.assertNotIn(mount_dir_ino, chowned_inos)
        self.assertNotIn(mount_child_ino, chowned_inos)

        # host_uid == 0 and UID mismatch (e.g., rootless userns mapping host uid to 0) perform no chown.
        for bad_uid in ('0', '2002'):
            with self.subTest(bad_uid=bad_uid):
                chowned.clear()
                with (
                    mock.patch.object(sys, 'argv', ['-c', str(self.workspace), bad_uid]),
                    mock.patch('os.stat', side_effect=fake_stat),
                    mock.patch('os.fstat', side_effect=fake_fstat),
                    mock.patch('os.chown', side_effect=fake_chown),
                    self.assertRaises(SystemExit) as cm,
                ):
                    exec(compile(runner.RECLAIM_OWNERSHIP_SCRIPT, 'reclaim.py', 'exec'), {})
                self.assertEqual(cm.exception.code, 0)
                self.assertEqual(chowned, [])

    def test_run_cleans_up_temp_env_file_when_docker_exec_fails(self):
        self.assertEqual(self.runner('start').returncode, 0)
        result = self.runner(
            'run', 'task', 'manual:build',
            MANUAL_VERSION='1.2.3',
            SOURCE_COMMIT='abc',
            FAKE_DOCKER_EXEC_FAIL='17',
            **self.synthetic_secrets(),
        )
        self.assertEqual(result.returncode, 17)
        run_entries = [e for e in self.entries() if '--env-file' in e['args']]
        self.assertEqual(len(run_entries), 1)
        self.assertEqual(run_entries[0]['env_mode'], '0o600')
        for key, sentinel in self.synthetic_secrets().items():
            self.assertNotIn(f'{key}=', run_entries[0]['env_text'])
            self.assertNotIn(sentinel, run_entries[0]['env_text'])
        self.assertFalse(Path(run_entries[0]['env_file']).exists())
        self.assertEqual(list(self.state_dir.glob('step*.env')), [])

    def test_start_cleans_up_container_and_state_on_failure(self):
        with self.subTest('docker run failure'):
            res = self.runner('start', FAKE_DOCKER_RUN_FAIL='1')
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(self.state_dir.exists())
            rm_calls = [c for c in self.calls() if c[:2] == ['rm', '-f']]
            self.assertGreaterEqual(len(rm_calls), 2)

        self.log.unlink(missing_ok=True)
        with self.subTest('safe.directory exec failure'):
            res = self.runner('start', FAKE_DOCKER_SAFE_DIR_FAIL='1')
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(self.state_dir.exists())
            calls = self.calls()
            safe_idx = next(i for i, c in enumerate(calls) if c[:1] == ['exec'] and 'safe.directory' in c)
            self.assertIn(['rm', '-f', 'livingproof-build-manual-42-1-publish'], calls[safe_idx + 1:])

    def test_control_character_in_allowlisted_env_is_rejected(self):
        self.assertEqual(self.runner('start').returncode, 0)
        for bad_value in ('1.2.3\nINJECTED=1', '1.2.3\rINJECTED=1'):
            with self.subTest(bad_value=bad_value):
                result = self.runner(
                    'run', 'task', 'manual:build',
                    MANUAL_VERSION=bad_value,
                    SOURCE_COMMIT='abc',
                )
                self.assertNotEqual(result.returncode, 0)
        runner = load_runner()
        with mock.patch.dict(os.environ, {'MANUAL_VERSION': '1.2.3'}, clear=False):
            self.assertEqual(runner.filtered_env(frozenset({'MANUAL_VERSION'})), {'MANUAL_VERSION': '1.2.3'})
        with mock.patch.object(os, 'environ', {'MANUAL_VERSION': '1.2.3\x00INJECTED'}):
            with self.assertRaises(ValueError):
                runner.filtered_env(frozenset({'MANUAL_VERSION'}))
        self.assertFalse([c for c in self.calls() if c[:1] == ['exec'] and '--env-file' in c])
        self.assertEqual(list(self.state_dir.glob('step*.env')), [])

    def test_write_env_file_cleans_up_on_write_error(self):
        runner = load_runner()
        with mock.patch.dict(os.environ, {'RUNNER_TEMP': str(self.runner_temp)}, clear=False):
            real_fdopen = os.fdopen

            class FailingHandle:
                def __init__(self, real):
                    self._real = real

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return self._real.__exit__(exc_type, exc, tb)

                def fileno(self):
                    return self._real.fileno()

                def write(self, _data):
                    raise OSError('disk full')

            def failing_fdopen(fd, *args, **kwargs):
                return FailingHandle(real_fdopen(fd, *args, **kwargs))

            with mock.patch('os.fdopen', side_effect=failing_fdopen):
                with self.assertRaises(OSError):
                    runner.write_env_file({'MANUAL_VERSION': '1.2.3'})
            self.assertEqual(list(self.state_dir.glob('step*.env')), [])

    def test_job_container_mode_filters_unrelated_secrets_and_cleans_state(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state_dir / 'mode').write_text('job-container\n', encoding='utf-8')
        probe = 'import json, os; print(json.dumps(dict(os.environ)))'
        result = self.runner(
            'run', sys.executable, '-c', probe,
            MANUAL_VERSION='1.2.3',
            SOURCE_COMMIT='abc',
            **self.synthetic_secrets(),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        env_map = json.loads(result.stdout)
        runner = load_runner()
        # bash -c adds SHLVL (and sometimes _) when executing the probe.
        self.assertLessEqual(set(env_map) - {'SHLVL', '_'}, runner.JOB_CONTAINER_BASE_ENV | runner.ALLOWED_ENV_VARS)
        self.assertEqual(env_map['MANUAL_VERSION'], '1.2.3')
        self.assertEqual(env_map['SOURCE_COMMIT'], 'abc')
        self.assertEqual(env_map['GITHUB_RUN_ID'], '42')
        self.assertNotIn('RUNNER_TEMP', env_map)
        self.assertIn('PATH', env_map)
        for key, sentinel in self.synthetic_secrets().items():
            self.assertNotIn(key, env_map)
            self.assertNotIn(sentinel, env_map.values())
        self.assertEqual(self.runner('stop').returncode, 0)
        self.assertFalse(self.state_dir.exists())

    def test_state_dir_and_mode_reject_symlinks(self):
        target = Path(self.tmp.name) / 'other-dir'
        target.mkdir()
        sentinel_file = target / 'keep.txt'
        sentinel_file.write_text('untouched', encoding='utf-8')
        target_mode = target / 'mode'
        target_mode.write_text('docker\n', encoding='utf-8')
        self.state_dir.symlink_to(target)

        res_start = self.runner('start')
        self.assertNotEqual(res_start.returncode, 0)
        res_run = self.runner('run', 'task', 'manual:verify')
        self.assertNotEqual(res_run.returncode, 0)
        self.log.unlink(missing_ok=True)
        res_stop = self.runner('stop')
        self.assertNotEqual(res_stop.returncode, 0)
        self.assertFalse(self.state_dir.is_symlink())
        self.assertEqual(sentinel_file.read_text(encoding='utf-8'), 'untouched')
        self.assertFalse([c for c in self.calls() if c[:2] == ['rm', '-f']])

        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.state_dir / 'mode').symlink_to(target_mode)
        res_mode = self.runner('run', 'task', 'manual:verify')
        self.assertNotEqual(res_mode.returncode, 0)
        self.assertEqual(target_mode.read_text(encoding='utf-8'), 'docker\n')

    def test_run_before_start_fails(self):
        result = self.runner('run', 'task', 'manual:setup')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse([c for c in self.calls() if c[0] == 'exec'])
        self.assertFalse(self.state_dir.exists())

    def test_missing_docker_fails_start_unless_the_job_is_already_containerised(self):
        empty = Path(self.tmp.name) / 'empty-bin'
        empty.mkdir()
        result = self.runner('start', PATH=str(empty))
        mode_file = self.state_dir / 'mode'
        if load_runner().inside_container():
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(mode_file.read_text().strip(), 'job-container')
            self.assertEqual(oct(stat.S_IMODE(self.state_dir.lstat().st_mode)), '0o700')
            self.assertEqual(oct(stat.S_IMODE(mode_file.lstat().st_mode)), '0o600')
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(mode_file.exists())

    def test_self_repo_action_path_avoids_duplicate_mount(self):
        self_action = self.workspace / '.github/actions/build-manual'
        self_action.mkdir(parents=True)
        res = self.runner('start', ACTION_PATH=str(self_action))
        self.assertEqual(res.returncode, 0, res.stderr)
        started = [c for c in self.calls() if c[:2] == ['run', '-d']]
        mounts = [started[0][i + 1] for i, a in enumerate(started[0]) if a == '-v']
        self.assertEqual(mounts, [f'{self.workspace}:{self.workspace}'])

    def test_action_yml_preserves_manual_inputs_and_cleanup_contract(self):
        text = ACTION_YML.read_text(encoding='utf-8')
        self.assertIn('MANUAL_VERSION: ${{ inputs.version }}', text)
        self.assertIn('SOURCE_COMMIT: ${{ inputs.source-commit }}', text)
        self.assertIn('forward-env:', text)
        self.assertIn('container_run.py" validate-env', text)
        self.assertIn('if: ${{ always() }}', text)
        self.assertIn('container_run.py" stop', text)
        self.assertEqual(text.count('MANUAL_FORWARD_ENV: ${{ inputs.forward-env }}'), 3)
        self.assertEqual(text.count("MANUAL_FORWARD_ENV: ''"), 2)
        setup_block = text.split('- name: Install manual tools', 1)[1].split('- name: ', 1)[0]
        copy_block = text.split('- name: Copy static assets into built manual', 1)[1].split('- name: ', 1)[0]
        self.assertIn("MANUAL_FORWARD_ENV: ''", setup_block)
        self.assertIn("MANUAL_FORWARD_ENV: ''", copy_block)
        self.assertNotIn('GH_TOKEN', text)
        self.assertNotIn('GITHUB_TOKEN', text)


if __name__ == '__main__':
    unittest.main()
