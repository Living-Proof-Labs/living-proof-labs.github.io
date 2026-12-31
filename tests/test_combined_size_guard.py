# SPDX-License-Identifier: Apache-2.0
"""The shared publisher checks combined site size after adding overlays."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import subprocess
from test_publish_pr_previews import REPO, SHA_B, FakeGitHub, _main_dir, publish_pr_previews

ROOT = Path(__file__).resolve().parents[1]


class CombinedSizeGuardTests(unittest.TestCase):
    def run_publish(self, enabled=True, fail=False):
        api = FakeGitHub()
        api.add_preview(
            40, SHA_B, {"index.html": b"scenario overlay", "data.bin": b"x" * 4000},
            event="workflow_dispatch", workflow="scenarios.yml",
            artifact_name="pr-preview-reports", raw_zip=True, head_branch="main",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = _main_dir(tmp)
            out = root / "site"
            record = root / "record.json"
            bins = root / "bin"
            bins.mkdir()
            reporter = root / "reporter"
            lines = [
                f"#!{sys.executable}",
                "import json, sys",
                "from pathlib import Path",
                f"out = Path({str(out)!r})",
                f"Path({str(record)!r}).write_text(json.dumps({{",
                " 'args': sys.argv[1:],",
                " 'overlay': (out / 'scenarios/index.html').exists(),",
                " 'previews': (out / 'pr/index.html').exists()",
                "}))",
                f"sys.exit({3 if fail else 0})",
            ]
            reporter.write_text(chr(10).join(lines) + chr(10))
            reporter.chmod(0o755)
            install = root / "install.json"
            uv = bins / "uv"
            uv.write_text(chr(10).join([
                f"#!{sys.executable}",
                "import json, sys, shutil",
                "from pathlib import Path",
                f"record = Path({str(install)!r})",
                "data = json.loads(record.read_text()) if record.exists() else []",
                "data.append(sys.argv[1:])",
                "record.write_text(json.dumps(data))",
                "if sys.argv[1] == 'venv':",
                " target = Path(sys.argv[-1]) / 'bin' / 'livingproof-reporter'",
                " target.parent.mkdir(parents=True)",
                f" shutil.copy({str(reporter)!r}, target)",
            ]) + chr(10))
            uv.chmod(0o755)
            args = [
                "assemble", "--repo", REPO, "--main-dir", str(main), "--output-dir", str(out),
                "--overlay-workflow", "scenarios.yml", "--overlay-subdir", "scenarios",
                "--overlay-default-branch", "--default-branch", "main",
            ]
            if enabled:
                args += [
                    "--size-guard-reporter-version", "5.24.0",
                    "--max-site-size-mb", "900",
                    "--size-guard-compress-trial-data",
                ]
            env = {"GITHUB_TOKEN": "tok", "PATH": str(bins) + os.pathsep + os.environ.get("PATH", "")}
            with mock.patch.dict(os.environ, env), mock.patch.object(
                publish_pr_previews, "make_client", return_value=(api.get_json, api.get_bytes)
            ):
                try:
                    rc = publish_pr_previews.main(args)
                except SystemExit as exc:
                    rc = exc.code
            return (
                rc,
                json.loads(record.read_text()) if record.exists() else None,
                json.loads(install.read_text()) if install.exists() else None,
            )

    def test_guard_runs_after_overlay_and_previews_are_assembled(self):
        rc, record, install = self.run_publish()
        self.assertEqual(rc, 0)
        self.assertIsNotNone(record)
        self.assertTrue(record["overlay"])
        self.assertTrue(record["previews"])
        self.assertEqual(record["args"][0], "enforce-site-size")
        self.assertIn("--overlay=scenarios", record["args"])
        self.assertIn("--max-site-size-mb=900", record["args"])
        self.assertIn("--compress-trial-data", record["args"])
        self.assertIn("livingproof-reporter==5.24.0", install[1])

    def test_guard_failure_fails_publisher(self):
        rc, record, _ = self.run_publish(fail=True)
        self.assertEqual(rc, 3)
        self.assertIsNotNone(record)

    def test_existing_callers_do_not_install_reporter(self):
        rc, record, install = self.run_publish(enabled=False)
        self.assertEqual(rc, 0)
        self.assertIsNone(record)
        self.assertIsNone(install)

    def test_action_does_not_mark_failed_guard_as_published(self):
        action = yaml.safe_load((ROOT / ".github/actions/publish-pr-previews/action.yml").read_text())
        script = next(s["run"] for s in action["runs"]["steps"] if s.get("id") == "assemble")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = root / "args.json"
            (root / "publish_pr_previews.py").write_text(chr(10).join([
                "import json, os, sys",
                f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))",
                "sys.exit(int(os.environ.get('STUB_EXIT', '0')))",
            ]))
            for code in ("0", "3"):
                output = root / f"output-{code}"
                output.write_text("")
                env = {
                    **os.environ, "ACTION_PATH": str(root), "SHOULD_ASSEMBLE": "true",
                    "TARGET_REPO": REPO, "PREVIEW_WORKFLOW": "verify.yml",
                    "MAIN_DIR": str(root / "main"), "OUTPUT_DIR": str(root / "out"),
                    "OVERLAY_WORKFLOW": "scenarios.yml", "OVERLAY_SUBDIR": "scenarios",
                    "SIZE_GUARD_REPORTER_VERSION": "5.24.0", "MAX_SITE_SIZE_MB": "950",
                    "SIZE_GUARD_COMPRESS_TRIAL_DATA": "true",
                    "GITHUB_OUTPUT": str(output), "STUB_EXIT": code,
                }
                proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, int(code), proc.stderr)
                args = json.loads(record.read_text())
                self.assertIn("--size-guard-reporter-version=5.24.0", args)
                self.assertIn("--max-site-size-mb=950", args)
                self.assertIn("--size-guard-compress-trial-data", args)
                self.assertEqual("published=true" in output.read_text(), code == "0")


if __name__ == "__main__":
    unittest.main()
