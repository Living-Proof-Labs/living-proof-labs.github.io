# SPDX-License-Identifier: Apache-2.0
"""Mock the official API and exercise distinct same-SHA artifact deployments."""
import hashlib
import importlib.util
import unittest
from pathlib import Path

path = Path(__file__).resolve().parents[1] / ".github/actions/deploy-pages/identity.py"
spec = importlib.util.spec_from_file_location("pages_identity", path)
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)


class APITest(unittest.TestCase):
    def setUp(self):
        self.evidence = b'{"version":"v4.6.16"}'
        self.env = {
            "GITHUB_REPOSITORY": "example/repo", "GITHUB_RUN_ID": "7",
            "GITHUB_SHA": "a" * 40, "ARTIFACT_ID": "18283320633",
            "ARTIFACT_NAME": "pages-1", "EXPECTED_BUILD_SHA256": hashlib.sha256(self.evidence).hexdigest(),
            "GITHUB_API_URL": "https://api.github.com", "GITHUB_TOKEN": "TEST",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://vstoken.actions.githubusercontent.com/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "TEST", "PREVIEW": "false",
            "TIMEOUT_MS": "2000", "REPORTING_INTERVAL_MS": "1000",
        }
        self.statuses = {}
        self.posts = []
        self.time = 0
        self.lost_response = False
        self.wrong_run = False

    def api(self, url, **kwargs):
        if "/actions/artifacts/" in url:
            return {"id": int(self.env["ARTIFACT_ID"]), "name": "pages-1", "expired": False,
                    "workflow_run": {"id": 8 if self.wrong_run else 7, "head_sha": "a" * 40}}
        if url.endswith("/pages"):
            return {"html_url": "https://example.com/repo/"}
        if url.endswith("/token"):
            return {"value": "OIDC"}
        if "payload" in kwargs:
            payload = kwargs["payload"]
            self.posts.append(payload)
            version = payload["pages_build_version"]
            self.statuses[version] = {"status": "succeed"}
            if self.lost_response:
                raise identity.DeploymentError("Ambiguous create")
            return {"id": version, "page_url": "https://example.com/repo/"}
        return self.statuses.get(url.rsplit("/", 1)[-1])

    def deploy(self):
        def sleep(seconds):
            self.time += seconds
        return identity.deploy(self.env, api_request=self.api, get_evidence=lambda url: self.evidence,
                               sleep=sleep, now=lambda: self.time)

    def test_same_sha_different_artifacts_and_same_artifact_retry(self):
        self.assertEqual(self.deploy(), "https://example.com/repo/")
        self.env["ARTIFACT_ID"] = "18283310277"
        self.deploy()
        self.deploy()
        self.assertEqual(len(self.posts), 2)
        self.assertNotEqual(self.posts[0]["pages_build_version"], self.posts[1]["pages_build_version"])
        self.assertEqual(self.posts[1]["artifact_id"], 18283310277)

    def test_ambiguous_creation_adopted_without_second_post(self):
        self.lost_response = True
        with self.assertRaises(identity.DeploymentError):
            self.deploy()
        self.lost_response = False
        self.deploy()
        self.assertEqual(len(self.posts), 1)

    def test_wrong_run_never_creates(self):
        self.wrong_run = True
        with self.assertRaisesRegex(identity.DeploymentError, "metadata"):
            self.deploy()
        self.assertEqual(self.posts, [])

    def test_green_api_but_stale_site_fails_closed(self):
        self.evidence = b'{"version":"v4.6.15"}'
        with self.assertRaisesRegex(identity.DeploymentError, "expected build.json"):
            self.deploy()
        with self.assertRaises(identity.DeploymentError):
            self.deploy()
        self.assertEqual(len(self.posts), 1)

    def test_oidc_credentials_never_sent_to_non_github_service(self):
        self.env["ACTIONS_ID_TOKEN_REQUEST_URL"] = "https://example.com/token"
        with self.assertRaisesRegex(identity.DeploymentError, "not a GitHub Actions service"):
            self.deploy()
        self.assertEqual(self.posts, [])
