# SPDX-License-Identifier: Apache-2.0
"""Resolve and copy static passthrough directories for the build-manual action."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path, PurePosixPath

DEFAULT_STATIC_DIR = "docs/static"
RESERVED_TOP_LEVEL = frozenset(
    {
        "pr",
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
        "license.html",
        "404.html",
        "build.json",
        "search.json",
        ".nojekyll",
    }
)


def normalize_destination(dest: str) -> str:
    """Validate and normalize a relative static destination inside artifacts/manual/html."""
    raw = dest.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise ValueError(f"Invalid static destination: {dest!r}")
    if raw.startswith("/"):
        raise ValueError(f"Static destination must be relative, not absolute: {dest!r}")
    trimmed = raw.rstrip("/")
    if not trimmed:
        raise ValueError(f"Invalid static destination: {dest!r}")
    parts = PurePosixPath(trimmed).parts
    if not parts:
        raise ValueError(f"Invalid static destination: {dest!r}")
    for part in parts:
        if not part or part in {".", ".."} or part.startswith("."):
            raise ValueError(f"Unsafe static destination segment in {dest!r}: {part!r}")
    if parts[0].lower() in RESERVED_TOP_LEVEL:
        raise ValueError(
            f"Static destination {dest!r} collides with reserved manual path {parts[0]!r}"
        )
    return "/".join(parts)


def _check_no_ancestor_symlinks(path: Path, anchor: Path) -> None:
    anchor_resolved = anchor.resolve()
    rel = path.relative_to(anchor)
    current = anchor
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Static directory must not traverse a symlink: {current}")
    if path.exists() and not path.resolve().is_relative_to(anchor_resolved):
        raise ValueError(f"Static directory escapes workspace: {path}")


def validate_source_tree(src: Path, *, workspace: Path | None = None) -> None:
    """Ensure src is a real directory containing only regular files and directories."""
    if src.is_symlink():
        raise ValueError(f"Static directory must not be a symlink: {src}")
    if workspace is not None:
        _check_no_ancestor_symlinks(src, workspace)
    if not src.exists() or not src.is_dir():
        raise ValueError(f"Static directory does not exist or is not a directory: {src}")
    for item in sorted(src.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"Static directory contains a symlink: {item}")
        if not (item.is_file() or item.is_dir()):
            raise ValueError(f"Static directory contains unsupported file type: {item}")


def load_manual_static_dirs(manual_json: Path) -> list[str]:
    """Read optional static_dirs from tools/manual/manual.json."""
    if not manual_json.is_file():
        return []
    data = json.loads(manual_json.read_text(encoding="utf-8"))
    raw = data.get("static_dirs")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("tools/manual/manual.json static_dirs must be a list of relative paths")
    seen: list[str] = []
    for item in raw:
        norm = normalize_destination(item)
        if norm not in seen:
            seen.append(norm)
    return seen


def resolve_passthrough(
    workspace: Path,
    static_dir: str = "",
    static_destination: str = "",
    manual_json: Path | None = None,
) -> tuple[list[tuple[Path, str]], list[str]]:
    """Resolve static passthrough (source_dir, dest_rel) pairs and destination prefixes."""
    workspace_abs = workspace.resolve()
    copy_map: dict[str, Path] = {}
    prefixes: list[str] = []

    def add_prefix(dest_rel: str) -> None:
        if dest_rel not in prefixes:
            prefixes.append(dest_rel)

    def add_copy(src: Path, dest_rel: str) -> None:
        existing = copy_map.get(dest_rel)
        if existing is not None:
            if existing.resolve() != src.resolve():
                raise ValueError(
                    f"Conflicting static sources for destination {dest_rel!r}: {existing} vs {src}"
                )
            return
        copy_map[dest_rel] = src

    default_path = workspace / DEFAULT_STATIC_DIR
    if default_path.is_symlink() or default_path.exists():
        validate_source_tree(default_path, workspace=workspace)
        add_prefix(DEFAULT_STATIC_DIR)
        add_copy(default_path, DEFAULT_STATIC_DIR)

    config_path = manual_json if manual_json is not None else workspace / "tools/manual/manual.json"
    for rel in load_manual_static_dirs(config_path):
        add_prefix(rel)
        candidate = workspace / rel
        if candidate.is_symlink() or candidate.exists():
            validate_source_tree(candidate, workspace=workspace)
            add_copy(candidate, rel)

    src_arg = static_dir.strip()
    dest_arg = static_destination.strip()
    if dest_arg and not src_arg:
        raise ValueError("static-destination requires static-dir")

    if src_arg:
        if "\x00" in src_arg:
            raise ValueError(f"Invalid static-dir: {static_dir!r}")
        raw_src = Path(src_arg)
        is_relative_to_workspace = not raw_src.is_absolute()
        if is_relative_to_workspace and ".." in raw_src.parts:
            raise ValueError(f"Relative static-dir must not contain '..': {static_dir!r}")
        src = raw_src if raw_src.is_absolute() else workspace / raw_src
        validate_source_tree(src, workspace=workspace if is_relative_to_workspace else None)
        if dest_arg:
            dest_rel = normalize_destination(dest_arg)
        else:
            resolved_src = src.resolve()
            if resolved_src == workspace_abs or not resolved_src.is_relative_to(workspace_abs):
                raise ValueError(
                    "static-destination is required when static-dir is outside the workspace"
                )
            dest_rel = normalize_destination(resolved_src.relative_to(workspace_abs).as_posix())
        add_prefix(dest_rel)
        add_copy(src, dest_rel)

    copy_pairs = [(src, dest_rel) for dest_rel, src in copy_map.items()]
    return copy_pairs, prefixes


def copy_static_tree(src: Path, html_root: Path, dest_rel: str) -> int:
    """Copy a validated static directory tree into html_root/dest_rel."""
    if not html_root.is_dir():
        raise ValueError(f"Built manual HTML directory does not exist: {html_root}")
    validate_source_tree(src)
    norm = normalize_destination(dest_rel)

    html_resolved = html_root.resolve()
    dest_root = (html_resolved / norm).resolve()
    if dest_root == html_resolved or not dest_root.is_relative_to(html_resolved):
        raise ValueError(f"Static destination escapes HTML directory: {dest_rel!r}")

    current = html_root
    for part in PurePosixPath(norm).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing to traverse symlink in HTML destination: {current}")
        if current.exists() and not current.is_dir():
            raise ValueError(f"Static destination collides with existing file: {current}")

    dest_root.mkdir(parents=True, exist_ok=True)
    copied = 0
    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        target = dest_root / rel
        if item.is_dir():
            if target.exists() and not target.is_dir():
                raise ValueError(f"Static directory collides with file: {target}")
            target.mkdir(parents=True, exist_ok=True)
        else:
            if target.exists() and target.is_dir():
                raise ValueError(f"Static file collides with directory: {target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)
            copied += 1
    return copied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    env_cmd = sub.add_parser("env", help="Emit JSON list of static destination prefixes")
    env_cmd.add_argument("--workspace", type=Path, default=Path("."))
    env_cmd.add_argument("--static-dir", default="")
    env_cmd.add_argument("--static-destination", default="")

    copy_cmd = sub.add_parser("copy", help="Copy static directories into artifacts/manual/html")
    copy_cmd.add_argument("--workspace", type=Path, default=Path("."))
    copy_cmd.add_argument("--html-dir", type=Path, default=Path("artifacts/manual/html"))
    copy_cmd.add_argument("--static-dir", default="")
    copy_cmd.add_argument("--static-destination", default="")

    args = parser.parse_args(argv)
    copy_pairs, prefixes = resolve_passthrough(
        args.workspace,
        static_dir=args.static_dir,
        static_destination=args.static_destination,
    )
    if args.command == "env":
        print(json.dumps(prefixes))
        return 0

    if not copy_pairs:
        return 0
    for src, dest_rel in copy_pairs:
        copied = copy_static_tree(src, args.html_dir, dest_rel)
        print(f"Copied {copied} static file(s) from {src} to {args.html_dir / dest_rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
