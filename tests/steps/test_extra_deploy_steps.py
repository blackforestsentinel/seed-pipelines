"""Tests für die eigenen Deploy-Schritte (extraDeploySteps in templates/web-app.yml), nur Standardbibliothek.

Vom Repo-Root: python3 -m unittest discover -s tests/steps -p "test_*.py"

Zwei Teile: die Prüfung der Form im Build-Job (Python im Schritt „Eigene Deploy-Schritte prüfen“) und
die Einbindung des Jobs extra in deploy_<env>. Die Einbindung ist die Sicherheitsaussage der README:
eigener Job, Service Connection der Umgebung, nie im PR-Lauf. Ob Azure DevOps das YAML so auflöst,
zeigt die Vorschau (tests/preview/extra-deploy-steps.yml).
"""

import unittest

import embedded

TEMPLATE = "templates/web-app.yml"
WEB_APP = (embedded.ROOT / TEMPLATE).read_text(encoding="utf-8")
steps = embedded.load(TEMPLATE, "extra-deploy-steps")

VALID = {"displayName": "Container App umstellen", "script": "az containerapp update --image \"$image\""}


def position(text, start=0):
    index = WEB_APP.find(text, start)
    if index < 0:
        raise AssertionError(f"web-app.yml enthält {text!r} nicht")
    return index


def extra_job():
    """Der Job extra: von seiner Bedingung bis zum Ende der Datei (er ist der letzte Job der Stage)."""
    start = position("- ${{ if gt(length(parameters.extraDeploySteps), 0) }}:\n                  - deployment: extra")
    return WEB_APP[start:]


class CheckTests(unittest.TestCase):
    def test_valid_steps_and_artifacts(self):
        self.assertEqual(steps.check([VALID], []), [])
        self.assertEqual(steps.check([VALID, dict(VALID, timeoutInMinutes=15)], ["preview-image", "data_1.0"]), [])
        # convertToJson liefert Zahlen je nach Schreibweise im YAML als Zahl oder Text.
        self.assertEqual(steps.check([dict(VALID, timeoutInMinutes="20")], []), [])

    def test_nothing_given(self):
        self.assertEqual(steps.check([], []), [])

    def test_not_a_list(self):
        self.assertEqual(len(steps.check("az group list", [])), 1)
        self.assertIn("eine Liste", steps.check({"script": "x"}, [])[0])
        self.assertIn("extraDeployArtifacts: eine Liste", steps.check([VALID], "preview-image")[0])

    def test_step_must_be_a_mapping(self):
        errors = steps.check(["az group list"], [])
        self.assertEqual(len(errors), 1)
        self.assertIn("Eintrag 1", errors[0])

    def test_tasks_and_connections_are_rejected(self):
        # Ein Schritt im Format einer stepList: Task und eigene Service Connection gibt es nicht.
        task = {"task": "AzureCLI@2", "displayName": "x", "inputs": {"azureSubscription": "sc-andere"}}
        errors = steps.check([task], [])
        self.assertTrue(any("unbekannt inputs, task" in e for e in errors), errors)
        self.assertTrue(any("script fehlt" in e for e in errors), errors)
        for key in ("env", "condition", "azureSubscription", "bash", "checkout", "workingDirectory"):
            with self.subTest(key=key):
                errors = steps.check([dict(VALID, **{key: "x"})], [])
                self.assertEqual(len(errors), 1)
                self.assertIn(f"unbekannt {key}", errors[0])

    def test_display_name_and_script_required(self):
        self.assertIn("displayName fehlt", steps.check([{"script": "true"}], [])[0])
        self.assertIn("displayName fehlt", steps.check([dict(VALID, displayName=" ")], [])[0])
        self.assertIn("displayName fehlt", steps.check([dict(VALID, displayName="a\nb")], [])[0])
        self.assertIn("script fehlt", steps.check([{"displayName": "x"}], [])[0])
        self.assertIn("script fehlt", steps.check([dict(VALID, script="\n ")], [])[0])
        self.assertIn("script fehlt", steps.check([dict(VALID, script=["true"])], [])[0])

    def test_timeout(self):
        for timeout in (0, -1, "1.5", "zehn", True):
            with self.subTest(timeout=timeout):
                self.assertIn("timeoutInMinutes", steps.check([dict(VALID, timeoutInMinutes=timeout)], [])[0])

    def test_artifact_names(self):
        for name in ("../api", "a/b", "", " web", "a b", 7, None):
            with self.subTest(name=name):
                errors = steps.check([VALID], [name])
                self.assertEqual(len(errors), 1)
                self.assertIn("kein Artefaktname", errors[0])

    def test_artifacts_without_steps(self):
        self.assertIn("ohne extraDeploySteps", steps.check([], ["preview-image"])[0])

    def test_values_are_cleaned_for_the_log(self):
        # Der Agent führt ##vso[...] in jeder Zeile aus, auch mitten im Text.
        errors = steps.check([dict(VALID, **{"##vso[task.setvariable variable=x]1\n": "x"})], ["##vso[task.complete]"])
        self.assertEqual(len(errors), 2)
        for error in errors:
            self.assertNotIn("##vso[", error)
            self.assertNotIn("\n", error)


class WiringTests(unittest.TestCase):
    def test_parameters_are_objects_not_step_lists(self):
        # stepList ließe jeden Task zu, samt eigener Service Connection.
        for name in ("extraDeploySteps", "extraDeployArtifacts"):
            self.assertIn(f"  - name: {name}\n    type: object\n    default: []\n", WEB_APP)

    def test_check_runs_in_build_also_in_pr_runs(self):
        check = position("displayName: Eigene Deploy-Schritte prüfen")
        # Im Build-Job, früh, und außerhalb der Bedingungen für PR-Läufe.
        self.assertLess(position("displayName: project.yaml abgleichen"), check)
        self.assertLess(check, position("- template: steps/seed-versions.yml"))
        self.assertLess(check, position("  # PR-Läufe enden nach dem Build"))
        condition = ("- ${{ if or(gt(length(parameters.extraDeploySteps), 0), "
                     "gt(length(parameters.extraDeployArtifacts), 0)) }}:\n              - bash: |")
        self.assertLess(position(condition), check)
        # Die Parameter kommen als JSON über die Umgebung, nicht als Text ins Skript.
        self.assertIn("SEED_EXTRA_DEPLOY_STEPS: ${{ convertToJson(parameters.extraDeploySteps) }}", WEB_APP)
        self.assertIn("SEED_EXTRA_DEPLOY_ARTIFACTS: ${{ convertToJson(parameters.extraDeployArtifacts) }}", WEB_APP)

    def test_script_text_only_in_the_extra_job(self):
        # Der Skripttext steht genau einmal im Template, im Job extra; der Build führt ihn nie aus.
        self.assertEqual(WEB_APP.count("${{ step.script }}"), 1)
        self.assertIn("${{ step.script }}", extra_job())

    def test_job_only_outside_pr_and_validation_runs(self):
        # Alles ab dieser Bedingung entsteht in PR-Läufen und mit validationOnly nicht. Sie steht auf
        # der Ebene der Stages; was folgt, ist bis zum Ende der Datei tiefer eingerückt.
        guard = position("  - ${{ if not(or(eq(variables['Build.Reason'], 'PullRequest'), parameters.validationOnly)) }}:\n"
                         "      - ${{ each env in parameters.environments }}:")
        self.assertLess(guard, position("- deployment: extra"))
        for line in WEB_APP[guard:].splitlines()[1:]:
            self.assertTrue(not line.strip() or line.startswith("      "), line)

    def test_job_is_separate_and_after_deploy(self):
        # Eigener Job nach dem Job deploy, in derselben Stage: hinter dem letzten Schritt des App-Deploys.
        deploy = position("              - deployment: deploy\n")
        last_deploy_step = position("- template: steps/extension-package.yml")
        extra = position("                  - deployment: extra\n")
        self.assertLess(deploy, last_deploy_step)
        self.assertLess(last_deploy_step, extra)
        job = extra_job()
        self.assertIn("dependsOn: deploy\n", job)
        self.assertIn("environment: ${{ parameters.project }}-${{ env.name }}-app\n", job)
        # Keine eigene Bedingung: Standard ist succeeded(), also nur nach erfolgreichem Deploy.
        self.assertNotIn("condition:", job)
        # Die geheimen Variablen und Dateien des Jobs deploy kommen hier nicht vor.
        for secret in ("swa_token", "kudu_token", "DownloadSecureFile"):
            self.assertNotIn(secret, job)

    def test_job_has_no_checkout_and_loads_only_named_artifacts(self):
        job = extra_job()
        self.assertNotIn("checkout:", job)
        self.assertEqual(job.count("- download: current"), 2)
        self.assertIn("artifact: tfoutputs_${{ env.name }}\n", job)
        self.assertIn("- ${{ each artifact in parameters.extraDeployArtifacts }}:\n"
                      "                                - download: current\n"
                      "                                  artifact: ${{ artifact }}\n", job)

    def test_steps_get_the_connection_of_the_environment(self):
        job = extra_job()
        # Jeder eigene Schritt ist ein AzureCLI@2 des Templates; andere Tasks entstehen hier nicht.
        self.assertEqual(job.count("- task: "), 1)
        self.assertIn("- ${{ each step in parameters.extraDeploySteps }}:\n"
                      "                                - task: AzureCLI@2\n", job)
        self.assertIn("azureSubscription: ${{ coalesce(env.serviceConnection, parameters.serviceConnection) }}\n", job)
        self.assertIn("inlineScript: |\n"
                      "                                      set -euo pipefail\n"
                      "                                      ${{ step.script }}\n", job)
        # Kein OIDC-Token der Service Connection in der Umgebung der Skripte.
        self.assertNotIn("addSpnToEnvironment", job)
        for name in ("SEED_PROJECT: ${{ parameters.project }}", "SEED_ENVIRONMENT: ${{ env.name }}",
                     "SEED_OUTPUTS_FILE: $(Pipeline.Workspace)/tfoutputs_${{ env.name }}/outputs.json",
                     "SEED_PROJECT_YAML: $(Pipeline.Workspace)/tfoutputs_${{ env.name }}/project.yaml",
                     "SEED_ARTIFACTS_DIR: $(Pipeline.Workspace)"):
            self.assertIn(name, job)

    def test_same_pool_as_the_other_jobs(self):
        self.assertIn("pool:\n"
                      "                      ${{ if eq(parameters.pool, '') }}:\n"
                      "                        vmImage: ${{ parameters.vmImage }}\n"
                      "                      ${{ else }}:\n"
                      "                        name: ${{ parameters.pool }}\n", extra_job())


if __name__ == "__main__":
    unittest.main()
