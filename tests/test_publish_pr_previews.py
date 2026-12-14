# SPDX-License-Identifier: Apache-2.0
"""Unit tests for publish_pr_previews.py."""

from __future__ import annotations

import importlib.util
import io
import json
import re
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
