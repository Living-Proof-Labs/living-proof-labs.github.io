# SPDX-License-Identifier: Apache-2.0
"""Check the publisher’s independently pinned release interfaces and Renovate policy."""

from __future__ import annotations

from functools import lru_cache
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen

REPO = "Living-Proof-Labs/collaboration-guidelines"
TAG = r"v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
USES = re.compile(
    r"^\s+uses:\s*Living-Proof-Labs/release-action/\.github/workflows/"
    rf"(?P<file>[\w.-]+\.ya?ml)@(?P<ref>\S+)(?: +#[^\n]*)?\s*$",
    re.MULTILINE,
)
# The writer workflow checks out moving main. This publisher calls the writer
# action directly so the sealed commit can be tagged after main advances.
ACTION = re.compile(
    rf"^\s+- uses:\s*{re.escape(REPO)}/\.github/actions/semantic-release@(?P<ref>\S+)\s*$",
    re.MULTILINE,
)
PRESET = re.compile(rf"^github>{REPO}:renovate-batching/leaves#(?P<ref>.+)$")
SHARED_WORKFLOWS = {
    "semantic-release.yml": {
        "inputs": {"dry-run", "draft-release", "expected-version", "expected-commit"},
        "outputs": {"draft-created", "published", "version", "git-tag", "release-url", "commit"},
        "contents": "write",
    },
    "semantic-release-candidate.yml": {
        "inputs": {"replay-tag"},
        "outputs": {"semver-version", "pep440-version", "debian-version",
                    "version", "git-tag", "commit", "run-id", "run-attempt"},
        "contents": "read",
    },
}


def _root() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "renovate.json").is_file():
            return candidate
    raise AssertionError("could not find the repository root (renovate.json)")


ROOT = _root()


def workflow_path() -> Path | None:
    for name in (".github/workflows/verify.yml", ".github/workflows/release.yml", ".github/workflows/docs.yml"):
        path = ROOT / name
        if path.is_file() and USES.search(path.read_text()):
            return path
    return None


def guideline_calls(text: str | None = None) -> dict[str, re.Match[str]]:
    path = workflow_path()
    if text is None:
        if path is None:
            return {}
        text = path.read_text()
    calls: dict[str, re.Match[str]] = {}
    for match in USES.finditer(text):
        headers = re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", text[: match.start()], re.MULTILINE)
        assert headers, "expected a job name above the guidelines workflow call"
        calls[headers[-1]] = match
    return calls


def preset_refs(config: dict | None = None) -> list[str]:
    config = config or json.loads((ROOT / "renovate.json").read_text())
    return [m.group("ref") for m in map(PRESET.match, config.get("extends", [])) if m]


def pinned_versions(text: str | None = None, config: dict | None = None) -> set[str]:
    refs = set(preset_refs(config))
    if text is not None or workflow_path() is not None:
        body = text if text is not None else workflow_path().read_text()
        refs |= {match.group("ref") for match in ACTION.finditer(body)}
    return refs


def _job_block(text: str, job: str) -> str:
    match = re.search(rf"^  {re.escape(job)}:\n", text, re.MULTILINE)
    assert match, f"job {job} not found"
    start = match.start()
    end = len(text)
    for later in re.finditer(r"^  [A-Za-z0-9_-]+:\s*$", text[match.end() :], re.MULTILINE):
        end = match.end() + later.start()
        break
    return text[start:end]


def _mapping(block: str, key: str, indent: int = 4) -> dict[str, str]:
    pad = " " * indent
    inner = " " * (indent + 2)
    found = re.search(rf"^{pad}{re.escape(key)}:\n((?:{inner}.*\n)*)", block, re.MULTILINE)
    if not found:
        return {}
    return dict(re.findall(rf"^{inner}([A-Za-z0-9_-]+):\s*(\S+)", found.group(1), re.MULTILINE))


def _workflow_call_keys(shared: str, section: str) -> set[str]:
    call = re.search(r"^  workflow_call:\n((?:    .*\n)+)", shared, re.MULTILINE)
    assert call, "expected a workflow_call interface"
    body = call.group(1)
    found = re.search(rf"^    {re.escape(section)}:\n((?:      .*\n)+)", body, re.MULTILINE)
    if not found:
        return set()
    return set(re.findall(r"^      ([A-Za-z0-9_-]+):", found.group(1), re.MULTILINE))


@lru_cache(maxsize=4)
def released_checks(ref: str) -> dict[str, str]:
    """Read the tested files from one exact tag snapshot without running it."""
    if not re.fullmatch(TAG, ref):
        raise ValueError("expected a full Guidelines release tag")
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    with tempfile.TemporaryDirectory() as checkout:
        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-C", checkout, *args],
                                           env=env, text=True, timeout=45)

        git("init", "--quiet")
        git("fetch", "--quiet", "--depth=1", f"https://github.com/{REPO}.git", f"refs/tags/{ref}")
        return {path: git("show", f"FETCH_HEAD:{path}")
                for path in ("renovate-batching.json", "renovate-preset.json")}


class GuidelinesPins(unittest.TestCase):
    def test_every_guidelines_pin_is_a_full_release_tag(self) -> None:
        refs = pinned_versions()
        self.assertTrue(refs, "expected a Renovate preset pin and/or a release workflow call")
        for ref in refs:
            self.assertRegex(ref, rf"^{TAG}$", f"{ref} is not a full vX.Y.Z release tag")

    def test_candidate_uses_an_immutable_commit(self) -> None:
        self.assertRegex(guideline_calls()["version"].group("ref"), r"^[0-9a-f]{40}$")

    def test_release_calls_use_only_their_shared_interfaces(self) -> None:
        path = workflow_path()
        self.assertIsNotNone(path, "publisher must call the shared resolver and writer")
        text = path.read_text()
        calls = guideline_calls(text)
        self.assertCountEqual(
            [match.group("file") for match in calls.values()], ["semantic-release-candidate.yml"])
        self.assertNotIn("semantic-release.yml", [match.group("file") for match in calls.values()])
        for name, match in calls.items():
            contract = SHARED_WORKFLOWS[match.group("file")]
            with self.subTest(job=name):
                block = _job_block(text, name)
                self.assertLessEqual(set(_mapping(block, "with")), contract["inputs"])
                self.assertEqual(_mapping(block, "permissions").get("contents"), contract["contents"])
                used = set(re.findall(rf"needs\.{re.escape(name)}\.outputs\.([\w-]+)", text))
                self.assertLessEqual(used, contract["outputs"])

    @unittest.skipUnless(workflow_path() is not None, "this repository has no guidelines workflow call")
    def test_an_unknown_release_output_is_reported(self) -> None:
        text = workflow_path().read_text()
        mutated = (
            text + "\n# needs.release.outputs.tag\n"
            if "needs.release.outputs" in text
            else text.replace(
                "permissions:", "needs.release.outputs.tag: placeholder\n  permissions:", 1
            )
        )
        found = set(re.findall(r"needs\.release\.outputs\.([\w-]+)", mutated))
        self.assertIn("tag", found)
        self.assertIn("tag", found - SHARED_WORKFLOWS["semantic-release.yml"]["outputs"])

    @unittest.skipUnless(os.environ.get("LIVINGPROOF_NETWORK"), "set LIVINGPROOF_NETWORK=1")
    def test_recorded_candidate_interface_matches_pinned_workflow(self) -> None:
        calls = guideline_calls()
        self.assertCountEqual(
            [match.group("file") for match in calls.values()], ["semantic-release-candidate.yml"])
        for match in calls.values():
            file, ref = match.group("file", "ref")
            with self.subTest(workflow=file, tag=ref):
                url = f"https://raw.githubusercontent.com/Living-Proof-Labs/release-action/{ref}/.github/workflows/{file}"
                with urlopen(url, timeout=45) as response:
                    shared = response.read().decode()
                for section in ("inputs", "outputs"):
                    self.assertEqual(_workflow_call_keys(shared, section), SHARED_WORKFLOWS[file][section])

    def test_this_repository_does_not_opt_in_to_docs_brand_updates(self) -> None:
        # Proposed by Vera in the living-proof-labs.github.io#51 review.
        # v9.4.0 adds a docs-brand manager that stays disabled until a consumer
        # opts in. This repo enables regex for content only and does not override
        # the disabled docs-brand package rule.
        config = json.loads((ROOT / "renovate.json").read_text())
        # Content and published-image tracking may use regex without opting into brand updates.
        allowed_patterns = {
            r"/^content\.lock\.json$/",
            r"/^\.github/workflows/docs\.yml$/",
        }
        for manager in config.get("customManagers", []):
            patterns = manager.get("managerFilePatterns") or []
            self.assertEqual(len(patterns), 1, manager)
            self.assertIn(patterns[0], allowed_patterns, manager)
            self.assertNotIn("docs-brand", json.dumps(manager))
        for rule in config.get("packageRules") or []:
            dumped = json.dumps(rule)
            if "docs-brand" in dumped or rule.get("matchDepTypes") == ["docs-brand"]:
                self.assertIs(rule.get("enabled"), False, rule)

    def test_published_browser_development_image_pins_and_renovate(self) -> None:
        config = json.loads((ROOT / "renovate.json").read_text())
        self.assertIn("devcontainer", config.get("enabledManagers", []))
        self.assertNotIn("dockerfile", config.get("enabledManagers", []))
        docs_managers = [
            m for m in config.get("customManagers", [])
            if m.get("managerFilePatterns") == [r"/^\.github/workflows/docs\.yml$/"]
        ]
        self.assertEqual(len(docs_managers), 1)
        self.assertEqual(docs_managers[0].get("datasourceTemplate"), "docker")
        docs_yml = (ROOT / ".github/workflows/docs.yml").read_text()
        devcontainer = json.loads((ROOT / ".devcontainer/devcontainer.json").read_text())
        pattern = re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", docs_managers[0]["matchStrings"][0])
        matches = list(re.finditer(pattern, docs_yml))
        self.assertEqual(len(matches), 5)
        pins = {
            f"{m.group('depName')}:{m.group('currentValue')}@{m.group('currentDigest')}"
            for m in matches
        }
        self.assertEqual(len(pins), 1)
        pinned_image = next(iter(pins))
        self.assertTrue(pinned_image.startswith("ghcr.io/living-proof-labs/browser-development:"))
        self.assertEqual(devcontainer.get("image"), pinned_image)
        version_tag = f"ghcr.io/living-proof-labs/browser-development:{matches[0].group('currentValue')}"
        for doc_rel in ("README.md", "brand/docs/README.md"):
            doc_text = (ROOT / doc_rel).read_text()
            self.assertIn(version_tag, doc_text)
            self.assertNotIn("@sha256:", doc_text)
        self.assertNotIn("CHROMIUM_PATH", docs_yml)
        self.assertNotIn("CHROMIUM_PATH", (ROOT / "templates/manual/check.py").read_text())
        self.assertNotIn("CHROMIUM_PATH", (ROOT / "tests/browser.py").read_text())
        self.assertNotIn("CHROMIUM_PATH", (ROOT / "tests/test_published_manuals.py").read_text())
        self.assertNotIn("docker build", docs_yml)
        self.assertFalse((ROOT / "Dockerfile").exists())
        self.assertFalse((ROOT / ".dockerignore").exists())

    @unittest.skipUnless(os.environ.get("LIVINGPROOF_NETWORK"), "set LIVINGPROOF_NETWORK=1")
    def test_pinned_preset_keeps_docs_brand_disabled_by_default(self) -> None:
        # Proposed by Vera in the living-proof-labs.github.io#51 review.
        (ref,) = preset_refs()
        files = released_checks(ref)
        self.assertIn("./renovate-preset", json.loads(files["renovate-batching.json"])["leaves"]["extends"])
        preset = json.loads(files["renovate-preset.json"])
        brand_rules = [
            rule
            for rule in preset.get("packageRules", [])
            if "docs-brand" in rule.get("matchDepTypes", [])
        ]
        self.assertTrue(brand_rules, f"pinned {ref} preset has no docs-brand packageRule")
        for rule in brand_rules:
            self.assertIs(rule.get("enabled"), False, rule)
            self.assertIs(rule.get("automerge"), False, rule)
        managers = [
            manager
            for manager in preset.get("customManagers", [])
            if manager.get("depTypeTemplate") == "docs-brand"
            or "docs-brand.lock.json" in json.dumps(manager)
        ]
        self.assertTrue(managers, f"pinned {ref} preset has no docs-brand.lock.json manager")




if __name__ == "__main__":
    unittest.main()
