# SPDX-License-Identifier: Apache-2.0
"""Seal and restore an exact release manual as a non-executable OCI artifact.

The receipt is a trust input, not data discovered from a mutable registry tag.
The caller must authenticate it (e.g. verify a workflow attestation) before
restoration. Missing historical receipts must be handled by the caller; an
invalid receipt, failed transfer, or corrupt bundle is never a legacy fallback.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

MEDIA = "application/vnd.livingproof.pages.release.tar.v1"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.empty.v1+json"
RECEIPT = "livingproof-release-manual-receipt/v1"
ATTEMPT_RECEIPT = "livingproof-release-manual-receipt/v2"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
COMMIT = re.compile(r"[0-9a-f]{40}")


def _publisher():
    path = Path(__file__).resolve().parents[1] / "publish-pr-previews/publish_pr_previews.py"
    spec = importlib.util.spec_from_file_location("release_manual_publisher", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def _decode(blob):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key in OCI artifact")
            result[key] = value
        return result
    return json.loads(blob, object_pairs_hook=unique)


def _identity(repo, tag, commit, run_id=None, attempt=None):
    if not (REPO.fullmatch(repo) and TAG.fullmatch(tag) and COMMIT.fullmatch(commit)):
        raise ValueError("Expected owner/repository, vX.Y.Z and full commit SHA")
    identity = {
        "org.opencontainers.image.source": f"https://github.com/{repo}",
        "org.opencontainers.image.version": tag,
        "org.opencontainers.image.revision": commit,
    }

    if run_id is not None or attempt is not None:
        if type(run_id) is not int or type(attempt) is not int or run_id <= 0 or attempt <= 0:
            raise ValueError("Invalid release run ID or attempt")
        identity.update({
            "org.livingproof.release.run-id": str(run_id),
            "org.livingproof.release.run-attempt": str(attempt),
        })
    return identity


def _desc(blob, media):
    return {"digest": "sha256:" + hashlib.sha256(blob).hexdigest(),
            "size": len(blob), "mediaType": media}


def _blob_path(layout, digest):
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid OCI digest")
    return layout / "blobs" / "sha256" / digest[7:]


def _write_blob(layout, blob, media):
    descriptor = _desc(blob, media)
    _blob_path(layout, descriptor["digest"]).write_bytes(blob)
    return descriptor


def _read_blob(layout, descriptor, media):
    if not isinstance(descriptor, dict) or set(descriptor) != {"mediaType", "digest", "size"}:
        raise ValueError("Invalid OCI descriptor")
    if descriptor["mediaType"] != media or type(descriptor["size"]) is not int:
        raise ValueError("Invalid OCI media type or size")
    path = _blob_path(layout, descriptor["digest"])
    if layout.is_symlink() or any(p.is_symlink() for p in (path.parent.parent, path.parent, path)):
        raise ValueError("Unexpected symlink in OCI layout")
    if not path.is_file():
        raise ValueError("OCI blob missing or not a regular file")
    if path.stat().st_size != descriptor["size"]:
        raise ValueError("OCI blob size mismatch")
    data = path.read_bytes()
    if _desc(data, media) != descriptor:
        raise ValueError("OCI blob digest mismatch")
    return data


def _verify_tar(archive, destination, tag, commit):
    # Reject ambiguous paths before invoking the existing hardened archive extractor.
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        for member in tf:
            name = member.name
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise ValueError("Control character in archive path")
            normalized = PurePosixPath(name)
            if normalized in seen:
                raise ValueError("Duplicate path in release archive")
            seen.add(normalized)
    publisher = _publisher()
    publisher.safe_extract_tar_bytes(archive, destination)
    publisher.verify_release_manual_dir(destination, tag, commit)


def seal(archive, layout, repo, tag, commit, *, run_id=None, attempt=None):
    """Keep the byte-exact accepted Pages tar; do not re-archive a rebuilt manual."""
    identity = _identity(repo, tag, commit, run_id, attempt)
    if layout.exists() or layout.is_symlink():
        raise ValueError("OCI layout destination already exists")
    archive_bytes = archive.read_bytes()
    with tempfile.TemporaryDirectory(dir=layout.parent) as tmp:
        base = Path(tmp)
        _verify_tar(archive_bytes, base / "verify", tag, commit)
        staged = base / "layout"
        (staged / "blobs" / "sha256").mkdir(parents=True)
        config = _write_blob(staged, b"{}", CONFIG)
        layer = _write_blob(staged, archive_bytes, MEDIA)
        manifest = _write_blob(staged, _encode({
            "schemaVersion": 2, "mediaType": MANIFEST, "artifactType": MEDIA,
            "config": config, "layers": [layer], "annotations": identity,
        }), MANIFEST)
        (staged / "oci-layout").write_bytes(_encode({"imageLayoutVersion": "1.0.0"}))
        (staged / "index.json").write_bytes(_encode({
            "schemaVersion": 2, "manifests": [{
                **manifest, "annotations": {"org.opencontainers.image.ref.name": tag}
            }],
        }))
        staged.rename(layout)
    return receipt_for_descriptor(manifest, repo, tag, commit, run_id=run_id, attempt=attempt)


def receipt_for_descriptor(descriptor, repo, tag, commit, *, run_id=None, attempt=None):
    _identity(repo, tag, commit, run_id, attempt)
    receipt = {"schema": RECEIPT, "repository": repo, "tag": tag,
               "commit": commit, "manifest": descriptor}
    if run_id is not None:
        receipt.update({"schema": ATTEMPT_RECEIPT, "run_id": run_id, "attempt": attempt})
    return receipt


def _receipt_descriptor(receipt, repo, tag, commit, *, run_id=None, attempt=None):
    expected = receipt_for_descriptor(None, repo, tag, commit, run_id=run_id, attempt=attempt)
    if not isinstance(receipt, dict) or set(receipt) != set(expected) or {
        key: value for key, value in receipt.items() if key != "manifest"
    } != {key: value for key, value in expected.items() if key != "manifest"}:
        raise ValueError("Receipt identity mismatch")
    descriptor = receipt["manifest"]
    if not isinstance(descriptor, dict) or set(descriptor) != {"mediaType", "digest", "size"}:
        raise ValueError("Invalid OCI descriptor in receipt")
    if (
        descriptor["mediaType"] != MANIFEST
        or not isinstance(descriptor["digest"], str)
        or not DIGEST.fullmatch(descriptor["digest"])
        or type(descriptor["size"]) is not int
        or descriptor["size"] <= 0
    ):
        raise ValueError("Invalid OCI manifest receipt")
    return descriptor


def restore(layout, receipt, target, repo, tag, commit, *, run_id=None, attempt=None):
    """Ignore mutable index tags; check exact trusted receipt and every blob."""
    descriptor = _receipt_descriptor(receipt, repo, tag, commit, run_id=run_id, attempt=attempt)
    if target.exists() or target.is_symlink():
        raise ValueError("Release destination already exists")
    manifest = _decode(_read_blob(layout, descriptor, MANIFEST))
    if not isinstance(manifest, dict) or set(manifest) != {
        "schemaVersion", "mediaType", "artifactType", "config", "layers", "annotations"
    } or (manifest["schemaVersion"], manifest["mediaType"], manifest["artifactType"],
          manifest["annotations"]) != (2, MANIFEST, MEDIA, _identity(repo, tag, commit, run_id, attempt)):
        raise ValueError("Unexpected OCI manifest or identity")
    if _read_blob(layout, manifest["config"], CONFIG) != b"{}":
        raise ValueError("Unexpected executable OCI config")
    layers = manifest["layers"]
    if not isinstance(layers, list) or len(layers) != 1:
        raise ValueError("Expected one release-manual tar layer")
    archive = _read_blob(layout, layers[0], MEDIA)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "manual"
        _verify_tar(archive, stage, tag, commit)
        stage.rename(target)


def restore_registry(receipt, target, repo, tag, commit, *, oras="oras", timeout=120, run_id=None, attempt=None, registry_config=None):
    """Copy from the repository-scoped GHCR path by digest, never by tag.

    All ORAS failures (including timeout, 404 for an attested digest, auth and
    server errors) propagate as hard errors. No retry with a mutable tag.
    """
    descriptor = _receipt_descriptor(receipt, repo, tag, commit, run_id=run_id, attempt=attempt)
    if target.exists() or target.is_symlink():
        raise ValueError("Release destination already exists")
    registry = f"ghcr.io/{repo.lower()}-manual"
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        layout = Path(tmp) / "layout"
        subprocess.run([
            oras, "cp", "--to-oci-layout",
            *(["--from-registry-config", str(registry_config)] if registry_config else []),
            f"{registry}@{descriptor['digest']}",
            f"{layout}:{tag}"
        ], check=True, timeout=timeout)
        restore(layout, receipt, target, repo, tag, commit, run_id=run_id, attempt=attempt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("seal", "restore", "restore-registry"):
        p = sub.add_parser(command)
        for field in ("repo", "tag", "commit"):
            p.add_argument(f"--{field}", required=True)
        if command != "restore-registry":
            p.add_argument("--layout", type=Path, required=True)
        p.add_argument("--receipt", type=Path, required=True)
        if command == "seal":
            p.add_argument("--archive", type=Path, required=True)
        else:
            p.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "seal":
        if args.receipt.exists() or args.receipt.is_symlink():
            raise ValueError("Receipt destination already exists")
        result = seal(args.archive, args.layout, args.repo, args.tag, args.commit)
        with args.receipt.open("xb") as out:
            out.write(_encode(result) + b"\n")
    else:
        receipt = _decode(args.receipt.read_bytes())
        if args.command == "restore-registry":
            restore_registry(receipt, args.target, args.repo, args.tag, args.commit)
        else:
            restore(args.layout, receipt, args.target, args.repo, args.tag, args.commit)


if __name__ == "__main__":
    main()
