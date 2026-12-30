# SPDX-License-Identifier: Apache-2.0
"""Release manual OCI transport preserves exact tar bytes and fails closed."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".github/actions/build-manual/manual_registry.py"
SPEC = importlib.util.spec_from_file_location("manual_registry", SCRIPT)
registry = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(registry)
REPO = "Living-Proof-Labs/livingproof-verifier"
TAG = "v20.20.3"
COMMIT = "f4788a9db12510de19a149ef05cdf61a61d7ba64"


class ManualRegistryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.layout = self.root / "layout"
        self.target = self.root / "target"
        self.archive = self.root / "artifact.tar"
        self.fixture()

    def fixture(self, extra=None, *, commit=COMMIT):
        with tarfile.open(self.archive, "w") as archive:
            for name, content in [
                ("build.json", json.dumps({
                    "edition": "release", "version": TAG[1:], "source_commit": commit,
                }).encode()),
                ("index.html", b"exact released bytes"),
                ("docs/sealed.txt", b"sealed, not regenerated"),
                *(extra or []),
            ]:
                member = tarfile.TarInfo(name)
                if content is None:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "/tmp/outside"
                    archive.addfile(member)
                else:
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))

    def seal(self):
        return registry.seal(self.archive, self.layout, REPO, TAG, COMMIT)

    def restore(self, receipt):
        registry.restore(self.layout, receipt, self.target, REPO, TAG, COMMIT)

    def test_seal_and_restore_cli(self):
        receipt_path = self.root / "receipt.json"
        args = ["--repo", REPO, "--tag", TAG, "--commit", COMMIT,
                "--layout", str(self.layout), "--receipt", str(receipt_path)]
        subprocess.run([sys.executable, str(SCRIPT), "seal", *args,
                        "--archive", str(self.archive)], check=True)
        receipt = json.loads(receipt_path.read_bytes())
        manifest = json.loads(registry._blob_path(self.layout, receipt["manifest"]["digest"]).read_bytes())
        self.assertEqual(registry._blob_path(self.layout, manifest["layers"][0]["digest"]).read_bytes(),
                         self.archive.read_bytes())
        # Deliberately corrupt the mutable index; digest-based local restore ignores it.
        (self.layout / "index.json").write_text("{}")
        subprocess.run([sys.executable, str(SCRIPT), "restore", *args,
                        "--target", str(self.target)], check=True)
        self.assertEqual((self.target / "docs/sealed.txt").read_bytes(), b"sealed, not regenerated")

    def test_receipt_identity(self):
        receipt = self.seal()
        for field, value in [("repository", "Other/repo"), ("tag", "v1.2.3"),
                             ("commit", "0" * 40), ("schema", "unknown")]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.restore({**receipt, field: value})
            self.assertFalse(self.target.exists())

    def test_tampered_manifest_and_tar(self):
        receipt = self.seal()
        path = registry._blob_path(self.layout, receipt["manifest"]["digest"])
        original = path.read_bytes()
        path.write_bytes(b"X" + original[1:])
        with self.assertRaises(ValueError):
            self.restore(receipt)
        path.write_bytes(original)
        layer = json.loads(original)["layers"][0]
        path = registry._blob_path(self.layout, layer["digest"])
        data = path.read_bytes()
        path.write_bytes(b"X" + data[1:])
        with self.assertRaises(ValueError):
            self.restore(receipt)
        self.assertFalse(self.target.exists())

    def test_attested_wrong_manifest_identity_or_executable_config(self):
        receipt = self.seal()
        original = json.loads(registry._read_blob(self.layout, receipt["manifest"], registry.MANIFEST))
        for change in [
            {"annotations": registry._identity(REPO, TAG, "0" * 40)},
            {"config": registry._write_blob(self.layout, b'{"entrypoint":"bad"}', registry.CONFIG)},
            {"layers": [*original["layers"], *original["layers"]]},
        ]:
            with self.subTest(change=change):
                forged = registry._write_blob(
                    self.layout, registry._encode({**original, **change}), registry.MANIFEST
                )
                with self.assertRaises(ValueError):
                    self.restore({**receipt, "manifest": forged})
                self.assertFalse(self.target.exists())

    def test_layout_symlink_rejected(self):
        receipt = self.seal()
        path = registry._blob_path(self.layout, receipt["manifest"]["digest"])
        copied = self.root / "manifest"
        path.rename(copied)
        path.symlink_to(copied)
        with self.assertRaises(ValueError):
            self.restore(receipt)
        self.assertFalse(self.target.exists())

    def test_nonregular_paths_and_preview_content_rejected(self):
        for extra in [[("../outside", b"bad")], [("pr/1/index.html", b"preview")],
                      [("index.html", b"duplicate")], [("link", None)]]:
            with self.subTest(extra=extra):
                self.fixture(extra)
                with self.assertRaises((ValueError, OSError)):
                    self.seal()
                self.assertFalse(self.layout.exists())
                self.assertFalse((self.root / "outside").exists())

    def test_wrong_build_identity_refused_before_seal(self):
        self.fixture(commit="0" * 40)
        with self.assertRaises(ValueError):
            self.seal()
        self.assertFalse(self.layout.exists())

    def test_immutable_target_preserved(self):
        receipt = self.seal()
        self.target.mkdir()
        (self.target / "keep").write_text("keep")
        with self.assertRaises(ValueError):
            self.restore(receipt)
        self.assertEqual((self.target / "keep").read_text(), "keep")

    def test_registry_transfer_failure_is_not_fallback(self):
        receipt = self.seal()
        for failure in (subprocess.CalledProcessError(1, ["oras"]),
                        subprocess.TimeoutExpired(["oras"], 120)):
            with self.subTest(failure=failure), mock.patch.object(
                registry.subprocess, "run", side_effect=failure
            ) as run:
                with self.assertRaises(type(failure)):
                    registry.restore_registry(receipt, self.target, REPO, TAG, COMMIT)
                self.assertIn(f"ghcr.io/{REPO.lower()}-manual@{receipt['manifest']['digest']}",
                              run.call_args.args[0])
                self.assertFalse(self.target.exists())

    @unittest.skipUnless(os.environ.get("ORAS") or shutil.which("oras"), "optional local ORAS executable")
    def test_real_oras_layout_transfer(self):
        receipt = self.seal()
        dest = self.root / "copied"
        oras = os.environ.get("ORAS") or shutil.which("oras")
        subprocess.run([oras, "cp", "--from-oci-layout", "--to-oci-layout",
                        f"{self.layout}@{receipt['manifest']['digest']}", f"{dest}:{TAG}"], check=True)
        registry.restore(dest, receipt, self.target, REPO, TAG, COMMIT)
        self.assertEqual((self.target / "index.html").read_bytes(), b"exact released bytes")
