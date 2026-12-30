# SPDX-License-Identifier: Apache-2.0
"""Exact registry release workflow attempt and attestation boundary."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

ACTION = Path(__file__).resolve().parents[1] / ".github/actions/build-manual"
sys.path.insert(0, str(ACTION))
import manual_registry as registry
import manual_registry_pilot as pilot

REPO = "Living-Proof-Labs/livingproof-reporter"
TAG = "v5.16.13"
COMMIT = "a" * 40
RUN = 1234
ATTEMPT = 2


def exact_run(**overrides):
    return dict({"head_sha": COMMIT, "head_branch": "main", "event": "push",
                 "head_repository": {"full_name": REPO}, "path": ".github/workflows/release.yml",
                 "id": RUN, "run_attempt": ATTEMPT, "status": "in_progress"}, **overrides)


class PilotTest(unittest.TestCase):
    def test_cutover_is_explicit_numeric_not_transport_fallback(self):
        self.assertTrue(pilot.legacy("v5.16.9", "v5.16.12"))
        self.assertTrue(pilot.legacy("v5.16.12", "v5.16.12"))
        self.assertFalse(pilot.legacy("v5.16.13", "v5.16.12"))
        with self.assertRaises(ValueError):
            pilot.legacy(TAG, "")

    def test_immutable_release_tag_identity(self):
        def get_json(url):
            if "/releases/" in url:
                return {"tag_name": TAG, "draft": False, "prerelease": False, "immutable": True}
            return {"object": {"type": "commit", "sha": COMMIT}}
        pilot.confirm_immutable_release(get_json, REPO, TAG, COMMIT)
        for commit in ["b" * 40, "bad"]:
            with self.assertRaises(ValueError):
                pilot.confirm_immutable_release(get_json, REPO, TAG, commit)
        with self.assertRaises(ValueError):
            pilot.confirm_immutable_release(lambda _: {"tag_name": TAG, "immutable": False},
                                            REPO, TAG, COMMIT)

    def test_active_release_successful_manual_job_not_blocked_by_deploy_lock(self):
        calls = []
        def get_json(url):
            calls.append(url)
            if "workflows/release.yml/runs?" in url:
                return {"workflow_runs": [exact_run(), exact_run(id=9999, event="pull_request")]}
            self.assertIn(f"/runs/{RUN}/attempts/{ATTEMPT}/jobs", url)
            return {"jobs": [
                {"name": "store-manual", "run_id": RUN, "run_attempt": ATTEMPT, "status": "completed", "conclusion": "success"},
                {"name": "deploy-docs", "status": "queued"},
            ]}
        self.assertEqual(pilot.select_attempt(get_json, REPO, TAG, COMMIT, wait=0),
                         (RUN, ATTEMPT))
        self.assertEqual(len(calls), 2)

    def test_store_success_independent_of_deploy_result_and_reject_ambiguity(self):
        def get_json(url, jobs):
            return ({"workflow_runs": [exact_run(status="completed", conclusion="failure")]}
                    if "workflows/" in url else {"jobs": jobs})
        store = {"name": "store-manual", "run_id": RUN, "run_attempt": ATTEMPT,
                 "status": "completed", "conclusion": "success"}
        self.assertEqual(pilot.select_attempt(lambda url: get_json(url, [
            store, {"name": "deploy-docs", "status": "completed", "conclusion": "failure"}
        ]), REPO, TAG, COMMIT, wait=0), (RUN, ATTEMPT))
        for jobs in [[store, store], [{**store, "run_attempt": ATTEMPT - 1}]]:
            with self.assertRaises(ValueError):
                pilot.select_attempt(lambda url: get_json(url, jobs), REPO, TAG, COMMIT, wait=0)

    def test_wait_is_bounded_and_no_old_attempt_fallback(self):
        counter = [0.0]
        def get_json(url):
            if "workflows/" in url:
                return {"workflow_runs": [exact_run(run_attempt=1), exact_run()]}
            self.assertIn(f"/attempts/{ATTEMPT}/jobs", url)
            return {"jobs": [{"name": "store-manual", "run_id": RUN, "run_attempt": ATTEMPT, "status": "in_progress"}]}
        with self.assertRaises(TimeoutError):
            pilot.select_attempt(get_json, REPO, TAG, COMMIT, wait=10,
                                 clock=lambda: counter[0],
                                 sleep=lambda n: counter.__setitem__(0, counter[0] + n))
        self.assertEqual(counter[0], 10)

    def test_api_permission_and_completion_failure_hard_fail(self):
        with self.assertRaises(urllib.error.HTTPError):
            pilot.select_attempt(lambda _: (_ for _ in ()).throw(
                urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", {}, None)
            ), REPO, TAG, COMMIT, wait=0)
        def get_json(url):
            return ({"workflow_runs": [exact_run()]} if "workflows/" in url else
                    {"jobs": [{"name": "store-manual", "run_id": RUN, "run_attempt": ATTEMPT, "status": "completed", "conclusion": "failure"}]})
        with self.assertRaises(ValueError):
            pilot.select_attempt(get_json, REPO, TAG, COMMIT, wait=0)

    def test_signature_required_and_run_identity_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_bytes(registry._encode({"annotations": registry._identity(
                REPO, TAG, COMMIT, RUN, ATTEMPT)}))
            expected_uri = f"https://github.com/{REPO}/actions/runs/{RUN}/attempts/{ATTEMPT}"
            verified = [{"verificationResult": {"signature": {"certificate": {
                "runInvocationURI": expected_uri
            }}}}]
            with mock.patch.object(pilot.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["gh"], 0, stdout=json.dumps(verified).encode()
            )) as cmd:
                receipt = pilot.verify_manifest(manifest, REPO, TAG, COMMIT, RUN, ATTEMPT)
                args = cmd.call_args.args[0]
                self.assertIn(f"{REPO}/.github/workflows/release.yml", args)
                self.assertIn(COMMIT, args)
                self.assertIn("refs/heads/main", args)
                self.assertIn("--deny-self-hosted-runners", args)
                self.assertEqual(args[-2:], ["--format", "json"])
                self.assertEqual(receipt["schema"], registry.ATTEMPT_RECEIPT)
                self.assertEqual(receipt["manifest"], registry._desc(manifest.read_bytes(), registry.MANIFEST))
                with self.assertRaises(ValueError):
                    pilot.verify_manifest(manifest, REPO, TAG, COMMIT, RUN, ATTEMPT + 1)
            with mock.patch.object(pilot.subprocess, "run",
                                   side_effect=subprocess.CalledProcessError(1, ["gh"])):
                with self.assertRaises(subprocess.CalledProcessError):
                    pilot.verify_manifest(manifest, REPO, TAG, COMMIT, RUN, ATTEMPT)

    def test_attestation_certificate_must_bind_exact_run_and_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_bytes(registry._encode({"annotations": registry._identity(
                REPO, TAG, COMMIT, RUN, ATTEMPT)}))
            expected = f"https://github.com/{REPO}/actions/runs/{RUN}/attempts/{ATTEMPT}"
            for certificate in (
                {},
                {"runInvocationURI": expected.replace(f"/runs/{RUN}/", "/runs/9876/")},
                {"runInvocationURI": expected.replace(f"/attempts/{ATTEMPT}", "/attempts/1")},
                {"runInvocationURI": expected + "/"},
                {"runInvocationURI": expected.replace(REPO, "Other/other")},
                None,
            ):
                with self.subTest(certificate=certificate):
                    # A producer may copy the expected invocation into a signed
                    # predicate, but only the certificate extension is trusted.
                    forged = [{"verificationResult": {
                        "signature": {"certificate": certificate},
                        "statement": {"predicate": {"runInvocationURI": expected}},
                    }}]
                    with mock.patch.object(pilot.subprocess, "run", return_value=subprocess.CompletedProcess(
                        ["gh"], 0, stdout=json.dumps(forged).encode()
                    )):
                        with self.assertRaises(ValueError):
                            pilot.verify_manifest(manifest, REPO, TAG, COMMIT, RUN, ATTEMPT)
            for invalid in (b"[]", b"{}", b"null", b"not-json"):
                with mock.patch.object(pilot.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["gh"], 0, stdout=invalid
                )):
                    with self.assertRaises(ValueError):
                        pilot.verify_manifest(manifest, REPO, TAG, COMMIT, RUN, ATTEMPT)

    def test_candidate_never_restored_before_signature_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "release"
            def transfer(cmd, **kwargs):
                if cmd[1:3] == ["manifest", "fetch"]:
                    Path(cmd[cmd.index("--output") + 1]).write_bytes(registry._encode({
                        "annotations": registry._identity(REPO, TAG, COMMIT, RUN, ATTEMPT)
                    }))
                else:
                    raise subprocess.CalledProcessError(1, cmd)
            with mock.patch.object(pilot.subprocess, "run", side_effect=transfer), \
                 mock.patch.object(registry, "restore_registry") as restore:
                with self.assertRaises(subprocess.CalledProcessError):
                    pilot.restore(target, REPO, TAG, COMMIT, RUN, ATTEMPT, Path(tmp) / "config")
                restore.assert_not_called()
                self.assertFalse(target.exists())

    @unittest.skipUnless(os.environ.get("ORAS") or shutil.which("oras"), "optional real ORAS")
    def test_oras_fetch_raw_manifest_retain_digest(self):
        # No registry writes: construct an OCI artifact locally, fetch its raw
        # manifest bytes exactly as the consumer would, and verify v2 identity.
        from test_manual_registry import ManualRegistryTest
        fixture = ManualRegistryTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt = registry.seal(fixture.archive, fixture.layout,
                                REPO, "v20.20.3", "f4788a9db12510de19a149ef05cdf61a61d7ba64",
                                run_id=RUN, attempt=ATTEMPT)
        out = fixture.root / "raw.json"
        oras = os.environ.get("ORAS") or shutil.which("oras")
        subprocess.run([oras, "manifest", "fetch", "--oci-layout",
                        "--output", str(out), f"{fixture.layout}:v20.20.3"], check=True)
        self.assertEqual(registry._desc(out.read_bytes(), registry.MANIFEST), receipt["manifest"])
        registry.restore(fixture.layout, receipt, fixture.target, REPO, "v20.20.3",
                         "f4788a9db12510de19a149ef05cdf61a61d7ba64",
                         run_id=RUN, attempt=ATTEMPT)
        self.assertEqual((fixture.target / "index.html").read_bytes(), b"exact released bytes")
