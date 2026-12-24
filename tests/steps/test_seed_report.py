"""Seed-Bericht (templates/steps/seed-report.yml): Einbindung und das bash-Skript des Schritts.

Führt genau das Skript aus dem Template aus. Braucht PyYAML (python3-yaml, wie auf den Agents) und bash.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import embedded
import yaml

STEPS = yaml.safe_load((embedded.ROOT / "templates/steps/seed-report.yml").read_text(encoding="utf-8"))["steps"]
WEB_APP = (embedded.ROOT / "templates/web-app.yml").read_text(encoding="utf-8")
READY = "##vso[task.setvariable variable=seedReportArtifact]"


class ScriptTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "project.yaml").write_text("project: my-app\n", encoding="utf-8")

    def run_step(self, **env):
        values = {"SEED_CHECKS": str(embedded.ROOT / "scripts/dotnet/checks.py"), "SEED_TEMP": str(self.root / "temp"),
                  "SEED_ATTEMPT": "1-1", "SEED_PROJECT_YAML": "project.yaml", "SEED_NUGET_PART": "fehlt.json",
                  "SEED_NPM_PART": "fehlt.json", "SEED_PIPELINES_REF": "refs/tags/v1.2.3", "TF_BUILD": "True", **env}
        # Jede Variable des Schritts setzt auch der Test; eine neue fiele hier auf.
        self.assertEqual(set(STEPS[0]["env"]), set(values) - {"TF_BUILD"})
        result = subprocess.run(["bash", "-c", STEPS[0]["bash"]], cwd=self.root, env={**os.environ, **values},
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_report_without_any_part(self):
        out = self.run_step()
        self.assertIn(READY + "seed-report\n", out)
        report = json.loads((self.root / "temp/seed-report/seed-report.json").read_text(encoding="utf-8"))
        self.assertEqual((report["project"], report["versions"]["pipelines"]), ("my-app", "v1.2.3"))
        self.assertEqual(report["build"], {"nuget": "failed", "npm": "none", "findings": []})

    def test_new_name_for_another_attempt(self):
        # Ein Artefaktname gilt je Lauf nur einmal; mit demselben Namen scheiterte der zweite Versuch.
        self.assertIn(READY + "seed-report-1-2\n", self.run_step(SEED_ATTEMPT="1-2"))
        self.assertIn(READY + "seed-report-2-1\n", self.run_step(SEED_ATTEMPT="2-1"))

    def test_broken_script_does_not_fail(self):
        for text in ("raise SystemExit(1)", "kein python (", None):
            with self.subTest(text=text):
                script = self.root / "broken.py"
                script.unlink(missing_ok=True)
                if text:
                    script.write_text(text, encoding="utf-8")
                out = self.run_step(SEED_CHECKS=str(script))
                self.assertNotIn(READY, out)
                self.assertIn("das Artefakt entfällt", out)

    def test_old_report_is_not_published(self):
        old = self.root / "temp/seed-report/seed-report.json"
        old.parent.mkdir(parents=True)
        old.write_text("{}", encoding="utf-8")
        self.assertNotIn(READY, self.run_step(SEED_CHECKS="fehlt.py"))


class WiringTests(unittest.TestCase):
    def test_steps_run_after_failure_and_keep_the_result(self):
        script, publish = STEPS
        self.assertEqual(script["condition"], "succeededOrFailed()")
        self.assertEqual(publish["condition"], "and(succeededOrFailed(), ne(variables['seedReportArtifact'], ''))")
        self.assertTrue(script["continueOnError"] and publish["continueOnError"])
        self.assertEqual((publish["publish"], publish["artifact"]), ("$(Agent.TempDirectory)/seed-report", "$(seedReportArtifact)"))

    def test_only_on_main_and_between_checks_and_build(self):
        step = WEB_APP.index("- template: steps/seed-report.yml")
        self.assertLess(WEB_APP.index("- template: steps/npm-checks.yml"), step)
        self.assertLess(step, WEB_APP.index("displayName: dotnet build"))
        condition = WEB_APP[:step].rstrip().splitlines()[-1].strip()
        self.assertEqual(condition, "- ${{ if and(eq(variables['Build.SourceBranch'], 'refs/heads/main'), "
                                    "not(or(eq(variables['Build.Reason'], 'PullRequest'), parameters.validationOnly))) }}:")

    def test_parts_come_from_the_checks(self):
        for name, template in (("nugetPart", "dotnet-checks"), ("npmPart", "npm-checks")):
            file = f"$(Agent.TempDirectory)/seed-report-{template.removesuffix('-checks').replace('dotnet', 'nuget')}.json"
            self.assertIn(f"{name}: {file}\n", WEB_APP)
            self.assertIn(f"reportFile: {file}\n", WEB_APP)
            steps = (embedded.ROOT / f"templates/steps/{template}.yml").read_text(encoding="utf-8")
            self.assertIn('set -- "$@" --report-file "$SEED_REPORT_FILE"', steps)
            self.assertIn("SEED_REPORT_FILE: ${{ parameters.reportFile }}", steps)


if __name__ == "__main__":
    unittest.main()
