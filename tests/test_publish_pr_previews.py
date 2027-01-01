# SPDX-License-Identifier: Apache-2.0
"""Unit tests for publish_pr_previews.py."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path
from unittest import mock

import yaml

_SCRIPT_PATH = (
    Path(__file__).resolve().parent.parent
    / ".github"
    / "actions"
    / "publish-pr-previews"
    / "publish_pr_previews.py"
)
_SPEC = importlib.util.spec_from_file_location("publish_pr_previews", _SCRIPT_PATH)
assert _SPEC and _SPEC.loader
publish_pr_previews = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(publish_pr_previews)


def _make_tar_bytes(entries: list[tuple[str, bytes | None, int | None, str | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data, entry_type, linkname in entries:
            info = tarfile.TarInfo(name=name)
            if entry_type is not None:
                info.type = entry_type
                if linkname:
                    info.linkname = linkname
                tf.addfile(info)
            elif data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class PublishPrPreviewsTests(unittest.TestCase):
    def test_safe_extract_tar_bytes_allows_valid_files(self) -> None:
        tar_bytes = _make_tar_bytes([("index.html", b"<h1>Hello</h1>", None, None)])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pr" / "43"
            publish_pr_previews.safe_extract_tar_bytes(tar_bytes, target)
            self.assertEqual((target / "index.html").read_bytes(), b"<h1>Hello</h1>")

    def test_safe_extract_tar_bytes_rejects_traversal(self) -> None:
        tar_bytes = _make_tar_bytes([("../escape.html", b"bad", None, None)])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                publish_pr_previews.safe_extract_tar_bytes(tar_bytes, Path(tmp))

    def test_safe_extract_tar_bytes_rejects_symlinks(self) -> None:
        tar_bytes = _make_tar_bytes([("link", None, tarfile.SYMTYPE, "/etc/passwd")])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                publish_pr_previews.safe_extract_tar_bytes(tar_bytes, Path(tmp))

    def test_is_same_repo_pr(self) -> None:
        repo = "Living-Proof-Labs/livingproof-evaluator-mcp"
        self.assertTrue(
            publish_pr_previews.is_same_repo_pr(
                {"state": "open", "head": {"repo": {"full_name": repo}}},
                repo,
            )
        )
        self.assertFalse(
            publish_pr_previews.is_same_repo_pr(
                {"state": "closed", "head": {"repo": {"full_name": repo}}},
                repo,
            )
        )
        self.assertFalse(
            publish_pr_previews.is_same_repo_pr(
                {"state": "open", "head": {"repo": {"full_name": "fork/repo"}}},
                repo,
            )
        )

    def test_render_pr_index_html(self) -> None:
        html_out = publish_pr_previews.render_pr_index_html(
            "Living-Proof-Labs/livingproof-evaluator-mcp",
            [{"number": 43, "title": "Show <AI> & reviews", "sha": "abcdef1234567"}],
        )
        self.assertIn('href="./43/"', html_out)
        self.assertIn("PR #43: Show &lt;AI&gt; &amp; reviews", html_out)
        self.assertIn("(abcdef1)", html_out)


def _zip_with_preview(files: dict[str, bytes]) -> bytes:
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("pr-preview.tar", inner.getvalue())
    return out.getvalue()


def _zip_with_files(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return out.getvalue()


SHA_A = "a" * 40
SHA_B = "b" * 40
REPO = "Living-Proof-Labs/demo"


class FakeGitHub:
    """In-memory GitHub API honouring page and per_page, to exercise real pagination."""

    def __init__(self) -> None:
        self.pulls: list[dict] = []
        self.runs: list[dict] = []
        self.artifacts: dict[int, list[dict]] = {}
        self.zips: dict[str, bytes] = {}
        self.release: dict | None = None
        self.refs: dict[str, dict] = {}
        self.tag_objects: dict[str, dict] = {}
        self.requests: list[str] = []
        self.run_queries: list[dict] = []
        self.workflow_run_queries: list[tuple[str, dict]] = []
        self.filter_artifact_name = True

    def get_json(self, url: str):
        self.requests.append(url)
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        path = parsed.path
        page = int(query.get("page", ["1"])[0])
        size = int(query.get("per_page", ["30"])[0])

        def window(items: list) -> list:
            return items[(page - 1) * size : page * size]

        if path.endswith("/pulls"):
            return window(self.pulls)
        wf_match = re.search(r"/actions/workflows/([^/]+)/runs$", path)
        if wf_match:
            workflow = urllib.parse.unquote(wf_match.group(1))
            # Deliberately ignore head_sha/event/status filters: the client must
            # re-check every run itself, and the query is asserted separately.
            self.run_queries.append(query)
            self.workflow_run_queries.append((workflow, query))
            matching = [r for r in self.runs if r.get("_workflow", "manual.yml") == workflow]
            return {"workflow_runs": window(matching), "total_count": len(matching)}
        match = re.search(r"/actions/runs/(\d+)/artifacts$", path)
        if match:
            items = self.artifacts.get(int(match.group(1)), [])
            name = query.get("name", [None])[0]
            if self.filter_artifact_name:
                items = [a for a in items if name is None or a["name"] == name]
            return {"artifacts": window(items), "total_count": len(items)}
        if path.endswith("/releases/latest"):
            if self.release is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
            return self.release
        if "/git/ref/tags/" in path:
            return self.refs[path.rsplit("/", 1)[1]]
        if "/git/tags/" in path:
            return self.tag_objects[path.rsplit("/", 1)[1]]
        raise AssertionError(f"unexpected request {url}")

    def get_bytes(self, url: str) -> bytes:
        return self.zips[url]

    def add_pr(self, number: int, sha: str, *, repo: str = REPO, title: str = "A change") -> None:
        self.pulls.append(
            {
                "number": number,
                "state": "open",
                "title": title,
                "head": {"sha": sha, "repo": {"full_name": repo}},
            }
        )

    def add_preview(
        self,
        run_id: int,
        sha: str,
        files: dict[str, bytes],
        *,
        event: str = "pull_request",
        repo: str = REPO,
        conclusion: str = "success",
        expired: bool | None = False,
        workflow: str = "manual.yml",
        artifact_name: str = "pr-preview-site",
        raw_zip: bool = False,
        zip_bytes: bytes | None = None,
        run_attempt: int = 1,
        head_branch: str | None = None,
    ) -> None:
        run: dict = {
            "id": run_id,
            "head_sha": sha,
            "event": event,
            "conclusion": conclusion,
            "run_attempt": run_attempt,
            "head_repository": {"full_name": repo},
            "_workflow": workflow,
        }
        if head_branch is not None:
            run["head_branch"] = head_branch
        self.runs.append(run)
        url = f"https://artifact.example/{run_id}.zip"
        self.artifacts.setdefault(run_id, []).append(
            {"name": artifact_name, "expired": expired, "archive_download_url": url}
        )
        if zip_bytes is not None:
            self.zips[url] = zip_bytes
        elif raw_zip:
            self.zips[url] = _zip_with_files(files)
        else:
            self.zips[url] = _zip_with_preview(files)


def _main_dir(tmp: str) -> Path:
    main = Path(tmp) / "main"
    main.mkdir()
    (main / "index.html").write_bytes(b"<h1>release 1.2.3</h1>")
    (main / "version.html").write_bytes(b"Source: release v1.2.3")
    return main


class AssembleSiteTests(unittest.TestCase):
    def _assemble(self, api: FakeGitHub, tmp: str):
        main = _main_dir(tmp)
        out = Path(tmp) / "site"
        published = publish_pr_previews.assemble_site(
            REPO, "manual.yml", main, out, api.get_json, api.get_bytes
        )
        return main, out, published

    def test_main_content_is_copied_unchanged_and_previews_stay_under_pr(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        # A preview that tries to ship its own index.html and version.html must not touch main.
        api.add_preview(10, SHA_A, {"index.html": b"PREVIEW", "version.html": b"candidate commit"})
        with tempfile.TemporaryDirectory() as tmp:
            main, out, published = self._assemble(api, tmp)
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual((out / "index.html").read_bytes(), b"<h1>release 1.2.3</h1>")
            self.assertEqual((out / "version.html").read_bytes(), b"Source: release v1.2.3")
            self.assertEqual((out / "pr" / "7" / "version.html").read_bytes(), b"candidate commit")
            self.assertEqual((main / "version.html").read_bytes(), b"Source: release v1.2.3")

    def test_closed_pr_preview_is_dropped(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"seven"})
        api.add_preview(11, SHA_B, {"index.html": b"eight"})  # PR 8 is closed: not in the open list
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual([p["number"] for p in published], [7])
            self.assertFalse((out / "pr" / "8").exists())
            index = (out / "pr" / "index.html").read_text(encoding="utf-8")
            self.assertIn("PR #7", index)
            self.assertNotIn("PR #8", index)

    def test_fork_pr_is_never_published(self) -> None:
        api = FakeGitHub()
        api.add_pr(9, SHA_A, repo="someone/fork")
        api.add_preview(10, SHA_A, {"index.html": b"x"}, repo="someone/fork")
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual(published, [])
            self.assertFalse((out / "pr" / "9").exists())

    def test_open_pr_lists_are_paginated(self) -> None:
        api = FakeGitHub()
        for number in range(1, 151):
            api.add_pr(number, SHA_A if number == 150 else SHA_B)
        api.add_preview(10, SHA_A, {"index.html": b"late page"})
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual([p["number"] for p in published], [150])
            self.assertTrue((out / "pr" / "150" / "index.html").is_file())

    def test_artifact_lookup_pages_past_first_hundred_runs(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        for run_id in range(1, 101):  # 100 untrusted runs for the same sha come first
            api.runs.append(
                {
                    "id": run_id,
                    "head_sha": SHA_A,
                    "event": "pull_request_target",
                    "conclusion": "success",
                    "head_repository": {"full_name": REPO},
                }
            )
        api.add_preview(500, SHA_A, {"index.html": b"found"})
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual([p["number"] for p in published], [5])

    def test_run_must_be_successful_pull_request_run_for_the_exact_head(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_preview(20, SHA_A, {"index.html": b"x"}, conclusion="failure")
        api.add_preview(21, SHA_A, {"index.html": b"x"}, event="workflow_dispatch")
        api.add_preview(22, SHA_A, {"index.html": b"x"}, repo="someone/fork")
        api.add_preview(23, SHA_B, {"index.html": b"stale head"})
        api.add_preview(24, SHA_A, {"index.html": b"x"}, expired=True)
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual(published, [])
            self.assertFalse((out / "pr" / "5").exists())

    def test_run_lookup_asks_for_exact_head_successful_pull_request_runs(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_preview(40, SHA_A, {"index.html": b"x"})
        with tempfile.TemporaryDirectory() as tmp:
            self._assemble(api, tmp)
        self.assertTrue(api.run_queries)
        for query in api.run_queries:
            self.assertEqual(query.get("head_sha"), [SHA_A])
            self.assertEqual(query.get("event"), ["pull_request"])
            self.assertEqual(query.get("status"), ["success"])

    def test_run_for_another_head_is_rejected_even_if_the_server_returns_it(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_preview(41, SHA_B, {"index.html": b"other head"})
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual(published, [])
            self.assertFalse((out / "pr" / "5").exists())

    def test_bad_preview_archive_is_skipped_without_blocking_main(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_pr(6, SHA_B)
        api.add_preview(30, SHA_A, {"../escape.html": b"bad"})
        api.add_preview(31, SHA_B, {"index.html": b"good"})
        with tempfile.TemporaryDirectory() as tmp:
            _, out, published = self._assemble(api, tmp)
            self.assertEqual([p["number"] for p in published], [6])
            self.assertFalse((out / "pr" / "5").exists())
            self.assertFalse((out / "escape.html").exists())

    def test_missing_main_content_refuses_and_does_not_publish_an_empty_site(self) -> None:
        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty"
            empty.mkdir()
            out = Path(tmp) / "site"
            with self.assertRaises(ValueError):
                publish_pr_previews.assemble_site(
                    REPO, "manual.yml", empty, out, api.get_json, api.get_bytes
                )
            self.assertFalse(out.exists())
            self.assertEqual(api.requests, [])

    def test_main_content_with_reserved_pr_entry_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            (main / "pr").mkdir()
            with self.assertRaises(ValueError):
                publish_pr_previews.check_main_dir(main)


class PaginateTests(unittest.TestCase):
    def test_refuses_to_truncate_endless_listing(self) -> None:
        def endless(_url: str):
            return [{}] * publish_pr_previews.PAGE_SIZE

        with self.assertRaises(RuntimeError):
            publish_pr_previews.paginate(endless, "https://api.github.com/x")


class ResolveLatestReleaseTests(unittest.TestCase):
    def test_lightweight_tag_resolves_to_its_commit(self) -> None:
        api = FakeGitHub()
        api.release = {"tag_name": "v1.2.3", "draft": False, "prerelease": False}
        api.refs["v1.2.3"] = {"object": {"type": "commit", "sha": SHA_A}}
        self.assertEqual(
            publish_pr_previews.resolve_latest_release(api.get_json, REPO),
            {"tag": "v1.2.3", "version": "1.2.3", "commit": SHA_A},
        )

    def test_annotated_tag_is_peeled_to_the_commit(self) -> None:
        api = FakeGitHub()
        api.release = {"tag_name": "v2.0.0", "draft": False, "prerelease": False}
        api.refs["v2.0.0"] = {"object": {"type": "tag", "sha": SHA_B}}
        api.tag_objects[SHA_B] = {"object": {"type": "commit", "sha": SHA_A}}
        self.assertEqual(publish_pr_previews.resolve_latest_release(api.get_json, REPO)["commit"], SHA_A)

    def test_no_release_is_reported_as_nothing_to_publish(self) -> None:
        api = FakeGitHub()
        with self.assertRaises(publish_pr_previews.NoReleaseError):
            publish_pr_previews.resolve_latest_release(api.get_json, REPO)

    def test_non_semver_and_draft_releases_are_refused(self) -> None:
        api = FakeGitHub()
        api.release = {"tag_name": "nightly", "draft": False, "prerelease": False}
        with self.assertRaises(ValueError):
            publish_pr_previews.resolve_latest_release(api.get_json, REPO)
        api.release = {"tag_name": "v1.0.0", "draft": True, "prerelease": False}
        with self.assertRaises(ValueError):
            publish_pr_previews.resolve_latest_release(api.get_json, REPO)


class ReleaseBundleRestoreTests(unittest.TestCase):
    def test_uses_exact_release_bundle_not_combined_pages_or_pr_output(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        report = b"release system-test report"
        metadata = {"edition": "release", "version": "1.8.0", "source_commit": SHA_A}
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as zf:
            zf.writestr(
                "artifact.tar",
                _make_tar_bytes(
                    [
                        ("index.html", b'<a href="system-test/index.html">Open report</a>', None, None),
                        ("build.json", json.dumps(metadata).encode(), None, None),
                        ("system-test/index.html", report, None, None),
                    ]
                ),
            )
        downloads: list[str] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                self.assertIn(f"head_sha={SHA_A}", url)
                run = {
                    "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                    "event": "push", "conclusion": "success", "head_repository": {"full_name": REPO},
                }
                return {"workflow_runs": [{**run, "id": 99, "event": "pull_request"}, run]}
            self.assertIn("/runs/17/artifacts?", url)
            return {
                "artifacts": [
                    {"id": 1, "name": "github-pages", "expired": False},
                    {"id": 2, "name": artifact_name, "expired": True},
                    {"id": 3, "name": artifact_name, "expired": False},
                ]
            }

        def download(url: str) -> bytes:
            downloads.append(url)
            return output.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api, get_bytes=download,
            )
            self.assertEqual((target / "system-test" / "index.html").read_bytes(), report)
            self.assertEqual(downloads, [f"https://api.github.com/repos/{REPO}/actions/artifacts/3/zip"])

    def test_missing_release_bundle_does_not_create_a_replacement_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaisesRegex(ValueError, "leave Pages unchanged"):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=lambda _: {"workflow_runs": []},
                    get_bytes=lambda _: self.fail("Should not download another artifact"),
                )
            self.assertFalse(target.exists())

    @staticmethod
    def _release_bundle_zip(*, version: str = "1.8.0", commit: str = SHA_A, edition: str = "release") -> bytes:
        metadata = {"edition": edition, "version": version, "source_commit": commit}
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as zf:
            zf.writestr(
                "artifact.tar",
                _make_tar_bytes(
                    [
                        ("index.html", b"<h1>Release manual</h1>", None, None),
                        ("build.json", json.dumps(metadata).encode(), None, None),
                    ]
                ),
            )
        return output.getvalue()

    def test_restores_from_in_progress_release_run_to_avoid_concurrency_deadlock(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        bundle_zip = self._release_bundle_zip()
        run_queries: list[str] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                run_queries.append(url)
                self.assertNotIn("status=success", url)
                return {
                    "workflow_runs": [
                        {
                            "id": 17,
                            "run_attempt": 1,
                            "head_sha": SHA_A,
                            "head_branch": "main",
                            "event": "push",
                            "status": "in_progress",
                            "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api, get_bytes=lambda _: bundle_zip,
            )
            self.assertTrue((target / "index.html").is_file())
            self.assertEqual(len(run_queries), 1)

    def test_waits_for_active_release_run_to_upload_bundle_and_succeeds(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        bundle_zip = self._release_bundle_zip()
        clock = [0.0]
        sleeps: list[float] = []
        poll = [0]

        def monotonic() -> float:
            return clock[0]

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock[0] += seconds

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                poll[0] += 1
                return {
                    "workflow_runs": [
                        {
                            "id": 17,
                            "run_attempt": 1,
                            "head_sha": SHA_A,
                            "head_branch": "main",
                            "event": "push",
                            "status": "in_progress",
                            "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            if poll[0] < 3:
                return {"artifacts": []}
            return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api, get_bytes=lambda _: bundle_zip,
                wait_seconds=60.0, poll_interval=10.0, sleep_fn=sleep, monotonic_fn=monotonic,
            )
            self.assertTrue((target / "index.html").is_file())
            self.assertEqual(sleeps, [10.0, 10.0])

    def test_does_not_wait_when_all_matching_runs_completed_without_bundle(self) -> None:
        sleeps: list[float] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                return {
                    "workflow_runs": [
                        {
                            "id": 17,
                            "run_attempt": 1,
                            "head_sha": SHA_A,
                            "head_branch": "main",
                            "event": "push",
                            "status": "completed",
                            "conclusion": "failure",
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            self.fail("Should not fetch artifacts for failed completed run")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaises(publish_pr_previews.MissingReleaseBundleError):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=api,
                    get_bytes=lambda _: self.fail("Should not download"),
                    wait_seconds=120.0, poll_interval=10.0,
                    sleep_fn=sleeps.append, monotonic_fn=lambda: 0.0,
                )
            self.assertEqual(sleeps, [])
            self.assertFalse(target.exists())

    def test_expired_bundle_stops_unless_newer_run_is_active(self) -> None:
        old_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        new_name = f"github-pages-v1.8.0-{SHA_A}-18-1"
        bundle_zip = self._release_bundle_zip()

        sleeps: list[float] = []

        def api_only_expired(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                return {
                    "workflow_runs": [
                        {
                            "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "push", "status": "completed", "conclusion": "success",
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            return {"artifacts": [{"id": 2, "name": old_name, "expired": True}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaises(publish_pr_previews.MissingReleaseBundleError):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=api_only_expired,
                    get_bytes=lambda _: self.fail("Should not download expired"),
                    wait_seconds=120.0, sleep_fn=sleeps.append, monotonic_fn=lambda: 0.0,
                )
            self.assertEqual(sleeps, [])

        clock = [0.0]
        sleeps2: list[float] = []
        poll = [0]

        def api_expired_plus_active(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                poll[0] += 1
                return {
                    "workflow_runs": [
                        {
                            "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "push", "status": "completed", "conclusion": "success",
                            "head_repository": {"full_name": REPO},
                        },
                        {
                            "id": 18, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "push", "status": "in_progress", "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        },
                    ]
                }
            if "/runs/17/" in url:
                return {"artifacts": [{"id": 2, "name": old_name, "expired": True}]}
            if poll[0] < 2:
                return {"artifacts": []}
            return {"artifacts": [{"id": 3, "name": new_name, "expired": False}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api_expired_plus_active,
                get_bytes=lambda _: bundle_zip,
                wait_seconds=60.0, poll_interval=10.0,
                sleep_fn=lambda s: (sleeps2.append(s), clock.__setitem__(0, clock[0] + s)),
                monotonic_fn=lambda: clock[0],
            )
            self.assertEqual(sleeps2, [10.0])
            self.assertTrue((target / "index.html").is_file())

    def test_empty_runs_grace_bounds_wait_when_no_run_exists(self) -> None:
        clock = [0.0]
        sleeps: list[float] = []

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaises(publish_pr_previews.MissingReleaseBundleError):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=lambda _: {"workflow_runs": []},
                    get_bytes=lambda _: self.fail("Should not download"),
                    wait_seconds=120.0, poll_interval=10.0, empty_runs_grace=15.0,
                    sleep_fn=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
                    monotonic_fn=lambda: clock[0],
                )
            self.assertEqual(sleeps, [10.0, 5.0])

    def test_ignores_cancelled_run_even_with_valid_bundle(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        bundle_zip = self._release_bundle_zip()
        sleeps: list[float] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                return {
                    "workflow_runs": [
                        {
                            "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "push", "status": "completed", "conclusion": "cancelled",
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaises(publish_pr_previews.MissingReleaseBundleError):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=api, get_bytes=lambda _: bundle_zip,
                    wait_seconds=60.0, poll_interval=10.0, sleep_fn=sleeps.append,
                )
            self.assertEqual(sleeps, [])

    def test_ignores_untrusted_in_progress_runs_while_waiting(self) -> None:
        clock = [0.0]
        sleeps: list[float] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                return {
                    "workflow_runs": [
                        {
                            "id": 11, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "push", "status": "in_progress", "conclusion": None,
                            "head_repository": {"full_name": "someone-else/fork"},
                        },
                        {
                            "id": 12, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "other",
                            "event": "push", "status": "in_progress", "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        },
                        {
                            "id": 13, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                            "event": "workflow_dispatch", "status": "in_progress", "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        },
                        {
                            "id": 14, "run_attempt": 1, "head_sha": SHA_B, "head_branch": "main",
                            "event": "push", "status": "in_progress", "conclusion": None,
                            "head_repository": {"full_name": REPO},
                        },
                    ]
                }
            self.fail(f"Must not inspect artifacts of untrusted runs: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            with self.assertRaises(publish_pr_previews.MissingReleaseBundleError):
                publish_pr_previews.restore_release(
                    repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                    commit=SHA_A, target=target, get_json=api,
                    get_bytes=lambda _: self.fail("no download"),
                    wait_seconds=120.0, poll_interval=10.0, empty_runs_grace=15.0,
                    sleep_fn=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)),
                    monotonic_fn=lambda: clock[0],
                )
            self.assertEqual(sleeps, [10.0, 5.0])

    def test_validates_inputs_paginates_runs_and_skips_null_expired(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        bundle_zip = self._release_bundle_zip()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for kwargs in (
                {"repo": "", "workflow": "release.yml", "branch": "main"},
                {"repo": REPO, "workflow": "", "branch": "main"},
                {"repo": REPO, "workflow": "release.yml", "branch": ""},
                {"repo": REPO, "workflow": "release.yml", "branch": "main", "wait_seconds": math.nan},
                {"repo": REPO, "workflow": "release.yml", "branch": "main", "poll_interval": math.inf},
                {"repo": REPO, "workflow": "release.yml", "branch": "main", "empty_runs_grace": -1.0},
            ):
                with self.assertRaises(ValueError):
                    publish_pr_previews.restore_release(
                        tag="v1.8.0", commit=SHA_A, target=root / "t",
                        get_json=lambda _: self.fail("must fail before querying API"),
                        get_bytes=lambda _: self.fail("no download"),
                        **kwargs,
                    )

            def api_paginated(url: str) -> dict:
                if "/runs?" in url:
                    if re.search(r"[?&]page=1(?:&|$)", url):
                        return {
                            "workflow_runs": [
                                {
                                    "id": 20, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                                    "event": "push", "status": "completed", "conclusion": "success",
                                    "head_repository": {"full_name": REPO},
                                }
                            ]
                            * 100
                        }
                    return {
                        "workflow_runs": [
                            {
                                "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                                "event": "push", "status": "completed", "conclusion": "success",
                                "head_repository": {"full_name": REPO},
                            }
                        ]
                    }
                if "/runs/20/" in url:
                    return {"artifacts": [{"id": 99, "name": f"github-pages-v1.8.0-{SHA_A}-20-1", "expired": None}]}
                return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

            target = root / "paginated"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api_paginated, get_bytes=lambda _: bundle_zip,
            )
            self.assertTrue((target / "index.html").is_file())

    def test_cli_restore_release_allow_missing_and_integrity_checks(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        valid_zip = self._release_bundle_zip()
        bad_zip = self._release_bundle_zip(version="9.9.9")

        def run_cli(get_json, get_bytes, extra_args: list[str], target: Path, out_file: Path) -> int:
            with (
                mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", "GITHUB_OUTPUT": str(out_file)}),
                mock.patch.object(publish_pr_previews, "make_client", return_value=(get_json, get_bytes)),
            ):
                return publish_pr_previews.main([
                    "restore-release",
                    "--repo", REPO, "--workflow", "release.yml", "--branch", "main",
                    "--tag", "v1.8.0", "--commit", SHA_A, "--target", str(target),
                    *extra_args,
                ])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out1 = root / "out1.txt"
            target1 = root / "target1"
            rc = run_cli(
                lambda _: {"workflow_runs": []},
                lambda _: self.fail("no download"),
                ["--allow-missing"],
                target1,
                out1,
            )
            self.assertEqual(rc, 0)
            self.assertFalse(target1.exists())
            self.assertEqual(out1.read_text(encoding="utf-8"), "restored=false\n")

            def api_found(url: str) -> dict:
                if "/runs?" in url:
                    return {
                        "workflow_runs": [
                            {
                                "id": 17, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                                "event": "push", "status": "completed", "conclusion": "success",
                                "head_repository": {"full_name": REPO},
                            }
                        ]
                    }
                return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

            out2 = root / "out2.txt"
            target2 = root / "target2"
            rc2 = run_cli(api_found, lambda _: valid_zip, ["--allow-missing"], target2, out2)
            self.assertEqual(rc2, 0)
            self.assertTrue((target2 / "index.html").is_file())
            self.assertEqual(out2.read_text(encoding="utf-8"), "restored=true\n")

            out3 = root / "out3.txt"
            target3 = root / "target3"
            with self.assertRaisesRegex(ValueError, "identity does not match"):
                run_cli(api_found, lambda _: bad_zip, ["--allow-missing"], target3, out3)
            self.assertFalse(target3.exists())

    def test_restores_from_workflow_run_release_workflow(self) -> None:
        artifact_name = f"github-pages-v1.8.0-{SHA_A}-17-1"
        bundle_zip = self._release_bundle_zip()
        run_queries: list[str] = []

        def api(url: str) -> dict:
            if "/workflows/release.yml/runs?" in url:
                run_queries.append(url)
                parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                self.assertEqual(parsed.get("branch"), ["main"])
                self.assertEqual(parsed.get("head_sha"), [SHA_A])
                self.assertNotIn("event", parsed)
                return {
                    "workflow_runs": [
                        {
                            "id": 17,
                            "run_attempt": 1,
                            "head_sha": SHA_A,
                            "head_branch": "main",
                            "event": "workflow_run",
                            "status": "completed",
                            "conclusion": "success",
                            "head_repository": {"full_name": REPO},
                        }
                    ]
                }
            return {"artifacts": [{"id": 3, "name": artifact_name, "expired": False}]}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            publish_pr_previews.restore_release(
                repo=REPO, workflow="release.yml", branch="main", tag="v1.8.0",
                commit=SHA_A, target=target, get_json=api, get_bytes=lambda _: bundle_zip,
            )
            self.assertTrue((target / "index.html").is_file())
            self.assertEqual(len(run_queries), 1)


class OverlayTests(unittest.TestCase):
    def test_omitting_overlay_workflow_does_not_query_any_overlay_endpoint(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"docs"})
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO, "manual.yml", main, out, api.get_json, api.get_bytes
            )
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual([wf for wf, _ in api.workflow_run_queries], ["manual.yml"])

    def test_workflow_dispatch_overlay_replaces_only_target_subdir(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(
            10,
            SHA_A,
            {
                "index.html": b"<h1>PR #7 manual</h1>",
                "assets/app.js": b"console.log('ok')",
                "reports/old.html": b"stale report",
            },
        )
        api.add_preview(
            20,
            SHA_A,
            {
                "index.html": b"<h1>Reports</h1>",
                "walk-hallway/index.html": b"PASS",
            },
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            raw_zip=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                main,
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual((out / "index.html").read_bytes(), b"<h1>release 1.2.3</h1>")
            self.assertEqual((out / "pr" / "7" / "index.html").read_bytes(), b"<h1>PR #7 manual</h1>")
            self.assertEqual((out / "pr" / "7" / "assets" / "app.js").read_bytes(), b"console.log('ok')")
            self.assertFalse((out / "pr" / "7" / "reports" / "old.html").exists())
            self.assertEqual((out / "pr" / "7" / "reports" / "index.html").read_bytes(), b"<h1>Reports</h1>")
            self.assertEqual(
                (out / "pr" / "7" / "reports" / "walk-hallway" / "index.html").read_bytes(),
                b"PASS",
            )

        overlay_queries = [q for wf, q in api.workflow_run_queries if wf == "scenarios.yml"]
        self.assertEqual(len(overlay_queries), 1)
        self.assertEqual(overlay_queries[0].get("head_sha"), [SHA_A])
        self.assertEqual(overlay_queries[0].get("status"), ["success"])
        self.assertNotIn("event", overlay_queries[0])

    def test_pull_request_wrapped_tar_overlay_and_custom_nested_subdir(self) -> None:
        api = FakeGitHub()
        api.add_pr(8, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"manual"})
        api.add_preview(
            21,
            SHA_A,
            {"index.html": b"wrapped tar report"},
            event="pull_request",
            workflow="scenarios.yml",
            artifact_name="custom-reports",
            raw_zip=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_artifact="custom-reports",
                overlay_subdir="nested/reports/",
            )
            self.assertEqual(
                (out / "pr" / "8" / "nested" / "reports" / "index.html").read_bytes(),
                b"wrapped tar report",
            )
            self.assertEqual((out / "pr" / "8" / "index.html").read_bytes(), b"manual")

    def test_overlay_absent_keeps_base_pr_preview_unchanged(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"manual", "reports/base.html": b"base"})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual((out / "pr" / "7" / "index.html").read_bytes(), b"manual")
            self.assertEqual((out / "pr" / "7" / "reports" / "base.html").read_bytes(), b"base")

    def test_overlay_ignores_stale_untrusted_failed_and_expired_runs(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"manual", "reports/base.html": b"keep"})
        api.add_preview(
            20, SHA_A, {"index.html": b"failed"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            conclusion="failure", raw_zip=True,
        )
        api.add_preview(
            21, SHA_A, {"index.html": b"target"}, event="pull_request_target",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            22, SHA_A, {"index.html": b"push"}, event="push",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            23, SHA_A, {"index.html": b"fork"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            repo="someone/fork", raw_zip=True,
        )
        api.add_preview(
            24, SHA_B, {"index.html": b"stale sha"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            25, SHA_A, {"index.html": b"expired"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            expired=True, raw_zip=True,
        )
        api.add_preview(
            26, SHA_A, {"index.html": b"unknown expired"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            expired=None, raw_zip=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual([p["number"] for p in published], [5])
            self.assertEqual((out / "pr" / "5" / "reports" / "base.html").read_bytes(), b"keep")
            self.assertFalse((out / "pr" / "5" / "reports" / "index.html").exists())

    def test_overlay_picks_newest_non_expired_run_across_pages(self) -> None:
        api = FakeGitHub()
        api.add_pr(5, SHA_A)
        api.add_preview(1000, SHA_A, {"index.html": b"manual"})
        for run_id in range(1, 101):
            api.add_preview(
                run_id, SHA_A, {"index.html": b"untrusted"}, event="pull_request_target",
                workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
            )
        api.add_preview(
            200, SHA_A, {"index.html": b"older valid"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            201, SHA_A, {"index.html": b"newer valid"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            202, SHA_A, {"index.html": b"newest expired"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            expired=True, raw_zip=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual(
                (out / "pr" / "5" / "reports" / "index.html").read_bytes(),
                b"newer valid",
            )

    def test_overlay_is_skipped_when_base_pr_preview_is_missing(self) -> None:
        api = FakeGitHub()
        api.add_pr(9, SHA_A)
        api.add_preview(
            30, SHA_A, {"index.html": b"orphan overlay"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual(published, [])
            self.assertFalse((out / "pr" / "9").exists())
            self.assertEqual([wf for wf, _ in api.workflow_run_queries], ["manual.yml"])

    def test_overlay_validation_and_path_safety(self) -> None:
        for bad_subdir in (
            "",
            ".",
            "..",
            "/reports",
            "reports/../escape",
            "reports//nested",
            "./reports",
            "reports/.",
            "reports\\sub",
            " reports",
            "reports ",
            "C:/reports",
            "C:reports",
            "reports\x00x",
            "reports\nx",
            "reports\rx",
            "reports\tx",
        ):
            with self.subTest(bad_subdir=bad_subdir):
                with self.assertRaises(ValueError):
                    publish_pr_previews.validate_overlay_subdir(bad_subdir)

        for bad_artifact in ("", "   ", "bad\nname", "bad\rname", "bad\tname", "bad\x00name"):
            with self.subTest(bad_artifact=bad_artifact):
                with self.assertRaises(ValueError):
                    publish_pr_previews.validate_overlay_artifact(bad_artifact)

        for bad_workflow in ("bad\nwf.yml", "bad\rwf.yml", "bad\twf.yml", "bad\x00wf.yml"):
            with self.subTest(bad_workflow=bad_workflow):
                with self.assertRaises(ValueError):
                    publish_pr_previews.validate_overlay_workflow(bad_workflow)

        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            out = Path(tmp) / "site"
            with self.assertRaises(ValueError):
                publish_pr_previews.assemble_site(
                    REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                    overlay_workflow="scenarios.yml", overlay_subdir="../escape",
                )
            self.assertFalse(out.exists())
            self.assertEqual(api.requests, [])

            with self.assertRaises(ValueError):
                publish_pr_previews.assemble_site(
                    REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                    overlay_workflow="scenarios\n.yml",
                )
            self.assertFalse(out.exists())
            self.assertEqual(api.requests, [])

    def test_multi_pr_isolation_with_mixed_overlay_states(self) -> None:
        sha_c = "c" * 40
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_pr(8, SHA_B)
        api.add_pr(9, sha_c)
        api.add_preview(101, SHA_A, {"index.html": b"m7", "reports/base.html": b"old7"})
        api.add_preview(102, SHA_B, {"index.html": b"m8", "reports/base.html": b"keep8"})
        api.add_preview(103, sha_c, {"index.html": b"m9", "reports/base.html": b"keep9"})
        api.add_preview(
            201, SHA_A, {"index.html": b"r7"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        api.add_preview(
            203, sha_c, {}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            zip_bytes=_zip_with_files({"../escape.html": b"bad"}),
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual([p["number"] for p in published], [7, 8, 9])
            self.assertEqual((out / "pr" / "7" / "reports" / "index.html").read_bytes(), b"r7")
            self.assertFalse((out / "pr" / "7" / "reports" / "base.html").exists())
            self.assertEqual((out / "pr" / "8" / "reports" / "base.html").read_bytes(), b"keep8")
            self.assertFalse((out / "pr" / "8" / "reports" / "index.html").exists())
            self.assertEqual((out / "pr" / "9" / "reports" / "base.html").read_bytes(), b"keep9")
            self.assertFalse((out / "pr" / "9" / "escape.html").exists())

    def test_artifact_pagination_client_name_filter_and_tie_breaking(self) -> None:
        api = FakeGitHub()
        api.filter_artifact_name = False
        api.add_pr(5, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"manual"})
        # Same run_id, higher run_attempt wins.
        api.runs.append(
            {
                "id": 50, "run_attempt": 1, "head_sha": SHA_A,
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            }
        )
        api.runs.append(
            {
                "id": 50, "run_attempt": 2, "head_sha": SHA_A,
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            }
        )
        # >100 unrelated artifacts before the real ones, plus duplicate non-expired
        # artifacts where highest id wins and missing URL is skipped.
        artifacts_50 = [
            {
                "id": idx, "name": "other-artifact", "expired": False,
                "archive_download_url": "https://artifact.example/wrong.zip",
            }
            for idx in range(1, 102)
        ]
        artifacts_50.extend([
            {
                "id": 200, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/older-id.zip",
            },
            {
                "id": 250, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/newer-id.zip",
            },
            {
                "id": 300, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": None,
            },
        ])
        api.artifacts[50] = artifacts_50
        api.zips["https://artifact.example/older-id.zip"] = _zip_with_files({"index.html": b"older"})
        api.zips["https://artifact.example/newer-id.zip"] = _zip_with_files({"index.html": b"newer"})
        api.zips["https://artifact.example/wrong.zip"] = _zip_with_files({"index.html": b"wrong"})

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual((out / "pr" / "5" / "reports" / "index.html").read_bytes(), b"newer")

        # Directly assert run_attempt=2 is selected before run_attempt=1.
        api_attempt = FakeGitHub()
        api_attempt.add_pr(6, SHA_A)
        api_attempt.add_preview(11, SHA_A, {"index.html": b"manual"})
        api_attempt.runs.extend([
            {
                "id": 60, "run_attempt": 1, "head_sha": SHA_A,
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
            {
                "id": 60, "run_attempt": 2, "head_sha": SHA_A,
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
        ])
        api_attempt.artifacts[60] = [
            {
                "id": 10, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/attempt-ok.zip",
            }
        ]
        url = publish_pr_previews.find_overlay_artifact_url(
            api_attempt.get_json, REPO, "scenarios.yml", "pr-preview-reports", SHA_A
        )
        self.assertEqual(url, "https://artifact.example/attempt-ok.zip")

    def test_safe_extract_zip_bytes_rejects_traversal_symlinks_and_special_entries(self) -> None:
        def make_zip(entries: list[tuple[str, bytes, int]]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for name, data, mode in entries:
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    zf.writestr(info, data)
            return buf.getvalue()

        cases = [
            ("traversal", [("../escape.html", b"bad", stat.S_IFREG | 0o644)]),
            ("absolute", [("/etc/passwd", b"bad", stat.S_IFREG | 0o644)]),
            ("backslash", [("a\\..\\escape.html", b"bad", stat.S_IFREG | 0o644)]),
            ("drive", [("C:/evil.html", b"bad", stat.S_IFREG | 0o644)]),
            ("dot_file", [(".", b"bad", stat.S_IFREG | 0o644)]),
            ("symlink", [("link", b"/etc/passwd", stat.S_IFLNK | 0o777)]),
            ("fifo", [("pipe", b"", stat.S_IFIFO | 0o644)]),
        ]
        for label, entries in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(ValueError):
                        publish_pr_previews.safe_extract_zip_bytes(make_zip(entries), Path(tmp))

    def test_wrapped_tar_overlay_and_corrupt_streams_preserve_base_preview(self) -> None:
        import gzip

        def wrap_tar(tar_bytes: bytes, mode: int = stat.S_IFREG | 0o644) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                info = zipfile.ZipInfo("pr-preview.tar")
                info.external_attr = mode << 16
                zf.writestr(info, tar_bytes)
            return buf.getvalue()

        # Build a deflated zip with a corrupted compressed payload to trigger zlib.error.
        corrupt_deflate = bytearray()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("index.html", b"hello world " * 50)
        corrupt_deflate.extend(buf.getvalue())
        marker = corrupt_deflate.find(b"index.html")
        self.assertGreater(marker, 0)
        data_offset = marker + len(b"index.html")
        corrupt_deflate[data_offset] ^= 0xFF
        corrupt_deflate[data_offset + 1] ^= 0xFF

        full_gz_tar = gzip.compress(
            _make_tar_bytes([("index.html", b"ok payload " * 100, None, None)])
        )
        truncated_gz_tar = full_gz_tar[: len(full_gz_tar) // 2]

        bad_cases = [
            ("tar_traversal", wrap_tar(_make_tar_bytes([("../escape.html", b"bad", None, None)]))),
            ("tar_symlink", wrap_tar(_make_tar_bytes([("link", None, tarfile.SYMTYPE, "/etc/passwd")]))),
            ("tar_backslash", wrap_tar(_make_tar_bytes([("a\\..\\bad.html", b"bad", None, None)]))),
            ("tar_drive", wrap_tar(_make_tar_bytes([("C:/evil.html", b"bad", None, None)]))),
            ("tar_dot_file", wrap_tar(_make_tar_bytes([(".", b"bad", None, None)]))),
            ("tar_fifo_entry", wrap_tar(b"", mode=stat.S_IFIFO | 0o644)),
            ("tar_empty", wrap_tar(_make_tar_bytes([]))),
            ("tar_truncated_gzip", wrap_tar(truncated_gz_tar)),
            ("zip_corrupt_deflate", bytes(corrupt_deflate)),
        ]
        for label, bad_bytes in bad_cases:
            with self.subTest(case=label):
                api = FakeGitHub()
                api.add_pr(7, SHA_A)
                api.add_preview(10, SHA_A, {"index.html": b"manual", "reports/base.html": b"keep"})
                api.add_preview(
                    20, SHA_A, {}, event="workflow_dispatch", workflow="scenarios.yml",
                    artifact_name="pr-preview-reports", zip_bytes=bad_bytes,
                )
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "site"
                    published = publish_pr_previews.assemble_site(
                        REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                        overlay_workflow="scenarios.yml",
                    )
                    self.assertEqual([p["number"] for p in published], [7])
                    self.assertEqual((out / "pr" / "7" / "index.html").read_bytes(), b"manual")
                    self.assertEqual((out / "pr" / "7" / "reports" / "base.html").read_bytes(), b"keep")

    def test_bad_overlay_archive_or_download_error_preserves_base_preview(self) -> None:
        symlink_zip = io.BytesIO()
        with zipfile.ZipFile(symlink_zip, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"/etc/passwd")

        bad_cases = [
            ("traversal", _zip_with_files({"../escape.html": b"bad"})),
            ("symlink", symlink_zip.getvalue()),
            ("empty_zip", _zip_with_files({})),
            ("corrupt_zip", b"not a zip archive"),
        ]
        for label, bad_bytes in bad_cases:
            with self.subTest(case=label):
                api = FakeGitHub()
                api.add_pr(7, SHA_A)
                api.add_preview(10, SHA_A, {"index.html": b"manual", "reports/base.html": b"keep"})
                api.add_preview(
                    20, SHA_A, {}, event="workflow_dispatch", workflow="scenarios.yml",
                    artifact_name="pr-preview-reports", zip_bytes=bad_bytes,
                )
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "site"
                    published = publish_pr_previews.assemble_site(
                        REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                        overlay_workflow="scenarios.yml",
                    )
                    self.assertEqual([p["number"] for p in published], [7])
                    self.assertEqual((out / "pr" / "7" / "index.html").read_bytes(), b"manual")
                    self.assertEqual((out / "pr" / "7" / "reports" / "base.html").read_bytes(), b"keep")
                    self.assertFalse((out / "pr" / "7" / "escape.html").exists())
                    self.assertFalse((out / "escape.html").exists())

        api_err = FakeGitHub()
        api_err.add_pr(7, SHA_A)
        api_err.add_preview(10, SHA_A, {"index.html": b"manual", "reports/base.html": b"keep"})
        api_err.add_preview(
            20, SHA_A, {"index.html": b"unreachable"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports", raw_zip=True,
        )
        orig_get_bytes = api_err.get_bytes

        def fail_overlay_download(url: str) -> bytes:
            if url.endswith("/20.zip"):
                raise urllib.error.URLError("transient failure")
            return orig_get_bytes(url)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api_err.get_json, fail_overlay_download,
                overlay_workflow="scenarios.yml",
            )
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual((out / "pr" / "7" / "reports" / "base.html").read_bytes(), b"keep")

    def test_replace_overlay_subdir_refuses_symlinks_non_dirs_and_rolls_back(self) -> None:
        overlay_zip = _zip_with_files({"index.html": b"new"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_bytes(b"untouched")

            pr_root_sym = root / "pr_root_sym"
            pr_root_sym.symlink_to(outside)
            with self.assertRaises(ValueError):
                publish_pr_previews.replace_overlay_subdir(
                    pr_root_sym, publish_pr_previews.validate_overlay_subdir("reports"), overlay_zip
                )
            self.assertFalse((outside / "reports").exists())

            pr_sym = root / "pr_sym"
            pr_sym.mkdir()
            (pr_sym / "reports").symlink_to(outside)
            with self.assertRaises(ValueError):
                publish_pr_previews.replace_overlay_subdir(
                    pr_sym, publish_pr_previews.validate_overlay_subdir("reports"), overlay_zip
                )
            self.assertEqual((outside / "keep.txt").read_bytes(), b"untouched")

            pr_parent_sym = root / "pr_parent_sym"
            pr_parent_sym.mkdir()
            (pr_parent_sym / "nested").symlink_to(outside)
            with self.assertRaises(ValueError):
                publish_pr_previews.replace_overlay_subdir(
                    pr_parent_sym,
                    publish_pr_previews.validate_overlay_subdir("nested/reports"),
                    overlay_zip,
                )
            self.assertFalse((outside / "reports").exists())

            pr_parent_file = root / "pr_parent_file"
            pr_parent_file.mkdir()
            (pr_parent_file / "nested").write_bytes(b"file parent")
            with self.assertRaises(ValueError):
                publish_pr_previews.replace_overlay_subdir(
                    pr_parent_file,
                    publish_pr_previews.validate_overlay_subdir("nested/reports"),
                    overlay_zip,
                )
            self.assertEqual((pr_parent_file / "nested").read_bytes(), b"file parent")

            pr_file = root / "pr_file"
            pr_file.mkdir()
            (pr_file / "reports").write_bytes(b"regular file")
            with self.assertRaises(ValueError):
                publish_pr_previews.replace_overlay_subdir(
                    pr_file, publish_pr_previews.validate_overlay_subdir("reports"), overlay_zip
                )
            self.assertEqual((pr_file / "reports").read_bytes(), b"regular file")

            # Sibling files in nested parent stay intact when replacing nested/reports.
            pr_nested = root / "pr_nested"
            (pr_nested / "nested" / "reports").mkdir(parents=True)
            (pr_nested / "nested" / "keep.html").write_bytes(b"sibling")
            (pr_nested / "nested" / "reports" / "old.html").write_bytes(b"old")
            stage_parent = root / "stage-parent"
            stage_parent.mkdir()
            publish_pr_previews.replace_overlay_subdir(
                pr_nested,
                publish_pr_previews.validate_overlay_subdir("nested/reports"),
                overlay_zip,
                stage_parent=stage_parent,
            )
            self.assertEqual((pr_nested / "nested" / "keep.html").read_bytes(), b"sibling")
            self.assertFalse((pr_nested / "nested" / "reports" / "old.html").exists())
            self.assertEqual((pr_nested / "nested" / "reports" / "index.html").read_bytes(), b"new")
            self.assertEqual(list(stage_parent.iterdir()), [])

            # Simulated failure on the second os.rename restores the original overlay atomically.
            (pr_nested / "nested" / "reports" / "before.html").write_bytes(b"original")
            real_rename = os.rename
            calls = [0]

            def fail_second_rename(src, dst):
                calls[0] += 1
                if calls[0] == 2:
                    raise OSError("simulated rename failure")
                return real_rename(src, dst)

            with mock.patch.object(os, "rename", side_effect=fail_second_rename):
                with self.assertRaises(OSError):
                    publish_pr_previews.replace_overlay_subdir(
                        pr_nested,
                        publish_pr_previews.validate_overlay_subdir("nested/reports"),
                        overlay_zip,
                        stage_parent=stage_parent,
                    )
            self.assertEqual((pr_nested / "nested" / "reports" / "before.html").read_bytes(), b"original")
            self.assertEqual(list(stage_parent.iterdir()), [])

    def test_cli_assemble_forwards_overlay_flags(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"manual"})
        api.add_preview(
            20, SHA_A, {"index.html": b"cli report"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="custom-artifact", raw_zip=True,
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}),
            mock.patch.object(
                publish_pr_previews, "make_client", return_value=(api.get_json, api.get_bytes)
            ),
        ):
            out = Path(tmp) / "site"
            rc = publish_pr_previews.main([
                "assemble",
                "--repo", REPO,
                "--workflow", "manual.yml",
                "--main-dir", str(_main_dir(tmp)),
                "--output-dir", str(out),
                "--overlay-workflow", "scenarios.yml",
                "--overlay-artifact", "custom-artifact",
                "--overlay-subdir", "custom-reports",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(
                (out / "pr" / "7" / "custom-reports" / "index.html").read_bytes(),
                b"cli report",
            )


class DefaultBranchOverlayTests(unittest.TestCase):
    def test_default_branch_overlay_parity_with_pr_previews_and_preserves_main(self) -> None:
        api = FakeGitHub()
        api.add_pr(7, SHA_A)
        api.add_preview(10, SHA_A, {"index.html": b"<h1>PR #7 manual</h1>"})
        api.add_preview(
            20,
            SHA_A,
            {"index.html": b"PR scenarios", "runs.json": b'["pr"]'},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            raw_zip=True,
            head_branch="feat/scenario-test",
        )
        api.add_preview(
            30,
            SHA_B,
            {"index.html": b"Main scenarios", "runs.json": b'["main"]', "30-1/index.html": b"PASS"},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            raw_zip=True,
            head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            (main / "docs").mkdir()
            (main / "docs" / "guide.html").write_bytes(b"released guide")
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                main,
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_artifact="pr-preview-reports",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
            )
            self.assertEqual([p["number"] for p in published], [7])
            self.assertEqual((out / "index.html").read_bytes(), b"<h1>release 1.2.3</h1>")
            self.assertEqual((out / "version.html").read_bytes(), b"Source: release v1.2.3")
            self.assertEqual((out / "docs" / "guide.html").read_bytes(), b"released guide")
            self.assertEqual((out / "scenarios" / "index.html").read_bytes(), b"Main scenarios")
            self.assertEqual((out / "scenarios" / "runs.json").read_bytes(), b'["main"]')
            self.assertEqual((out / "scenarios" / "30-1" / "index.html").read_bytes(), b"PASS")
            self.assertEqual((out / "pr" / "7" / "scenarios" / "index.html").read_bytes(), b"PR scenarios")
            self.assertEqual((out / "pr" / "7" / "scenarios" / "runs.json").read_bytes(), b'["pr"]')
            self.assertFalse((main / "scenarios").exists())

        branch_queries = [
            q for wf, q in api.workflow_run_queries if wf == "scenarios.yml" and "branch" in q
        ]
        self.assertEqual(len(branch_queries), 1)
        self.assertEqual(branch_queries[0].get("branch"), ["main"])
        self.assertEqual(branch_queries[0].get("event"), ["workflow_dispatch"])
        self.assertEqual(branch_queries[0].get("status"), ["success"])
        self.assertNotIn("head_sha", branch_queries[0])

    def test_default_branch_overlay_runs_with_no_open_prs_and_accepts_wrapped_tar(self) -> None:
        api = FakeGitHub()
        api.add_preview(
            40,
            SHA_B,
            {"index.html": b"wrapped main overlay"},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="custom-reports",
            raw_zip=False,
            head_branch="trunk",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            published = publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_artifact="custom-reports",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="trunk",
            )
            self.assertEqual(published, [])
            self.assertTrue((out / "pr" / "index.html").is_file())
            self.assertEqual((out / "scenarios" / "index.html").read_bytes(), b"wrapped main overlay")

    def test_default_branch_overlay_disabled_by_default_does_not_query_branch(self) -> None:
        api = FakeGitHub()
        api.add_preview(
            30,
            SHA_B,
            {"index.html": b"main overlay"},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            raw_zip=True,
            head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
            )
            self.assertFalse((out / "reports").exists())
        self.assertEqual(api.workflow_run_queries, [])

    def test_default_branch_overlay_selects_latest_trusted_non_expired_across_pages(self) -> None:
        api = FakeGitHub()
        for run_id in range(1, 101):
            api.add_preview(
                run_id, SHA_A, {"index.html": b"untrusted"}, event="pull_request_target",
                workflow="scenarios.yml", artifact_name="pr-preview-reports",
                raw_zip=True, head_branch="main",
            )
        api.add_preview(
            200, SHA_A, {"index.html": b"older valid"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            201, SHA_B, {"index.html": b"latest valid"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            202, SHA_B, {"index.html": b"failed"}, event="workflow_dispatch",
            conclusion="failure", workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            203, SHA_B, {"index.html": b"push"}, event="push",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            204, SHA_B, {"index.html": b"pr"}, event="pull_request",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            205, SHA_B, {"index.html": b"other branch"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="feature/x",
        )
        api.add_preview(
            206, SHA_B, {"index.html": b"fork"}, event="workflow_dispatch",
            repo="someone/fork", workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            207, "not-a-sha", {"index.html": b"bad sha"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        api.add_preview(
            208, SHA_B, {"index.html": b"expired"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            expired=True, raw_zip=True, head_branch="main",
        )
        api.add_preview(
            209, SHA_B, {"index.html": b"unknown expired"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            expired=None, raw_zip=True, head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
            )
            self.assertEqual((out / "scenarios" / "index.html").read_bytes(), b"latest valid")

        # Tie-break same run ID on higher run_attempt and deduplicate artifact lookups.
        api_attempt = FakeGitHub()
        api_attempt.runs.extend([
            {
                "id": 70, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
            {
                "id": 70, "run_attempt": 2, "head_sha": SHA_A, "head_branch": "main",
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
        ])
        api_attempt.artifacts[70] = [
            {
                "id": 10, "name": "other-artifact", "expired": False,
                "archive_download_url": "https://artifact.example/wrong.zip",
            },
            {
                "id": 11, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "http://artifact.example/insecure.zip",
            },
            {
                "id": 12, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/main-attempt.zip",
            },
            {
                "id": 13, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "file:///etc/passwd",
            },
        ]
        found_pair = publish_pr_previews._find_default_branch_overlay_run_and_url(
            api_attempt.get_json, REPO, "scenarios.yml", "pr-preview-reports", "main"
        )
        assert found_pair is not None
        self.assertEqual(found_pair[0]["run_attempt"], 2)
        self.assertEqual(found_pair[1], "https://artifact.example/main-attempt.zip")

        # Deduplicate repeated run IDs when no unexpired artifact exists.
        api_empty = FakeGitHub()
        api_empty.runs.extend([
            {
                "id": 71, "run_attempt": 1, "head_sha": SHA_A, "head_branch": "main",
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
            {
                "id": 71, "run_attempt": 2, "head_sha": SHA_A, "head_branch": "main",
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            },
        ])
        api_empty.artifacts[71] = []
        self.assertIsNone(
            publish_pr_previews.find_default_branch_overlay_artifact_url(
                api_empty.get_json, REPO, "scenarios.yml", "pr-preview-reports", "main"
            )
        )
        artifact_reqs = [u for u in api_empty.requests if "/runs/71/artifacts" in u]
        self.assertEqual(len(artifact_reqs), 1)

        # Lazy pagination stops on page 1 when a valid artifact is already found.
        pages_requested: list[int] = []

        def lazy_api(url: str):
            parsed = urllib.parse.urlparse(url)
            q = urllib.parse.parse_qs(parsed.query)
            if "/workflows/scenarios.yml/runs" in parsed.path:
                page = int(q["page"][0])
                pages_requested.append(page)
                return {
                    "workflow_runs": [
                        {
                            "id": 1000 - i, "run_attempt": 1, "head_sha": SHA_B,
                            "head_branch": "main", "event": "workflow_dispatch",
                            "conclusion": "success", "head_repository": {"full_name": REPO},
                        }
                        for i in range(publish_pr_previews.PAGE_SIZE)
                    ]
                }
            return {
                "artifacts": [
                    {
                        "id": 500, "name": "pr-preview-reports", "expired": False,
                        "archive_download_url": "https://artifact.example/page1.zip",
                    }
                ]
            }

        self.assertEqual(
            publish_pr_previews.find_default_branch_overlay_artifact_url(
                lazy_api, REPO, "scenarios.yml", "pr-preview-reports", "main"
            ),
            "https://artifact.example/page1.zip",
        )
        self.assertEqual(pages_requested, [1])

        # Exceeding MAX_PAGES degrades to None instead of raising RuntimeError.
        def endless_untrusted(url: str):
            return {
                "workflow_runs": [
                    {
                        "id": 1, "run_attempt": 1, "head_sha": SHA_B,
                        "head_branch": "other", "event": "workflow_dispatch",
                        "conclusion": "success", "head_repository": {"full_name": REPO},
                    }
                ]
                * publish_pr_previews.PAGE_SIZE
            }

        self.assertIsNone(
            publish_pr_previews.find_default_branch_overlay_artifact_url(
                endless_untrusted, REPO, "scenarios.yml", "pr-preview-reports", "main"
            )
        )

    def test_default_branch_overlay_multi_artifact_pagination_and_slash_branch(self) -> None:
        api = FakeGitHub()
        api.filter_artifact_name = False
        api.runs.append(
            {
                "id": 80, "run_attempt": 1, "head_sha": SHA_B, "head_branch": "release/main",
                "event": "workflow_dispatch", "conclusion": "success",
                "head_repository": {"full_name": REPO}, "_workflow": "scenarios.yml",
            }
        )
        items = [
            {
                "id": idx, "name": "other", "expired": False,
                "archive_download_url": "https://artifact.example/wrong.zip",
            }
            for idx in range(1, 102)
        ]
        items.extend([
            {
                "id": 200, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/old.zip",
            },
            {
                "id": 250, "name": "pr-preview-reports", "expired": False,
                "archive_download_url": "https://artifact.example/new.zip",
            },
        ])
        api.artifacts[80] = items
        api.zips["https://artifact.example/new.zip"] = _zip_with_files(
            {"index.html": b"paged ok", "pr/7/index.html": b"scoped", ".nojekyll": b""}
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                overlay_workflow="scenarios.yml", overlay_subdir="reports/pr",
                overlay_default_branch=True, default_branch="release/main",
            )
            self.assertEqual((out / "reports" / "pr" / "index.html").read_bytes(), b"paged ok")
            self.assertEqual((out / "reports" / "pr" / "pr" / "7" / "index.html").read_bytes(), b"scoped")
            self.assertTrue((out / "reports" / "pr" / ".nojekyll").is_file())
            self.assertFalse((out / ".nojekyll").exists())
            self.assertFalse((out / "pr" / "7").exists())
        self.assertTrue(any("branch=release%2Fmain" in u for u in api.requests))

    def test_default_branch_overlay_absent_or_bad_archive_preserves_site(self) -> None:
        symlink_zip = io.BytesIO()
        with zipfile.ZipFile(symlink_zip, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"/etc/passwd")

        cases = [
            ("absent", None),
            ("traversal", _zip_with_files({"../escape.html": b"bad"})),
            ("symlink", symlink_zip.getvalue()),
            ("empty", _zip_with_files({})),
            ("corrupt", b"not a zip"),
        ]
        for label, bad_zip in cases:
            with self.subTest(case=label):
                api = FakeGitHub()
                api.add_pr(7, SHA_A)
                api.add_preview(10, SHA_A, {"index.html": b"pr manual"})
                if bad_zip is not None:
                    api.add_preview(
                        30, SHA_B, {}, event="workflow_dispatch", workflow="scenarios.yml",
                        artifact_name="pr-preview-reports", zip_bytes=bad_zip, head_branch="main",
                    )
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "site"
                    published = publish_pr_previews.assemble_site(
                        REPO, "manual.yml", _main_dir(tmp), out, api.get_json, api.get_bytes,
                        overlay_workflow="scenarios.yml", overlay_subdir="scenarios",
                        overlay_default_branch=True, default_branch="main",
                    )
                    self.assertEqual([p["number"] for p in published], [7])
                    self.assertEqual((out / "index.html").read_bytes(), b"<h1>release 1.2.3</h1>")
                    self.assertEqual((out / "pr" / "7" / "index.html").read_bytes(), b"pr manual")
                    self.assertFalse((out / "scenarios").exists())
                    self.assertFalse((out / "escape.html").exists())

        api_err = FakeGitHub()
        api_err.add_preview(
            30, SHA_B, {"index.html": b"unreachable"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"

            def fail_download(_url: str) -> bytes:
                raise urllib.error.URLError("transient")

            publish_pr_previews.assemble_site(
                REPO, "manual.yml", _main_dir(tmp), out, api_err.get_json, fail_download,
                overlay_workflow="scenarios.yml", overlay_subdir="scenarios",
                overlay_default_branch=True, default_branch="main",
            )
            self.assertEqual((out / "index.html").read_bytes(), b"<h1>release 1.2.3</h1>")
            self.assertFalse((out / "scenarios").exists())

    def test_default_branch_overlay_validation_and_reserved_paths_sync(self) -> None:
        static_path = (
            Path(__file__).resolve().parent.parent
            / ".github" / "actions" / "build-manual" / "static_passthrough.py"
        )
        spec = importlib.util.spec_from_file_location("static_passthrough", static_path)
        assert spec and spec.loader
        static_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(static_mod)
        self.assertEqual(
            publish_pr_previews.RESERVED_DEFAULT_BRANCH_TOP_LEVEL,
            {entry.lower() for entry in static_mod.RESERVED_TOP_LEVEL},
        )

        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            out = Path(tmp) / "site"
            with self.assertRaisesRegex(ValueError, "requires --overlay-workflow"):
                publish_pr_previews.assemble_site(
                    REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                    overlay_default_branch=True, default_branch="main",
                )
            for bad_branch in ("", "   ", " main", "main ", "main\n", "main\x00"):
                with self.subTest(bad_branch=bad_branch):
                    with self.assertRaises(ValueError):
                        publish_pr_previews.assemble_site(
                            REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                            overlay_workflow="scenarios.yml",
                            overlay_default_branch=True, default_branch=bad_branch,
                        )
            for bad_subdir in (
                "pr", "PR", "PR/scenarios", "pr/scenarios", "docs", "assets", "assets/sub",
                "index.html", "version.html", "build.json", "search.json",
                "sitemap.xml", "sitemap.xml.gz", ".nojekyll", ".hidden", "scenarios/.hidden",
            ):
                with self.subTest(bad_subdir=bad_subdir):
                    with self.assertRaises(ValueError):
                        publish_pr_previews.assemble_site(
                            REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                            overlay_workflow="scenarios.yml", overlay_subdir=bad_subdir,
                            overlay_default_branch=True, default_branch="main",
                        )
            self.assertFalse(out.exists())
            self.assertEqual(api.requests, [])

        # Nested docs/scenarios is allowed when absent from main_dir.
        api_nested = FakeGitHub()
        api_nested.add_preview(
            50, SHA_B, {"index.html": b"nested main"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="pr-preview-reports",
            raw_zip=True, head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            main = _main_dir(tmp)
            (main / "docs").mkdir()
            (main / "docs" / "guide.html").write_bytes(b"guide")
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO, "manual.yml", main, out, api_nested.get_json, api_nested.get_bytes,
                overlay_workflow="scenarios.yml", overlay_subdir="docs/scenarios",
                overlay_default_branch=True, default_branch="main",
            )
            self.assertEqual((out / "docs" / "guide.html").read_bytes(), b"guide")
            self.assertEqual((out / "docs" / "scenarios" / "index.html").read_bytes(), b"nested main")

    def test_default_branch_overlay_skips_existing_case_colliding_and_symlink_main_paths(self) -> None:
        scenarios = [
            ("exact_dir", "scenarios", lambda m, _o: ((m / "scenarios").mkdir(), (m / "scenarios" / "keep.html").write_bytes(b"rel"))),
            ("case_dir", "scenarios", lambda m, _o: ((m / "Scenarios").mkdir(), (m / "Scenarios" / "keep.html").write_bytes(b"rel"))),
            ("regular_file", "scenarios", lambda m, _o: (m / "scenarios").write_bytes(b"rel file")),
            ("nested_leaf", "docs/scenarios", lambda m, _o: ((m / "docs" / "scenarios").mkdir(parents=True), (m / "docs" / "scenarios" / "keep.html").write_bytes(b"rel"))),
            ("parent_case", "docs/scenarios", lambda m, _o: ((m / "DOCS").mkdir(), (m / "DOCS" / "keep.html").write_bytes(b"rel"))),
            ("symlink_leaf", "scenarios", lambda m, o: (m / "scenarios").symlink_to(o)),
            ("dangling_symlink_leaf", "scenarios", lambda m, o: (m / "scenarios").symlink_to(o / "missing")),
            ("symlink_parent", "docs/scenarios", lambda m, o: (m / "docs").symlink_to(o)),
        ]
        for label, subdir, setup in scenarios:
            with self.subTest(collision=label):
                api = FakeGitHub()
                api.add_pr(7, SHA_A)
                api.add_preview(10, SHA_A, {"index.html": b"pr manual"})
                api.add_preview(
                    30, SHA_B, {"index.html": b"SHOULD NOT OVERWRITE"},
                    event="workflow_dispatch", workflow="scenarios.yml",
                    artifact_name="pr-preview-reports", raw_zip=True, head_branch="main",
                )
                with tempfile.TemporaryDirectory() as tmp:
                    outside = Path(tmp) / "outside"
                    outside.mkdir()
                    (outside / "keep.txt").write_bytes(b"safe")
                    main = _main_dir(tmp)
                    setup(main, outside)
                    out = Path(tmp) / "site"
                    # shutil.copytree copies symlinks when symlinks=True; mirror that for the copied tree check.
                    if "symlink" in label:
                        out.mkdir()
                        (out / "index.html").write_bytes(b"<h1>release 1.2.3</h1>")
                        setup(out, outside)
                        with self.assertRaises(ValueError):
                            publish_pr_previews.replace_overlay_subdir(
                                out,
                                publish_pr_previews.validate_overlay_subdir(subdir),
                                _zip_with_files({"index.html": b"bad"}),
                                allow_replace=False,
                            )
                        self.assertEqual((outside / "keep.txt").read_bytes(), b"safe")
                        self.assertFalse((outside / "scenarios").exists())
                        continue
                    published = publish_pr_previews.assemble_site(
                        REPO, "manual.yml", main, out, api.get_json, api.get_bytes,
                        overlay_workflow="scenarios.yml", overlay_subdir=subdir,
                        overlay_default_branch=True, default_branch="main",
                    )
                    self.assertEqual([p["number"] for p in published], [7])
                    self.assertFalse(
                        any(wf == "scenarios.yml" and "branch" in q for wf, q in api.workflow_run_queries)
                    )
                    if label == "regular_file":
                        self.assertEqual((out / "scenarios").read_bytes(), b"rel file")
                    elif label == "case_dir":
                        self.assertEqual((out / "Scenarios" / "keep.html").read_bytes(), b"rel")
                    elif label == "exact_dir":
                        self.assertEqual((out / "scenarios" / "keep.html").read_bytes(), b"rel")
                    elif label == "nested_leaf":
                        self.assertEqual((out / "docs" / "scenarios" / "keep.html").read_bytes(), b"rel")
                    else:
                        self.assertEqual((out / "DOCS" / "keep.html").read_bytes(), b"rel")

        # Direct replace_overlay_subdir(..., allow_replace=False) refusal & empty parent cleanup on rename failure.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "site"
            (target / "Scenarios").mkdir(parents=True)
            (target / "Scenarios" / "keep.html").write_bytes(b"rel")
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                publish_pr_previews.replace_overlay_subdir(
                    target,
                    publish_pr_previews.validate_overlay_subdir("scenarios"),
                    _zip_with_files({"index.html": b"new"}),
                    allow_replace=False,
                )
            self.assertEqual((target / "Scenarios" / "keep.html").read_bytes(), b"rel")

            clean_target = root / "clean_site"
            clean_target.mkdir()
            stage_parent = root / "stage"
            stage_parent.mkdir()
            with mock.patch.object(os, "rename", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    publish_pr_previews.replace_overlay_subdir(
                        clean_target,
                        publish_pr_previews.validate_overlay_subdir("nested/deep/scenarios"),
                        _zip_with_files({"index.html": b"new"}),
                        stage_parent=stage_parent,
                        allow_replace=False,
                    )
            self.assertFalse((clean_target / "nested").exists())
            self.assertEqual(list(stage_parent.iterdir()), [])

    def test_cli_assemble_forwards_default_branch_overlay_flags(self) -> None:
        api = FakeGitHub()
        api.add_preview(
            30, SHA_B, {"index.html": b"cli main report"}, event="workflow_dispatch",
            workflow="scenarios.yml", artifact_name="custom-artifact",
            raw_zip=True, head_branch="main",
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}),
            mock.patch.object(
                publish_pr_previews, "make_client", return_value=(api.get_json, api.get_bytes)
            ),
        ):
            main_dir = _main_dir(tmp)
            out = Path(tmp) / "site"
            rc = publish_pr_previews.main([
                "assemble",
                "--repo", REPO,
                "--workflow", "manual.yml",
                "--main-dir", str(main_dir),
                "--output-dir", str(out),
                "--overlay-workflow", "scenarios.yml",
                "--overlay-artifact", "custom-artifact",
                "--overlay-subdir", "scenarios",
                "--overlay-default-branch",
                "--default-branch", "main",
            ])
            self.assertEqual(rc, 0)
            self.assertEqual((out / "scenarios" / "index.html").read_bytes(), b"cli main report")

            with self.assertRaisesRegex(ValueError, "requires --overlay-workflow"):
                publish_pr_previews.main([
                    "assemble",
                    "--repo", REPO,
                    "--workflow", "manual.yml",
                    "--main-dir", str(main_dir),
                    "--output-dir", str(Path(tmp) / "bad1"),
                    "--overlay-default-branch",
                    "--default-branch", "main",
                ])
            with self.assertRaises(ValueError):
                publish_pr_previews.main([
                    "assemble",
                    "--repo", REPO,
                    "--workflow", "manual.yml",
                    "--main-dir", str(main_dir),
                    "--output-dir", str(Path(tmp) / "bad2"),
                    "--overlay-workflow", "scenarios.yml",
                    "--overlay-default-branch",
                ])


class PublishPrPreviewsContractTests(unittest.TestCase):
    def test_action_and_workflow_handle_missing_bundle_and_settle_artifact_readback(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        workflow = yaml.safe_load((root / ".github/workflows/publish-pr-previews.yml").read_text())

        for key in (
            "overlay-workflow",
            "overlay-artifact",
            "overlay-subdir",
            "overlay-default-branch",
            "overlay-missing-message",
            "allow-missing-release-bundle",
            "release-bundle-wait-seconds",
            "rebuild-missing-release-bundle",
            "static-dirs",
            "python-version",
            "task-version",
            "artifact-name",
            "include-hidden-files",
        ):
            self.assertIn(key, action["inputs"])
        self.assertEqual(action["inputs"]["overlay-workflow"]["default"], "")
        self.assertEqual(action["inputs"]["overlay-artifact"]["default"], "pr-preview-reports")
        self.assertEqual(action["inputs"]["overlay-subdir"]["default"], "reports")
        self.assertEqual(action["inputs"]["overlay-default-branch"]["default"], "false")
        self.assertEqual(action["inputs"]["overlay-missing-message"]["default"], "")
        self.assertEqual(action["inputs"]["allow-missing-release-bundle"]["default"], "false")
        self.assertEqual(action["inputs"]["release-bundle-wait-seconds"]["default"], "120")
        self.assertEqual(action["inputs"]["rebuild-missing-release-bundle"]["default"], "false")
        self.assertEqual(action["inputs"]["static-dirs"]["default"], "docs/reports docs/static")
        self.assertEqual(action["inputs"]["python-version"]["default"], "3.12")
        self.assertEqual(action["inputs"]["task-version"]["default"], "3.54.0")
        self.assertEqual(
            action["inputs"]["artifact-name"]["default"],
            "github-pages-${{ github.run_attempt }}",
        )
        self.assertEqual(action["outputs"]["published"]["value"], "${{ steps.assemble.outputs.published }}")
        self.assertEqual(action["outputs"]["artifact-id"]["value"], "${{ steps.upload.outputs.artifact_id }}")

        wf_inputs = (workflow.get("on") or workflow[True])["workflow_call"]["inputs"]
        self.assertEqual(wf_inputs["overlay-workflow"]["default"], "")
        self.assertEqual(wf_inputs["overlay-artifact"]["default"], "pr-preview-reports")
        self.assertEqual(wf_inputs["overlay-subdir"]["default"], "reports")
        self.assertEqual(wf_inputs["overlay-default-branch"]["default"], "false")
        self.assertEqual(wf_inputs["overlay-missing-message"]["default"], "")
        self.assertEqual(wf_inputs["release-bundle-wait-seconds"]["default"], "120")

        steps = action["runs"]["steps"]
        restore_idx = next(i for i, s in enumerate(steps) if s.get("id") == "restore")
        guard_idx = next(i for i, s in enumerate(steps) if s.get("id") == "src-guard")
        checkout_idx = next(
            i for i, s in enumerate(steps) if s.get("name") == "Check out exact release tag for fallback rebuild"
        )
        setup_uv_idx = next(
            i for i, s in enumerate(steps) if s.get("name") == "Set up uv and Python for fallback rebuild"
        )
        setup_task_idx = next(
            i for i, s in enumerate(steps) if s.get("name") == "Set up Task for fallback rebuild"
        )
        rebuild_idx = next(
            i for i, s in enumerate(steps) if s.get("name") == "Rebuild release manual from exact release tag"
        )
        assemble_idx = next(i for i, s in enumerate(steps) if s.get("id") == "assemble")
        cleanup_idx = next(
            i
            for i, s in enumerate(steps)
            if s.get("name") == "Clean up fallback rebuild workspace and temporary manual"
        )
        upload_idx = next(i for i, s in enumerate(steps) if s.get("id") == "upload")
        self.assertTrue(
            restore_idx < guard_idx < checkout_idx < setup_uv_idx < setup_task_idx < rebuild_idx < assemble_idx < cleanup_idx < upload_idx
        )
        self.assertEqual(steps[checkout_idx]["with"]["ref"], "refs/tags/${{ inputs.release-tag }}")
        self.assertEqual(steps[checkout_idx]["with"]["persist-credentials"], False)
        self.assertEqual(steps[checkout_idx]["with"]["path"], ".lpl-release-manual-src")
        self.assertEqual(steps[setup_uv_idx]["with"]["enable-cache"], False)
        self.assertEqual(steps[setup_task_idx]["with"]["version"], "${{ inputs.task-version }}")
        self.assertEqual(
            steps[assemble_idx]["env"]["SHOULD_ASSEMBLE"],
            "${{ (steps.restore.outputs.ready == 'true' || steps.restore.outputs.should-rebuild == 'true') && 'true' || 'false' }}",
        )
        self.assertEqual(steps[cleanup_idx]["if"], "always() && steps.restore.outputs.should-rebuild == 'true'")
        self.assertEqual(steps[cleanup_idx]["env"]["SRC_GUARD_SAFE"], "${{ steps.src-guard.outputs.safe }}")
        self.assertEqual(steps[upload_idx]["if"], "steps.assemble.outputs.published == 'true'")
        self.assertEqual(steps[upload_idx]["with"]["name"], "${{ inputs.artifact-name }}")
        id_check_step = steps[upload_idx + 1]
        self.assertIn("steps.upload.outputs.artifact_id", id_check_step["env"]["UPLOADED_ID"])
        readback_steps = [
            s for s in steps[upload_idx + 1 :] if "actions/download-artifact@" in str(s.get("uses", ""))
        ]
        self.assertGreaterEqual(len(readback_steps), 2)
        for step in readback_steps:
            self.assertEqual(step["with"]["name"], "${{ inputs.artifact-name }}")
        verify_step = steps[-1]
        self.assertIn('test -s "$readback/artifact.tar"', verify_step["run"])

        publish_steps = workflow["jobs"]["publish"]["steps"]
        assemble_step = next(s for s in publish_steps if s.get("id") == "assemble")
        self.assertEqual(assemble_step["with"]["allow-missing-release-bundle"], "true")
        self.assertEqual(assemble_step["with"]["overlay-workflow"], "${{ inputs.overlay-workflow }}")
        self.assertEqual(assemble_step["with"]["overlay-artifact"], "${{ inputs.overlay-artifact }}")
        self.assertEqual(assemble_step["with"]["overlay-subdir"], "${{ inputs.overlay-subdir }}")
        self.assertEqual(
            assemble_step["with"]["overlay-default-branch"],
            "${{ inputs.overlay-default-branch }}",
        )
        self.assertEqual(
            assemble_step["with"]["overlay-missing-message"],
            "${{ inputs.overlay-missing-message }}",
        )
        deploy_step = next(s for s in publish_steps if s.get("id") == "deployment")
        self.assertIn("steps.assemble.outputs.published == 'true'", deploy_step["if"])
        release_idx = next(i for i, s in enumerate(publish_steps) if s.get("id") == "release")
        for s in publish_steps[release_idx + 1 : publish_steps.index(assemble_step)]:
            self.assertIn("inputs.release-workflow == ''", s["if"])

    @staticmethod
    def _parse_kv(path: Path) -> dict[str, str]:
        result: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                result[key] = value
        return result

    def _run_action_scripts(
        self,
        restore_script: str,
        assemble_script: str,
        env: dict[str, str],
        tmp_dir: Path,
        tag: str,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], subprocess.CompletedProcess[str] | None, dict[str, str]]:
        restore_out = tmp_dir / f"restore-{tag}.txt"
        restore_out.write_text("", encoding="utf-8")
        restore_proc = subprocess.run(
            ["bash", "-c", restore_script],
            env={**env, "GITHUB_OUTPUT": str(restore_out)},
            capture_output=True,
            text=True,
            check=False,
        )
        restore_vals = self._parse_kv(restore_out)
        if restore_proc.returncode != 0:
            return restore_proc, restore_vals, None, {}
        should_assemble = (
            "true"
            if restore_vals.get("ready") == "true" or restore_vals.get("should-rebuild") == "true"
            else "false"
        )
        assemble_out = tmp_dir / f"assemble-{tag}.txt"
        assemble_out.write_text("", encoding="utf-8")
        assemble_proc = subprocess.run(
            ["bash", "-c", assemble_script],
            env={
                **env,
                "GITHUB_OUTPUT": str(assemble_out),
                "SHOULD_ASSEMBLE": should_assemble,
                "MAIN_DIR": restore_vals.get("main-dir", env.get("MAIN_DIR", "")),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return restore_proc, restore_vals, assemble_proc, self._parse_kv(assemble_out)

    def test_action_assemble_script_sets_published_output_correctly(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        restore_script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "restore")
        assemble_script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "assemble")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stub_dir = tmp_dir / "action"
            stub_dir.mkdir()
            (stub_dir / "publish_pr_previews.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "cmd = sys.argv[1]\n"
                "if cmd == 'restore-release':\n"
                "    if os.environ.get('STUB_RESTORE_ARGS_FILE'):\n"
                "        Path(os.environ['STUB_RESTORE_ARGS_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
                "    if os.environ.get('STUB_RESTORE_FAIL'):\n"
                "        raise SystemExit(1)\n"
                "    restored = os.environ['STUB_RESTORED']\n"
                "    if restored == 'false' and '--allow-missing' not in sys.argv:\n"
                "        raise SystemExit(3)\n"
                "    Path(os.environ['GITHUB_OUTPUT']).write_text(f'restored={restored}\\n')\n"
                "elif cmd == 'assemble':\n"
                "    if os.environ.get('STUB_ASSEMBLE_SHOULD_FAIL'):\n"
                "        raise SystemExit(2)\n"
                "    if os.environ.get('STUB_ARGS_FILE'):\n"
                "        Path(os.environ['STUB_ARGS_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
                "    out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output-dir='))\n"
                "    Path(out).mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            runner_temp = tmp_dir / "runner-temp"
            runner_temp.mkdir()
            for stub_restored, expected_published in (("false", "false"), ("true", "true")):
                args_file = tmp_dir / f"args-{stub_restored}.json"
                env = {
                    **os.environ,
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_TOKEN": "tok",
                    "ACTION_PATH": str(stub_dir),
                    "MAIN_DIR": str(tmp_dir / f"main-{stub_restored}"),
                    "OUTPUT_DIR": str(tmp_dir / f"site-{stub_restored}"),
                    "PREVIEW_WORKFLOW": "pr-manual.yml",
                    "TARGET_REPO": REPO,
                    "DEFAULT_BRANCH": "main",
                    "RELEASE_WORKFLOW": "release.yml",
                    "RELEASE_TAG": "v1.8.0",
                    "RELEASE_COMMIT": SHA_A,
                    "ALLOW_MISSING_RELEASE_BUNDLE": " true ",
                    "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                    "REBUILD_MISSING_RELEASE_BUNDLE": "false",
                    "STUB_RESTORED": stub_restored,
                    "STUB_ARGS_FILE": str(args_file),
                    **({"STUB_ASSEMBLE_SHOULD_FAIL": "1"} if stub_restored == "false" else {}),
                }
                r_proc, r_vals, a_proc, a_vals = self._run_action_scripts(
                    restore_script, assemble_script, env, tmp_dir, f"basic-{stub_restored}"
                )
                self.assertEqual(r_proc.returncode, 0, msg=r_proc.stderr)
                assert a_proc is not None
                self.assertEqual(a_proc.returncode, 0, msg=a_proc.stderr)
                self.assertEqual(a_vals.get("published"), expected_published)
                self.assertEqual(r_vals.get("should-rebuild"), "false")
                if stub_restored == "true":
                    self.assertFalse(
                        any(a.startswith("--overlay-workflow") for a in json.loads(args_file.read_text(encoding="utf-8")))
                    )

            for label, allow_missing, rebuild_mode, stub_restored, expect_rc, expect_ready, expect_rebuild, expect_allow_flag in (
                ("default_empty_strict_fails", "", "", "false", 3, None, None, False),
                ("default_empty_restored", "", "", "true", 0, "true", "false", False),
                ("false_strict_fails", "false", "false", "false", 3, None, None, False),
                ("false_allow_missing_skips", "true", "false", "false", 0, "false", "false", True),
                ("whitespace_allow_missing_skips", " true ", " ", "false", 0, "false", "false", True),
                ("true_strict_missing_rebuilds", "false", "true", "false", 0, "false", "true", True),
                ("true_overrides_allow_missing", "true", "true", "false", 0, "false", "true", True),
                ("true_restored_no_rebuild", "true", "true", "true", 0, "true", "false", True),
            ):
                with self.subTest(rebuild_case=label):
                    restore_args_file = tmp_dir / f"rargs-{label}.json"
                    restore_out = tmp_dir / f"rout-{label}.txt"
                    restore_out.write_text("", encoding="utf-8")
                    env = {
                        **os.environ,
                        "RUNNER_TEMP": str(runner_temp),
                        "GITHUB_OUTPUT": str(restore_out),
                        "GITHUB_TOKEN": "tok",
                        "ACTION_PATH": str(stub_dir),
                        "MAIN_DIR": str(tmp_dir / f"main-{label}"),
                        "TARGET_REPO": REPO,
                        "DEFAULT_BRANCH": "main",
                        "RELEASE_WORKFLOW": "release.yml",
                        "RELEASE_TAG": "v1.8.0",
                        "RELEASE_COMMIT": SHA_A,
                        "ALLOW_MISSING_RELEASE_BUNDLE": allow_missing,
                        "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                        "REBUILD_MISSING_RELEASE_BUNDLE": rebuild_mode,
                        "STUB_RESTORED": stub_restored,
                        "STUB_RESTORE_ARGS_FILE": str(restore_args_file),
                    }
                    proc = subprocess.run(["bash", "-c", restore_script], env=env, capture_output=True, text=True, check=False)
                    self.assertEqual(proc.returncode, expect_rc, msg=proc.stderr)
                    rargs = json.loads(restore_args_file.read_text(encoding="utf-8"))
                    self.assertEqual("--allow-missing" in rargs, expect_allow_flag)
                    if expect_rc == 0:
                        vals = self._parse_kv(restore_out)
                        self.assertEqual(vals.get("ready"), expect_ready)
                        self.assertEqual(vals.get("should-rebuild"), expect_rebuild)
                        if expect_rebuild == "true":
                            rebuilt_path = Path(vals["main-dir"])
                            self.assertTrue(rebuilt_path.is_dir())
                            self.assertTrue(str(rebuilt_path).startswith(str(runner_temp / "lpl-rebuilt-release-")))
                        else:
                            self.assertEqual(vals.get("main-dir"), str(tmp_dir / f"main-{label}"))

            no_temp_out = tmp_dir / "no-runner-temp.txt"
            no_temp_out.write_text("", encoding="utf-8")
            no_temp_env = {
                k: v for k, v in os.environ.items() if k != "RUNNER_TEMP"
            } | {
                "GITHUB_OUTPUT": str(no_temp_out),
                "GITHUB_TOKEN": "tok",
                "ACTION_PATH": str(stub_dir),
                "MAIN_DIR": str(tmp_dir / "main-notemp"),
                "TARGET_REPO": REPO,
                "DEFAULT_BRANCH": "main",
                "RELEASE_WORKFLOW": "release.yml",
                "RELEASE_TAG": "v1.8.0",
                "RELEASE_COMMIT": SHA_A,
                "ALLOW_MISSING_RELEASE_BUNDLE": "false",
                "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                "REBUILD_MISSING_RELEASE_BUNDLE": "true",
                "STUB_RESTORED": "false",
            }
            no_temp_proc = subprocess.run(["bash", "-c", restore_script], env=no_temp_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(no_temp_proc.returncode, 0)
            self.assertIn("RUNNER_TEMP must be set", no_temp_proc.stderr)
            self.assertEqual(no_temp_out.read_text(encoding="utf-8"), "")

            for bad_label, bad_allow, bad_rebuild, bad_tag, bad_commit, expected_err in (
                ("invalid_allow_missing", "True", "false", "v1.8.0", SHA_A, "Invalid allow-missing-release-bundle"),
                ("invalid_rebuild_mode", "false", "auto", "v1.8.0", SHA_A, "Invalid rebuild-missing-release-bundle"),
                ("invalid_release_tag", "false", "false", "1.8.0", SHA_A, "Invalid release-tag"),
                ("invalid_release_commit", "false", "false", "v1.8.0", "main", "Invalid release-commit"),
            ):
                with self.subTest(bad_release_case=bad_label):
                    out_f = tmp_dir / f"bad-{bad_label}.txt"
                    out_f.write_text("", encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-c", restore_script],
                        env={
                            **os.environ,
                            "RUNNER_TEMP": str(runner_temp),
                            "GITHUB_OUTPUT": str(out_f),
                            "GITHUB_TOKEN": "tok",
                            "ACTION_PATH": str(stub_dir),
                            "MAIN_DIR": str(tmp_dir / f"main-{bad_label}"),
                            "TARGET_REPO": REPO,
                            "DEFAULT_BRANCH": "main",
                            "RELEASE_WORKFLOW": "release.yml",
                            "RELEASE_TAG": bad_tag,
                            "RELEASE_COMMIT": bad_commit,
                            "ALLOW_MISSING_RELEASE_BUNDLE": bad_allow,
                            "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                            "REBUILD_MISSING_RELEASE_BUNDLE": bad_rebuild,
                            "STUB_RESTORED": "false",
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(expected_err, proc.stderr)
                    self.assertEqual(out_f.read_text(encoding="utf-8"), "")

            for label, ov_wf, ov_art, ov_sub, ov_default, release_wf, stub_restored, expected_pub, expected_tail in (
                ("whitespace_skipped", "   \t ", "", "", "", "", "true", "true", None),
                (
                    "defaults",
                    "scenarios.yml",
                    "",
                    "",
                    "false",
                    "",
                    "true",
                    "true",
                    [
                        "--overlay-workflow=scenarios.yml",
                        "--overlay-artifact=pr-preview-reports",
                        "--overlay-subdir=reports",
                    ],
                ),
                (
                    "custom",
                    "scenarios.yml",
                    "my-reports",
                    "verify/reports",
                    "  ",
                    "",
                    "true",
                    "true",
                    [
                        "--overlay-workflow=scenarios.yml",
                        "--overlay-artifact=my-reports",
                        "--overlay-subdir=verify/reports",
                    ],
                ),
                (
                    "default_branch_enabled",
                    "scenarios.yml",
                    "pr-preview-reports",
                    "scenarios",
                    " true ",
                    "",
                    "true",
                    "true",
                    [
                        "--overlay-workflow=scenarios.yml",
                        "--overlay-artifact=pr-preview-reports",
                        "--overlay-subdir=scenarios",
                        "--overlay-default-branch",
                        "--default-branch=main",
                    ],
                ),
                (
                    "default_branch_with_release_restored",
                    "scenarios.yml",
                    "pr-preview-reports",
                    "scenarios",
                    "true",
                    "release.yml",
                    "true",
                    "true",
                    [
                        "--overlay-workflow=scenarios.yml",
                        "--overlay-artifact=pr-preview-reports",
                        "--overlay-subdir=scenarios",
                        "--overlay-default-branch",
                        "--default-branch=main",
                    ],
                ),
                (
                    "default_branch_with_release_missing",
                    "scenarios.yml",
                    "pr-preview-reports",
                    "scenarios",
                    "true",
                    "release.yml",
                    "false",
                    "false",
                    None,
                ),
            ):
                with self.subTest(overlay_case=label):
                    overlay_args = tmp_dir / f"args-overlay-{label}.json"
                    env = {
                        **os.environ,
                        "RUNNER_TEMP": str(runner_temp),
                        "GITHUB_TOKEN": "tok",
                        "ACTION_PATH": str(stub_dir),
                        "MAIN_DIR": str(tmp_dir / f"main-overlay-{label}"),
                        "OUTPUT_DIR": str(tmp_dir / f"site-overlay-{label}"),
                        "PREVIEW_WORKFLOW": "manual.yml",
                        "OVERLAY_WORKFLOW": ov_wf,
                        "OVERLAY_ARTIFACT": ov_art,
                        "OVERLAY_SUBDIR": ov_sub,
                        "OVERLAY_DEFAULT_BRANCH": ov_default,
                        "TARGET_REPO": REPO,
                        "DEFAULT_BRANCH": "main",
                        "RELEASE_WORKFLOW": release_wf,
                        "RELEASE_TAG": "v1.8.0" if release_wf else "",
                        "RELEASE_COMMIT": SHA_A if release_wf else "",
                        "ALLOW_MISSING_RELEASE_BUNDLE": "true" if release_wf else "false",
                        "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                        "REBUILD_MISSING_RELEASE_BUNDLE": "false",
                        "STUB_RESTORED": stub_restored,
                        "STUB_ARGS_FILE": str(overlay_args),
                    }
                    r_proc, _, a_proc, a_vals = self._run_action_scripts(
                        restore_script, assemble_script, env, tmp_dir, f"overlay-{label}"
                    )
                    self.assertEqual(r_proc.returncode, 0, msg=r_proc.stderr)
                    assert a_proc is not None
                    self.assertEqual(a_proc.returncode, 0, msg=a_proc.stderr)
                    self.assertEqual(a_vals.get("published"), expected_pub)
                    if expected_pub == "false":
                        self.assertFalse(overlay_args.exists())
                        continue
                    parsed_args = json.loads(overlay_args.read_text(encoding="utf-8"))
                    if expected_tail is None:
                        self.assertFalse(any(a.startswith("--overlay-workflow") for a in parsed_args))
                        self.assertNotIn("--overlay-default-branch", parsed_args)
                    else:
                        self.assertEqual(parsed_args[-len(expected_tail) :], expected_tail)

            for bad_label, ov_wf, ov_default, default_branch, release_wf, expected_err in (
                ("missing_workflow", "", "true", "main", "", "requires overlay-workflow"),
                ("missing_workflow_release_missing", "", "true", "main", "release.yml", "requires overlay-workflow"),
                ("missing_branch", "scenarios.yml", "true", "", "", "default_branch"),
                ("invalid_bool", "scenarios.yml", "yes", "main", "", "Invalid overlay-default-branch"),
                ("internal_space", "scenarios.yml", "tr ue", "main", "", "Invalid overlay-default-branch"),
                ("internal_newline", "scenarios.yml", "tr\nue", "main", "", "Invalid overlay-default-branch"),
                ("uppercase", "scenarios.yml", "TRUE", "main", "", "Invalid overlay-default-branch"),
            ):
                with self.subTest(bad_default_branch_case=bad_label):
                    bad_out = tmp_dir / f"out-bad-{bad_label}.txt"
                    bad_out.write_text("", encoding="utf-8")
                    bad_proc = subprocess.run(
                        ["bash", "-c", restore_script],
                        env={
                            **os.environ,
                            "RUNNER_TEMP": str(runner_temp),
                            "GITHUB_OUTPUT": str(bad_out),
                            "GITHUB_TOKEN": "tok",
                            "ACTION_PATH": str(stub_dir),
                            "MAIN_DIR": str(tmp_dir / f"main-bad-{bad_label}"),
                            "OVERLAY_WORKFLOW": ov_wf,
                            "OVERLAY_DEFAULT_BRANCH": ov_default,
                            "TARGET_REPO": REPO,
                            "DEFAULT_BRANCH": default_branch,
                            "RELEASE_WORKFLOW": release_wf,
                            "RELEASE_TAG": "v1.8.0" if release_wf else "",
                            "RELEASE_COMMIT": SHA_A if release_wf else "",
                            "ALLOW_MISSING_RELEASE_BUNDLE": "true" if release_wf else "false",
                            "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                            "REBUILD_MISSING_RELEASE_BUNDLE": "false",
                            "STUB_RESTORED": "false",
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(bad_proc.returncode, 0)
                    self.assertIn(expected_err, bad_proc.stderr)
                    self.assertEqual(bad_out.read_text(encoding="utf-8"), "")

            fail_out = tmp_dir / "out-fail.txt"
            fail_out.write_text("", encoding="utf-8")
            fail_env = {
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(fail_out),
                "GITHUB_TOKEN": "tok",
                "ACTION_PATH": str(stub_dir),
                "MAIN_DIR": str(tmp_dir / "main-fail"),
                "TARGET_REPO": REPO,
                "DEFAULT_BRANCH": "main",
                "RELEASE_WORKFLOW": "release.yml",
                "RELEASE_TAG": "v1.8.0",
                "RELEASE_COMMIT": SHA_A,
                "ALLOW_MISSING_RELEASE_BUNDLE": "false",
                "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                "REBUILD_MISSING_RELEASE_BUNDLE": "false",
                "STUB_RESTORE_FAIL": "1",
            }
            fail_proc = subprocess.run(["bash", "-c", restore_script], env=fail_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(fail_proc.returncode, 0)
            self.assertEqual(fail_out.read_text(encoding="utf-8"), "")

    def test_verify_release_dir_cli_and_rebuild_tag_guard(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        guard_step = next(s for s in action["runs"]["steps"] if s.get("id") == "src-guard")
        rebuild_step = next(
            s for s in action["runs"]["steps"] if s.get("name") == "Rebuild release manual from exact release tag"
        )
        cleanup_step = next(
            s
            for s in action["runs"]["steps"]
            if s.get("name") == "Clean up fallback rebuild workspace and temporary manual"
        )
        self.assertEqual(rebuild_step["if"], "steps.restore.outputs.should-rebuild == 'true' && steps.src-guard.outputs.safe == 'true'")
        self.assertEqual(rebuild_step["working-directory"], ".lpl-release-manual-src")

        with tempfile.TemporaryDirectory() as tmp:
            root_tmp = Path(tmp)
            good = root_tmp / "good"
            good.mkdir()
            (good / "index.html").write_text("<h1>v1.8.0</h1>", encoding="utf-8")
            (good / "build.json").write_text(
                json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_A}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                rc = publish_pr_previews.main([
                    "verify-release-dir",
                    "--tag", "v1.8.0",
                    "--commit", SHA_A,
                    "--target", str(good),
                ])
            self.assertEqual(rc, 0)

            outside = root_tmp / "outside.json"
            outside.write_text(
                json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_A}),
                encoding="utf-8",
            )
            for label, setup in (
                ("bad_version", lambda d: (d / "build.json").write_text(json.dumps({"edition": "release", "version": "9.9.9", "source_commit": SHA_A}), encoding="utf-8")),
                ("bad_commit", lambda d: (d / "build.json").write_text(json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_B}), encoding="utf-8")),
                ("bad_edition", lambda d: (d / "build.json").write_text(json.dumps({"edition": "preview", "version": "1.8.0", "source_commit": SHA_A}), encoding="utf-8")),
                ("non_dict", lambda d: (d / "build.json").write_text("[]", encoding="utf-8")),
                ("malformed_json", lambda d: (d / "build.json").write_text("{bad", encoding="utf-8")),
                ("non_utf8", lambda d: (d / "build.json").write_bytes(b"\xff\xfe")),
                ("missing_build_json", lambda d: None),
                ("dir_build_json", lambda d: (d / "build.json").mkdir()),
                ("symlink_build_json", lambda d: (d / "build.json").symlink_to(outside)),
                ("fifo_build_json", lambda d: os.mkfifo(d / "build.json")),
                ("descendant_symlink", lambda d: ((d / "extra").symlink_to(outside), (d / "build.json").write_text(json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_A}), encoding="utf-8"))),
                ("symlink_index", lambda d: ((d / "index.html").unlink(), (d / "index.html").symlink_to(outside), (d / "build.json").write_text(json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_A}), encoding="utf-8"))),
                ("dangling_pr_symlink", lambda d: ((d / "pr").symlink_to(root_tmp / "nonexistent"), (d / "build.json").write_text(json.dumps({"edition": "release", "version": "1.8.0", "source_commit": SHA_A}), encoding="utf-8"))),
            ):
                with self.subTest(verify_case=label):
                    case_dir = root_tmp / f"case-{label}"
                    case_dir.mkdir()
                    (case_dir / "index.html").write_text("<h1>manual</h1>", encoding="utf-8")
                    setup(case_dir)
                    with self.assertRaises(ValueError):
                        publish_pr_previews.verify_release_manual_dir(case_dir, "v1.8.0", SHA_A)

            sym_dir = root_tmp / "sym-dir"
            sym_dir.symlink_to(good)
            with self.assertRaises(ValueError):
                publish_pr_previews.verify_release_manual_dir(sym_dir, "v1.8.0", SHA_A)
            with self.assertRaises(ValueError):
                publish_pr_previews.verify_release_manual_dir(good, "1.8.0", SHA_A)
            with self.assertRaises(ValueError):
                publish_pr_previews.verify_release_manual_dir(good, "v1.8.0", "not-a-sha")

            # src-guard rejects existing dir and symlink, and cleanup leaves them untouched.
            ws_dir = root_tmp / "ws with spaces"
            ws_dir.mkdir()
            preexisting = ws_dir / ".lpl-release-manual-src"
            preexisting.mkdir()
            (preexisting / "keep.txt").write_text("keep", encoding="utf-8")
            guard_out = root_tmp / "guard.txt"
            guard_out.write_text("", encoding="utf-8")
            guard_proc = subprocess.run(
                ["bash", "-c", guard_step["run"]],
                env={**os.environ, "GITHUB_WORKSPACE": str(ws_dir), "GITHUB_OUTPUT": str(guard_out)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(guard_proc.returncode, 0)
            self.assertIn("already exists", guard_proc.stderr)
            self.assertEqual(guard_out.read_text(encoding="utf-8"), "")
            rebuilt_tmp = Path(tempfile.mkdtemp(prefix="lpl-rebuilt-release-", dir=root_tmp))
            cleanup_proc = subprocess.run(
                ["bash", "-c", cleanup_step["run"]],
                env={
                    **os.environ,
                    "GITHUB_WORKSPACE": str(ws_dir),
                    "RUNNER_TEMP": str(root_tmp),
                    "SRC_GUARD_SAFE": "",
                    "REBUILT_DIR": str(rebuilt_tmp),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cleanup_proc.returncode, 0, msg=cleanup_proc.stderr)
            self.assertTrue((preexisting / "keep.txt").is_file())
            self.assertFalse(rebuilt_tmp.exists())
            shutil.rmtree(preexisting)
            preexisting.symlink_to(root_tmp / "dangling-target")
            sym_guard_proc = subprocess.run(
                ["bash", "-c", guard_step["run"]],
                env={**os.environ, "GITHUB_WORKSPACE": str(ws_dir), "GITHUB_OUTPUT": str(guard_out)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(sym_guard_proc.returncode, 0)
            self.assertIn("already exists", sym_guard_proc.stderr)
            preexisting.unlink()

            # Fallback rebuild rejects moved/mismatched tag.
            repo_dir = ws_dir / ".lpl-release-manual-src"
            repo_dir.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
            (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)
            subprocess.run(["git", "tag", "v1.8.0"], cwd=repo_dir, check=True)
            actual_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()
            self.assertNotEqual(actual_sha, SHA_A)
            proc = subprocess.run(
                ["bash", "-c", rebuild_step["run"]],
                cwd=repo_dir,
                env={
                    **os.environ,
                    "ACTION_PATH": str(root / ".github/actions/publish-pr-previews"),
                    "RELEASE_TAG": "v1.8.0",
                    "RELEASE_COMMIT": SHA_A,
                    "INPUT_STATIC_DIRS": "docs/reports docs/static",
                    "REBUILT_DIR": str(root_tmp / "out-mismatch"),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("does not resolve to expected release commit", proc.stderr)

            # Fallback rebuild happy path for both lightweight and annotated tags inside a path with spaces.
            fake_bin = root_tmp / "fake-bin"
            fake_bin.mkdir()
            task_log = root_tmp / "task-calls.jsonl"
            (fake_bin / "task").write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "cmd = sys.argv[1]\n"
                "with open(os.environ['TASK_LOG'], 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps({'cmd': cmd, 'MANUAL_VERSION': os.environ.get('MANUAL_VERSION'), 'SOURCE_COMMIT': os.environ.get('SOURCE_COMMIT'), 'MANUAL_STATIC_DIRS': os.environ.get('MANUAL_STATIC_DIRS')}) + '\\n')\n"
                "if cmd == 'manual:build':\n"
                "    html_dir = Path('artifacts/manual/html')\n"
                "    html_dir.mkdir(parents=True, exist_ok=True)\n"
                "    (html_dir / 'index.html').write_text('<h1>rebuilt</h1>', encoding='utf-8')\n"
                "    (html_dir / 'build.json').write_text(json.dumps({'edition': 'release', 'version': os.environ['MANUAL_VERSION'], 'source_commit': os.environ['SOURCE_COMMIT']}), encoding='utf-8')\n",
                encoding="utf-8",
            )
            os.chmod(fake_bin / "task", 0o755)
            for tag_kind, tag_name in (("lightweight", "v1.8.1"), ("annotated", "v1.8.2")):
                with self.subTest(tag_kind=tag_kind):
                    if tag_kind == "lightweight":
                        subprocess.run(["git", "tag", tag_name], cwd=repo_dir, check=True)
                    else:
                        subprocess.run(["git", "tag", "-a", tag_name, "-m", "release"], cwd=repo_dir, check=True)
                    task_log.write_text("", encoding="utf-8")
                    rebuilt_out = Path(tempfile.mkdtemp(prefix="lpl-rebuilt-release-", dir=root_tmp))
                    ok_proc = subprocess.run(
                        ["bash", "-c", rebuild_step["run"]],
                        cwd=repo_dir,
                        env={
                            **os.environ,
                            "PATH": f"{fake_bin}:{os.environ['PATH']}",
                            "TASK_LOG": str(task_log),
                            "ACTION_PATH": str(root / ".github/actions/publish-pr-previews"),
                            "RELEASE_TAG": tag_name,
                            "RELEASE_COMMIT": actual_sha,
                            "INPUT_STATIC_DIRS": "docs/reports docs/static",
                            "REBUILT_DIR": str(rebuilt_out),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(ok_proc.returncode, 0, msg=ok_proc.stderr)
                    calls = [json.loads(line) for line in task_log.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual([c["cmd"] for c in calls], ["manual:setup", "manual:build", "manual:verify"])
                    for call in calls:
                        self.assertEqual(call["MANUAL_VERSION"], tag_name[1:])
                        self.assertEqual(call["SOURCE_COMMIT"], actual_sha)
                    self.assertEqual(json.loads(calls[1]["MANUAL_STATIC_DIRS"]), ["docs/reports", "docs/static"])
                    self.assertEqual(json.loads(calls[2]["MANUAL_STATIC_DIRS"]), ["docs/reports", "docs/static"])
                    self.assertTrue((rebuilt_out / "index.html").is_file())
                    self.assertEqual(json.loads((rebuilt_out / "build.json").read_text(encoding="utf-8"))["source_commit"], actual_sha)
                    shutil.rmtree(rebuilt_out)
                    shutil.rmtree(repo_dir / "artifacts")



class OverlayMissingMessageTests(unittest.TestCase):
    def test_pr_missing_overlay_writes_escaped_placeholder_and_preserves_present_and_colliding(self) -> None:
        api = FakeGitHub()
        api.add_pr(10, SHA_A)
        api.add_preview(100, SHA_A, {"index.html": b"pr10"})
        api.add_pr(11, SHA_B)
        api.add_preview(110, SHA_B, {"index.html": b"pr11"})
        api.add_preview(
            111,
            SHA_B,
            {"index.html": b"real overlay"},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            raw_zip=True,
        )
        api.add_pr(12, "c" * 40)
        api.add_preview(120, "c" * 40, {"index.html": b"pr12", "Scenarios/existing.html": b"keep"})

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="nested/scenarios",
                overlay_missing_message='Reports <script>"x"</script> & not ready yet.',
            )
            placeholder = (out / "pr" / "10" / "nested" / "scenarios" / "index.html").read_text(encoding="utf-8")
            self.assertIn("nested/scenarios/ unavailable", placeholder)
            self.assertIn("Reports &lt;script&gt;&quot;x&quot;&lt;/script&gt; &amp; not ready yet.", placeholder)
            self.assertNotIn("<script>", placeholder)
            self.assertIn(f"PR #10 ({SHA_A[:7]})", placeholder)
            self.assertIn('href="../../"', placeholder)

            self.assertEqual(
                (out / "pr" / "11" / "nested" / "scenarios" / "index.html").read_bytes(),
                b"real overlay",
            )
            self.assertEqual((out / "pr" / "12" / "index.html").read_bytes(), b"pr12")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site-collide"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_missing_message="Unavailable here.",
            )
            self.assertEqual((out / "pr" / "12" / "Scenarios" / "existing.html").read_bytes(), b"keep")
            self.assertFalse((out / "pr" / "12" / "scenarios").exists())
            single_placeholder = (out / "pr" / "10" / "scenarios" / "index.html").read_text(encoding="utf-8")
            self.assertIn('href="../"', single_placeholder)

    def test_default_branch_missing_overlay_writes_placeholder_unless_present_or_colliding(self) -> None:
        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="No default-branch run yet.",
            )
            placeholder = (out / "scenarios" / "index.html").read_text(encoding="utf-8")
            self.assertIn("No default-branch run yet.", placeholder)
            self.assertIn("main", placeholder)
            self.assertIn('href="../"', placeholder)

        api_with_overlay = FakeGitHub()
        api_with_overlay.add_preview(
            200,
            SHA_A,
            {"index.html": b"main overlay"},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            head_branch="main",
            raw_zip=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site-present"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api_with_overlay.get_json,
                api_with_overlay.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="No default-branch run yet.",
            )
            self.assertEqual((out / "scenarios" / "index.html").read_bytes(), b"main overlay")

        with tempfile.TemporaryDirectory() as tmp:
            main_dir = _main_dir(tmp)
            (main_dir / "Scenarios").mkdir()
            (main_dir / "Scenarios" / "index.html").write_bytes(b"released")
            out = Path(tmp) / "site-collision"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                main_dir,
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="Should not overwrite.",
            )
            self.assertEqual((out / "Scenarios" / "index.html").read_bytes(), b"released")

    def test_validation_and_symlink_safety(self) -> None:
        self.assertEqual(publish_pr_previews.validate_overlay_missing_message("   "), "")
        self.assertEqual(publish_pr_previews.validate_overlay_missing_message(" ok "), "ok")
        with self.assertRaises(ValueError):
            publish_pr_previews.validate_overlay_missing_message("bad\nline")
        with self.assertRaises(ValueError):
            publish_pr_previews.validate_overlay_missing_message("x" * 501)

        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                publish_pr_previews.assemble_site(
                    REPO,
                    "manual.yml",
                    _main_dir(tmp),
                    Path(tmp) / "out",
                    api.get_json,
                    api.get_bytes,
                    overlay_missing_message="Needs overlay workflow",
                )

            outside = Path(tmp) / "outside"
            outside.mkdir()
            target_root = Path(tmp) / "target"
            target_root.mkdir()
            (target_root / "scenarios").symlink_to(outside)
            with self.assertRaises(ValueError):
                publish_pr_previews.write_missing_overlay_page(
                    target_root,
                    publish_pr_previews.validate_overlay_subdir("scenarios"),
                    repo=REPO,
                    message="Unavailable",
                    context_label="main",
                )
            self.assertFalse((outside / "index.html").exists())

    def test_cli_and_action_forward_overlay_missing_message(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        restore_script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "restore")
        assemble_script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "assemble")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stub_dir = tmp_dir / "action"
            stub_dir.mkdir()
            (stub_dir / "publish_pr_previews.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['STUB_ARGS_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
                "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output-dir='))\n"
                "Path(out).mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            args_file = tmp_dir / "args.json"
            out_file = tmp_dir / "out.txt"
            out_file.write_text("", encoding="utf-8")
            proc = subprocess.run(
                ["bash", "-c", assemble_script],
                env={
                    **os.environ,
                    "GITHUB_OUTPUT": str(out_file),
                    "GITHUB_TOKEN": "tok",
                    "ACTION_PATH": str(stub_dir),
                    "SHOULD_ASSEMBLE": "true",
                    "MAIN_DIR": str(tmp_dir / "main"),
                    "OUTPUT_DIR": str(tmp_dir / "site"),
                    "PREVIEW_WORKFLOW": "verify.yml",
                    "OVERLAY_WORKFLOW": "scenarios.yml",
                    "OVERLAY_ARTIFACT": "pr-preview-reports",
                    "OVERLAY_SUBDIR": "scenarios",
                    "OVERLAY_DEFAULT_BRANCH": "true",
                    "OVERLAY_MISSING_MESSAGE": "  --leading-dash message  ",
                    "TARGET_REPO": REPO,
                    "DEFAULT_BRANCH": "main",
                    "STUB_ARGS_FILE": str(args_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            parsed = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertIn("--overlay-missing-message=--leading-dash message", parsed)

            bad_out = tmp_dir / "bad.txt"
            bad_out.write_text("", encoding="utf-8")
            bad_proc = subprocess.run(
                ["bash", "-c", restore_script],
                env={
                    **os.environ,
                    "GITHUB_OUTPUT": str(bad_out),
                    "GITHUB_TOKEN": "tok",
                    "ACTION_PATH": str(stub_dir),
                    "MAIN_DIR": str(tmp_dir / "main2"),
                    "OVERLAY_WORKFLOW": "",
                    "OVERLAY_DEFAULT_BRANCH": "false",
                    "OVERLAY_MISSING_MESSAGE": "Unavailable",
                    "TARGET_REPO": REPO,
                    "DEFAULT_BRANCH": "main",
                    "RELEASE_WORKFLOW": "",
                    "RELEASE_TAG": "",
                    "RELEASE_COMMIT": "",
                    "ALLOW_MISSING_RELEASE_BUNDLE": "false",
                    "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                    "REBUILD_MISSING_RELEASE_BUNDLE": "false",
                    "STUB_ARGS_FILE": str(args_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            self.assertIn("overlay-missing-message requires overlay-workflow", bad_proc.stderr)

            api = FakeGitHub()
            api.add_pr(42, SHA_A)
            api.add_preview(420, SHA_A, {"index.html": b"manual"})
            main_dir = _main_dir(tmp)
            cli_out = tmp_dir / "cli-site"
            with unittest.mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}), unittest.mock.patch.object(
                publish_pr_previews, "make_client", return_value=(api.get_json, api.get_bytes)
            ):
                rc = publish_pr_previews.main([
                    "assemble",
                    "--repo", REPO,
                    "--workflow", "manual.yml",
                    "--main-dir", str(main_dir),
                    "--output-dir", str(cli_out),
                    "--overlay-workflow", "scenarios.yml",
                    "--overlay-subdir", "scenarios",
                    "--overlay-missing-message", "CLI unavailable message",
                ])
            self.assertEqual(rc, 0)
            self.assertIn(
                "CLI unavailable message",
                (cli_out / "pr" / "42" / "scenarios" / "index.html").read_text(encoding="utf-8"),
            )

    def test_write_failure_cleans_up_created_parents_without_partial_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "target"
            target_root.mkdir()
            with unittest.mock.patch.object(
                publish_pr_previews.os, "rename", side_effect=OSError("disk full")
            ):
                with self.assertRaises(OSError):
                    publish_pr_previews.write_missing_overlay_page(
                        target_root,
                        publish_pr_previews.validate_overlay_subdir("nested/scenarios"),
                        repo=REPO,
                        message="Unavailable",
                        context_label="main",
                    )
            self.assertFalse((target_root / "nested").exists())

    def test_corrupt_overlay_and_download_error_do_not_write_placeholder(self) -> None:
        api = FakeGitHub()
        api.add_pr(21, SHA_A)
        api.add_preview(210, SHA_A, {"index.html": b"pr21"})
        api.add_preview(
            211,
            SHA_A,
            {},
            event="workflow_dispatch",
            workflow="scenarios.yml",
            artifact_name="pr-preview-reports",
            head_branch="main",
            zip_bytes=b"not a valid zip",
        )

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="Should not mask corrupt overlay.",
            )
            self.assertEqual((out / "pr" / "21" / "index.html").read_bytes(), b"pr21")
            self.assertFalse((out / "pr" / "21" / "scenarios").exists())
            self.assertFalse((out / "scenarios").exists())

        failed_hits: list[str] = []

        def fail_overlay_download(url: str) -> bytes:
            if url.endswith("/211.zip"):
                failed_hits.append(url)
                raise urllib.error.URLError("transient network error")
            return api.get_bytes(url)

        with tempfile.TemporaryDirectory() as tmp:
            out_err = Path(tmp) / "site-err"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                _main_dir(tmp),
                out_err,
                api.get_json,
                fail_overlay_download,
                overlay_workflow="scenarios.yml",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="Should not mask download failure.",
            )
            self.assertEqual(len(failed_hits), 2)
            self.assertEqual((out_err / "pr" / "21" / "index.html").read_bytes(), b"pr21")
            self.assertFalse((out_err / "pr" / "21" / "scenarios").exists())
            self.assertFalse((out_err / "scenarios").exists())

    def test_boundary_validation_whitespace_and_nested_default_branch(self) -> None:
        self.assertEqual(len(publish_pr_previews.validate_overlay_missing_message("x" * 500)), 500)
        for bad in ("bad\u0085ctrl", "bad\u2028sep", "bad\u202ebidi", "bad\u2066iso"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                publish_pr_previews.validate_overlay_missing_message(bad)

        api = FakeGitHub()
        api.add_pr(30, SHA_A)  # No preview artifact
        with tempfile.TemporaryDirectory() as tmp:
            main_dir = _main_dir(tmp)
            (main_dir / "docs").mkdir()
            (main_dir / "docs" / "guide.html").write_bytes(b"guide")
            out = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                main_dir,
                out,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="docs/scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="No docs/scenarios run yet.",
            )
            self.assertFalse((out / "pr" / "30").exists())
            self.assertEqual((out / "docs" / "guide.html").read_bytes(), b"guide")
            nested = (out / "docs" / "scenarios" / "index.html").read_text(encoding="utf-8")
            self.assertIn('href="../../"', nested)
            self.assertIn("No docs/scenarios run yet.", nested)

            out_ws = Path(tmp) / "site-ws"
            publish_pr_previews.assemble_site(
                REPO,
                "manual.yml",
                main_dir,
                out_ws,
                api.get_json,
                api.get_bytes,
                overlay_workflow="scenarios.yml",
                overlay_subdir="docs/scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_missing_message="   ",
            )
            self.assertFalse((out_ws / "docs" / "scenarios").exists())

            with self.assertRaises(ValueError):
                publish_pr_previews.assemble_site(
                    REPO,
                    "manual.yml",
                    main_dir,
                    Path(tmp) / "site-reserved",
                    api.get_json,
                    api.get_bytes,
                    overlay_workflow="scenarios.yml",
                    overlay_subdir="pr",
                    overlay_default_branch=True,
                    default_branch="main",
                    overlay_missing_message="Reserved path.",
                )

            with self.assertRaises(ValueError):
                publish_pr_previews.write_missing_overlay_page(
                    Path(tmp),
                    publish_pr_previews.validate_overlay_subdir("scenarios"),
                    repo=REPO,
                    message="   ",
                    context_label="main",
                )

    def test_action_whitespace_and_special_chars_in_overlay_missing_message(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "assemble")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stub_dir = tmp_dir / "action"
            stub_dir.mkdir()
            (stub_dir / "publish_pr_previews.py").write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "Path(os.environ['STUB_ARGS_FILE']).write_text(json.dumps(sys.argv[1:]))\n"
                "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output-dir='))\n"
                "Path(out).mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            args_file = tmp_dir / "args.json"
            out_file = tmp_dir / "out.txt"
            out_file.write_text("", encoding="utf-8")
            # Whitespace-only message with empty overlay-workflow is accepted and omitted.
            proc_ws = subprocess.run(
                ["bash", "-c", script],
                env={
                    **os.environ,
                    "GITHUB_OUTPUT": str(out_file),
                    "GITHUB_TOKEN": "tok",
                    "ACTION_PATH": str(stub_dir),
                    "SHOULD_ASSEMBLE": "true",
                    "MAIN_DIR": str(tmp_dir / "main-ws"),
                    "OUTPUT_DIR": str(tmp_dir / "site-ws"),
                    "PREVIEW_WORKFLOW": "verify.yml",
                    "OVERLAY_WORKFLOW": "",
                    "OVERLAY_MISSING_MESSAGE": "   \t  ",
                    "TARGET_REPO": REPO,
                    "DEFAULT_BRANCH": "main",
                    "STUB_ARGS_FILE": str(args_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_ws.returncode, 0, msg=proc_ws.stderr)
            parsed_ws = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertFalse(any(a.startswith("--overlay-missing-message") for a in parsed_ws))

            special = "No reports for 'PR' \"yet\" $(id) `uname` * — café"
            out_file.write_text("", encoding="utf-8")
            proc_sp = subprocess.run(
                ["bash", "-c", script],
                env={
                    **os.environ,
                    "GITHUB_OUTPUT": str(out_file),
                    "GITHUB_TOKEN": "tok",
                    "ACTION_PATH": str(stub_dir),
                    "SHOULD_ASSEMBLE": "true",
                    "MAIN_DIR": str(tmp_dir / "main-sp"),
                    "OUTPUT_DIR": str(tmp_dir / "site-sp"),
                    "PREVIEW_WORKFLOW": "verify.yml",
                    "OVERLAY_WORKFLOW": "scenarios.yml",
                    "OVERLAY_ARTIFACT": "pr-preview-reports",
                    "OVERLAY_SUBDIR": "scenarios",
                    "OVERLAY_DEFAULT_BRANCH": "true",
                    "OVERLAY_MISSING_MESSAGE": special,
                    "TARGET_REPO": REPO,
                    "DEFAULT_BRANCH": "main",
                    "STUB_ARGS_FILE": str(args_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_sp.returncode, 0, msg=proc_sp.stderr)
            parsed_sp = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertIn(f"--overlay-missing-message={special}", parsed_sp)


def _make_partial_overlay_zip(
    *,
    run_id: str = "900",
    run_attempt: str = "1",
    commit: str = "a" * 40,
    lanes: list[dict[str, str]],
    recorded_runs: list[str] | None = None,
    include_lanes_file: bool = True,
    lanes_file_override: list[dict[str, str]] | None = None,
    include_index_html: bool = True,
    extra_files: dict[str, bytes] | None = None,
) -> bytes:
    dirname = f"{run_id}-{run_attempt}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as zf:
        zf.writestr(
            "runs.json",
            json.dumps(
                [
                    {
                        "dir": dirname,
                        "run_id": run_id,
                        "run_attempt": run_attempt,
                        "commit": commit,
                        "lanes": lanes,
                    }
                ]
            ),
        )
        if include_index_html:
            zf.writestr(f"{dirname}/index.html", "<!doctype html><title>Scenarios</title>")
        if include_lanes_file:
            zf.writestr(
                f"{dirname}/lanes.json",
                json.dumps(lanes if lanes_file_override is None else lanes_file_override),
            )
        run_ids = (
            recorded_runs
            if recorded_runs is not None
            else [lane["run_id"] for lane in lanes if lane["status"] == "recorded"]
        )
        zf.writestr(
            f"{dirname}/index.json",
            json.dumps(
                {"runs": [{"id": rid, "manifest": f"runs/{rid}/run.json"} for rid in run_ids]}
            ),
        )
        for rid in run_ids:
            zf.writestr(
                f"{dirname}/runs/{rid}/run.json",
                json.dumps({"id": rid, "verdict": "PASS"}),
            )
            zf.writestr(
                f"{dirname}/runs/{rid}/video/demo.webm",
                b"webm-placeholder",
            )
        for rel, data in (extra_files or {}).items():
            zf.writestr(rel, data)
    return buf.getvalue()


def _make_lane(
    idx: int,
    *,
    status: str = "recorded",
    verdict: str = "PASS",
    run_id: str | None = None,
) -> dict[str, str]:
    resolved_run_id = (
        run_id if run_id is not None else (f"run-{idx:02d}" if status == "recorded" else "")
    )
    return {
        "robot": "g1",
        "scenario": f"scenario-{idx:02d}",
        "world": "hallway",
        "status": status,
        "simulator": "gazebo" if status == "recorded" else "",
        "recorded_robot": "g1" if status == "recorded" else "",
        "run_id": resolved_run_id,
        "verdict": "" if status == "missing" else verdict,
        "reason": "" if status == "recorded" else "Lane did not upload a record.",
        "job_url": "https://github.com/Living-Proof-Labs/livingproof-sim-gazebo/actions/runs/900",
    }


class PartialOverlayTests(unittest.TestCase):
    REPO = "Living-Proof-Labs/livingproof-sim-gazebo"
    SHA = "a" * 40

    def _run(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "id": 900,
            "run_attempt": 1,
            "head_sha": self.SHA,
            "head_branch": "main",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "path": ".github/workflows/scenarios.yml",
            "repository": {"full_name": self.REPO},
            "head_repository": {"full_name": self.REPO},
        }
        base.update(overrides)
        return base

    def test_59_recorded_plus_1_missing_partial_overlay_is_accepted(self) -> None:
        lanes = [_make_lane(i) for i in range(59)] + [_make_lane(59, status="missing")]
        archive = _make_partial_overlay_zip(commit=self.SHA, lanes=lanes)
        run = self._run()
        self.assertTrue(
            publish_pr_previews.is_trusted_default_branch_overlay_run(
                run, self.REPO, "main", allow_partial=True, workflow="scenarios.yml"
            )
        )
        publish_pr_previews.validate_partial_overlay_zip(archive, run=run)

        def get_json(url: str) -> dict[str, object]:
            if "/workflows/scenarios.yml/runs?" in url:
                self.assertIn("status=completed", url)
                return {"workflow_runs": [run]}
            if "/runs/900/artifacts?" in url:
                return {
                    "artifacts": [
                        {
                            "id": 50,
                            "name": "pr-preview-reports",
                            "expired": False,
                            "archive_download_url": "https://api.github.com/repos/x/y/artifacts/50/zip",
                        }
                    ]
                }
            if "/pulls?state=open" in url:
                return []  # type: ignore[return-value]
            raise AssertionError(url)

        with tempfile.TemporaryDirectory() as tmp:
            main_dir = Path(tmp) / "main"
            main_dir.mkdir()
            (main_dir / "index.html").write_text("<h1>Manual</h1>", encoding="utf-8")
            out_dir = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                self.REPO,
                "verify.yml",
                main_dir,
                out_dir,
                get_json,
                lambda _url: archive,
                overlay_workflow="scenarios.yml",
                overlay_artifact="pr-preview-reports",
                overlay_subdir="scenarios",
                overlay_default_branch=True,
                default_branch="main",
                overlay_allow_partial=True,
            )
            disk_lanes = json.loads((out_dir / "scenarios" / "900-1" / "lanes.json").read_text())
            self.assertEqual(len(disk_lanes), 60)
            self.assertEqual(sum(lane["status"] == "recorded" for lane in disk_lanes), 59)
            missing = [lane for lane in disk_lanes if lane["status"] == "missing"]
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["verdict"], "")
            self.assertTrue((out_dir / "scenarios" / "900-1" / "runs" / "run-00" / "run.json").is_file())
            self.assertTrue((out_dir / "scenarios" / "900-1" / "runs" / "run-00" / "video" / "demo.webm").is_file())

    def test_zero_recorded_partial_overlay_is_accepted(self) -> None:
        lanes = [_make_lane(0, status="missing"), _make_lane(1, status="error", verdict="ERROR")]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w") as zf:
            zf.writestr(
                "runs.json",
                json.dumps(
                    [
                        {
                            "dir": "900-1",
                            "run_id": "900",
                            "run_attempt": "1",
                            "commit": self.SHA,
                            "lanes": lanes,
                        }
                    ]
                ),
            )
            zf.writestr("900-1/index.html", "<!doctype html><p>NOT RECORDED</p>")
            zf.writestr("900-1/lanes.json", json.dumps(lanes))
        publish_pr_previews.validate_partial_overlay_zip(buf.getvalue(), run=self._run())

    def _rewrite_archive(self, archive: bytes, replacements: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(archive)) as src, zipfile.ZipFile(buf, "w") as dst:
            for info in src.infolist():
                if info.filename not in replacements:
                    dst.writestr(info, src.read(info))
            for name, contents in replacements.items():
                dst.writestr(name, contents)
        return buf.getvalue()

    def test_partial_overlay_rejects_unaccounted_data(self) -> None:
        lanes = [_make_lane(0), _make_lane(1, status="missing")]
        archive = _make_partial_overlay_zip(commit=self.SHA, lanes=lanes)
        for label, candidate in (
            ("missing verdict", self._rewrite_archive(archive, {
                "900-1/runs/run-00/run.json": b'{"id":"run-00"}',
            })),
            ("extra indexed run", _make_partial_overlay_zip(
                commit=self.SHA, lanes=lanes, recorded_runs=["run-00", "extra"],
            )),
            ("unindexed run directory", self._rewrite_archive(archive, {
                "900-1/runs/extra/run.json": b'{"id":"extra","verdict":"PASS"}',
            })),
            ("invalid matching verdict", self._rewrite_archive(
                _make_partial_overlay_zip(commit=self.SHA, lanes=[_make_lane(0, verdict="UNKNOWN")]),
                {"900-1/runs/run-00/run.json": b'{"id":"run-00","verdict":"UNKNOWN"}'},
            )),
            ("unlisted dispatch directory", self._rewrite_archive(archive, {
                "899-1/index.html": b"<p>unverified</p>",
            })),
        ):
            with self.subTest(label=label), self.assertRaises(ValueError):
                publish_pr_previews.validate_partial_overlay_zip(candidate, run=self._run())

    def test_historical_dispatch_needs_trusted_exact_attempt_and_valid_accounting(self) -> None:
        lanes = [_make_lane(0)]
        archive = _make_partial_overlay_zip(commit=self.SHA, lanes=lanes)
        prior = _make_partial_overlay_zip(run_id="899", commit=self.SHA, lanes=[
            _make_lane(1, status="error", run_id="run-01", verdict="PASS")
        ], recorded_runs=["run-01"])
        with zipfile.ZipFile(io.BytesIO(prior)) as zf:
            replacements = {name: zf.read(name) for name in zf.namelist() if name != "runs.json"}
            prior_meta = json.loads(zf.read("runs.json"))
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            replacements["runs.json"] = json.dumps(json.loads(zf.read("runs.json")) + prior_meta).encode()
        history = self._rewrite_archive(archive, replacements)
        expected = f"https://api.github.com/repos/{self.REPO}/actions/runs/899/attempts/1"
        def fetch(url: str) -> dict[str, object]:
            self.assertEqual(url, expected)
            return self._run(id=899, conclusion="success")

        with self.assertRaises(ValueError):
            publish_pr_previews.validate_partial_overlay_zip(history, run=self._run())
        publish_pr_previews.validate_partial_overlay_zip(history, run=self._run(), get_json=fetch)
        for invalid in (
            self._run(id=899, run_attempt=2),
            self._run(id=899, conclusion="cancelled"),
            self._run(id=899, head_sha="b" * 40),
            self._run(id=899, path=".github/workflows/other.yml"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                publish_pr_previews.validate_partial_overlay_zip(history, run=self._run(), get_json=lambda _: invalid)
        missing_error_index = self._rewrite_archive(history, {"899-1/index.json": b'{"runs":[]}'})
        with self.assertRaises(ValueError):
            publish_pr_previews.validate_partial_overlay_zip(missing_error_index, run=self._run(), get_json=fetch)

        # Exercise the same candidate discovery and publication entrypoint as the action.
        def get_json(url: str) -> dict[str, object]:
            if url == expected:
                return fetch(url)
            if "/workflows/scenarios.yml/runs?" in url:
                return {"workflow_runs": [self._run()]}
            if "/runs/900/artifacts?" in url:
                return {"artifacts": [{"id": 50, "name": "pr-preview-reports", "expired": False,
                    "archive_download_url": "https://api.github.com/repos/x/y/artifacts/50/zip"}]}
            if "/pulls?state=open" in url:
                return []  # type: ignore[return-value]
            raise AssertionError(url)

        with tempfile.TemporaryDirectory() as tmp:
            main_dir = Path(tmp) / "main"
            main_dir.mkdir()
            (main_dir / "index.html").write_text("<h1>Manual</h1>", encoding="utf-8")
            out_dir = Path(tmp) / "site"
            publish_pr_previews.assemble_site(
                self.REPO, "verify.yml", main_dir, out_dir, get_json, lambda _: history,
                overlay_workflow="scenarios.yml", overlay_artifact="pr-preview-reports",
                overlay_subdir="scenarios", overlay_default_branch=True, default_branch="main",
                overlay_allow_partial=True,
            )
            self.assertTrue((out_dir / "scenarios" / "899-1" / "runs" / "run-01" / "run.json").is_file())
            self.assertTrue((out_dir / "scenarios" / "900-1" / "runs" / "run-00" / "run.json").is_file())

    def test_partial_mode_rejects_non_completed_cancelled_timed_out_and_wrong_path(self) -> None:
        self.assertFalse(
            publish_pr_previews.is_trusted_default_branch_overlay_run(
                self._run(), self.REPO, "main", allow_partial=False, workflow="scenarios.yml"
            )
        )
        for bad in (
            {"status": "in_progress"},
            {"conclusion": "cancelled"},
            {"conclusion": "timed_out"},
            {"conclusion": "skipped"},
            {"path": ".github/workflows/other.yml"},
            {"repository": {"full_name": "evil/repo"}},
            {"repository": None},
            {"repository": self.REPO},
            {"head_repository": {"full_name": "evil/repo"}},
            {"head_branch": "other"},
            {"event": "push"},
        ):
            self.assertFalse(
                publish_pr_previews.is_trusted_default_branch_overlay_run(
                    self._run(**bad),
                    self.REPO,
                    "main",
                    allow_partial=True,
                    workflow="scenarios.yml",
                ),
                msg=f"should reject {bad}",
            )
        # Empty workflow fails closed in partial mode.
        self.assertFalse(
            publish_pr_previews.is_trusted_default_branch_overlay_run(
                self._run(), self.REPO, "main", allow_partial=True, workflow=""
            )
        )
        self.assertFalse(
            publish_pr_previews.is_trusted_overlay_run(
                self._run(), self.REPO, self.SHA, allow_partial=True, workflow=""
            )
        )

    def test_validate_partial_overlay_rejects_unrelated_or_tampered_artifacts(self) -> None:
        run = self._run()
        good_lanes = [_make_lane(0), _make_lane(1, status="missing")]

        dup_buf = io.BytesIO()
        with zipfile.ZipFile(dup_buf, mode="w") as zf:
            zf.writestr("900-1/lanes.json", "[]")
            zf.writestr("900-1/lanes.json", json.dumps(good_lanes))
            zf.writestr(
                "runs.json",
                json.dumps([{"dir": "900-1", "run_id": "900", "run_attempt": "1", "commit": self.SHA, "lanes": good_lanes}]),
            )
            zf.writestr("900-1/index.html", "<h1>x</h1>")
            zf.writestr("900-1/index.json", json.dumps({"runs": [{"id": "run-00", "manifest": "runs/run-00/run.json"}]}))
            zf.writestr("900-1/runs/run-00/run.json", json.dumps({"id": "run-00", "verdict": "PASS"}))

        bad_manifest_buf = io.BytesIO()
        with zipfile.ZipFile(bad_manifest_buf, mode="w") as zf:
            zf.writestr("runs.json", json.dumps([{"dir": "900-1", "run_id": "900", "run_attempt": "1", "commit": self.SHA, "lanes": good_lanes}]))
            zf.writestr("900-1/index.html", "<h1>x</h1>")
            zf.writestr("900-1/lanes.json", json.dumps(good_lanes))
            zf.writestr("900-1/index.json", json.dumps({"runs": [{"id": "run-00", "manifest": "runs/other/run.json"}]}))
            zf.writestr("900-1/runs/run-00/run.json", json.dumps({"id": "run-00", "verdict": "PASS"}))

        cases = [
            ("wrong attempt", _make_partial_overlay_zip(run_attempt="2", commit=self.SHA, lanes=good_lanes)),
            ("wrong sha", _make_partial_overlay_zip(commit="b" * 40, lanes=good_lanes)),
            ("missing lanes.json", _make_partial_overlay_zip(commit=self.SHA, lanes=good_lanes, include_lanes_file=False)),
            (
                "mismatched lanes.json",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=good_lanes,
                    lanes_file_override=[_make_lane(0)],
                ),
            ),
            (
                "missing lane has manufactured verdict",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=[_make_lane(0), {**_make_lane(1, status="missing"), "verdict": "FAIL"}],
                ),
            ),
            (
                "recorded lane missing manifest",
                _make_partial_overlay_zip(commit=self.SHA, lanes=good_lanes, recorded_runs=[]),
            ),
            (
                "recorded lane verdict mismatch",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=[_make_lane(0, verdict="FAIL"), _make_lane(1, status="missing")],
                ),
            ),
            (
                "duplicate run_id across lanes",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=[_make_lane(0, run_id="same"), _make_lane(1, run_id="same")],
                    recorded_runs=["same"],
                ),
            ),
            (
                "unsafe run_id",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=[_make_lane(0, run_id="run:0")],
                    recorded_runs=["run:0"],
                ),
            ),
            ("duplicate zip member", dup_buf.getvalue()),
            ("mismatched index manifest", bad_manifest_buf.getvalue()),
            (
                "error lane without run has PASS verdict",
                _make_partial_overlay_zip(
                    commit=self.SHA,
                    lanes=[_make_lane(0, status="error", verdict="PASS")],
                ),
            ),
            (
                "missing index.html",
                _make_partial_overlay_zip(commit=self.SHA, lanes=good_lanes, include_index_html=False),
            ),
        ]
        for label, archive in cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    publish_pr_previews.validate_partial_overlay_zip(archive, run=run)

        for bad_attempt in (True, False, 0, -1, 1.9, "0", "01", ["1"]):
            with self.subTest(bad_attempt=bad_attempt):
                with self.assertRaises(ValueError):
                    publish_pr_previews.validate_partial_overlay_zip(
                        _make_partial_overlay_zip(commit=self.SHA, lanes=good_lanes),
                        run=self._run(run_attempt=bad_attempt),
                    )

    def test_invalid_newer_failed_artifact_falls_back_to_older_valid_run(self) -> None:
        bad_run = self._run(id=901)
        good_run = self._run(id=900, conclusion="success")
        good_lanes = [_make_lane(0), _make_lane(1, status="missing")]
        bad_zip = _make_partial_overlay_zip(run_id="901", commit="b" * 40, lanes=good_lanes)
        good_zip = _make_partial_overlay_zip(run_id="900", commit=self.SHA, lanes=good_lanes)
        zips = {
            "https://api.github.com/repos/x/y/artifacts/91/zip": bad_zip,
            "https://api.github.com/repos/x/y/artifacts/90/zip": good_zip,
        }

        def get_json(url: str) -> dict[str, object]:
            if "/workflows/scenarios.yml/runs?" in url:
                return {"workflow_runs": [bad_run, good_run]}
            if "/runs/901/artifacts?" in url:
                return {
                    "artifacts": [
                        {
                            "id": 91,
                            "name": "pr-preview-reports",
                            "expired": False,
                            "archive_download_url": "https://api.github.com/repos/x/y/artifacts/91/zip",
                        }
                    ]
                }
            if "/runs/900/artifacts?" in url:
                return {
                    "artifacts": [
                        {
                            "id": 90,
                            "name": "pr-preview-reports",
                            "expired": False,
                            "archive_download_url": "https://api.github.com/repos/x/y/artifacts/90/zip",
                        }
                    ]
                }
            raise AssertionError(url)

        found = publish_pr_previews._find_default_branch_overlay_run_and_url(
            get_json,
            self.REPO,
            "scenarios.yml",
            "pr-preview-reports",
            "main",
            get_bytes=lambda url: zips[url],
            allow_partial=True,
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found[0]["id"], 900)
        self.assertEqual(found[2], good_zip)

    def test_cancelled_partial_overlay_is_published_only_when_enabled(self) -> None:
        lanes = [_make_lane(i) for i in range(59)] + [_make_lane(59, status="missing")]
        good = _make_partial_overlay_zip(commit=self.SHA, lanes=lanes)
        older = _make_partial_overlay_zip(run_id="899", commit=self.SHA, lanes=[_make_lane(0)])

        def publish(
            *,
            enabled: bool,
            artifacts_present: bool = True,
            expired: bool = False,
            archive: bytes = good,
            conclusion: str = "cancelled",
        ) -> tuple[bool, bool]:
            run = self._run(conclusion=conclusion)
            previous = self._run(id=899, conclusion="success")

            def artifact(identifier: int, is_expired: bool = False) -> dict[str, object]:
                return {
                    "id": identifier,
                    "name": "pr-preview-reports",
                    "expired": is_expired,
                    "archive_download_url": f"https://api.github.com/repos/x/y/artifacts/{identifier}/zip",
                }

            def get_json(url: str) -> object:
                if "/workflows/scenarios.yml/runs?" in url:
                    return {"workflow_runs": [run, previous]}
                if "/runs/900/artifacts?" in url:
                    return {"artifacts": [artifact(50, expired)] if artifacts_present else []}
                if "/runs/899/artifacts?" in url:
                    return {"artifacts": [artifact(49)]}
                if "/pulls?state=open" in url:
                    return []
                raise AssertionError(url)

            with tempfile.TemporaryDirectory() as tmp:
                main_dir = Path(tmp) / "main"
                main_dir.mkdir()
                (main_dir / "index.html").write_text("<h1>Manual</h1>", encoding="utf-8")
                out = Path(tmp) / "site"
                publish_pr_previews.assemble_site(
                    self.REPO, "verify.yml", main_dir, out, get_json,
                    lambda url: archive if url.endswith("/50/zip") else older,
                    overlay_workflow="scenarios.yml", overlay_artifact="pr-preview-reports",
                    overlay_subdir="scenarios", overlay_default_branch=True, default_branch="main",
                    overlay_allow_partial=True,
                    **({"overlay_allow_cancelled": True} if enabled else {}),
                )
                current = out / "scenarios" / "900-1" / "lanes.json"
                if current.is_file():
                    disk = json.loads(current.read_text())
                    self.assertEqual(len(disk), 60)
                    self.assertEqual(disk[-1]["status"], "missing")
                    self.assertEqual(disk[-1]["verdict"], "")
                published = (current.is_file(), (out / "scenarios" / "899-1").is_dir())

                pr_overlay = publish_pr_previews.find_overlay_artifact_url(
                    get_json, self.REPO, "scenarios.yml", "pr-preview-reports", self.SHA,
                    get_bytes=lambda url: archive if url.endswith("/50/zip") else older,
                    allow_partial=True,
                    **({"allow_cancelled": True} if enabled else {}),
                )
                self.assertEqual(
                    pr_overlay.endswith("/50/zip") if pr_overlay else False,
                    published[0],
                )
                return published

        self.assertEqual(publish(enabled=True), (True, False))
        self.assertEqual(publish(enabled=False), (False, True))
        self.assertEqual(publish(enabled=True, artifacts_present=False), (False, True))
        self.assertEqual(publish(enabled=True, expired=True), (False, True))
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(publish(enabled=True, archive=b"not a zip"), (False, True))
        self.assertEqual(publish(enabled=True, conclusion="timed_out"), (False, True))
        self.assertEqual(publish(enabled=True, conclusion="failure"), (True, False))
        for bad in (
            {"status": "in_progress"},
            {"path": ".github/workflows/other.yml"},
            {"head_repository": {"full_name": "other/repo"}},
            {"head_branch": "other"},
            {"event": "pull_request"},
        ):
            with self.subTest(bad=bad):
                self.assertFalse(
                    publish_pr_previews.is_trusted_default_branch_overlay_run(
                        self._run(conclusion="cancelled", **bad), self.REPO, "main",
                        allow_partial=True, allow_cancelled=True, workflow="scenarios.yml",
                    )
                )

    def test_action_forwards_overlay_allow_partial_and_rejects_invalid_value(self) -> None:
        action_path = (
            Path(__file__).resolve().parent.parent
            / ".github"
            / "actions"
            / "publish-pr-previews"
            / "action.yml"
        )
        action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
        self.assertEqual(action["inputs"]["overlay-allow-partial"]["default"], "false")
        restore_step = next(step for step in action["runs"]["steps"] if step.get("id") == "restore")
        assemble_step = next(step for step in action["runs"]["steps"] if step.get("id") == "assemble")
        script = assemble_step["run"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stub_dir = tmp_dir / "stub"
            stub_dir.mkdir()
            args_file = tmp_dir / "args.json"
            (stub_dir / "publish_pr_previews.py").write_text(
                "import json, os, sys\n"
                "open(os.environ['STUB_ARGS_FILE'], 'w').write(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            out_file = tmp_dir / "out.txt"
            base_env = {
                **os.environ,
                "GITHUB_OUTPUT": str(out_file),
                "GITHUB_TOKEN": "tok",
                "ACTION_PATH": str(stub_dir),
                "SHOULD_ASSEMBLE": "true",
                "MAIN_DIR": str(tmp_dir / "main"),
                "OUTPUT_DIR": str(tmp_dir / "site"),
                "PREVIEW_WORKFLOW": "verify.yml",
                "OVERLAY_WORKFLOW": "scenarios.yml",
                "OVERLAY_ARTIFACT": "pr-preview-reports",
                "OVERLAY_SUBDIR": "scenarios",
                "OVERLAY_DEFAULT_BRANCH": "true",
                "OVERLAY_MISSING_MESSAGE": "",
                "OVERLAY_ALLOW_PARTIAL": " true ",
                "TARGET_REPO": self.REPO,
                "DEFAULT_BRANCH": "main",
                "STUB_ARGS_FILE": str(args_file),
            }
            proc = subprocess.run(["bash", "-c", script], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("--overlay-allow-partial", json.loads(args_file.read_text(encoding="utf-8")))
            for value in ("true", "false", "maybe"):
                with self.subTest(overlay_allow_cancelled=value):
                    proc_cancelled = subprocess.run(
                        ["bash", "-c", script],
                        env={**base_env, "OVERLAY_ALLOW_CANCELLED": value},
                        capture_output=True, text=True, check=False,
                    )
                    if value == "maybe":
                        self.assertNotEqual(proc_cancelled.returncode, 0)
                        self.assertIn("Invalid overlay-allow-cancelled", proc_cancelled.stderr)
                    else:
                        self.assertEqual(proc_cancelled.returncode, 0, msg=proc_cancelled.stderr)
                        forwarded = json.loads(args_file.read_text(encoding="utf-8"))
                        self.assertEqual("--overlay-allow-cancelled" in forwarded, value == "true")

            bad_env = {**base_env, "OVERLAY_ALLOW_PARTIAL": "maybe"}
            proc_bad = subprocess.run(["bash", "-c", script], env=bad_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn("overlay-allow-partial must be 'true' or 'false'", proc_bad.stderr)

            restore_bad = {
                **base_env,
                "OVERLAY_WORKFLOW": "",
                "OVERLAY_DEFAULT_BRANCH": "false",
                "OVERLAY_ALLOW_PARTIAL": "true",
                "RELEASE_WORKFLOW": "",
                "RELEASE_TAG": "",
                "RELEASE_COMMIT": "",
                "ALLOW_MISSING_RELEASE_BUNDLE": "false",
                "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                "REBUILD_MISSING_RELEASE_BUNDLE": "false",
            }
            proc_restore = subprocess.run(
                ["bash", "-c", restore_step["run"]], env=restore_bad, capture_output=True, text=True, check=False
            )
            self.assertNotEqual(proc_restore.returncode, 0)
            self.assertIn("overlay-allow-partial requires overlay-workflow", proc_restore.stderr)


if __name__ == "__main__":
    unittest.main()
