# SPDX-License-Identifier: Apache-2.0
"""Resolve and copy static passthrough directories for the build-manual action."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
from pathlib import Path, PurePosixPath

DEFAULT_STATIC_DIR = "docs/static"
RESERVED_TOP_LEVEL = frozenset(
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


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_destination(dest: str) -> str:
    """Validate and normalize a relative static destination inside artifacts/manual/html."""
    raw = dest.strip()
    if not raw or _has_control_chars(dest) or "\\" in raw:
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
    top = parts[0].lower()
    if top == "docs" and len(parts) == 1:
        raise ValueError(
            f"Static destination {dest!r} collides with reserved manual directory 'docs'; "
            "use a subdirectory such as 'docs/static' or 'docs/reports'"
        )
    if top != "docs" and top in RESERVED_TOP_LEVEL:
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
            raise ValueError(f"Static path must not traverse a symlink: {current}")
    if path.exists() and not path.resolve().is_relative_to(anchor_resolved):
        raise ValueError(f"Static path escapes anchor {anchor}: {path}")


def validate_source_tree(src: Path, *, workspace: Path | None = None) -> None:
    """Ensure src is a real directory containing only non-hardlinked regular files and dirs."""
    if src.is_symlink():
        raise ValueError(f"Static directory must not be a symlink: {src}")
    if workspace is not None:
        _check_no_ancestor_symlinks(src, workspace)
    if not src.exists() or not src.is_dir():
        raise ValueError(f"Static directory does not exist or is not a directory: {src}")
    for item in sorted(src.rglob("*")):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Static directory contains a symlink: {item}")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Static directory contains unsupported file type: {item}")
        if info.st_nlink != 1:
            raise ValueError(f"Static directory contains a hard link: {item}")


def _check_prefix_conflicts(existing: list[str], candidate: str) -> None:
    cand_lower = candidate.lower()
    for prev in existing:
        if prev == candidate:
            continue
        prev_lower = prev.lower()
        if prev_lower == cand_lower:
            raise ValueError(f"Case-colliding static destinations: {prev!r} vs {candidate!r}")
        if cand_lower.startswith(prev_lower + "/") or prev_lower.startswith(cand_lower + "/"):
            raise ValueError(f"Overlapping static destinations: {prev!r} vs {candidate!r}")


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
        _check_prefix_conflicts(seen, norm)
        if norm not in seen:
            seen.append(norm)
    return seen


def resolve_passthrough(
    workspace: Path,
    static_dir: str = "",
    static_destination: str = "",
    manual_json: Path | None = None,
    static_dirs: str = "",
) -> tuple[list[tuple[Path, str]], list[str]]:
    """Resolve static passthrough (source_dir, dest_rel) pairs and destination prefixes."""
    ws_lex = Path(os.path.abspath(workspace))
    ws_abs = workspace.resolve()
    copy_map: dict[str, Path] = {}
    prefixes: list[str] = []

    def add_prefix(dest_rel: str) -> None:
        _check_prefix_conflicts(prefixes, dest_rel)
        if dest_rel not in prefixes:
            prefixes.append(dest_rel)

    def add_copy(src: Path, dest_rel: str) -> None:
        add_prefix(dest_rel)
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
        add_copy(default_path, DEFAULT_STATIC_DIR)

    config_path = manual_json if manual_json is not None else workspace / "tools/manual/manual.json"
    for rel in load_manual_static_dirs(config_path):
        add_prefix(rel)
        candidate = workspace / rel
        if candidate.is_symlink() or candidate.exists():
            validate_source_tree(candidate, workspace=workspace)
            add_copy(candidate, rel)

    if any((ord(ch) < 32 and ch not in " \t\n") or ord(ch) == 127 for ch in static_dirs):
        raise ValueError(f"Invalid static-dirs: {static_dirs!r}")
    for raw_item in static_dirs.split():
        rel = normalize_destination(raw_item)
        add_prefix(rel)
        candidate = workspace / rel
        if candidate.is_symlink() or candidate.exists():
            validate_source_tree(candidate, workspace=workspace)
            add_copy(candidate, rel)

    src_arg = static_dir.strip()
    dest_arg = static_destination.strip()
    if _has_control_chars(static_dir):
        raise ValueError(f"Invalid static-dir: {static_dir!r}")
    if dest_arg and not src_arg:
        raise ValueError("static-destination requires static-dir")

    if src_arg:
        raw_src = Path(src_arg)
        if ".." in raw_src.parts:
            raise ValueError(f"static-dir must not contain '..': {static_dir!r}")
        if raw_src.is_absolute():
            src = raw_src
            if src.is_relative_to(ws_lex):
                anchor: Path | None = ws_lex
            elif src.is_relative_to(ws_abs):
                anchor = ws_abs
            else:
                anchor = None
        else:
            src = workspace / raw_src
            anchor = workspace
        validate_source_tree(src, workspace=anchor)
        if dest_arg:
            dest_rel = normalize_destination(dest_arg)
        else:
            if anchor is None:
                raise ValueError(
                    "static-destination is required when static-dir is outside the workspace"
                )
            resolved_src = src.resolve()
            if resolved_src == ws_abs or not resolved_src.is_relative_to(ws_abs):
                raise ValueError(
                    "static-destination is required when static-dir is outside the workspace"
                )
            dest_rel = normalize_destination(resolved_src.relative_to(ws_abs).as_posix())
        add_copy(src, dest_rel)

    copy_pairs = [(src, dest_rel) for dest_rel, src in copy_map.items()]
    return copy_pairs, prefixes


def copy_static_tree(
    src: Path, html_root: Path, dest_rel: str, *, workspace: Path | None = None
) -> int:
    """Copy a validated static directory tree into html_root/dest_rel."""
    if html_root.is_symlink():
        raise ValueError(f"Built manual HTML directory must not be a symlink: {html_root}")
    if workspace is not None:
        html_lex = Path(os.path.abspath(html_root))
        ws_lex = Path(os.path.abspath(workspace))
        if html_lex.is_relative_to(ws_lex):
            _check_no_ancestor_symlinks(html_lex, ws_lex)
    if not html_root.exists() or not html_root.is_dir():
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
        if target.is_symlink():
            raise ValueError(f"Refusing to traverse symlink in HTML destination: {target}")
        if not target.parent.resolve().is_relative_to(html_resolved):
            raise ValueError(f"Static target escapes HTML directory: {target}")
        if item.is_dir():
            if target.exists() and not target.is_dir():
                raise ValueError(f"Static directory collides with file: {target}")
            target.mkdir(parents=True, exist_ok=True)
        else:
            if target.exists():
                if target.is_dir():
                    raise ValueError(f"Static file collides with directory: {target}")
                if target.lstat().st_nlink != 1:
                    raise ValueError(f"Refusing hard link in HTML destination: {target}")
                if target.read_bytes() != item.read_bytes():
                    raise ValueError(
                        f"Refusing to overwrite existing manual file with different bytes: {target}"
                    )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)
            copied += 1
    return copied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    env_cmd = sub.add_parser("env", help="Emit JSON list of static destination prefixes")
    env_cmd.add_argument("--workspace", type=Path, default=Path("."))
    env_cmd.add_argument("--static-dirs", default="")
    env_cmd.add_argument("--static-dir", default="")
    env_cmd.add_argument("--static-destination", default="")

    copy_cmd = sub.add_parser("copy", help="Copy static directories into artifacts/manual/html")
    copy_cmd.add_argument("--workspace", type=Path, default=Path("."))
    copy_cmd.add_argument("--html-dir", type=Path, default=Path("artifacts/manual/html"))
    copy_cmd.add_argument("--static-dirs", default="")
    copy_cmd.add_argument("--static-dir", default="")
    copy_cmd.add_argument("--static-destination", default="")

    args = parser.parse_args(argv)
    copy_pairs, prefixes = resolve_passthrough(
        args.workspace,
        static_dir=args.static_dir,
        static_destination=args.static_destination,
        static_dirs=args.static_dirs,
    )
    if args.command == "env":
        print(json.dumps(prefixes))
        return 0

    if not copy_pairs:
        return 0
    for src, dest_rel in copy_pairs:
        copied = copy_static_tree(src, args.html_dir, dest_rel, workspace=args.workspace)
        print(f"Copied {copied} static file(s) from {src} to {args.html_dir / dest_rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
