#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run build-manual steps inside the shared browser-development container.

Composite actions cannot declare a job container, so the shared manual steps run
through `docker exec` in one long-lived container per job. Keeping a single
container lets `manual:setup` install tools that later steps reuse, including
system-wide installs. When the job already runs inside a container and no Docker
daemon is reachable, the command runs in that container instead.
"""
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

IMAGE = (
    'ghcr.io/living-proof-labs/browser-development:1.0.3'
    '@sha256:0eac858b6dc0cfeb6217e2337e079aa5dfd0d0e285c55e566a3c46cf87acecbc'
)
STATE_DIR = 'livingproof-build-manual'
HOST_ONLY = {'PATH', 'HOME', 'HOSTNAME', 'PWD', 'OLDPWD', 'SHELL', 'USER', 'LOGNAME'}
NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def state_dir() -> Path:
    base = os.environ.get('RUNNER_TEMP') or '/tmp'
    path = Path(base) / STATE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def container_name() -> str:
    run = os.environ.get('GITHUB_RUN_ID', 'local')
    attempt = os.environ.get('GITHUB_RUN_ATTEMPT', '1')
    job = re.sub(r'[^A-Za-z0-9_.-]', '-', os.environ.get('GITHUB_JOB', 'job'))
    return f'livingproof-build-manual-{run}-{attempt}-{job}'


def docker_available() -> bool:
    if not shutil.which('docker'):
        return False
    probe = subprocess.run(
        ['docker', 'info'],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


def inside_container() -> bool:
    return Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()


def write_env_file() -> Path:
    path = state_dir() / 'step.env'
    lines = []
    for key, value in sorted(os.environ.items()):
        if key in HOST_ONLY or not NAME_RE.match(key) or '\n' in value:
            continue
        lines.append(f'{key}={value}')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


def browser_prelude() -> str:
    # Playwright pins a browser revision per release. Tests that honour
    # MANUAL_BROWSER_PATH use the Chromium shipped in the image when the pinned
    # revision is not installed there.
    return (
        'if [ -z "${MANUAL_BROWSER_PATH:-}" ]; then '
        'for b in /ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell '
        '/ms-playwright/chromium-*/chrome-linux64/chrome; do '
        'if [ -x "$b" ]; then export MANUAL_BROWSER_PATH="$b"; break; fi; done; fi; '
    )


def start() -> int:
    if not docker_available():
        if inside_container():
            print('Docker is unavailable inside this container job; manual steps run in the job container.')
            (state_dir() / 'mode').write_text('job-container\n', encoding='utf-8')
            return 0
        print('Docker is required to run the manual build in the browser-development container.', file=sys.stderr)
        return 1
    workspace = os.environ['GITHUB_WORKSPACE']
    action_root = Path(os.environ['ACTION_PATH']).resolve().parents[2]
    name = container_name()
    subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd = [
        'docker', 'run', '-d', '--name', name,
        '-v', f'{workspace}:{workspace}',
        '-v', f'{action_root}:{action_root}:ro',
        '-v', f'{state_dir()}:{state_dir()}',
        '-w', workspace,
        '-e', 'HOME=/tmp',
        IMAGE, 'sleep', 'infinity',
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    (state_dir() / 'mode').write_text('docker\n', encoding='utf-8')
    # The container runs as root while the checkout belongs to the runner user,
    # so Git would otherwise refuse the repository as dubiously owned.
    subprocess.run(
        ['docker', 'exec', name, 'git', 'config', '--global', '--add', 'safe.directory', workspace],
        check=True,
    )
    print(f'Started {name} from {IMAGE}')
    return 0


def run(command: list[str]) -> int:
    if not command:
        print('usage: container_run.py run <command...>', file=sys.stderr)
        return 2
    mode_file = state_dir() / 'mode'
    mode = mode_file.read_text(encoding='utf-8').strip() if mode_file.exists() else ''
    script = browser_prelude() + 'exec ' + shlex.join(command)
    if mode == 'job-container':
        return subprocess.run(['bash', '-c', script]).returncode
    if mode != 'docker':
        print('The browser-development container was not started.', file=sys.stderr)
        return 1
    env_file = write_env_file()
    return subprocess.run([
        'docker', 'exec', '--env-file', str(env_file), '-w', os.environ['GITHUB_WORKSPACE'],
        container_name(), 'bash', '-c', script,
    ]).returncode


def stop() -> int:
    mode_file = state_dir() / 'mode'
    mode = mode_file.read_text(encoding='utf-8').strip() if mode_file.exists() else ''
    if mode == 'docker':
        subprocess.run(['docker', 'rm', '-f', container_name()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print('usage: container_run.py start|run|stop', file=sys.stderr)
        return 2
    if argv[1] == 'start':
        return start()
    if argv[1] == 'run':
        return run(argv[2:])
    if argv[1] == 'stop':
        return stop()
    print(f'unknown command {argv[1]}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
