# SPDX-License-Identifier: Apache-2.0
"""Unit tests for publish_pr_previews.py."""

from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import re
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
        if "/actions/workflows/" in path and path.endswith("/runs"):
            # Deliberately ignore head_sha/event/status filters: the client must
            # re-check every run itself, and the query is asserted separately.
            self.run_queries.append(query)
            return {"workflow_runs": window(self.runs), "total_count": len(self.runs)}
        match = re.search(r"/actions/runs/(\d+)/artifacts$", path)
        if match:
            items = self.artifacts.get(int(match.group(1)), [])
            name = query.get("name", [None])[0]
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
        expired: bool = False,
    ) -> None:
        self.runs.append(
            {
                "id": run_id,
                "head_sha": sha,
                "event": event,
                "conclusion": conclusion,
                "run_attempt": 1,
                "head_repository": {"full_name": repo},
            }
        )
        url = f"https://artifact.example/{run_id}.zip"
        self.artifacts.setdefault(run_id, []).append(
            {"name": "pr-preview-site", "expired": expired, "archive_download_url": url}
        )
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


class PublishPrPreviewsContractTests(unittest.TestCase):
    def test_action_and_workflow_handle_missing_bundle_and_settle_artifact_readback(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        workflow = yaml.safe_load((root / ".github/workflows/publish-pr-previews.yml").read_text())

        for key in (
            "allow-missing-release-bundle",
            "release-bundle-wait-seconds",
            "artifact-name",
            "include-hidden-files",
        ):
            self.assertIn(key, action["inputs"])
        self.assertEqual(action["inputs"]["allow-missing-release-bundle"]["default"], "false")
        self.assertEqual(
            action["inputs"]["artifact-name"]["default"],
            "github-pages-${{ github.run_attempt }}",
        )
        self.assertEqual(action["outputs"]["published"]["value"], "${{ steps.assemble.outputs.published }}")
        self.assertEqual(action["outputs"]["artifact-id"]["value"], "${{ steps.upload.outputs.artifact_id }}")

        steps = action["runs"]["steps"]
        upload_idx = next(i for i, s in enumerate(steps) if s.get("id") == "upload")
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
        deploy_step = next(s for s in publish_steps if s.get("id") == "deployment")
        self.assertIn("steps.assemble.outputs.published == 'true'", deploy_step["if"])
        release_idx = next(i for i, s in enumerate(publish_steps) if s.get("id") == "release")
        for s in publish_steps[release_idx + 1 : publish_steps.index(assemble_step)]:
            self.assertIn("inputs.release-workflow == ''", s["if"])

    def test_action_assemble_script_sets_published_output_correctly(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action = yaml.safe_load((root / ".github/actions/publish-pr-previews/action.yml").read_text())
        script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "assemble")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            stub_dir = tmp_dir / "action"
            stub_dir.mkdir()
            (stub_dir / "publish_pr_previews.py").write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "cmd = sys.argv[1]\n"
                "if cmd == 'restore-release':\n"
                "    if os.environ.get('STUB_RESTORE_FAIL'):\n"
                "        raise SystemExit(1)\n"
                "    restored = os.environ['STUB_RESTORED']\n"
                "    Path(os.environ['GITHUB_OUTPUT']).write_text(f'restored={restored}\\n')\n"
                "elif cmd == 'assemble':\n"
                "    if os.environ.get('STUB_ASSEMBLE_SHOULD_FAIL'):\n"
                "        raise SystemExit(2)\n"
                "    Path(sys.argv[sys.argv.index('--output-dir') + 1]).mkdir(parents=True, exist_ok=True)\n",
                encoding="utf-8",
            )
            for stub_restored, expected_published in (("false", "published=false\n"), ("true", "published=true\n")):
                out_file = tmp_dir / f"out-{stub_restored}.txt"
                out_file.write_text("", encoding="utf-8")
                env = {
                    **os.environ,
                    "GITHUB_OUTPUT": str(out_file),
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
                    "ALLOW_MISSING_RELEASE_BUNDLE": "true",
                    "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                    "STUB_RESTORED": stub_restored,
                    **({"STUB_ASSEMBLE_SHOULD_FAIL": "1"} if stub_restored == "false" else {}),
                }
                proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(out_file.read_text(encoding="utf-8"), expected_published)

            fail_out = tmp_dir / "out-fail.txt"
            fail_out.write_text("", encoding="utf-8")
            fail_env = {
                **os.environ,
                "GITHUB_OUTPUT": str(fail_out),
                "GITHUB_TOKEN": "tok",
                "ACTION_PATH": str(stub_dir),
                "MAIN_DIR": str(tmp_dir / "main-fail"),
                "OUTPUT_DIR": str(tmp_dir / "site-fail"),
                "PREVIEW_WORKFLOW": "pr-manual.yml",
                "TARGET_REPO": REPO,
                "DEFAULT_BRANCH": "main",
                "RELEASE_WORKFLOW": "release.yml",
                "RELEASE_TAG": "v1.8.0",
                "RELEASE_COMMIT": SHA_A,
                "ALLOW_MISSING_RELEASE_BUNDLE": "false",
                "RELEASE_BUNDLE_WAIT_SECONDS": "120",
                "STUB_RESTORE_FAIL": "1",
            }
            fail_proc = subprocess.run(["bash", "-c", script], env=fail_env, capture_output=True, text=True, check=False)
            self.assertNotEqual(fail_proc.returncode, 0)
            self.assertEqual(fail_out.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
