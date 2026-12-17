# SPDX-License-Identifier: Apache-2.0
"""Verify the shared deploy-pages retry action and attempt-scoped Pages artifacts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_PAGES_ACTION = ROOT / ".github" / "actions" / "deploy-pages" / "action.yml"
PUBLISH_PREVIEWS_ACTION = ROOT / ".github" / "actions" / "publish-pr-previews" / "action.yml"
PUBLISH_PREVIEWS_WORKFLOW = ROOT / ".github" / "workflows" / "publish-pr-previews.yml"
DOCS_WORKFLOW = ROOT / ".github" / "workflows" / "docs.yml"

DEPLOY_PAGES_PIN = "actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346"
ATTEMPT_SCOPED_DEFAULT = "github-pages-${{ github.run_attempt }}"


class DeployPagesActionTests(unittest.TestCase):
    def test_shared_deploy_pages_action_retries_once_with_same_inputs(self) -> None:
        self.assertTrue(DEPLOY_PAGES_ACTION.is_file())
        raw_text = DEPLOY_PAGES_ACTION.read_text(encoding="utf-8")
        self.assertEqual(raw_text.count(f"{DEPLOY_PAGES_PIN} # v5.0.1"), 2)
        action = yaml.safe_load(raw_text)
        self.assertEqual(action["runs"]["using"], "composite")

        expected_inputs = {
            "token": "${{ github.token }}",
            "timeout": "600000",
            "error_count": "10",
            "reporting_interval": "5000",
            "artifact_name": ATTEMPT_SCOPED_DEFAULT,
            "preview": "false",
        }
        self.assertEqual(set(action["inputs"]), set(expected_inputs))
        for key, default_val in expected_inputs.items():
            self.assertIs(action["inputs"][key]["required"], False, key)
            self.assertEqual(action["inputs"][key]["default"], default_val, key)

        self.assertEqual(
            action["outputs"]["page_url"]["value"],
            "${{ steps.deploy_retry.outputs.page_url || steps.deploy.outputs.page_url }}",
        )

        steps = action["runs"]["steps"]
        self.assertEqual(len(steps), 3)
        first, settle, retry = steps

        expected_with = {
            "token": "${{ inputs.token || github.token }}",
            "timeout": "${{ inputs.timeout }}",
            "error_count": "${{ inputs.error_count }}",
            "reporting_interval": "${{ inputs.reporting_interval }}",
            "artifact_name": "${{ inputs.artifact_name || format('github-pages-{0}', github.run_attempt) }}",
            "preview": "${{ inputs.preview }}",
        }
        self.assertEqual(first["id"], "deploy")
        self.assertEqual(first["uses"], DEPLOY_PAGES_PIN)
        self.assertIs(first["continue-on-error"], True)
        self.assertEqual(first["with"], expected_with)

        self.assertEqual(settle["if"], "steps.deploy.outcome == 'failure'")
        self.assertEqual(settle["shell"], "bash")
        self.assertIn("::warning::", settle["run"])
        self.assertRegex(settle["run"], r"\bsleep 15\b")

        self.assertEqual(retry["id"], "deploy_retry")
        self.assertEqual(retry["if"], "steps.deploy.outcome == 'failure'")
        self.assertNotIn("continue-on-error", retry, "the retry must fail the step")
        self.assertEqual(retry["uses"], DEPLOY_PAGES_PIN)
        self.assertEqual(retry["with"], first["with"], "the retry must use the same inputs")

        deploy_steps = [
            step for step in steps if str(step.get("uses", "")).startswith("actions/deploy-pages@")
        ]
        self.assertEqual(len(deploy_steps), 2)

    def test_settle_step_logs_warning_and_sleeps_15_seconds(self) -> None:
        action = yaml.safe_load(DEPLOY_PAGES_ACTION.read_text(encoding="utf-8"))
        settle = action["runs"]["steps"][1]
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            log_path = Path(tmp) / "sleep.log"
            sleep_stub = bin_dir / "sleep"
            sleep_stub.write_text(f'#!/bin/sh\necho "$1" >> "{log_path}"\n', encoding="utf-8")
            sleep_stub.chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
            proc = subprocess.run(
                ["bash", "-eu", "-o", "pipefail", "-c", settle["run"]],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("::warning::", proc.stdout)
            self.assertEqual(log_path.read_text(encoding="utf-8").splitlines(), ["15"])

    def test_publish_pr_previews_keeps_default_while_workflow_uses_attempt_scoped_deploy(self) -> None:
        deploy_action = yaml.safe_load(DEPLOY_PAGES_ACTION.read_text(encoding="utf-8"))
        previews_action = yaml.safe_load(PUBLISH_PREVIEWS_ACTION.read_text(encoding="utf-8"))
        self.assertEqual(previews_action["inputs"]["artifact-name"]["default"], "github-pages")
        self.assertEqual(deploy_action["inputs"]["artifact_name"]["default"], ATTEMPT_SCOPED_DEFAULT)

        previews_wf = yaml.safe_load(PUBLISH_PREVIEWS_WORKFLOW.read_text(encoding="utf-8"))
        publish_job = previews_wf["jobs"]["publish"]
        steps = publish_job["steps"]
        assemble_step = next(s for s in steps if s.get("id") == "assemble")
        deploy_step = next(s for s in steps if s.get("id") == "deployment")
        self.assertEqual(assemble_step["with"]["artifact-name"], ATTEMPT_SCOPED_DEFAULT)
        self.assertEqual(deploy_step["uses"], "$/.github/actions/deploy-pages")
        self.assertEqual(deploy_step["with"]["artifact_name"], ATTEMPT_SCOPED_DEFAULT)
        self.assertEqual(
            deploy_step["if"],
            "steps.release.outputs.has-release == 'true' && steps.assemble.outputs.published == 'true'",
        )
        self.assertEqual(
            publish_job["environment"]["url"],
            "${{ steps.deployment.outputs.page_url }}",
        )
        self.assertFalse(
            any(str(s.get("uses", "")).startswith("actions/deploy-pages@") for s in steps),
        )

    def test_docs_workflow_uses_shared_deploy_pages_with_attempt_scoped_artifact(self) -> None:
        docs_wf = yaml.safe_load(DOCS_WORKFLOW.read_text(encoding="utf-8"))
        deploy_job = docs_wf["jobs"]["deploy"]
        steps = deploy_job["steps"]
        deploy_step = steps[-1]
        self.assertEqual(deploy_step["id"], "deployment")
        self.assertEqual(deploy_step["uses"], "./.github/actions/deploy-pages")
        self.assertEqual(deploy_step["if"], "steps.freshness.outputs.current == 'true'")
        self.assertEqual(deploy_step["with"], {"artifact_name": ATTEMPT_SCOPED_DEFAULT})
        self.assertEqual(
            deploy_job["environment"]["url"],
            "${{ steps.deployment.outputs.page_url }}",
        )
        checkout_step = next(
            (s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")),
            None,
        )
        download_step = next(
            (s for s in steps if str(s.get("uses", "")).startswith("actions/download-artifact@")),
        )
        publisher_check_step = next(
            (s for s in steps if "publisher-check" in str(s.get("run", ""))),
        )
        self.assertIsNotNone(checkout_step, "deploy job must check out repo to run ./.github/actions/deploy-pages")
        self.assertEqual(checkout_step["if"], "steps.freshness.outputs.current == 'true'")
        self.assertEqual(checkout_step["with"]["ref"], "${{ github.sha }}")
        self.assertIs(checkout_step["with"]["persist-credentials"], False)
        self.assertLess(steps.index(checkout_step), steps.index(download_step))
        self.assertLess(steps.index(checkout_step), steps.index(publisher_check_step))
        self.assertLess(steps.index(checkout_step), steps.index(deploy_step))
        self.assertFalse(
            any(str(s.get("uses", "")).startswith("actions/deploy-pages@") for s in steps),
        )

    def test_every_workflow_and_action_yaml_parses(self) -> None:
        files = sorted((ROOT / ".github").rglob("*.yml")) + sorted((ROOT / ".github").rglob("*.yaml"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=str(path.relative_to(ROOT))):
                parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
                self.assertIsInstance(parsed, dict)

    def test_action_metadata_descriptions_have_no_template_expressions(self) -> None:
        action_files = sorted(ROOT.glob("action.y*ml")) + sorted(
            (ROOT / ".github" / "actions").rglob("action.y*ml")
        )
        self.assertIn(DEPLOY_PAGES_ACTION, action_files)
        for path in action_files:
            manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
            for field in ("name", "author", "description"):
                value = manifest.get(field)
                if isinstance(value, str):
                    self.assertNotIn("${{", value, f"{path}: {field} must not contain expressions")
                    self.assertNotIn("}}", value, f"{path}: {field} must not contain expressions")
            for section in ("inputs", "outputs"):
                entries = manifest.get(section) or {}
                for key, meta in entries.items():
                    if isinstance(meta, dict) and isinstance(meta.get("description"), str):
                        desc = meta["description"]
                        self.assertNotIn("${{", desc, f"{path}: {section}.{key}.description")
                        self.assertNotIn("}}", desc, f"{path}: {section}.{key}.description")


if __name__ == "__main__":
    unittest.main()
