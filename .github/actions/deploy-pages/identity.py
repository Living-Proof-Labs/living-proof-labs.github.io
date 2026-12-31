# SPDX-License-Identifier: Apache-2.0
"""Opt-in Pages API transport for exact, artifact-distinct deployments."""

import hashlib
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
POSITIVE = re.compile(r"[1-9][0-9]*")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PENDING = {"deployment_queued", "deployment_in_progress", "deployment_attempt_error"}


class DeploymentError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, *, token=None, payload=None, missing=False, limit=1024 * 1024):
    """Never follow authenticated redirects or expose response bodies or tokens."""
    if urlsplit(url).scheme != "https":
        raise DeploymentError("HTTPS is required.")
    headers = {"Accept": "application/json", "User-Agent": "livingproof-pages", "Cache-Control": "no-cache"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    try:
        with build_opener(NoRedirect()).open(Request(url, data=data, headers=headers), timeout=20) as response:
            read = response.read(limit + 1)
            if len(read) > limit:
                raise DeploymentError("Response exceeded size limit.")
            return read
    except HTTPError as error:
        if missing and error.code == 404:
            return None
        raise DeploymentError(f"HTTP {error.code}; request was not retried.") from None
    except (URLError, OSError):
        raise DeploymentError("Network request failed; request was not retried.") from None


def json_request(url, **kwargs):
    raw = request(url, **kwargs)
    if raw is None:
        return None
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise DeploymentError("Expected a JSON response.") from None
    if not isinstance(result, dict):
        raise DeploymentError("Expected a JSON object.")
    return result


def build_version(repository, run_id, source_sha, artifact_id):
    """40 hex chars, stable for exactly one workflow artifact and source."""
    if not REPO.fullmatch(repository) or not SHA.fullmatch(source_sha):
        raise DeploymentError("Invalid repository or source SHA.")
    if not POSITIVE.fullmatch(run_id) or not POSITIVE.fullmatch(artifact_id):
        raise DeploymentError("Invalid workflow run or artifact ID.")
    # Artifact IDs are immutable; the actual OIDC source SHA remains unchanged.
    return hashlib.sha256(f"pages-artifact/v1:{repository}:{run_id}:{source_sha}:{artifact_id}".encode()).hexdigest()[:40]


def deploy(env, *, api_request=json_request, get_evidence=request, sleep=time.sleep, now=time.monotonic):
    repo, run, sha = (env[k] for k in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_SHA"))
    artifact_id, name, expected = (env[k] for k in ("ARTIFACT_ID", "ARTIFACT_NAME", "EXPECTED_BUILD_SHA256"))
    version = build_version(repo, run, sha, artifact_id)
    if not DIGEST.fullmatch(expected):
        raise DeploymentError("expected_build_sha256 must be the assembled build.json SHA-256.")
    if env["GITHUB_API_URL"] != "https://api.github.com":
        raise DeploymentError("Artifact-specific deployment currently supports github.com only.")
    if env["PREVIEW"] != "false":
        raise DeploymentError("Artifact-specific identity supports production Pages, not preview deployments.")
    timeout = min(600, int(env["TIMEOUT_MS"]) / 1000)
    interval = int(env["REPORTING_INTERVAL_MS"]) / 1000
    if timeout <= 0 or not 0 < interval <= 30:
        raise DeploymentError("Invalid deployment timeout or polling interval.")
    api = f"https://api.github.com/repos/{repo}"
    token = env["GITHUB_TOKEN"]

    def call(path, **kwargs):
        return api_request(api + path, token=token, **kwargs)

    artifact = call(f"/actions/artifacts/{artifact_id}")
    workflow = artifact.get("workflow_run") or {}
    if (str(artifact.get("id")) != artifact_id or artifact.get("name") != name
            or artifact.get("expired") is not False or str(workflow.get("id")) != run
            or workflow.get("head_sha") != sha):
        raise DeploymentError("Artifact metadata does not match the current workflow, SHA and name.")
    site = call("/pages")
    page_url = site.get("html_url", "")
    parts = urlsplit(page_url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or any(ord(c) <= 32 for c in page_url):
        raise DeploymentError("Pages returned an invalid public URL.")
    status_path = "/pages/deployments/" + version
    status = call(status_path, missing=True)
    if status is None:
        # One creation per invocation. If response is ambiguous, stop rather than
        # issue a second POST; a later retry checks this exact identity first.
        oidc_url = env["ACTIONS_ID_TOKEN_REQUEST_URL"]
        oidc_parts = urlsplit(oidc_url)
        # Only the runner-provided GitHub Actions OIDC service may receive
        # its request token; do not follow redirects or set a custom audience.
        if (oidc_parts.scheme != "https" or not oidc_parts.hostname
                or not oidc_parts.hostname.endswith(".actions.githubusercontent.com")
                or oidc_parts.username or oidc_parts.password
                or oidc_parts.port not in (None, 443) or oidc_parts.fragment):
            raise DeploymentError("OIDC request URL is not a GitHub Actions service.")
        oidc = api_request(oidc_url, token=env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"])
        oidc_token = oidc.get("value")
        if not isinstance(oidc_token, str) or not oidc_token:
            raise DeploymentError("OIDC did not return a token.")
        created = call("/pages/deployments", payload={
            "artifact_id": int(artifact_id), "pages_build_version": version,
            "oidc_token": oidc_token,
        })
        if str(created.get("id") or "") != version:
            raise DeploymentError("Pages did not return the requested artifact-specific identity.")
        print(f"Created Pages deployment {version} for artifact {artifact_id} at source {sha}")
    else:
        print(f"Checking existing Pages deployment {version} for artifact {artifact_id}")
    deadline = now() + timeout
    while now() < deadline:
        status = call(status_path, missing=True)
        state = status.get("status") if status else None
        if state == "succeed":
            # A green API status alone is insufficient: compare the exact
            # public metadata from the assembled artifact, not just its SHA.
            public = page_url.rstrip("/") + "/build.json?pages-artifact=" + quote(version) + "&poll=" + str(time.time_ns())
            try:
                if hashlib.sha256(get_evidence(public)).hexdigest() == expected:
                    return page_url
            except DeploymentError:
                pass
        elif state is not None and state not in PENDING:
            raise DeploymentError("Pages reported an unsuccessful deployment status.")
        sleep(interval)
    raise DeploymentError("Pages did not serve the expected build.json before timeout; no duplicate POST was made.")


def main():
    try:
        url = deploy(os.environ)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"page_url={url}\n")
    except (DeploymentError, KeyError, ValueError):
        # No raw exceptions, headers, response bodies, or OIDC token in logs.
        exc = sys.exc_info()[1]
        print(f"::error::{exc if isinstance(exc, DeploymentError) else 'Invalid deployment inputs or missing runner configuration.'}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
