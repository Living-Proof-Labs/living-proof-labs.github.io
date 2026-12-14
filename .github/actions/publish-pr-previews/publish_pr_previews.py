# SPDX-License-Identifier: Apache-2.0
"""Combine the verified main manual with eligible same-repository PR previews."""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any


class _NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req.remove_header("Authorization")
        return new_req


_OPENER = urllib.request.build_opener(_NoAuthRedirectHandler)


def _github_request(
    url: str,
    token: str,
    accept: str = "application/vnd.github+json",
) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "living-proof-labs-pr-preview-publisher",
        },
    )
    with _OPENER.open(req, timeout=30) as resp:
        return resp.read()


def _github_json(url: str, token: str) -> Any:
    return json.loads(_github_request(url, token).decode("utf-8"))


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

            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe path in archive: {member.name}")

            dest_path = (target_root / member_path).resolve()
            if dest_path != target_root and target_root not in dest_path.parents:
                raise ValueError(f"Path escapes target directory: {member.name}")

            if member.isdir():
                dest_path.mkdir(parents=True, exist_ok=True)
            else:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ValueError(f"Could not read file from archive: {member.name}")
                with extracted, open(dest_path, "wb") as out_f:
                    shutil.copyfileobj(extracted, out_f)


def extract_preview_from_zip(zip_bytes: bytes, target_dir: Path) -> None:
    """Extract pr-preview.tar from a GitHub Actions artifact zip into target_dir."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        if "pr-preview.tar" not in names:
            raise ValueError(f"Artifact zip missing pr-preview.tar (found: {names})")
        tar_bytes = zf.read("pr-preview.tar")
    safe_extract_tar_bytes(tar_bytes, target_dir)


def is_same_repo_pr(pr: dict[str, Any], repo: str) -> bool:
    """Return True only if the PR is open and its head belongs to the same repository."""
    if pr.get("state") != "open":
        return False
    head = pr.get("head") or {}
    head_repo = head.get("repo") or {}
    return head_repo.get("full_name") == repo


def find_matching_run_id(
    repo: str,
    workflow: str,
    head_sha: str,
    token: str,
) -> int | None:
    """Find the latest successful workflow run for the exact head_sha."""
    encoded_workflow = urllib.parse.quote(workflow, safe="")
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"{encoded_workflow}/runs?head_sha={head_sha}&status=completed&per_page=20"
    )
    data = _github_json(url, token)
    for run in data.get("workflow_runs", []):
        if run.get("head_sha") == head_sha and run.get("conclusion") == "success":
            return int(run["id"])
    return None


def find_preview_artifact_url(repo: str, run_id: int, token: str) -> str | None:
    """Find the pr-preview-site artifact download URL for a workflow run."""
    url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=50"
    data = _github_json(url, token)
    for artifact in data.get("artifacts", []):
        if artifact.get("name") == "pr-preview-site" and not artifact.get("expired", False):
            return str(artifact["archive_download_url"])
    return None


def fetch_latest_release_main(
    repo: str,
    release_workflow: str,
    default_branch: str,
    target_dir: Path,
    token: str,
) -> None:
    """Download and extract the latest successful release Pages artifact from default_branch."""
    encoded_workflow = urllib.parse.quote(release_workflow, safe="")
    runs_url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/"
        f"{encoded_workflow}/runs?branch={urllib.parse.quote(default_branch, safe='')}"
        f"&status=completed&per_page=20"
    )
    runs_data = _github_json(runs_url, token)
    for run in runs_data.get("workflow_runs", []):
        if run.get("conclusion") != "success":
            continue
        run_id = int(run["id"])
        artifacts_url = f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=50"
        artifacts_data = _github_json(artifacts_url, token)
        for artifact in artifacts_data.get("artifacts", []):
            name = str(artifact.get("name", ""))
            if name.startswith("github-pages-") and not artifact.get("expired", False):
                zip_bytes = _github_request(
                    str(artifact["archive_download_url"]),
                    token,
                    accept="application/vnd.github+json",
                )
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    if "artifact.tar" not in zf.namelist():
                        continue
                    safe_extract_tar_bytes(zf.read("artifact.tar"), target_dir)
                print(f"Using released main manual from {release_workflow} run {run_id} ({name})")
                return
    raise RuntimeError(
        f"No unexpired github-pages-* artifact found in recent successful {release_workflow} runs on {default_branch}"
    )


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


def publish_previews(
    repo: str,
    workflow: str,
    main_dir: Path | None,
    output_dir: Path,
    token: str,
    *,
    release_workflow: str | None = None,
    default_branch: str = "main",
) -> list[dict[str, Any]]:
    """Assemble main_dir (or latest release artifact) and eligible PR previews into output_dir."""
    if output_dir.exists():
        shutil.rmtree(output_dir)
    if main_dir is not None:
        shutil.copytree(main_dir, output_dir)
    elif release_workflow:
        fetch_latest_release_main(repo, release_workflow, default_branch, output_dir, token)
    else:
        raise ValueError("Either main_dir or release_workflow must be provided")

    pulls_url = f"https://api.github.com/repos/{repo}/pulls?state=open&per_page=100"
    pulls = _github_json(pulls_url, token)

    published: list[dict[str, Any]] = []
    for pr in pulls:
        number = pr.get("number")
        if not is_same_repo_pr(pr, repo):
            print(f"Skipping PR #{number}: not an open same-repository PR", file=sys.stderr)
            continue

        head_sha = pr["head"]["sha"]
        try:
            run_id = find_matching_run_id(repo, workflow, head_sha, token)
            if run_id is None:
                print(
                    f"Skipping PR #{number}: no successful {workflow} run for {head_sha[:7]}",
                    file=sys.stderr,
                )
                continue

            artifact_url = find_preview_artifact_url(repo, run_id, token)
            if artifact_url is None:
                print(
                    f"Skipping PR #{number}: no valid pr-preview-site artifact on run {run_id}",
                    file=sys.stderr,
                )
                continue

            zip_bytes = _github_request(artifact_url, token, accept="application/vnd.github+json")
            pr_dir = output_dir / "pr" / str(number)
            extract_preview_from_zip(zip_bytes, pr_dir)
            published.append(
                {
                    "number": int(number),
                    "title": str(pr.get("title") or f"Pull Request #{number}"),
                    "sha": str(head_sha),
                }
            )
            print(f"Published PR #{number} ({head_sha[:7]}) to pr/{number}/")
        except (urllib.error.URLError, ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
            print(f"Warning: failed to publish PR #{number}: {exc}", file=sys.stderr)
            pr_dir = output_dir / "pr" / str(number)
            if pr_dir.exists():
                shutil.rmtree(pr_dir)

    pr_root = output_dir / "pr"
    pr_root.mkdir(parents=True, exist_ok=True)
    (pr_root / "index.html").write_text(render_pr_index_html(repo, published), encoding="utf-8")
    return published


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--workflow", default="manual.yml", help="Preview workflow filename")
    parser.add_argument("--main-dir", type=Path, default=None, help="Built main HTML directory")
    parser.add_argument("--release-workflow", default=None, help="Release workflow filename to fetch main artifact from")
    parser.add_argument("--default-branch", default="main", help="Default branch name")
    parser.add_argument("--output-dir", required=True, type=Path, help="Combined Pages directory")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("GITHUB_TOKEN environment variable is required", file=sys.stderr)
        return 1

    publish_previews(
        repo=args.repo,
        workflow=args.workflow,
        main_dir=args.main_dir,
        output_dir=args.output_dir,
        token=token,
        release_workflow=args.release_workflow,
        default_branch=args.default_branch,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
