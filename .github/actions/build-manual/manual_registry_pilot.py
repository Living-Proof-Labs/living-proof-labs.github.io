# SPDX-License-Identifier: Apache-2.0
"""Hosted release-manual transport. Resolve an exact release run before attestation.

OCI tag is only discovery; the signed bytes bind the source and producing
workflow attempt. Version cutover is explicit, not inferred from a failed read.
"""

import argparse
import math
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.parse

import manual_registry as registry


def legacy(tag, through):
    if not (registry.TAG.fullmatch(tag) and registry.TAG.fullmatch(through)):
        raise ValueError("Invalid release/cutover version")
    semver = lambda value: tuple(map(int, value[1:].split(".")))
    return semver(tag) <= semver(through)


def attempt_tag(tag, commit, run_id, attempt):
    registry._identity("owner/repo", tag, commit, run_id, attempt)
    return f"{tag}-{commit}-{run_id}-{attempt}"


def confirm_immutable_release(get_json, repo, tag, commit):
    registry._identity(repo, tag, commit)
    publisher = registry._publisher()
    base = f"{publisher.API}/repos/{repo}"
    encoded = urllib.parse.quote(tag, safe="")
    release = get_json(f"{base}/releases/tags/{encoded}")
    if (release.get("tag_name") != tag or release.get("draft") is not False
            or release.get("prerelease") is not False or release.get("immutable") is not True):
        raise ValueError("Expected exact published immutable release")
    obj = get_json(f"{base}/git/ref/tags/{encoded}").get("object") or {}
    for _ in range(3):
        if obj.get("type") == "commit":
            break
        if obj.get("type") != "tag" or not registry.COMMIT.fullmatch(obj.get("sha", "")):
            raise ValueError("Unexpected immutable release tag object")
        obj = get_json(f"{base}/git/tags/{obj['sha']}").get("object") or {}
    if (obj.get("type"), obj.get("sha")) != ("commit", commit):
        raise ValueError("Immutable release tag does not match expected source commit")


def select_attempt(get_json, repo, tag, commit, *, wait=120, interval=5,
                   clock=time.monotonic, sleep=time.sleep):
    """Wait for store-manual, never its Pages-deploy job (which may be lock-blocked)."""
    registry._identity(repo, tag, commit)
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("Invalid wait budget")
    publisher = registry._publisher()
    base = f"{publisher.API}/repos/{repo}/actions"
    query = urllib.parse.urlencode({"branch": "main", "head_sha": commit, "event": "push"})
    end = clock() + wait
    while True:
        runs = publisher.paginate(get_json, f"{base}/workflows/release.yml/runs?{query}",
                                  "workflow_runs")
        exact = [
            r for r in runs
            if r.get("head_sha") == commit and r.get("head_branch") == "main"
            and r.get("event") == "push" and (r.get("head_repository") or {}).get("full_name") == repo
            and r.get("path") in {".github/workflows/release.yml", ".github/workflows/release.yml@refs/heads/main"}
        ]
        if exact:
            # Never select an older attempt to hide a failed or malformed current attempt.
            run = max(exact, key=lambda r: (r["id"], r["run_attempt"]))
            run_id, attempt = run["id"], run["run_attempt"]
            attempt_tag(tag, commit, run_id, attempt)
            jobs = publisher.paginate(get_json, f"{base}/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
            build = [j for j in jobs if j.get("name") == "store-manual"]
            if any((j.get("run_id"), j.get("run_attempt")) != (run_id, attempt) for j in build):
                raise ValueError("Manual job is not from exact release attempt")
            if len(build) > 1:
                raise ValueError("Ambiguous release manual job")
            if build and build[0].get("status") == "completed":
                if build[0].get("conclusion") != "success":
                    raise ValueError("Exact release manual registry publication did not succeed")
                return run_id, attempt
            if run.get("status") == "completed":
                raise ValueError("Completed release run lacks successful manual registry publication")
        remaining = end - clock()
        if remaining <= 0:
            raise TimeoutError("Exact release manual job not ready; leave Pages unchanged")
        sleep(min(interval, remaining))


def verify_manifest(manifest, repo, tag, commit, run_id, attempt, *, gh="gh"):
    """No trust in tag lookup until GitHub validates the exact downloaded bytes."""
    result = subprocess.run([
        gh, "attestation", "verify", str(manifest), "--repo", repo,
        "--signer-workflow", f"{repo}/.github/workflows/release.yml",
        "--source-ref", "refs/heads/main", "--source-digest", commit,
        "--deny-self-hosted-runners", "--format", "json"
    ], check=True, timeout=120, stdout=subprocess.PIPE)
    # GitHub CLI v2.108.0 emits verified results. Sigstore's certificate summary
    # puts Fulcio's signed runInvocationURI extension directly under certificate.
    # Do not trust workflow-controllable statement/predicate fields for this.
    verified = registry._decode(result.stdout)
    expected = f"https://github.com/{repo}/actions/runs/{run_id}/attempts/{attempt}"
    if not isinstance(verified, list) or not verified:
        raise ValueError("No cryptographically verified manual attestation")
    for item in verified:
        try:
            certificate = item["verificationResult"]["signature"]["certificate"]
            if isinstance(certificate, dict) and certificate.get("runInvocationURI") == expected:
                break
        except (KeyError, TypeError):
            continue
    else:
        raise ValueError("Verified attestation certificate does not bind the selected workflow invocation")
    data = manifest.read_bytes()
    m = registry._decode(data)
    if not isinstance(m, dict) or m.get("annotations") != registry._identity(
        repo, tag, commit, run_id, attempt
    ):
        raise ValueError("Signed OCI manifest identity does not match selected workflow attempt")
    return registry.receipt_for_descriptor(registry._desc(data, registry.MANIFEST), repo, tag,
                                           commit, run_id=run_id, attempt=attempt)


def publish(archive, root, repo, tag, commit, run_id, attempt, config, *, oras="oras"):
    """Transfer from sealed digest to the unique release attempt tag; read back before signing."""
    layout = root / "layout"
    receipt = registry.seal(archive, layout, repo, tag, commit, run_id=run_id, attempt=attempt)
    descriptor = receipt["manifest"]
    path = registry._blob_path(layout, descriptor["digest"])
    source = f"{layout}@{descriptor['digest']}"
    remote = f"ghcr.io/{repo.lower()}-manual:{attempt_tag(tag, commit, run_id, attempt)}"
    subprocess.run([oras, "cp", "--from-oci-layout", "--to-registry-config", str(config),
                    source, remote], check=True, timeout=120)
    observed = root / "registry-manifest.json"
    subprocess.run([oras, "manifest", "fetch", "--registry-config", str(config),
                    "--output", str(observed), remote], check=True, timeout=120)
    if observed.read_bytes() != path.read_bytes():
        raise ValueError("Registry tag readback differs from sealed manifest")
    registry.restore_registry(receipt, root / "restored", repo, tag, commit, oras=oras,
                              run_id=run_id, attempt=attempt, registry_config=config)
    return observed


def restore(target, repo, tag, commit, run_id, attempt, config, *, oras="oras", gh="gh"):
    remote = f"ghcr.io/{repo.lower()}-manual:{attempt_tag(tag, commit, run_id, attempt)}"
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        manifest = Path(tmp) / "registry-manifest.json"
        subprocess.run([oras, "manifest", "fetch", "--registry-config", str(config),
                        "--output", str(manifest), remote], check=True, timeout=120)
        receipt = verify_manifest(manifest, repo, tag, commit, run_id, attempt, gh=gh)
        registry.restore_registry(receipt, target, repo, tag, commit, oras=oras,
                                  run_id=run_id, attempt=attempt, registry_config=config)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("publish", "restore"))
    p.add_argument("--repo", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--registry-config", type=Path, required=True)
    p.add_argument("--root", type=Path)
    p.add_argument("--archive", type=Path)
    p.add_argument("--tar-sha256")
    p.add_argument("--target", type=Path)
    p.add_argument("--legacy-through")
    p.add_argument("--wait", type=int, default=120)
    args = p.parse_args()
    if args.mode == "publish":
        if (os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"],
            os.environ["GITHUB_REF_PROTECTED"], os.environ["GITHUB_SHA"]) != (
            "push", "refs/heads/main", "true", args.commit
        ) or args.repo != os.environ["GITHUB_REPOSITORY"]:
            raise ValueError("Only exact protected main release push may publish a manual")
        if not args.tar_sha256 or hashlib.sha256(args.archive.read_bytes()).hexdigest() != args.tar_sha256:
            raise ValueError("Accepted Pages tar checksum mismatch")
        get_json, _ = registry._publisher().make_client(os.environ["GH_TOKEN"])
        confirm_immutable_release(get_json, args.repo, args.tag, args.commit)
        manifest = publish(args.archive, args.root, args.repo, args.tag, args.commit,
                           int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"]),
                           args.registry_config)
        print(f"manifest={manifest}")
    else:
        if legacy(args.tag, args.legacy_through):
            print("restored=false")
            return
        get_json, _ = registry._publisher().make_client(os.environ["GH_TOKEN"])
        confirm_immutable_release(get_json, args.repo, args.tag, args.commit)
        run_id, attempt = select_attempt(get_json, args.repo, args.tag, args.commit, wait=args.wait)
        restore(args.target, args.repo, args.tag, args.commit, run_id, attempt, args.registry_config)
        print("restored=true")


if __name__ == "__main__":
    main()
