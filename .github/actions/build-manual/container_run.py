#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Run build-manual steps inside the shared browser-development container.

Composite actions cannot declare a job container, so the shared manual steps run
through `docker exec` in one long-lived container per job. Keeping a single
container lets `manual:setup` install tools that later steps reuse, including
system-wide installs. When the job already runs inside a container and no Docker
daemon is reachable, the command runs in that container instead.
"""
import errno
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

IMAGE = (
    'ghcr.io/living-proof-labs/browser-development:1.0.3'
    '@sha256:0eac858b6dc0cfeb6217e2337e079aa5dfd0d0e285c55e566a3c46cf87acecbc'
)
STATE_DIR = 'livingproof-build-manual'
NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*\Z')

# Explicit manual inputs and shared contract variables forwarded into steps.
MANUAL_INPUT_ENV = frozenset({
    'DOCS_BRAND_CSS',
    'MANUAL_BRAND_PATH',
    'MANUAL_BRAND_SHA256',
    'MANUAL_BRAND_STAGED',
    'MANUAL_BROWSER_PATH',
    'MANUAL_STATIC_DIRS',
    'MANUAL_VERSION',
    'SOURCE_COMMIT',
    'SOURCE_DIRTY',
})

# Non-secret GitHub Actions metadata used for build provenance and tool output.
RUNNER_METADATA_ENV = frozenset({
    'CI',
    'GITHUB_ACTIONS',
    'GITHUB_EVENT_NAME',
    'GITHUB_JOB',
    'GITHUB_REF',
    'GITHUB_REF_NAME',
    'GITHUB_REF_TYPE',
    'GITHUB_REPOSITORY',
    'GITHUB_REPOSITORY_OWNER',
    'GITHUB_RUN_ATTEMPT',
    'GITHUB_RUN_ID',
    'GITHUB_RUN_NUMBER',
    'GITHUB_SHA',
    'GITHUB_WORKFLOW',
    'GITHUB_WORKSPACE',
    'RUNNER_ARCH',
    'RUNNER_OS',
})

ALLOWED_ENV_VARS = MANUAL_INPUT_ENV | RUNNER_METADATA_ENV

# Variables callers may not pass through MANUAL_FORWARD_ENV because they control
# action execution, host runtime credentials, shell/linker hooks, or container IPC.
FORBIDDEN_FORWARD_ENV = frozenset({
    'ACTION_PATH',
    'BASHOPTS',
    'BASH_ENV',
    'CDPATH',
    'ENV',
    'GITHUB_ACTION_PATH',
    'GITHUB_ENV',
    'GITHUB_OUTPUT',
    'GITHUB_PATH',
    'GITHUB_STATE',
    'GITHUB_STEP_SUMMARY',
    'GLOBIGNORE',
    'HOME',
    'IFS',
    'MANUAL_FORWARD_ENV',
    'NODE_OPTIONS',
    'PATH',
    'PROMPT_COMMAND',
    'PS4',
    'PYTHONHOME',
    'PYTHONPATH',
    'PYTHONSTARTUP',
    'RUNNER_TEMP',
    'SHELLOPTS',
    'SSH_AUTH_SOCK',
})
FORBIDDEN_FORWARD_PREFIXES = (
    'ACTIONS_',
    'DOCKER_',
    'DYLD_',
    'INPUT_',
    'LD_',
)

# Executed inside the container (as root) after steps write to the bind-mounted
# workspace. Skips host root and UID-mismatched mounts (such as rootless user
# namespaces), walks iteratively with dir_fd + O_NOFOLLOW within a single
# filesystem, and restores root-owned entries to the workspace directory owner.
RECLAIM_OWNERSHIP_SCRIPT = """
import errno, os, stat, sys
workspace = sys.argv[1]
host_uid = int(sys.argv[2])
if host_uid == 0:
    sys.exit(0)
dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
try:
    top_fd = os.open(workspace, dir_flags)
except OSError as exc:
    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
        sys.exit(0)
    raise
try:
    root_st = os.fstat(top_fd)
    if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid != host_uid:
        sys.exit(0)
    root_dev = root_st.st_dev
    target_uid = root_st.st_uid
    target_gid = root_st.st_gid
    stack = [()]
    while stack:
        rel_parts = stack.pop()
        cur_fd = os.dup(top_fd)
        ok = True
        try:
            for part in rel_parts:
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                        ok = False
                        break
                    raise
                os.close(cur_fd)
                cur_fd = next_fd
                if os.fstat(cur_fd).st_dev != root_dev:
                    ok = False
                    break
            if not ok:
                continue
            with os.scandir(cur_fd) as it:
                entries = [entry.name for entry in it]
            for name in entries:
                try:
                    st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                # Only gate directories on st_dev: overlayfs can report a
                # different st_dev for files/symlinks than their parent dir.
                if is_dir and st.st_dev != root_dev:
                    continue
                if st.st_uid == 0:
                    try:
                        os.chown(name, target_uid, target_gid, dir_fd=cur_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                if is_dir:
                    stack.append(rel_parts + (name,))
        finally:
            os.close(cur_fd)
finally:
    os.close(top_fd)
"""

# Runtime environment retained only when already running inside a job container
# without a reachable Docker daemon.
JOB_CONTAINER_BASE_ENV = frozenset({
    'CURL_CA_BUNDLE',
    'HOME',
    'HOSTNAME',
    'LANG',
    'LC_ALL',
    'LC_CTYPE',
    'LOGNAME',
    'PATH',
    'PLAYWRIGHT_BROWSERS_PATH',
    'PWD',
    'REQUESTS_CA_BUNDLE',
    'SHELL',
    'SSL_CERT_DIR',
    'SSL_CERT_FILE',
    'TERM',
    'TMPDIR',
    'TZ',
    'USER',
    'UV_CACHE_DIR',
    'UV_LINK_MODE',
    'UV_PROJECT_ENVIRONMENT',
    'XDG_CACHE_HOME',
    'XDG_CONFIG_HOME',
    'XDG_DATA_HOME',
})


def open_private_dir(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    try:
        dir_fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RuntimeError(f'Refusing unsafe state directory: {path}') from exc
        raise
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f'State path is not a directory: {path}')
        if st.st_uid != os.getuid():
            raise RuntimeError(f'State directory is not owned by current user: {path}')
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def state_dir(create: bool = True) -> Path:
    runner_temp = os.environ.get('RUNNER_TEMP')
    if runner_temp:
        path = Path(runner_temp) / STATE_DIR
    else:
        path = Path('/tmp') / f'{STATE_DIR}-{os.getuid()}'
    if not create:
        return path
    if path.is_symlink():
        raise RuntimeError(f'Refusing symlinked state directory: {path}')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    dir_fd = open_private_dir(path)
    try:
        os.fchmod(dir_fd, 0o700)
    finally:
        os.close(dir_fd)
    return path


def cleanup_state_dir() -> None:
    path = state_dir(create=False)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if st.st_uid != os.getuid():
        raise RuntimeError(f'State directory is not owned by current user: {path}')
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def write_private_file(path: Path, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
    dir_fd = open_private_dir(path.parent)
    try:
        fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(content)
        except BaseException:
            os.unlink(path.name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)


def read_mode() -> str:
    sdir = state_dir(create=False)
    try:
        dir_fd = open_private_dir(sdir)
    except FileNotFoundError:
        return ''
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open('mode', flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return ''
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise RuntimeError(f'Refusing symlinked mode file: {sdir / "mode"}') from exc
            raise
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise RuntimeError(f'Invalid mode file: {sdir / "mode"}')
            return handle.read().strip()
    finally:
        os.close(dir_fd)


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


def parse_forward_env(raw: str) -> frozenset[str]:
    if '\0' in raw:
        raise ValueError('Unsupported NUL byte in forward-env')
    if not raw.strip():
        return frozenset()
    names: set[str] = set()
    for token in raw.split():
        if not NAME_RE.match(token):
            raise ValueError(
                'Invalid environment variable name in forward-env '
                '(expected whitespace-separated names matching [A-Za-z_][A-Za-z0-9_]*)'
            )
        if token in FORBIDDEN_FORWARD_ENV or token.startswith(FORBIDDEN_FORWARD_PREFIXES):
            raise ValueError(f'Refusing to forward reserved or unsafe environment variable: {token}')
        names.add(token)
    return frozenset(names)


def filtered_env(allowlist: frozenset[str]) -> dict[str, str]:
    selected: dict[str, str] = {}
    for key in sorted(allowlist):
        value = os.environ.get(key)
        if value is None or not NAME_RE.match(key):
            continue
        if '\n' in value or '\r' in value or '\0' in value:
            raise ValueError(f'Unsupported control character in environment variable {key}')
        selected[key] = value
    return selected


def write_env_file(env_vars: dict[str, str]) -> Path:
    sdir = state_dir(create=True)
    fd, raw_path = tempfile.mkstemp(prefix='step-', suffix='.env', dir=sdir)
    path = Path(raw_path)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            os.fchmod(handle.fileno(), 0o600)
            lines = [f'{key}={value}' for key, value in sorted(env_vars.items())]
            handle.write('\n'.join(lines) + ('\n' if lines else ''))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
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


def remove_container(name: str) -> None:
    subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def reclaim_workspace_ownership(workspace: str, name: str) -> int:
    host_uid = os.getuid()
    if host_uid == 0:
        return 0
    proc = subprocess.run(
        ['docker', 'exec', name, 'python3', '-c', RECLAIM_OWNERSHIP_SCRIPT, workspace, str(host_uid)],
        check=False,
    )
    if proc.returncode != 0:
        print(
            f'Warning: failed to restore runner ownership for {workspace} (exit {proc.returncode}).',
            file=sys.stderr,
        )
    return proc.returncode


def start() -> int:
    if not docker_available():
        if inside_container():
            print('Docker is unavailable inside this container job; manual steps run in the job container.')
            write_private_file(state_dir(create=True) / 'mode', 'job-container\n')
            return 0
        print('Docker is required to run the manual build in the browser-development container.', file=sys.stderr)
        return 1
    workspace = os.environ['GITHUB_WORKSPACE']
    workspace_resolved = Path(workspace).resolve()
    action_root = Path(os.environ['ACTION_PATH']).resolve().parents[2]
    name = container_name()
    sdir = state_dir(create=True)
    remove_container(name)
    cmd = [
        'docker', 'run', '-d', '--name', name,
        '-v', f'{workspace}:{workspace}',
    ]
    if action_root != workspace_resolved:
        cmd.extend(['-v', f'{action_root}:{action_root}:ro'])
    cmd.extend([
        '-w', workspace,
        '-e', 'HOME=/tmp',
        IMAGE, 'sleep', 'infinity',
    ])
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
        write_private_file(sdir / 'mode', 'docker\n')
        # The container runs as root while the checkout belongs to the runner user,
        # so Git would otherwise refuse the repository as dubiously owned.
        subprocess.run(
            ['docker', 'exec', name, 'git', 'config', '--global', '--add', 'safe.directory', workspace],
            check=True,
        )
    except BaseException:
        remove_container(name)
        cleanup_state_dir()
        raise
    print(f'Started {name} from {IMAGE}')
    return 0


def run(command: list[str]) -> int:
    if not command:
        print('usage: container_run.py run <command...>', file=sys.stderr)
        return 2
    mode = read_mode()
    extra_env = parse_forward_env(os.environ.get('MANUAL_FORWARD_ENV', ''))
    script = browser_prelude() + 'exec ' + shlex.join(command)
    if mode == 'job-container':
        env = filtered_env(JOB_CONTAINER_BASE_ENV | ALLOWED_ENV_VARS | extra_env)
        return subprocess.run(['bash', '-c', script], env=env).returncode
    if mode != 'docker':
        print('The browser-development container was not started.', file=sys.stderr)
        return 1
    workspace = os.environ['GITHUB_WORKSPACE']
    name = container_name()
    env_vars = filtered_env(ALLOWED_ENV_VARS | extra_env)
    env_file = write_env_file(env_vars)

    def _cleanup_on_term(signum: int, _frame: object) -> None:
        env_file.unlink(missing_ok=True)
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    previous_term = signal.signal(signal.SIGTERM, _cleanup_on_term)
    proc = None
    reclaim_rc = 0
    try:
        proc = subprocess.run([
            'docker', 'exec', '--env-file', str(env_file), '-w', workspace,
            name, 'bash', '-c', script,
        ])
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        env_file.unlink(missing_ok=True)
        reclaim_rc = reclaim_workspace_ownership(workspace, name)
    if proc is not None and proc.returncode != 0:
        return proc.returncode
    return reclaim_rc


def stop() -> int:
    try:
        mode = read_mode()
        if mode == 'docker':
            name = container_name()
            workspace = os.environ.get('GITHUB_WORKSPACE')
            if workspace:
                reclaim_workspace_ownership(workspace, name)
            remove_container(name)
    finally:
        cleanup_state_dir()
    return 0


def validate_env() -> int:
    parse_forward_env(os.environ.get('MANUAL_FORWARD_ENV', ''))
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print('usage: container_run.py start|run|stop|validate-env', file=sys.stderr)
        return 2
    try:
        if argv[1] == 'start':
            return start()
        if argv[1] == 'run':
            return run(argv[2:])
        if argv[1] == 'stop':
            return stop()
        if argv[1] == 'validate-env':
            return validate_env()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f'unknown command {argv[1]}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
