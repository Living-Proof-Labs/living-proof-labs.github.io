# SPDX-License-Identifier: Apache-2.0
"""Assemble a repository's GitHub Pages site: main manual plus open-PR previews.

The site is always the *main* manual (supplied by the caller from a release) plus
one `pr/<number>/` directory per open, same-repository pull request whose
preview workflow succeeded for the exact current head commit. When explicitly
enabled with `--overlay-default-branch`, the latest successful same-repository
`workflow_dispatch` overlay artifact on the default branch is also placed at
`<output-dir>/<overlay-subdir>/` without modifying existing released manual
files or `pr/`. Nothing here builds main, and a PR preview can never write
outside its own `pr/<number>/` directory.

Subcommands:
  assemble           copy --main-dir and add previews into --output-dir
  resolve-release    print the latest published release (tag, version, commit)
  restore-release    restore the exact release Pages bundle for a tag and commit
  verify-release-dir verify a release manual directory matches its tag and commit
"""

from __future__ import annotations

import argparse
import html
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

API = "https://api.github.com"
PREVIEW_ARTIFACT = "pr-preview-site"
DEFAULT_OVERLAY_ARTIFACT = "pr-preview-reports"
DEFAULT_OVERLAY_SUBDIR = "reports"
OVERLAY_EVENTS = frozenset({"workflow_dispatch", "pull_request"})
DEFAULT_BRANCH_OVERLAY_EVENT = "workflow_dispatch"
# Kept in sync with .github/actions/build-manual/static_passthrough.py (tested in
# tests/test_publish_pr_previews.py); duplicated because each composite action
# executes standalone from its own github.action_path.
RESERVED_DEFAULT_BRANCH_TOP_LEVEL = frozenset(
    {
        "pr",
        "docs",
        "assets",
        "index.html",
        "overview.html",
        "commands.html",
        "contracts.html",
        "tasks.html",
        "related.html",
        "help.html",
        "version.html",
        "api.html",
        "inputs.html",
        "agents.html",
        "license.html",
        "404.html",
        "build.json",
        "search.json",
        "sitemap.xml",
        "sitemap.xml.gz",
        ".nojekyll",
    }
)
PAGE_SIZE = 100
MAX_PAGES = 30
MAX_OVERLAY_MISSING_MESSAGE_LENGTH = 500
RELEASE_TAG = re.compile(r"^v(\d+\.\d+\.\d+)$")
SHA = re.compile(r"^[0-9a-f]{40}$")

GetJson = Callable[[str], Any]
GetBytes = Callable[[str], bytes]


class NoReleaseError(RuntimeError):
    """The repository has no published (non-draft, non-prerelease) release."""


class MissingReleaseBundleError(ValueError):
    """The published release Pages bundle is missing or expired."""


class _NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req.remove_header("Authorization")
        return new_req


_OPENER = urllib.request.build_opener(_NoAuthRedirectHandler)


def _github_request(url: str, token: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "living-proof-labs-pr-preview-publisher",
        },
    )
    with _OPENER.open(req, timeout=30) as resp:
        return resp.read()


def make_client(token: str) -> tuple[GetJson, GetBytes]:
    def get_json(url: str) -> Any:
        return json.loads(_github_request(url, token).decode("utf-8"))

    def get_bytes(url: str) -> bytes:
        return _github_request(url, token)

    return get_json, get_bytes


def paginate(get_json: GetJson, url: str, key: str | None = None) -> list[Any]:
    """Return every item of a paginated list endpoint; never silently truncate."""
    sep = "&" if "?" in url else "?"
    items: list[Any] = []
    for page in range(1, MAX_PAGES + 1):
        data = get_json(f"{url}{sep}per_page={PAGE_SIZE}&page={page}")
        batch = data if key is None else data.get(key, [])
        items.extend(batch)
        if len(batch) < PAGE_SIZE:
            return items
    raise RuntimeError(f"More than {MAX_PAGES * PAGE_SIZE} items at {url}; refusing to truncate")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_archive_member_path(name: str, target_root: Path, *, is_dir: bool) -> Path:
    if "\x00" in name or "\\" in name:
        raise ValueError(f"Unsafe path in archive: {name}")
    posix = PurePosixPath(name)
    win = PureWindowsPath(name)
    if posix.is_absolute() or win.is_absolute() or win.drive or ".." in posix.parts:
        raise ValueError(f"Unsafe path in archive: {name}")
    dest_path = (target_root / Path(*posix.parts)).resolve()
    if dest_path != target_root and target_root not in dest_path.parents:
        raise ValueError(f"Path escapes target directory: {name}")
    if not is_dir and dest_path == target_root:
        raise ValueError(f"Unsafe file path in archive: {name}")
    return dest_path


def safe_extract_tar_bytes(tar_bytes: bytes, target_dir: Path) -> None:
    """Safely extract tar bytes into target_dir, rejecting unsafe paths and links."""
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)

    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Unsafe link in archive: {member.name}")
            if not (member.isreg() or member.isdir()):
                raise ValueError(f"Unsupported archive entry type: {member.name}")

            dest_path = _validate_archive_member_path(
                member.name, target_root, is_dir=member.isdir()
            )
            if member.isdir():
                dest_path.mkdir(parents=True, exist_ok=True)
            else:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Could not read file from archive: {member.name}")
                with extracted, open(dest_path, "wb") as out_f:
                    shutil.copyfileobj(extracted, out_f)


def _safe_extract_zip(zf: zipfile.ZipFile, target_dir: Path) -> None:
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)

    for info in zf.infolist():
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"Unsafe symlink in archive: {info.filename}")
        file_type = stat.S_IFMT(mode)
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ValueError(f"Unsupported archive entry type: {info.filename}")

        is_dir = info.is_dir() or file_type == stat.S_IFDIR
        dest_path = _validate_archive_member_path(info.filename, target_root, is_dir=is_dir)
        if is_dir:
            dest_path.mkdir(parents=True, exist_ok=True)
        else:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as extracted, open(dest_path, "wb") as out_f:
                shutil.copyfileobj(extracted, out_f)


def safe_extract_zip_bytes(zip_bytes: bytes, target_dir: Path) -> None:
    """Safely extract zip bytes into target_dir, rejecting unsafe paths, links, and special entries."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        _safe_extract_zip(zf, target_dir)


def extract_preview_from_zip(zip_bytes: bytes, target_dir: Path) -> None:
    """Extract pr-preview.tar from a GitHub Actions artifact zip into target_dir."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if "pr-preview.tar" not in names:
            raise ValueError(f"Artifact zip missing pr-preview.tar (found: {names})")
        tar_bytes = zf.read("pr-preview.tar")
    safe_extract_tar_bytes(tar_bytes, target_dir)


def extract_overlay_from_zip(zip_bytes: bytes, target_dir: Path) -> None:
    """Extract an overlay artifact zip (either wrapped pr-preview.tar or raw files) into target_dir."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Overlay artifact zip is empty")
        if len(infos) == 1 and infos[0].filename == "pr-preview.tar":
            mode = infos[0].external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG) or infos[0].is_dir():
                raise ValueError("Unsafe pr-preview.tar entry in overlay archive")
            safe_extract_tar_bytes(zf.read(infos[0]), target_dir)
        else:
            _safe_extract_zip(zf, target_dir)
    if not any(path.is_file() for path in target_dir.rglob("*")):
        raise ValueError("Overlay artifact archive contains no files")


def validate_overlay_subdir(overlay_subdir: str) -> PurePosixPath:
    """Validate and return a safe relative subdirectory path inside pr/<number>/."""
    if _has_control_chars(overlay_subdir) or "\\" in overlay_subdir:
        raise ValueError(f"Invalid overlay subdir: {overlay_subdir!r}")
    if overlay_subdir != overlay_subdir.strip():
        raise ValueError(f"Invalid overlay subdir: {overlay_subdir!r}")
    if overlay_subdir.startswith("/"):
        raise ValueError(f"Overlay subdir must be relative: {overlay_subdir!r}")
    cleaned = overlay_subdir[:-1] if overlay_subdir.endswith("/") else overlay_subdir
    if not cleaned:
        raise ValueError(f"Overlay subdir must be non-empty: {overlay_subdir!r}")
    win = PureWindowsPath(cleaned)
    if win.is_absolute() or win.drive:
        raise ValueError(f"Overlay subdir must be relative: {overlay_subdir!r}")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe overlay subdir: {overlay_subdir!r}")
    return PurePosixPath(*parts)


def validate_overlay_artifact(overlay_artifact: str) -> str:
    """Validate and return a non-empty overlay artifact name."""
    name = overlay_artifact.strip()
    if not name or _has_control_chars(name):
        raise ValueError(f"Invalid overlay artifact name: {overlay_artifact!r}")
    return name


def validate_overlay_workflow(overlay_workflow: str) -> str:
    """Validate and return a trimmed overlay workflow filename (empty string disables overlays)."""
    workflow = overlay_workflow.strip()
    if workflow and _has_control_chars(workflow):
        raise ValueError(f"Invalid overlay workflow name: {overlay_workflow!r}")
    return workflow


def validate_default_branch(default_branch: str) -> str:
    """Validate and return a non-empty default branch name without surrounding whitespace."""
    if not default_branch or default_branch != default_branch.strip() or _has_control_chars(default_branch):
        raise ValueError(f"Invalid default branch name: {default_branch!r}")
    return default_branch


def _has_unsafe_display_control_chars(value: str) -> bool:
    return _has_control_chars(value) or any(
        0x80 <= ord(ch) <= 0x9F
        or ord(ch) in (0x2028, 0x2029)
        or 0x202A <= ord(ch) <= 0x202E
        or 0x2066 <= ord(ch) <= 0x2069
        for ch in value
    )


def validate_overlay_missing_message(message: str) -> str:
    """Validate optional plain-text message shown when no matching overlay exists."""
    cleaned = message.strip()
    if not cleaned:
        return ""
    if _has_unsafe_display_control_chars(cleaned):
        raise ValueError("Invalid overlay missing message: control characters are not allowed")
    if len(cleaned) > MAX_OVERLAY_MISSING_MESSAGE_LENGTH:
        raise ValueError(
            f"Invalid overlay missing message: must be at most {MAX_OVERLAY_MISSING_MESSAGE_LENGTH} characters"
        )
    return cleaned


def validate_default_branch_overlay_subdir(subdir_rel: PurePosixPath) -> PurePosixPath:
    """Reject reserved manual paths, pr/, and dotfiles when overlaying onto the site root."""
    for part in subdir_rel.parts:
        if part.startswith("."):
            raise ValueError(
                f"Default-branch overlay subdir must not contain hidden segments: {subdir_rel}"
            )
    top = subdir_rel.parts[0].lower()
    if top == "docs" and len(subdir_rel.parts) == 1:
        raise ValueError(
            "Default-branch overlay subdir 'docs' collides with the reserved manual directory; "
            "use a subdirectory such as 'docs/reports'"
        )
    if top != "docs" and top in RESERVED_DEFAULT_BRANCH_TOP_LEVEL:
        raise ValueError(
            f"Default-branch overlay subdir '{subdir_rel}' collides with reserved path '{subdir_rel.parts[0]}'"
        )
    return subdir_rel


def _find_existing_case_insensitive_collision(root: Path, subdir_rel: PurePosixPath) -> Path | None:
    """Return an existing path colliding with subdir_rel (including case mismatches), if any."""
    if not root.exists():
        return None
    current = root
    for idx, part in enumerate(subdir_rel.parts):
        if not current.is_dir():
            return current
        part_lower = part.lower()
        is_leaf = idx == len(subdir_rel.parts) - 1
        matches = sorted(
            (entry for entry in current.iterdir() if entry.name.lower() == part_lower),
            key=lambda entry: entry.name,
        )
        if not matches:
            return None
        if is_leaf:
            return matches[0]
        exact = next((entry for entry in matches if entry.name == part), None)
        if exact is None or exact.is_symlink() or not exact.is_dir():
            return matches[0]
        current = exact
    return None


def _check_overlay_target(pr_dir: Path, subdir_rel: PurePosixPath) -> tuple[Path, Path]:
    if pr_dir.is_symlink():
        raise ValueError(f"Refusing to modify symlinked preview directory: {pr_dir}")
    pr_root = pr_dir.resolve()
    current = pr_root
    for part in subdir_rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing to traverse or replace symlink in preview: {subdir_rel}")
        if current.exists() and not current.is_dir():
            raise ValueError(f"Overlay path component is not a directory: {subdir_rel}")
    overlay_dir = current.resolve()
    if overlay_dir == pr_root or pr_root not in overlay_dir.parents:
        raise ValueError(f"Overlay subdir escapes PR preview directory: {subdir_rel}")
    return pr_root, overlay_dir


def _cleanup_created_parents(created_parents: list[Path]) -> None:
    for parent in reversed(created_parents):
        try:
            parent.rmdir()
        except OSError:
            break


def replace_overlay_subdir(
    pr_dir: Path,
    subdir_rel: PurePosixPath,
    zip_bytes: bytes,
    *,
    stage_parent: Path | None = None,
    allow_replace: bool = True,
) -> None:
    """Stage overlay extraction on the same filesystem and atomically install pr_dir/subdir_rel."""
    pr_root, overlay_dir = _check_overlay_target(pr_dir, subdir_rel)
    if not allow_replace:
        collision = _find_existing_case_insensitive_collision(pr_root, subdir_rel)
        if collision is not None:
            raise ValueError(f"Refusing to overwrite existing path: {collision}")
    staging_parent = stage_parent if stage_parent is not None else pr_root.parent

    with tempfile.TemporaryDirectory(
        prefix="living-proof-labs-overlay-", dir=staging_parent
    ) as stage_root:
        stage_dir = Path(stage_root) / "overlay"
        extract_overlay_from_zip(zip_bytes, stage_dir)

        _, overlay_dir = _check_overlay_target(pr_dir, subdir_rel)
        if not allow_replace:
            collision = _find_existing_case_insensitive_collision(pr_root, subdir_rel)
            if collision is not None:
                raise ValueError(f"Refusing to overwrite existing path: {collision}")

        created_parents: list[Path] = []
        current = pr_root
        try:
            for part in subdir_rel.parts[:-1]:
                current = current / part
                if not current.exists():
                    current.mkdir()
                    created_parents.append(current)

            _, overlay_dir = _check_overlay_target(pr_dir, subdir_rel)
            if not allow_replace:
                collision = _find_existing_case_insensitive_collision(pr_root, subdir_rel)
                if collision is not None:
                    raise ValueError(f"Refusing to overwrite existing path: {collision}")

            backup_dir: Path | None = None
            if overlay_dir.exists():
                if not allow_replace:
                    raise ValueError(f"Refusing to overwrite existing path: {overlay_dir}")
                backup_dir = Path(stage_root) / "backup"
                os.rename(overlay_dir, backup_dir)
            try:
                os.rename(stage_dir, overlay_dir)
            except Exception:
                if backup_dir is not None and backup_dir.exists() and not overlay_dir.exists():
                    os.rename(backup_dir, overlay_dir)
                raise
        except Exception:
            _cleanup_created_parents(created_parents)
            raise


def is_same_repo_pr(pr: dict[str, Any], repo: str) -> bool:
    """Return True only if the PR is open and its head belongs to the same repository."""
    if pr.get("state") != "open":
        return False
    head = pr.get("head") or {}
    head_repo = head.get("repo") or {}
    return head_repo.get("full_name") == repo


def is_trusted_preview_run(run: dict[str, Any], repo: str, head_sha: str) -> bool:
    """A preview run counts only if it was a successful same-repo pull_request run of this head."""
    head_repo = (run.get("head_repository") or {}).get("full_name")
    return (
        run.get("head_sha") == head_sha
        and run.get("conclusion") == "success"
        and run.get("event") == "pull_request"
        and head_repo == repo
    )


def _workflow_path(workflow: str) -> str:
    cleaned = workflow.strip()
    if not cleaned:
        return ""
    if cleaned.startswith(".github/workflows/"):
        return cleaned
    return f".github/workflows/{cleaned}"


def _has_matching_workflow_and_repo(run: dict[str, Any], repo: str, workflow: str) -> bool:
    repository = run.get("repository")
    if not isinstance(repository, dict) or repository.get("full_name") != repo:
        return False
    expected_path = _workflow_path(workflow)
    if not expected_path or run.get("path") != expected_path:
        return False
    return True


def is_trusted_overlay_run(
    run: dict[str, Any],
    repo: str,
    head_sha: str,
    *,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
    workflow: str = "",
) -> bool:
    """An overlay run counts only if it was a trusted same-repo dispatch or PR run of this head."""
    head_repo = (run.get("head_repository") or {}).get("full_name")
    if run.get("head_sha") != head_sha or run.get("event") not in OVERLAY_EVENTS or head_repo != repo:
        return False
    if allow_partial:
        return (
            run.get("status") == "completed"
            and (
                run.get("conclusion") in ("success", "failure")
                or (
                    allow_cancelled
                    and run.get("conclusion") == "cancelled"
                    and run.get("event") == "workflow_dispatch"
                )
            )
            and _has_matching_workflow_and_repo(run, repo, workflow)
        )
    return run.get("conclusion") == "success"


def is_trusted_default_branch_overlay_run(
    run: dict[str, Any],
    repo: str,
    branch: str,
    *,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
    workflow: str = "",
) -> bool:
    """A default-branch overlay run counts only for a trusted same-repo workflow_dispatch on branch."""
    head_repo = (run.get("head_repository") or {}).get("full_name")
    head_sha = str(run.get("head_sha") or "")
    if (
        run.get("head_branch") != branch
        or run.get("event") != DEFAULT_BRANCH_OVERLAY_EVENT
        or head_repo != repo
        or not SHA.fullmatch(head_sha)
    ):
        return False
    if allow_partial:
        return (
            run.get("status") == "completed"
            and (
                run.get("conclusion") in ("success", "failure")
                or (
                    allow_cancelled
                    and run.get("conclusion") == "cancelled"
                    and run.get("event") == "workflow_dispatch"
                )
            )
            and _has_matching_workflow_and_repo(run, repo, workflow)
        )
    return run.get("conclusion") == "success"


_RUN_VERDICTS = frozenset({"PASS", "FAIL", "INCONCLUSIVE", "NONE", "UNSUPPORTED"})
_PARTIAL_LANE_STATUSES = frozenset({"recorded", "error", "missing"})
_PARTIAL_LANE_FIELDS = (
    "robot",
    "scenario",
    "world",
    "status",
    "simulator",
    "recorded_robot",
    "run_id",
    "verdict",
    "reason",
    "job_url",
)
_POS_INT_STR = re.compile(r"^[1-9][0-9]*$")
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_PARTIAL_FILES = 10000
_MAX_PARTIAL_BYTES = 1024 * 1024 * 1024
_MAX_PARTIAL_JSON_BYTES = 5 * 1024 * 1024


def _no_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key {key!r} in overlay metadata")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant {token!r} in overlay metadata")


def _load_strict_json_file(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing required overlay file: {path.name}")
    if path.stat().st_size > _MAX_PARTIAL_JSON_BYTES:
        raise ValueError(f"Overlay metadata file exceeds size limit: {path.name}")
    try:
        return json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_no_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in overlay file {path.name}: {exc}") from exc


def _parse_positive_int(value: Any, *, field_name: str, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: boolean is not allowed")
    if isinstance(value, int):
        if value < 1:
            raise ValueError(f"Invalid {field_name}: must be positive")
        return value
    if isinstance(value, str) and _POS_INT_STR.fullmatch(value):
        return int(value)
    raise ValueError(f"Invalid {field_name}: {value!r}")


def _is_safe_run_id(value: str) -> bool:
    return bool(_SAFE_RUN_ID_RE.fullmatch(value))


def _check_run_manifest(dispatch_dir: Path, run_id: str) -> dict[str, Any]:
    runs_root = dispatch_dir / "runs"
    if runs_root.is_symlink() or not runs_root.is_dir():
        raise ValueError(f"Overlay missing valid runs directory for {run_id}")
    run_dir = runs_root / run_id
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise ValueError(f"Overlay missing valid run directory for {run_id}")
    runs_resolved = runs_root.resolve()
    run_dir_resolved = run_dir.resolve()
    if run_dir_resolved.parent != runs_resolved:
        raise ValueError(f"Overlay run directory escapes runs/: {run_id}")
    run_doc = _load_strict_json_file(run_dir / "run.json")
    if not isinstance(run_doc, dict) or run_doc.get("id") != run_id:
        raise ValueError(f"Overlay has invalid run.json for {run_id}")
    return run_doc


def _extract_partial_overlay_bounded(zip_bytes: bytes, target_dir: Path) -> None:
    """Extract overlay zip/tar safely with duplicate-member rejection and size/file bounds."""
    target_root = target_dir.resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    seen_paths: set[str] = set()
    file_count = 0
    total_bytes = 0

    def _record_member(name: str, is_dir: bool) -> None:
        normalized = str(PurePosixPath(name))
        if not is_dir:
            if normalized in seen_paths:
                raise ValueError(f"Duplicate archive entry in partial overlay: {normalized}")
            seen_paths.add(normalized)

    def _copy_bounded(src: Any, dest_path: Path, member_name: str) -> None:
        nonlocal file_count, total_bytes
        file_count += 1
        if file_count > _MAX_PARTIAL_FILES:
            raise ValueError(f"Partial overlay exceeds {_MAX_PARTIAL_FILES} files")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with open(dest_path, "wb") as out_f:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > _MAX_PARTIAL_BYTES:
                    raise ValueError(
                        f"Partial overlay exceeds {_MAX_PARTIAL_BYTES} extracted bytes ({member_name})"
                    )
                out_f.write(chunk)

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Overlay artifact zip is empty")
        if len(infos) == 1 and infos[0].filename == "pr-preview.tar":
            mode = infos[0].external_attr >> 16
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG) or infos[0].is_dir():
                raise ValueError("Unsafe pr-preview.tar entry in overlay archive")
            if infos[0].file_size > _MAX_PARTIAL_BYTES:
                raise ValueError("Wrapped pr-preview.tar exceeds extracted byte limit")
            tar_buf = bytearray()
            with zf.open(infos[0], "r") as tar_stream:
                while True:
                    chunk = tar_stream.read(65536)
                    if not chunk:
                        break
                    tar_buf.extend(chunk)
                    if len(tar_buf) > _MAX_PARTIAL_BYTES:
                        raise ValueError("Wrapped pr-preview.tar exceeds extracted byte limit")
            with tarfile.open(fileobj=io.BytesIO(tar_buf), mode="r:*") as tf:
                for member in tf.getmembers():
                    if member.issym() or member.islnk():
                        raise ValueError(f"Unsafe link in archive: {member.name}")
                    if not (member.isreg() or member.isdir()):
                        raise ValueError(f"Unsupported archive entry type: {member.name}")
                    dest_path = _validate_archive_member_path(
                        member.name, target_root, is_dir=member.isdir()
                    )
                    _record_member(member.name, member.isdir())
                    if member.isdir():
                        dest_path.mkdir(parents=True, exist_ok=True)
                    else:
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            raise ValueError(f"Could not read file from archive: {member.name}")
                        with extracted:
                            _copy_bounded(extracted, dest_path, member.name)
        else:
            for info in infos:
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError(f"Unsafe symlink in archive: {info.filename}")
                file_type = stat.S_IFMT(mode)
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError(f"Unsupported archive entry type: {info.filename}")
                is_dir = info.is_dir() or file_type == stat.S_IFDIR
                dest_path = _validate_archive_member_path(info.filename, target_root, is_dir=is_dir)
                _record_member(info.filename, is_dir)
                if is_dir:
                    dest_path.mkdir(parents=True, exist_ok=True)
                else:
                    with zf.open(info, "r") as extracted:
                        _copy_bounded(extracted, dest_path, info.filename)
    if file_count == 0:
        raise ValueError("Overlay artifact archive contains no files")


def _validate_dispatch(dispatch_dir: Path, entry: dict[str, Any]) -> None:
    expected_dir = dispatch_dir.name
    entry_lanes = entry.get("lanes")
    if not isinstance(entry_lanes, list) or not entry_lanes:
        raise ValueError(f"Overlay entry {expected_dir} must carry non-empty lane accounting")

    if dispatch_dir.is_symlink() or not dispatch_dir.is_dir():
        raise ValueError(f"Overlay missing dispatch directory {expected_dir}")
    index_html = dispatch_dir / "index.html"
    if index_html.is_symlink() or not index_html.is_file():
        raise ValueError(f"Overlay missing {expected_dir}/index.html")
    disk_lanes = _load_strict_json_file(dispatch_dir / "lanes.json")
    if disk_lanes != entry_lanes:
        raise ValueError(f"Overlay {expected_dir}/lanes.json does not match runs.json lanes")

    seen_lanes: set[tuple[str, str]] = set()
    seen_run_ids: set[str] = set()
    for lane in entry_lanes:
        if not isinstance(lane, dict):
            raise ValueError("Overlay lane record must be an object")
        for field in _PARTIAL_LANE_FIELDS:
            if not isinstance(lane.get(field), str):
                raise ValueError(f"Overlay lane record has invalid {field!r}")
        robot = lane["robot"]
        scenario = lane["scenario"]
        if not robot or not scenario:
            raise ValueError("Overlay lane record must identify robot and scenario")
        key = (robot, scenario)
        if key in seen_lanes:
            raise ValueError(f"Duplicate overlay lane record for {robot}/{scenario}")
        seen_lanes.add(key)

        status = lane["status"]
        if status not in _PARTIAL_LANE_STATUSES:
            raise ValueError(f"Overlay lane {robot}/{scenario} has invalid status {status!r}")
        lane_run_id = lane["run_id"]
        verdict = lane["verdict"]
        if lane_run_id:
            if lane_run_id in seen_run_ids:
                raise ValueError(
                    f"Duplicate overlay run_id {lane_run_id!r} across lanes"
                )
            seen_run_ids.add(lane_run_id)
        if status == "missing":
            if lane_run_id or verdict:
                raise ValueError(
                    f"Missing overlay lane {robot}/{scenario} must not carry a run_id or verdict"
                )
        elif status == "recorded" or lane_run_id:
            if not _is_safe_run_id(lane_run_id):
                raise ValueError(f"Overlay lane {robot}/{scenario} has invalid run_id")
            doc_verdict = _check_run_manifest(dispatch_dir, lane_run_id).get("verdict")
            if not isinstance(doc_verdict, str) or doc_verdict not in _RUN_VERDICTS or verdict != doc_verdict:
                raise ValueError(
                    f"Overlay lane {robot}/{scenario} verdict {verdict!r} does not match a valid run.json verdict {doc_verdict!r}"
                )
        elif verdict not in ("", "ERROR"):
            raise ValueError(f"Error overlay lane {robot}/{scenario} without run_id must not carry verdict {verdict!r}")

    # Even zero-record overlays may contain an empty index, but never unaccounted runs.
    index_path = dispatch_dir / "index.json"
    indexed_manifests: dict[str, str] = {}
    if index_path.exists() or seen_run_ids:
        report_index = _load_strict_json_file(index_path)
        raw_runs = report_index.get("runs") if isinstance(report_index, dict) else None
        if not isinstance(raw_runs, list):
            raise ValueError(f"Overlay {expected_dir}/index.json must list runs")
        for item in raw_runs:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                raise ValueError(f"Overlay {expected_dir}/index.json has invalid run entry")
            item_id = item["id"]
            if not _is_safe_run_id(item_id) or item_id in indexed_manifests:
                raise ValueError(f"Overlay {expected_dir}/index.json has invalid or duplicate run id {item_id!r}")
            manifest = item.get("manifest")
            if manifest != f"runs/{item_id}/run.json":
                raise ValueError(f"Overlay {expected_dir}/index.json entry {item_id!r} has mismatched manifest")
            indexed_manifests[item_id] = manifest
            if item_id in seen_run_ids and "verdict" in item:
                if item["verdict"] != _check_run_manifest(dispatch_dir, item_id).get("verdict"):
                    raise ValueError(f"Overlay index verdict mismatch for {item_id}")
    if set(indexed_manifests) != seen_run_ids:
        raise ValueError(f"Overlay {expected_dir}/index.json runs do not match lane accounting")
    runs_root = dispatch_dir / "runs"
    if runs_root.exists() and not runs_root.is_dir():
        raise ValueError(f"Overlay {expected_dir}/runs is not a directory")
    actual = {item.name for item in runs_root.iterdir()} if runs_root.is_dir() else set()
    if actual != seen_run_ids:
        raise ValueError(f"Overlay {expected_dir}/runs directories do not match lane accounting")


def validate_partial_overlay_zip(
    zip_bytes: bytes,
    *,
    run: dict[str, Any],
    stage_parent: Path | None = None,
    get_json: GetJson | None = None,
    allow_cancelled: bool = False,
) -> None:
    """Verify every dispatch against workflow identity and complete lane accounting."""
    run_id = _parse_positive_int(run.get("id"), field_name="run.id")
    attempt = _parse_positive_int(run.get("run_attempt"), field_name="run.run_attempt", default=1)
    head_sha = str(run.get("head_sha") or "")
    if not SHA.fullmatch(head_sha):
        raise ValueError("Overlay workflow run is missing valid head_sha")
    expected_dir = f"{run_id}-{attempt}"
    temp_dir_arg = str(stage_parent) if stage_parent is not None else None
    with tempfile.TemporaryDirectory(prefix="partial-overlay-check-", dir=temp_dir_arg) as stage:
        stage_root = Path(stage).resolve()
        _extract_partial_overlay_bounded(zip_bytes, stage_root)
        runs_meta = _load_strict_json_file(stage_root / "runs.json")
        if not isinstance(runs_meta, list) or not runs_meta:
            raise ValueError("Overlay runs.json must be a non-empty list")
        seen_dirs: set[str] = set()
        for entry in runs_meta:
            if not isinstance(entry, dict):
                raise ValueError("Overlay runs.json entries must be objects")
            rid = _parse_positive_int(entry.get("run_id"), field_name="entry.run_id")
            att = _parse_positive_int(entry.get("run_attempt"), field_name="entry.run_attempt")
            dirname = f"{rid}-{att}"
            if entry.get("dir") != dirname or dirname in seen_dirs:
                raise ValueError(f"Invalid or duplicate overlay dispatch {dirname}")
            seen_dirs.add(dirname)
            if entry.get("commit") != head_sha:
                raise ValueError(f"Overlay entry commit mismatch for {dirname}")
            if dirname != expected_dir:
                # Producer carries earlier dispatches of this exact head. Validate the
                # exact attempt using the already-authorized read-only Actions client.
                if (rid, att) >= (run_id, attempt) or get_json is None:
                    raise ValueError(f"Unverified historical overlay dispatch {dirname}")
                repo = (run.get("repository") or {}).get("full_name")
                if not repo:
                    raise ValueError(f"Missing repository for historical dispatch {dirname}")
                prior = get_json(f"{API}/repos/{repo}/actions/runs/{rid}/attempts/{att}")
                if (
                    not isinstance(prior, dict)
                    or prior.get("id") != rid
                    or prior.get("run_attempt") != att
                    or prior.get("head_branch") != run.get("head_branch")
                    or prior.get("path") != run.get("path")
                    or not is_trusted_overlay_run(
                        prior, repo, head_sha, allow_partial=True, workflow=str(run.get("path") or ""),
                        allow_cancelled=allow_cancelled
                    )
                ):
                    raise ValueError(f"Unverified historical overlay dispatch {dirname}")
            _validate_dispatch(stage_root / dirname, entry)
        if expected_dir not in seen_dirs:
            raise ValueError(f"Overlay runs.json must contain exactly one entry for {expected_dir}")
        actual = {item.name for item in stage_root.iterdir() if item.name not in ("runs.json", "index.html")}
        if actual != seen_dirs:
            raise ValueError("Overlay archive contains unaccounted dispatch entries")


def _is_https_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.netloc)


def _find_overlay_artifact_in_runs(
    get_json: GetJson,
    repo: str,
    artifact_name: str,
    candidates: list[dict[str, Any]],
    *,
    get_bytes: GetBytes | None = None,
    validate_partial: bool = False,
    allow_cancelled: bool = False,
    stage_parent: Path | None = None,
) -> tuple[dict[str, Any], str, bytes | None] | None:
    encoded_artifact = urllib.parse.quote(artifact_name, safe="")
    seen_run_ids: set[int] = set()

    def _run_sort_key(run: dict[str, Any]) -> tuple[int, int]:
        return (
            _parse_positive_int(run.get("id"), field_name="run.id"),
            _parse_positive_int(run.get("run_attempt"), field_name="run.run_attempt", default=1),
        )

    valid_candidates: list[dict[str, Any]] = []
    for run in candidates:
        try:
            _run_sort_key(run)
        except ValueError as exc:
            print(f"Warning: skipping overlay run with invalid identity: {exc}", file=sys.stderr)
            continue
        valid_candidates.append(run)

    for run in sorted(valid_candidates, key=_run_sort_key, reverse=True):
        run_id = _parse_positive_int(run.get("id"), field_name="run.id")
        if run_id in seen_run_ids:
            continue
        seen_run_ids.add(run_id)
        artifacts_url = (
            f"{API}/repos/{repo}/actions/runs/{run_id}/artifacts?name={encoded_artifact}"
        )
        matching_artifacts = [
            artifact
            for artifact in paginate(get_json, artifacts_url, "artifacts")
            if artifact.get("name") == artifact_name and artifact.get("expired") is False
        ]
        matching_artifacts.sort(key=lambda a: int(a.get("id") or 0), reverse=True)
        for artifact in matching_artifacts:
            download_url = artifact.get("archive_download_url")
            if isinstance(download_url, str):
                cleaned_url = download_url.strip()
                if _is_https_url(cleaned_url):
                    if validate_partial:
                        if get_bytes is None:
                            raise ValueError("get_bytes is required to validate partial overlay artifacts")
                        try:
                            zip_bytes = get_bytes(cleaned_url)
                            validate_partial_overlay_zip(
                                zip_bytes, run=run, stage_parent=stage_parent, get_json=get_json,
                                allow_cancelled=allow_cancelled
                            )
                        except (
                            urllib.error.URLError,
                            ValueError,
                            RuntimeError,
                            zipfile.BadZipFile,
                            zipfile.LargeZipFile,
                            tarfile.TarError,
                            zlib.error,
                            EOFError,
                            OSError,
                        ) as exc:
                            print(
                                f"Warning: rejecting invalid overlay artifact {artifact_name} "
                                f"from run {run_id}: {exc}",
                                file=sys.stderr,
                            )
                            continue
                        return run, cleaned_url, zip_bytes
                    return run, cleaned_url, None
    return None


def find_preview_artifact_url(
    get_json: GetJson, repo: str, workflow: str, head_sha: str
) -> str | None:
    """Return the archive URL of the newest valid preview artifact for exactly head_sha."""
    encoded_workflow = urllib.parse.quote(workflow, safe="")
    runs_url = (
        f"{API}/repos/{repo}/actions/workflows/{encoded_workflow}/runs"
        f"?head_sha={head_sha}&event=pull_request&status=success"
    )
    runs = paginate(get_json, runs_url, "workflow_runs")
    candidates = [run for run in runs if is_trusted_preview_run(run, repo, head_sha)]
    for run in sorted(candidates, key=lambda r: (int(r["id"]), int(r.get("run_attempt") or 1)), reverse=True):
        artifacts_url = (
            f"{API}/repos/{repo}/actions/runs/{int(run['id'])}/artifacts?name={PREVIEW_ARTIFACT}"
        )
        for artifact in paginate(get_json, artifacts_url, "artifacts"):
            if artifact.get("name") == PREVIEW_ARTIFACT and not artifact.get("expired", False):
                return str(artifact["archive_download_url"])
    return None


def _find_overlay_artifact_with_bytes(
    get_json: GetJson,
    repo: str,
    workflow: str,
    artifact_name: str,
    head_sha: str,
    *,
    get_bytes: GetBytes | None = None,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
    stage_parent: Path | None = None,
) -> tuple[dict[str, Any], str, bytes | None] | None:
    encoded_workflow = urllib.parse.quote(workflow, safe="")
    status = "completed" if allow_partial else "success"
    runs_url = (
        f"{API}/repos/{repo}/actions/workflows/{encoded_workflow}/runs"
        f"?head_sha={head_sha}&status={status}"
    )
    runs = paginate(get_json, runs_url, "workflow_runs")
    candidates = [
        run
        for run in runs
        if is_trusted_overlay_run(
            run, repo, head_sha, allow_partial=allow_partial, workflow=workflow, allow_cancelled=allow_cancelled
        )
    ]
    return _find_overlay_artifact_in_runs(
        get_json,
        repo,
        artifact_name,
        candidates,
        get_bytes=get_bytes,
        validate_partial=allow_partial,
        stage_parent=stage_parent, allow_cancelled=allow_cancelled,
    )


def find_overlay_artifact_url(
    get_json: GetJson,
    repo: str,
    workflow: str,
    artifact_name: str,
    head_sha: str,
    *,
    get_bytes: GetBytes | None = None,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
) -> str | None:
    """Return the archive URL of the newest valid overlay artifact for exactly head_sha."""
    found = _find_overlay_artifact_with_bytes(
        get_json,
        repo,
        workflow,
        artifact_name,
        head_sha,
        get_bytes=get_bytes,
        allow_partial=allow_partial, allow_cancelled=allow_cancelled,
    )
    return found[1] if found is not None else None


def _find_default_branch_overlay_run_and_url(
    get_json: GetJson,
    repo: str,
    workflow: str,
    artifact_name: str,
    branch: str,
    *,
    get_bytes: GetBytes | None = None,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
    stage_parent: Path | None = None,
) -> tuple[dict[str, Any], str, bytes | None] | None:
    """Scan default-branch workflow_dispatch runs newest-page-first and stop at the first valid artifact.

    Unlike head_sha queries, default-branch run history grows without bound, so eager
    full pagination would waste API calls and eventually hard-fail deploys past MAX_PAGES.
    """
    encoded_workflow = urllib.parse.quote(workflow, safe="")
    encoded_branch = urllib.parse.quote(branch, safe="")
    status = "completed" if allow_partial else "success"
    base_url = (
        f"{API}/repos/{repo}/actions/workflows/{encoded_workflow}/runs"
        f"?branch={encoded_branch}&event={DEFAULT_BRANCH_OVERLAY_EVENT}&status={status}"
    )
    for page in range(1, MAX_PAGES + 1):
        data = get_json(f"{base_url}&per_page={PAGE_SIZE}&page={page}")
        batch = data.get("workflow_runs", [])
        candidates = [
            run
            for run in batch
            if is_trusted_default_branch_overlay_run(
                run, repo, branch, allow_partial=allow_partial, workflow=workflow, allow_cancelled=allow_cancelled
            )
        ]
        found = _find_overlay_artifact_in_runs(
            get_json,
            repo,
            artifact_name,
            candidates,
            get_bytes=get_bytes,
            validate_partial=allow_partial,
            stage_parent=stage_parent, allow_cancelled=allow_cancelled,
        )
        if found is not None:
            return found
        if len(batch) < PAGE_SIZE:
            return None
    print(
        f"Warning: searched {MAX_PAGES * PAGE_SIZE} default-branch runs of {workflow} on {branch} "
        f"without finding an unexpired {artifact_name} artifact; skipping default-branch overlay",
        file=sys.stderr,
    )
    return None


def find_default_branch_overlay_artifact_url(
    get_json: GetJson,
    repo: str,
    workflow: str,
    artifact_name: str,
    branch: str,
    *,
    get_bytes: GetBytes | None = None,
    allow_partial: bool = False,
    allow_cancelled: bool = False,
) -> str | None:
    """Return the archive URL of the newest valid workflow_dispatch overlay artifact on branch."""
    found = _find_default_branch_overlay_run_and_url(
        get_json,
        repo,
        workflow,
        artifact_name,
        branch,
        get_bytes=get_bytes,
        allow_partial=allow_partial, allow_cancelled=allow_cancelled,
    )
    return found[1] if found is not None else None


def render_pr_index_html(repo: str, previews: list[dict[str, Any]]) -> str:
    """Render a clean HTML index page listing active PR previews."""
    rows = []
    for pr in sorted(previews, key=lambda item: item["number"], reverse=True):
        num = pr["number"]
        title = html.escape(pr["title"])
        sha = html.escape(pr["sha"][:7])
        rows.append(
            f'      <li><a href="./{num}/">PR #{num}: {title}</a> '
            f'<span class="sha">({sha})</span></li>'
        )
    if rows:
        body = "    <ul>\n" + "\n".join(rows) + "\n    </ul>"
    else:
        body = "    <p>No active pull request previews are currently published.</p>"

    escaped_repo = html.escape(repo)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pull Request Previews — {escaped_repo}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 48rem; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.6; color: #1f2328; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 0.5rem; }}
    p.back {{ margin-top: 0; margin-bottom: 2rem; }}
    ul {{ padding-left: 1.25rem; }}
    li {{ margin: 0.5rem 0; }}
    a {{ color: #0969da; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    .sha {{ color: #656d76; font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.9em; }}
  </style>
</head>
<body>
  <h1>Pull Request Previews</h1>
  <p class="back"><a href="../">&larr; Back to main documentation</a></p>
{body}
</body>
</html>
"""


def render_missing_overlay_html(
    repo: str,
    subdir_rel: PurePosixPath,
    message: str,
    *,
    back_href: str,
    context_label: str,
) -> str:
    """Render a minimal placeholder page when no matching overlay artifact exists."""
    escaped_repo = html.escape(repo, quote=True)
    escaped_subdir = html.escape(subdir_rel.as_posix(), quote=True)
    escaped_message = html.escape(message, quote=True)
    escaped_back = html.escape(back_href, quote=True)
    escaped_context = html.escape(context_label, quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escaped_subdir}/ unavailable — {escaped_repo}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 48rem; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.6; color: #1f2328; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 0.5rem; }}
    p.meta {{ color: #656d76; font-size: 0.95rem; }}
    p.back {{ margin-top: 1.5rem; }}
    a {{ color: #0969da; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <h1>{escaped_subdir}/ unavailable</h1>
  <p>{escaped_message}</p>
  <p class="meta">No matching published overlay was found for {escaped_context}.</p>
  <p class="back"><a href="{escaped_back}">&larr; Back to manual</a></p>
</body>
</html>
"""


def write_missing_overlay_page(
    target_root: Path,
    subdir_rel: PurePosixPath,
    *,
    repo: str,
    message: str,
    context_label: str,
    stage_parent: Path | None = None,
) -> bool:
    """Atomically install a placeholder index.html at target_root/subdir_rel without overwriting."""
    validated_message = validate_overlay_missing_message(message)
    if not validated_message:
        raise ValueError("Invalid overlay missing message: must be non-empty")

    root_resolved, overlay_dir = _check_overlay_target(target_root, subdir_rel)
    collision = _find_existing_case_insensitive_collision(root_resolved, subdir_rel)
    if collision is not None:
        print(
            f"Warning: skipping missing-overlay placeholder: existing path collides at "
            f"{collision.relative_to(root_resolved)}",
            file=sys.stderr,
        )
        return False

    back_href = "../" * len(subdir_rel.parts)
    page_html = render_missing_overlay_html(
        repo,
        subdir_rel,
        validated_message,
        back_href=back_href,
        context_label=context_label,
    )
    staging_parent = stage_parent if stage_parent is not None else root_resolved.parent

    with tempfile.TemporaryDirectory(
        prefix="living-proof-labs-overlay-", dir=staging_parent
    ) as stage_root:
        stage_dir = Path(stage_root) / "overlay"
        stage_dir.mkdir()
        (stage_dir / "index.html").write_text(page_html, encoding="utf-8")

        created_parents: list[Path] = []
        current = root_resolved
        try:
            for part in subdir_rel.parts[:-1]:
                current = current / part
                if not current.exists():
                    current.mkdir()
                    created_parents.append(current)

            _, overlay_dir = _check_overlay_target(target_root, subdir_rel)
            collision = _find_existing_case_insensitive_collision(root_resolved, subdir_rel)
            if collision is not None or overlay_dir.exists():
                target_label = (
                    collision.relative_to(root_resolved)
                    if collision is not None
                    else overlay_dir.relative_to(root_resolved)
                )
                print(
                    f"Warning: skipping missing-overlay placeholder: existing path collides at "
                    f"{target_label}",
                    file=sys.stderr,
                )
                _cleanup_created_parents(created_parents)
                return False

            os.rename(stage_dir, overlay_dir)
        except Exception:
            _cleanup_created_parents(created_parents)
            raise
    return True


def check_main_dir(main_dir: Path) -> None:
    """Refuse to assemble a site whose main content is missing or collides with previews."""
    index_path = main_dir / "index.html"
    if index_path.is_symlink() or not index_path.is_file():
        raise ValueError(f"Main manual {main_dir} has no index.html; refusing to publish")
    pr_path = main_dir / "pr"
    if pr_path.is_symlink() or pr_path.exists():
        raise ValueError(f"Main manual {main_dir} already has a pr/ entry; it is reserved for previews")


def assemble_site(
    repo: str,
    workflow: str,
    main_dir: Path,
    output_dir: Path,
    get_json: GetJson,
    get_bytes: GetBytes,
    *,
    overlay_workflow: str = "",
    overlay_artifact: str = DEFAULT_OVERLAY_ARTIFACT,
    overlay_subdir: str = DEFAULT_OVERLAY_SUBDIR,
    overlay_default_branch: bool = False,
    default_branch: str = "",
    overlay_missing_message: str = "",
    overlay_allow_partial: bool = False,
    overlay_allow_cancelled: bool = False,
) -> list[dict[str, Any]]:
    """Copy main_dir unchanged into output_dir and add eligible previews under pr/<number>/."""
    check_main_dir(main_dir)
    overlay_wf = validate_overlay_workflow(overlay_workflow)
    validated_overlay_artifact = ""
    validated_overlay_subdir: PurePosixPath | None = None
    validated_default_branch = ""
    validated_missing_message = validate_overlay_missing_message(overlay_missing_message)
    if validated_missing_message and not overlay_wf:
        raise ValueError("--overlay-missing-message requires --overlay-workflow")
    if overlay_allow_partial and not overlay_wf:
        raise ValueError("--overlay-allow-partial requires --overlay-workflow")
    if overlay_allow_cancelled and not (overlay_wf and overlay_allow_partial):
        raise ValueError("--overlay-allow-cancelled requires --overlay-workflow and --overlay-allow-partial")
    if overlay_wf:
        validated_overlay_artifact = validate_overlay_artifact(overlay_artifact)
        validated_overlay_subdir = validate_overlay_subdir(overlay_subdir)
    if overlay_default_branch:
        if not overlay_wf:
            raise ValueError("--overlay-default-branch requires --overlay-workflow")
        validated_default_branch = validate_default_branch(default_branch)
        assert validated_overlay_subdir is not None
        validate_default_branch_overlay_subdir(validated_overlay_subdir)

    if output_dir.exists():
        shutil.rmtree(output_dir)
    shutil.copytree(main_dir, output_dir)
    overlay_stage_parent = output_dir.resolve().parent

    pulls = paginate(get_json, f"{API}/repos/{repo}/pulls?state=open")

    published: list[dict[str, Any]] = []
    for pr in pulls:
        number = pr.get("number")
        if not isinstance(number, int) or not is_same_repo_pr(pr, repo):
            print(f"Skipping PR #{number}: not an open same-repository PR", file=sys.stderr)
            continue

        head_sha = str((pr.get("head") or {}).get("sha") or "")
        if not SHA.match(head_sha):
            print(f"Skipping PR #{number}: unexpected head sha", file=sys.stderr)
            continue
        pr_dir = output_dir / "pr" / str(number)
        try:
            artifact_url = find_preview_artifact_url(get_json, repo, workflow, head_sha)
            if artifact_url is None:
                print(
                    f"Skipping PR #{number}: no successful {workflow} preview for {head_sha[:7]}",
                    file=sys.stderr,
                )
                continue
            extract_preview_from_zip(get_bytes(artifact_url), pr_dir)
            published.append(
                {
                    "number": number,
                    "title": str(pr.get("title") or f"Pull Request #{number}"),
                    "sha": head_sha,
                }
            )
            print(f"Published PR #{number} ({head_sha[:7]}) to pr/{number}/")
        except (urllib.error.URLError, ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
            print(f"Warning: failed to publish PR #{number}: {exc}", file=sys.stderr)
            if pr_dir.exists():
                shutil.rmtree(pr_dir)
            continue

        if overlay_wf and validated_overlay_subdir is not None:
            try:
                found_pr_overlay = _find_overlay_artifact_with_bytes(
                    get_json,
                    repo,
                    overlay_wf,
                    validated_overlay_artifact,
                    head_sha,
                    get_bytes=get_bytes,
                    allow_partial=overlay_allow_partial,
                    stage_parent=overlay_stage_parent, allow_cancelled=overlay_allow_cancelled,
                )
                if found_pr_overlay is None:
                    qualifier = "completed" if overlay_allow_partial else "successful"
                    print(
                        f"Skipping overlay for PR #{number}: no {qualifier} {overlay_wf} "
                        f"artifact {validated_overlay_artifact} for {head_sha[:7]}",
                        file=sys.stderr,
                    )
                    if validated_missing_message:
                        wrote = write_missing_overlay_page(
                            pr_dir,
                            validated_overlay_subdir,
                            repo=repo,
                            message=validated_missing_message,
                            context_label=f"PR #{number} ({head_sha[:7]})",
                            stage_parent=overlay_stage_parent,
                        )
                        if wrote:
                            print(
                                f"Wrote missing-overlay placeholder for PR #{number} "
                                f"-> pr/{number}/{validated_overlay_subdir}/index.html"
                            )
                else:
                    _pr_overlay_run, overlay_url, preloaded_bytes = found_pr_overlay
                    replace_overlay_subdir(
                        pr_dir,
                        validated_overlay_subdir,
                        preloaded_bytes if preloaded_bytes is not None else get_bytes(overlay_url),
                        stage_parent=overlay_stage_parent,
                    )
                    print(
                        f"Applied overlay {validated_overlay_artifact} from {overlay_wf} "
                        f"to PR #{number} ({head_sha[:7]}) -> pr/{number}/{validated_overlay_subdir}/"
                    )
            except (
                urllib.error.URLError,
                ValueError,
                zipfile.BadZipFile,
                zipfile.LargeZipFile,
                tarfile.TarError,
                zlib.error,
                EOFError,
                OSError,
            ) as exc:
                print(
                    f"Warning: failed to apply overlay for PR #{number}: {exc}",
                    file=sys.stderr,
                )

    pr_root = output_dir / "pr"
    pr_root.mkdir(parents=True, exist_ok=True)
    (pr_root / "index.html").write_text(render_pr_index_html(repo, published), encoding="utf-8")

    if overlay_default_branch and validated_overlay_subdir is not None:
        try:
            _check_overlay_target(output_dir, validated_overlay_subdir)
            collision = _find_existing_case_insensitive_collision(
                output_dir, validated_overlay_subdir
            )
            if collision is not None:
                print(
                    f"Warning: skipping default-branch overlay: main manual already contains "
                    f"{collision.relative_to(output_dir)}",
                    file=sys.stderr,
                )
            else:
                found = _find_default_branch_overlay_run_and_url(
                    get_json,
                    repo,
                    overlay_wf,
                    validated_overlay_artifact,
                    validated_default_branch,
                    get_bytes=get_bytes,
                    allow_partial=overlay_allow_partial,
                    stage_parent=overlay_stage_parent, allow_cancelled=overlay_allow_cancelled,
                )
                if found is None:
                    qualifier = "completed" if overlay_allow_partial else "successful"
                    print(
                        f"Skipping default-branch overlay: no {qualifier} {overlay_wf} "
                        f"{DEFAULT_BRANCH_OVERLAY_EVENT} artifact {validated_overlay_artifact} "
                        f"for {validated_default_branch}",
                        file=sys.stderr,
                    )
                    if validated_missing_message:
                        wrote = write_missing_overlay_page(
                            output_dir,
                            validated_overlay_subdir,
                            repo=repo,
                            message=validated_missing_message,
                            context_label=validated_default_branch,
                            stage_parent=overlay_stage_parent,
                        )
                        if wrote:
                            print(
                                f"Wrote missing-overlay placeholder for {validated_default_branch} "
                                f"-> {validated_overlay_subdir}/index.html"
                            )
                else:
                    overlay_run, overlay_url, preloaded_bytes = found
                    overlay_sha = str(overlay_run.get("head_sha") or "")
                    replace_overlay_subdir(
                        output_dir,
                        validated_overlay_subdir,
                        preloaded_bytes if preloaded_bytes is not None else get_bytes(overlay_url),
                        stage_parent=overlay_stage_parent,
                        allow_replace=False,
                    )
                    print(
                        f"Applied default-branch overlay {validated_overlay_artifact} from "
                        f"{overlay_wf} ({validated_default_branch}@{overlay_sha[:7]}, "
                        f"run {overlay_run['id']}) -> {validated_overlay_subdir}/"
                    )
        except (
            urllib.error.URLError,
            ValueError,
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            tarfile.TarError,
            zlib.error,
            EOFError,
            OSError,
        ) as exc:
            print(
                f"Warning: failed to apply default-branch overlay for {validated_default_branch}: {exc}",
                file=sys.stderr,
            )

    return published


def resolve_latest_release(get_json: GetJson, repo: str) -> dict[str, str]:
    """Return {tag, version, commit} of the latest published release, or raise NoReleaseError."""
    try:
        release = get_json(f"{API}/repos/{repo}/releases/latest")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NoReleaseError(f"{repo} has no published release") from exc
        raise
    if release.get("draft") or release.get("prerelease"):
        raise ValueError("The latest release is a draft or prerelease")
    tag = str(release.get("tag_name") or "")
    match = RELEASE_TAG.match(tag)
    if not match:
        raise ValueError(f"Latest release tag {tag!r} is not vX.Y.Z")

    ref = get_json(f"{API}/repos/{repo}/git/ref/tags/{urllib.parse.quote(tag, safe='')}")
    obj = ref.get("object") or {}
    for _ in range(3):  # peel annotated tags
        if obj.get("type") == "commit":
            break
        if obj.get("type") != "tag":
            raise ValueError(f"Tag {tag} points at a {obj.get('type')!r}, not a commit")
        obj = get_json(f"{API}/repos/{repo}/git/tags/{obj['sha']}").get("object") or {}
    commit = str(obj.get("sha") or "")
    if obj.get("type") != "commit" or not SHA.match(commit):
        raise ValueError(f"Could not resolve tag {tag} to a commit")
    return {"tag": tag, "version": match.group(1), "commit": commit}


def _write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(lines)
    print(lines, end="")


def _is_run_completed(run: dict[str, Any]) -> bool:
    return run.get("status") == "completed" or run.get("conclusion") is not None


def verify_release_manual_dir(target: Path, tag: str, commit: str) -> None:
    """Verify target contains a release manual matching the exact semver tag and commit."""
    match = RELEASE_TAG.fullmatch(tag)
    if not match or not SHA.fullmatch(commit):
        raise ValueError("Invalid identity for the release manual")
    if target.is_symlink() or not target.is_dir():
        raise ValueError(f"Release manual directory is missing or a symlink: {target}")
    for root, dirs, files in os.walk(target, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            entry = root_path / name
            if entry.is_symlink():
                raise ValueError(f"Release manual directory contains a symlink: {entry}")
    check_main_dir(target)
    build_path = target / "build.json"
    if build_path.is_symlink():
        raise ValueError(f"Release bundle metadata must not be a symlink: {build_path}")
    try:
        build_stat = build_path.lstat()
    except OSError as exc:
        raise ValueError(f"Release bundle metadata is missing or unreadable: {build_path}") from exc
    if not stat.S_ISREG(build_stat.st_mode):
        raise ValueError(f"Release bundle metadata must be a regular file: {build_path}")
    try:
        build = json.loads(build_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Release bundle metadata is invalid JSON: {build_path}") from exc
    if (
        not isinstance(build, dict)
        or build.get("edition") != "release"
        or build.get("version") != match.group(1)
        or build.get("source_commit") != commit
    ):
        raise ValueError("Release bundle identity does not match its tag and commit")


def restore_release(
    *,
    repo: str,
    workflow: str,
    branch: str,
    tag: str,
    commit: str,
    target: Path,
    get_json: GetJson,
    get_bytes: GetBytes,
    wait_seconds: float = 0.0,
    poll_interval: float = 10.0,
    empty_runs_grace: float = 15.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> None:
    """Restore the exact main bundle built by the trusted release workflow."""
    if not repo.strip() or not workflow.strip() or not branch.strip():
        raise ValueError("Repository, workflow, and branch must be non-empty")
    match = RELEASE_TAG.fullmatch(tag)
    if not match or not SHA.fullmatch(commit):
        raise ValueError("Invalid identity for the release manual")
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError("wait_seconds must be finite and non-negative")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll_interval must be finite and positive")
    if not math.isfinite(empty_runs_grace) or empty_runs_grace < 0:
        raise ValueError("empty_runs_grace must be finite and non-negative")
    if target.exists():
        raise ValueError(f"Release destination already exists: {target}")

    base = f"{API}/repos/{repo}/actions"
    encoded_workflow = urllib.parse.quote(workflow, safe="")
    # Do not filter status=success: when the release deploy job is queued behind
    # this preview job on repository-manual-pages, the release workflow stays
    # in_progress even after build-manual has uploaded its verified artifact.
    # Do not filter event=push: callers such as livingproof-sim-gazebo trigger
    # their release workflow via workflow_run after main verification passes.
    filters = urllib.parse.urlencode({"branch": branch, "head_sha": commit})
    start = monotonic_fn()
    deadline = start + wait_seconds

    while True:
        runs = paginate(get_json, f"{base}/workflows/{encoded_workflow}/runs?{filters}", "workflow_runs")
        matching_runs = [
            run
            for run in runs
            if (
                run.get("head_sha") == commit
                and run.get("head_branch") == branch
                and run.get("event") in {"push", "workflow_run"}
                and (run.get("head_repository") or {}).get("full_name") == repo
            )
        ]
        eligible_runs = [
            run
            for run in matching_runs
            if not _is_run_completed(run) or run.get("conclusion") == "success"
        ]
        eligible_runs.sort(
            key=lambda r: (int(r["id"]), int(r.get("run_attempt") or 1)),
            reverse=True,
        )

        saw_expired = False
        for run in eligible_runs:
            run_id = int(run["id"])
            attempt = int(run.get("run_attempt") or 1)
            name = f"github-pages-{tag}-{commit}-{run_id}-{attempt}"
            encoded_name = urllib.parse.quote(name, safe="")
            artifacts = paginate(
                get_json, f"{base}/runs/{run_id}/artifacts?name={encoded_name}", "artifacts"
            )
            for artifact in artifacts:
                if artifact.get("name") != name:
                    continue
                if artifact.get("expired") is True:
                    saw_expired = True
                    continue
                if artifact.get("expired") is not False:
                    continue
                if target.exists():
                    raise ValueError(f"Release destination already exists: {target}")
                # Never reuse the release job's final combined 'github-pages' artifact:
                # it already contains previews, which must be rebuilt from current PR heads.
                zip_bytes = get_bytes(f"{base}/artifacts/{int(artifact['id'])}/zip")
                try:
                    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                        safe_extract_tar_bytes(zf.read("artifact.tar"), target)
                    verify_release_manual_dir(target, tag, commit)
                except Exception:
                    shutil.rmtree(target, ignore_errors=True)
                    raise
                print(f"Restored exact release Pages artifact {artifact['id']} for {tag}")
                return

        now = monotonic_fn()
        remaining = deadline - now
        any_active = any(not _is_run_completed(run) for run in matching_runs)
        if any_active:
            budget = remaining
        elif not matching_runs and not saw_expired:
            budget = min(remaining, (start + empty_runs_grace) - now)
        else:
            budget = 0.0
        if budget <= 0:
            break
        delay = min(poll_interval, budget)
        print(
            f"Waiting {delay:.1f}s for release Pages bundle {tag} from {workflow}...",
            file=sys.stderr,
        )
        sleep_fn(delay)

    raise MissingReleaseBundleError(
        f"Release bundle for {tag} is missing or expired; leave Pages unchanged"
    )


def prepare_size_guard(version: str, temp: Path) -> Path:
    """Install the pinned shared reporter before assembling the combined site."""
    if len(version.split(".")) != 3 or not all(part.isascii() and part.isdigit() for part in version.split(".")):
        raise ValueError("size-guard-reporter-version must be an exact version such as 5.24.0")
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required to run the combined site size guard")
    env_dir = temp / "reporter"
    subprocess.run([uv, "venv", "--python", sys.executable, str(env_dir)], check=True, stdout=sys.stderr)
    subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(env_dir / "bin" / "python"),
            f"livingproof-reporter=={version}",
        ],
        check=True,
        stdout=sys.stderr,
    )
    return env_dir / "bin" / "livingproof-reporter"


def run_size_guard(
    reporter: Path,
    output: Path,
    overlay: str,
    max_site_size_mb: str,
    compress: bool,
) -> None:
    command = [str(reporter), "enforce-site-size", f"--site-dir={output}"]
    if overlay:
        first = PurePosixPath(overlay).parts[0].lower()
        if first not in ("reports", "pr"):
            command.append(f"--overlay={overlay}")
    if max_site_size_mb:
        command.append(f"--max-site-size-mb={max_site_size_mb}")
    if compress:
        command.append("--compress-trial-data")
    result = subprocess.run(command, check=False)
    if result.returncode:
        raise SystemExit(result.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    assemble = sub.add_parser("assemble", help="Assemble main manual plus open-PR previews")
    assemble.add_argument("--repo", required=True, help="owner/repo")
    assemble.add_argument("--workflow", default="manual.yml", help="Preview workflow filename")
    assemble.add_argument("--main-dir", required=True, type=Path, help="Main manual HTML directory")
    assemble.add_argument("--output-dir", required=True, type=Path, help="Combined Pages directory")
    assemble.add_argument(
        "--overlay-workflow",
        default="",
        help="Optional workflow filename supplying an overlay artifact for open PR head commits (and default-branch workflow_dispatch runs with --overlay-default-branch)",
    )
    assemble.add_argument(
        "--overlay-artifact",
        default=DEFAULT_OVERLAY_ARTIFACT,
        help="Overlay artifact name to download from --overlay-workflow",
    )
    assemble.add_argument(
        "--overlay-subdir",
        default=DEFAULT_OVERLAY_SUBDIR,
        help="Target subdirectory inside each pr/<number>/ preview (and site root with --overlay-default-branch)",
    )
    assemble.add_argument(
        "--overlay-default-branch",
        action="store_true",
        help="Also apply the latest successful same-repository workflow_dispatch overlay from --default-branch at <output-dir>/<overlay-subdir>/",
    )
    assemble.add_argument(
        "--default-branch",
        default="",
        help="Default branch name required when --overlay-default-branch is set",
    )
    assemble.add_argument(
        "--overlay-missing-message",
        default="",
        help=(
            "Optional plain-text message (<= 500 chars, no internal control chars or newlines; "
            "whitespace-only disables; requires --overlay-workflow; use --overlay-missing-message=... "
            "for leading dashes) rendered at <overlay-subdir>/index.html when no matching overlay exists"
        ),
    )
    assemble.add_argument(
        "--overlay-allow-partial",
        action="store_true",
        help=(
            "Also accept completed same-repository overlay runs whose conclusion is 'failure' "
            "(never cancelled or timed_out) after validating workflow path, ref/SHA, run ID/attempt, "
            "and lane accounting"
        ),
    )

    assemble.add_argument(
        "--overlay-allow-cancelled",
        action="store_true",
        help=(
            "With --overlay-allow-partial, also accept completed same-repository workflow_dispatch "
            "runs whose conclusion is 'cancelled', subject to the same partial-overlay validation"
        ),
    )

    assemble.add_argument(
        "--size-guard-reporter-version",
        default="",
        help="Exact livingproof-reporter version to use to enforce the combined site size limit",
    )
    assemble.add_argument(
        "--max-site-size-mb",
        default="",
        help="Combined site size limit in MB for the size guard (reporter default: 950)",
    )
    assemble.add_argument(
        "--size-guard-compress-trial-data",
        action="store_true",
        help="Compress the combined site before pruning if it exceeds the size limit",
    )

    release = sub.add_parser("resolve-release", help="Resolve the latest published release")
    release.add_argument("--repo", required=True, help="owner/repo")

    restore = sub.add_parser("restore-release", help="Restore a published release Pages bundle")
    for name in ("repo", "workflow", "branch", "tag", "commit"):
        restore.add_argument(f"--{name}", required=True)
    restore.add_argument("--target", required=True, type=Path)
    restore.add_argument(
        "--wait-seconds",
        type=float,
        default=0.0,
        help="Maximum seconds to wait for an active release workflow bundle",
    )
    restore.add_argument(
        "--poll-interval",
        type=float,
        default=10.0,
        help="Seconds between polls while waiting for an active release workflow",
    )
    restore.add_argument(
        "--allow-missing",
        action="store_true",
        help="Exit 0 with restored=false when the release bundle is missing or expired",
    )

    verify_dir = sub.add_parser(
        "verify-release-dir",
        help="Verify a built release manual directory matches the exact tag and commit",
    )
    verify_dir.add_argument("--tag", required=True)
    verify_dir.add_argument("--commit", required=True)
    verify_dir.add_argument("--target", required=True, type=Path)

    args = parser.parse_args(argv)
    if args.command == "verify-release-dir":
        verify_release_manual_dir(args.target, args.tag, args.commit)
        print(f"Verified release manual directory at {args.target} for {args.tag}")
        return 0

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN environment variable is required", file=sys.stderr)
        return 1
    get_json, get_bytes = make_client(token)

    if args.command == "resolve-release":
        try:
            _write_outputs({"has-release": "true", **resolve_latest_release(get_json, args.repo)})
        except NoReleaseError as exc:
            print(f"::notice::{exc}; nothing to publish yet")
            _write_outputs({"has-release": "false"})
        return 0

    if args.command == "restore-release":
        try:
            restore_release(
                repo=args.repo,
                workflow=args.workflow,
                branch=args.branch,
                tag=args.tag,
                commit=args.commit,
                target=args.target,
                get_json=get_json,
                get_bytes=get_bytes,
                wait_seconds=args.wait_seconds,
                poll_interval=args.poll_interval,
            )
        except MissingReleaseBundleError as exc:
            if not args.allow_missing:
                raise
            print(f"::notice::{exc}")
            _write_outputs({"restored": "false"})
            return 0
        _write_outputs({"restored": "true"})
        return 0

    enabled = bool(args.size_guard_reporter_version)
    if not enabled and (args.max_site_size_mb or args.size_guard_compress_trial_data):
        parser.error("--max-site-size-mb and --size-guard-compress-trial-data require --size-guard-reporter-version")
    with tempfile.TemporaryDirectory(prefix="lpl-size-guard-") as guard_tmp:
        reporter = prepare_size_guard(args.size_guard_reporter_version, Path(guard_tmp)) if enabled else None
        assemble_site(
            args.repo,
            args.workflow,
            args.main_dir,
            args.output_dir,
            get_json,
            get_bytes,
            overlay_workflow=args.overlay_workflow,
            overlay_artifact=args.overlay_artifact,
            overlay_subdir=args.overlay_subdir,
            overlay_default_branch=args.overlay_default_branch,
            default_branch=args.default_branch,
            overlay_missing_message=args.overlay_missing_message,
            overlay_allow_partial=args.overlay_allow_partial,
            **({"overlay_allow_cancelled": True} if args.overlay_allow_cancelled else {}),
        )
        if reporter is not None:
            overlay = args.overlay_subdir if args.overlay_workflow else ""
            run_size_guard(
                reporter,
                args.output_dir,
                overlay,
                args.max_site_size_mb,
                args.size_guard_compress_trial_data,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
