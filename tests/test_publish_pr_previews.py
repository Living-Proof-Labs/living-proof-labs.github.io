# SPDX-License-Identifier: Apache-2.0
"""Unit tests for publish_pr_previews.py."""

from __future__ import annotations

import importlib.util
import io
import tarfile
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
