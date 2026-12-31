# SPDX-License-Identifier: Apache-2.0
"""Verify the shared deploy-pages retry action and attempt-scoped Pages artifacts."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY_PAGES_ACTION = ROOT / ".github" / "actions" / "deploy-pages" / "action.yml"
UPLOAD_PAGES_ACTION = ROOT / ".github" / "actions" / "upload-pages-artifact" / "action.yml"
PUBLISH_PREVIEWS_ACTION = ROOT / ".github" / "actions" / "publish-pr-previews" / "action.yml"
PUBLISH_PREVIEWS_WORKFLOW = ROOT / ".github" / "workflows" / "publish-pr-previews.yml"
DOCS_WORKFLOW = ROOT / ".github" / "workflows" / "docs.yml"

DEPLOY_PAGES_PIN = "actions/deploy-pages@368f82528645a54fb793d4d04e342629a3f51346"
UPLOAD_PAGES_PIN = "actions/upload-pages-artifact@184611a949513b20f61dfa428290541c8711cfdf"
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
            "artifact_id": "",
            "expected_build_sha256": "",
        }
        self.assertEqual(set(action["inputs"]), set(expected_inputs))
        for key, default_val in expected_inputs.items():
            self.assertIs(action["inputs"][key]["required"], False, key)
            self.assertEqual(action["inputs"][key]["default"], default_val, key)

        self.assertEqual(
            action["outputs"]["page_url"]["value"],
            "${{ steps.artifact_deploy.outputs.page_url || steps.deploy_retry.outputs.page_url || steps.deploy.outputs.page_url }}",
        )

        steps = action["runs"]["steps"]
        self.assertEqual(len(steps), 4)
        first, settle, retry, exact = steps
        self.assertEqual(exact["if"], "inputs.artifact_id != ''")
        self.assertEqual(first["if"], "inputs.artifact_id == ''")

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

        self.assertEqual(settle["if"], "inputs.artifact_id == '' && steps.deploy.outcome == 'failure'")
        self.assertEqual(settle["shell"], "bash")
        self.assertIn("::warning::", settle["run"])
        self.assertRegex(settle["run"], r"\bsleep 15\b")

        self.assertEqual(retry["id"], "deploy_retry")
        self.assertEqual(retry["if"], "inputs.artifact_id == '' && steps.deploy.outcome == 'failure'")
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

    def test_publish_pr_previews_and_workflow_use_attempt_scoped_deploy(self) -> None:
        deploy_action = yaml.safe_load(DEPLOY_PAGES_ACTION.read_text(encoding="utf-8"))
        previews_action = yaml.safe_load(PUBLISH_PREVIEWS_ACTION.read_text(encoding="utf-8"))
        self.assertEqual(previews_action["inputs"]["artifact-name"]["default"], ATTEMPT_SCOPED_DEFAULT)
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
        self.assertIn(UPLOAD_PAGES_ACTION, action_files)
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

    def test_upload_pages_artifact_action_exports_attempt_scoped_name_and_id(self) -> None:
        self.assertTrue(UPLOAD_PAGES_ACTION.is_file())
        raw_text = UPLOAD_PAGES_ACTION.read_text(encoding="utf-8")
        self.assertIn(f"{UPLOAD_PAGES_PIN} # v5.0.1", raw_text)
        action = yaml.safe_load(raw_text)
        self.assertEqual(action["runs"]["using"], "composite")
        self.assertEqual(
            set(action["inputs"]),
            {"name", "path", "retention-days", "include-hidden-files"},
        )
        self.assertEqual(action["inputs"]["name"]["default"], ATTEMPT_SCOPED_DEFAULT)
        self.assertEqual(
            set(action["outputs"]),
            {"artifact_id", "artifact_name"},
        )
        self.assertEqual(
            action["outputs"]["artifact_id"]["value"],
            "${{ steps.upload.outputs.artifact_id }}",
        )
        self.assertEqual(
            action["outputs"]["artifact_name"]["value"],
            "${{ steps.verify_upload.outputs.artifact_name }}",
        )

        steps = action["runs"]["steps"]
        self.assertEqual(len(steps), 3)
        resolve_step, upload_step, check_step = steps
        self.assertEqual(resolve_step["id"], "resolve_name")
        self.assertEqual(resolve_step["shell"], "bash")
        self.assertEqual(resolve_step["env"]["INPUT_NAME"], "${{ inputs.name }}")
        self.assertEqual(upload_step["id"], "upload")
        self.assertEqual(upload_step["uses"], UPLOAD_PAGES_PIN)
        self.assertEqual(
            upload_step["with"],
            {
                "name": "${{ steps.resolve_name.outputs.artifact_name }}",
                "path": "${{ inputs.path }}",
                "retention-days": "${{ inputs.retention-days }}",
                "include-hidden-files": "${{ inputs.include-hidden-files }}",
            },
        )
        self.assertEqual(check_step["id"], "verify_upload")
        self.assertEqual(check_step["shell"], "bash")
        self.assertEqual(check_step["env"]["UPLOADED_ID"], "${{ steps.upload.outputs.artifact_id }}")
        self.assertEqual(
            check_step["env"]["RESOLVED_NAME"],
            "${{ steps.resolve_name.outputs.artifact_name }}",
        )

    def test_upload_pages_artifact_shell_steps_validate_name_and_artifact_id(self) -> None:
        action = yaml.safe_load(UPLOAD_PAGES_ACTION.read_text(encoding="utf-8"))
        resolve_step, _, check_step = action["runs"]["steps"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for label, input_name, attempt, expected in (
                ("default", "github-pages-1", "1", "artifact_name=github-pages-1\n"),
                ("trimmed", "  custom-pages\t ", "1", "artifact_name=custom-pages\n"),
                ("empty_fallback", "", "3", "artifact_name=github-pages-3\n"),
                ("whitespace_fallback", "  \t ", "4", "artifact_name=github-pages-4\n"),
            ):
                with self.subTest(case=label):
                    out = tmp_dir / f"{label}.txt"
                    out.write_text("", encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-c", resolve_step["run"]],
                        env={
                            **os.environ,
                            "GITHUB_OUTPUT": str(out),
                            "INPUT_NAME": input_name,
                            "GITHUB_RUN_ATTEMPT": attempt,
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertEqual(out.read_text(encoding="utf-8"), expected)

            for label, input_name, attempt in (
                ("empty_attempt", "", ""),
                ("zero_attempt", "", "0"),
                ("leading_zero_attempt", "", "01"),
                ("negative_attempt", "", "-1"),
                ("non_numeric_attempt", "", "abc"),
                ("newline", "github-pages-1\nevil=1", "1"),
                ("carriage_return", "github-pages-1\revil=1", "1"),
            ):
                with self.subTest(bad_case=label):
                    out = tmp_dir / f"bad-{label}.txt"
                    out.write_text("", encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-c", resolve_step["run"]],
                        env={
                            **os.environ,
                            "GITHUB_OUTPUT": str(out),
                            "INPUT_NAME": input_name,
                            "GITHUB_RUN_ATTEMPT": attempt,
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(out.read_text(encoding="utf-8"), "")

            # Artifact ID guard rejects empty, zero, leading-zero, and non-numeric values without exporting artifact_name
            for bad_id in ("", "0", "01", "-1", "abc", "12a"):
                with self.subTest(bad_id=bad_id):
                    out_chk = tmp_dir / f"chk-bad-{repr(bad_id)}.txt"
                    out_chk.write_text("", encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-c", check_step["run"]],
                        env={
                            **os.environ,
                            "GITHUB_OUTPUT": str(out_chk),
                            "UPLOADED_ID": bad_id,
                            "RESOLVED_NAME": "github-pages-1",
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0, msg=f"accepted invalid artifact ID {bad_id!r}")
                    self.assertIn("Expected positive integer artifact_id", proc.stderr)
                    self.assertEqual(out_chk.read_text(encoding="utf-8"), "")

            out_ok = tmp_dir / "chk-ok.txt"
            out_ok.write_text("", encoding="utf-8")
            proc = subprocess.run(
                ["bash", "-c", check_step["run"]],
                env={
                    **os.environ,
                    "GITHUB_OUTPUT": str(out_ok),
                    "UPLOADED_ID": "987654",
                    "RESOLVED_NAME": "github-pages-1",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(out_ok.read_text(encoding="utf-8"), "artifact_name=github-pages-1\n")

    def test_split_job_contract_covers_full_and_deploy_only_reruns(self) -> None:
        upload_action = yaml.safe_load(UPLOAD_PAGES_ACTION.read_text(encoding="utf-8"))
        deploy_action = yaml.safe_load(DEPLOY_PAGES_ACTION.read_text(encoding="utf-8"))

        def eval_expr(expr: str, ctx: dict) -> str:
            expr = expr.strip()
            if "||" in expr:
                for part in expr.split("||"):
                    val = eval_expr(part, ctx)
                    if val:
                        return val
                return ""
            m_fmt = re.fullmatch(r"format\('([^']+)'\s*,\s*([^)]+)\)", expr)
            if m_fmt:
                return m_fmt.group(1).format(eval_expr(m_fmt.group(2), ctx))
            if expr.startswith("'") and expr.endswith("'"):
                return expr[1:-1]
            cur: object = ctx
            for key in expr.split("."):
                cur = cur.get(key, "") if isinstance(cur, dict) else ""
            return "" if cur is None else str(cur)

        def eval_template(template: str, ctx: dict) -> str:
            return re.sub(
                r"\$\{\{\s*(.*?)\s*\}\}",
                lambda m: eval_expr(m.group(1), ctx),
                template,
            )

        def run_producer(attempt: int, upload_enabled: bool = True) -> dict[str, str]:
            if not upload_enabled:
                return {"pages-artifact-id": "", "pages-artifact-name": ""}
            ctx = {"github": {"run_attempt": str(attempt)}, "inputs": {}, "steps": {}}
            default_name = eval_template(upload_action["inputs"]["name"]["default"], ctx)
            resolve_step, upload_step, check_step = upload_action["runs"]["steps"]
            with tempfile.TemporaryDirectory() as tmp:
                out_resolve = Path(tmp) / "resolve.txt"
                out_resolve.write_text("", encoding="utf-8")
                proc = subprocess.run(
                    ["bash", "-c", resolve_step["run"]],
                    env={
                        **os.environ,
                        "GITHUB_OUTPUT": str(out_resolve),
                        "INPUT_NAME": eval_template(resolve_step["env"]["INPUT_NAME"], {**ctx, "inputs": {"name": default_name}}),
                        "GITHUB_RUN_ATTEMPT": str(attempt),
                    },
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(proc.returncode, 0)
                resolved_name = dict(
                    line.split("=", 1) for line in out_resolve.read_text(encoding="utf-8").splitlines()
                )["artifact_name"]
                ctx["steps"] = {
                    "resolve_name": {"outputs": {"artifact_name": resolved_name}},
                    "upload": {"outputs": {"artifact_id": str(1000 + attempt)}},
                }
                uploaded_name = eval_template(upload_step["with"]["name"], ctx)
                out_verify = Path(tmp) / "verify.txt"
                out_verify.write_text("", encoding="utf-8")
                proc_verify = subprocess.run(
                    ["bash", "-c", check_step["run"]],
                    env={
                        **os.environ,
                        "GITHUB_OUTPUT": str(out_verify),
                        "UPLOADED_ID": eval_template(check_step["env"]["UPLOADED_ID"], ctx),
                        "RESOLVED_NAME": eval_template(check_step["env"]["RESOLVED_NAME"], ctx),
                    },
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(proc_verify.returncode, 0)
                verified_name = dict(
                    line.split("=", 1) for line in out_verify.read_text(encoding="utf-8").splitlines()
                )["artifact_name"]
            ctx["steps"]["verify_upload"] = {"outputs": {"artifact_name": verified_name}}
            return {
                "uploaded_name": uploaded_name,
                "pages-artifact-id": eval_template(upload_action["outputs"]["artifact_id"]["value"], ctx),
                "pages-artifact-name": eval_template(upload_action["outputs"]["artifact_name"]["value"], ctx),
            }

        def run_deploy(attempt: int, producer_outputs: dict[str, str], *, pass_producer_name: bool = True) -> tuple[bool, list[str]]:
            if not (producer_outputs["pages-artifact-id"] and producer_outputs["pages-artifact-name"]):
                return False, []
            ctx_job = {
                "github": {"run_attempt": str(attempt)},
                "needs": {"producer": {"outputs": producer_outputs}},
            }
            if pass_producer_name:
                passed_name = eval_template("${{ needs.producer.outputs.pages-artifact-name }}", ctx_job)
            else:
                passed_name = eval_template(deploy_action["inputs"]["artifact_name"]["default"], ctx_job)
            ctx_action = {
                "github": {"run_attempt": str(attempt)},
                "inputs": {"artifact_name": passed_name},
            }
            first, _, retry, _ = deploy_action["runs"]["steps"]
            return True, [
                eval_template(first["with"]["artifact_name"], ctx_action),
                eval_template(retry["with"]["artifact_name"], ctx_action),
            ]

        # 1. Initial attempt (attempt 1)
        attempt1 = run_producer(1)
        self.assertEqual(attempt1["uploaded_name"], "github-pages-1")
        self.assertEqual(attempt1["pages-artifact-name"], "github-pages-1")
        ran, deployed_names = run_deploy(1, attempt1)
        self.assertTrue(ran)
        self.assertEqual(deployed_names, ["github-pages-1", "github-pages-1"])

        # 2. Full rerun (Re-run all jobs at attempt 2): producer uploads a fresh artifact name
        attempt2_full = run_producer(2)
        self.assertEqual(attempt2_full["uploaded_name"], "github-pages-2")
        self.assertNotEqual(attempt2_full["uploaded_name"], attempt1["uploaded_name"])
        ran, deployed_names = run_deploy(2, attempt2_full)
        self.assertTrue(ran)
        self.assertEqual(deployed_names, ["github-pages-2", "github-pages-2"])

        # 3. Deploy-only rerun (Re-run failed jobs at attempt 2): producer outputs stay at attempt 1
        ran, deployed_names = run_deploy(2, attempt1, pass_producer_name=True)
        self.assertTrue(ran)
        self.assertEqual(
            deployed_names,
            [attempt1["uploaded_name"], attempt1["uploaded_name"]],
        )

        # Contrast: recomputing run_attempt in deploy breaks deploy-only reruns
        _, broken_names = run_deploy(2, attempt1, pass_producer_name=False)
        self.assertEqual(broken_names, ["github-pages-2", "github-pages-2"])
        self.assertNotEqual(broken_names[0], attempt1["uploaded_name"])

        # 4. Skipped upload (for example, PR run without publish-pages) skips deploy cleanly
        skipped = run_producer(1, upload_enabled=False)
        ran, deployed_names = run_deploy(1, skipped)
        self.assertFalse(ran)
        self.assertEqual(deployed_names, [])

    def test_readme_documents_split_job_upload_and_deploy_rerun_contract(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(".github/actions/upload-pages-artifact", readme)
        self.assertIn("Full rerun", readme)
        self.assertIn("Deployment-only rerun", readme)


if __name__ == "__main__":
    unittest.main()
