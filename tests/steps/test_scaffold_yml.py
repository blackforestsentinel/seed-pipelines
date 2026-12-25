"""templates/scaffold.yml und seine Schritte, nur Standardbibliothek (PyYAML, wenn vorhanden).

Ersetzt keinen Lauf, hält aber fest, was die Sicherheit des Scaffolds trägt: die Reihenfolge aus
dem Plan (prüfen, Identität, Template, Terraform, verify, berechtigen), Eingaben nur über die
Umgebung, kein PAT-Modus mehr, und die Terraform-Werte aus der Umgebung (steps/scaffold-config.yml).
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import embedded

SCAFFOLD = (embedded.ROOT / "templates/scaffold.yml").read_text(encoding="utf-8")
CONFIG = "templates/steps/scaffold-config.yml"

try:
    import yaml
except ImportError:  # pragma: no cover - auf den Agents und in der CI vorhanden
    yaml = None


def position(text, start=0):
    index = SCAFFOLD.find(text, start)
    if index < 0:
        raise AssertionError(f"scaffold.yml enthält {text!r} nicht")
    return index


class OrderTests(unittest.TestCase):
    def test_reihenfolge_bei_new(self):
        new = position("# --- new (und createProject mit servicePrincipal)")
        steps = ["displayName: Projektidentitäten je Umgebung anlegen", "displayName: seed-template ins Repo",
                 "displayName: terraform apply", "displayName: Federated Credential",
                 "displayName: main prüfen", "displayName: Pipeline berechtigen und ersten Lauf starten"]
        positions = [position(step, new) for step in steps]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(position("displayName: Zielprojekt, Person und Repo prüfen"), new)
        self.assertLess(position("displayName: Namen prüfen und eintragen"), new)

    def test_create_project_erst_der_name_dann_das_projekt(self):
        start = position("# --- createProject: Projekt anlegen")
        block = SCAFFOLD[start:position("# Name in die Registry", start)]
        names = [block.index(f"displayName: {name}") for name in (
            "Namen vormerken", "Azure-DevOps-Projekt anlegen", "Vormerkung zurücknehmen", "Repo für den nächsten Lauf freigeben")]
        self.assertEqual(names, sorted(names))
        # Vormerken prüft auch im dryRun; nur das Zurücknehmen entfällt dort.
        self.assertNotIn("parameters.dryRun) }}:", block[:names[0]])
        self.assertIn('if [ "$SEED_DRY_RUN" = true ]; then args+=(--dry-run); fi', block[names[0]:names[1]])
        self.assertIn("${{ if not(parameters.dryRun) }}:", block[names[1]:names[2]])
        self.assertIn("condition: and(failed(), eq(variables['seedCreationRefused'], 'true'))", block[names[2]:names[3]])
        self.assertLess(position("displayName: Abgegebenes Projekt erkennen"), start)

    def test_kennung_nur_ueber_env_und_nur_bei_create_project(self):
        uses = [m.start() for m in re.finditer(r"\$\(seedCreationToken\)", SCAFFOLD)]
        self.assertEqual(len(uses), 4)
        for use in uses:
            self.assertRegex(SCAFFOLD[SCAFFOLD.rfind("\n", 0, use):use], r"^\n +SEED_CREATION_TOKEN: $")
            self.assertGreater(SCAFFOLD.rfind("eq(parameters.mode, 'createProject')", 0, use), 0)

    def test_terraform_berechtigt_nicht_selbst(self):
        config = (embedded.ROOT / CONFIG).read_text(encoding="utf-8")
        self.assertIn('"authorize_service_connections": false', config)
        self.assertIn('"create_project": false', config)
        self.assertIn('"create_service_connection": true', config)
        self.assertIn('"requester_can_approve": ${{ lower(parameters.requesterCanApprove) }}', config)
        self.assertIn('"create_resource_groups": false', config)

    def test_service_connection_je_umgebung(self):
        config = (embedded.ROOT / CONFIG).read_text(encoding="utf-8")
        self.assertRegex(config, r"environment_service_connections +=  ?var\.project\.environment_service_connections")
        self.assertIn('output "workload_identity_federation"', config)
        self.assertIn('output "service_connection_ids"', config)
        # Die einzelne Service Connection gibt es im Scaffold nicht mehr.
        self.assertNotIn("service_connection_identity =", config)
        self.assertNotIn('"service_connection":', config)
        self.assertNotIn("workload_identity_federation_issuer", SCAFFOLD)
        self.assertIn("terraform output -json workload_identity_federation", SCAFFOLD)
        self.assertNotIn('"sc-$SEED_NAME"', SCAFFOLD)

    def test_environment_targets_ueberall_wo_umgebungen_geprueft_werden(self):
        self.assertIn("  - name: environmentTargets\n    type: object\n    default: {}\n", SCAFFOLD)
        # check (vor allem anderen), prepare, reserve und beide Aufrufe von identity
        self.assertEqual(SCAFFOLD.count("--environment-targets-json \"$SEED_ENVIRONMENT_TARGETS\""), 5)
        self.assertEqual(SCAFFOLD.count("SEED_ENVIRONMENT_TARGETS: ${{ convertToJson(parameters.environmentTargets) }}"), 5)
        check = position("displayName: Zielprojekt, Person und Repo prüfen")
        self.assertLess(position("--environment-targets-json"), check)

    def test_federate_je_umgebung(self):
        self.assertEqual(SCAFFOLD.count("--environments-json \"$SEED_ENVIRONMENTS\" --federation-json \"$SEED_FEDERATION\""), 2)
        self.assertEqual(SCAFFOLD.count("SEED_FEDERATION: $(seedFederation)"), 2)

    def test_zielrepo_nur_referenziert(self):
        index = position("- checkout: git://")
        self.assertIn("condition: false", SCAFFOLD[index:index + 300])
        self.assertNotIn("persistCredentials", SCAFFOLD)

    def test_pat_bricht_ab(self):
        self.assertIn("values: [jobToken, servicePrincipal, pat]", SCAFFOLD)
        self.assertIn("pat gibt es ab v0.20.0 nicht mehr", SCAFFOLD)
        self.assertNotIn("SeedScaffoldPat", SCAFFOLD)

    def test_versionen(self):
        for name, version in (("terraformModuleVersion", "v0.23.0"), ("pipelinesVersion", "v0.27.0"), ("templateRef", "v0.24.0")):
            with self.subTest(name=name):
                self.assertIn(f"  - name: {name}\n    type: string\n    default: {version}\n", SCAFFOLD)


@unittest.skipUnless(yaml, "PyYAML fehlt")
class InputTests(unittest.TestCase):
    """Eingaben der startenden Person nie als Text in einem Skript, nur in env."""

    INPUTS = ("parameters.name", "parameters.adoProject", "parameters.repository", "parameters.approvers",
              "parameters.environments", "parameters.environmentTargets", "parameters.templateRef",
              "parameters.templateUrl", "parameters.operationId", "parameters.policyPath", "parameters.minReviewers")

    def scripts(self, node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("bash", "pwsh", "script", "inlineScript") and isinstance(value, str):
                    yield value
                else:
                    yield from self.scripts(value)
        elif isinstance(node, list):
            for item in node:
                yield from self.scripts(item)

    def test_keine_eingaben_in_skripten(self):
        for path in ("templates/scaffold.yml", "templates/steps/scaffold-token.yml"):
            document = yaml.safe_load((embedded.ROOT / path).read_text(encoding="utf-8"))
            for script in self.scripts(document):
                for name in self.INPUTS:
                    self.assertNotIn(name, script, f"{path}: {name} im Skript")

    def test_yaml_lesbar(self):
        for path in ("templates/scaffold.yml", "templates/steps/scaffold-config.yml", "templates/steps/scaffold-token.yml",
                     "scaffold/central-pipelines.yml"):
            with self.subTest(path=path):
                self.assertIsNotNone(yaml.safe_load((embedded.ROOT / path).read_text(encoding="utf-8")))


IDENTITIES = {
    "dev": {"clientId": "c-dev", "principalId": "p-dev", "subscriptionId": "s-dev", "subscriptionName": "Abo Dev"},
    "prod": {"clientId": "c-prod", "principalId": "p-prod", "subscriptionId": "s-prod", "subscriptionName": "Abo Prod"},
}


class TfvarsTests(unittest.TestCase):
    def setUp(self):
        self.tfvars = embedded.load(CONFIG, "scaffold-tfvars")
        self.static = {"project": {"name": "kundenportal", "create_project": False, "environments": ["dev", "prod"]}}
        self.env = {
            "SEED_PROJECT_NAME": "Projekt-0042", "SEED_REPOSITORY": "kundenportal", "SEED_TENANT_ID": "t",
            "SEED_ENVIRONMENT_IDENTITIES": json.dumps(IDENTITIES), "SEED_REQUESTER_EMAIL": "erika@example.org",
        }

    def test_werte_aus_der_umgebung(self):
        project = self.tfvars.merge(self.static, self.env)["project"]
        self.assertEqual(project["ado_project"], "Projekt-0042")
        self.assertEqual(project["repository"], "kundenportal")
        self.assertEqual(project["environment_service_connections"], {
            "dev": {"name": "sc-kundenportal-dev", "identity": {
                "tenant_id": "t", "subscription_id": "s-dev", "subscription_name": "Abo Dev", "client_id": "c-dev"}},
            "prod": {"name": "sc-kundenportal-prod", "identity": {
                "tenant_id": "t", "subscription_id": "s-prod", "subscription_name": "Abo Prod", "client_id": "c-prod"}},
        })
        self.assertEqual(list(project["environment_service_connections"]), ["dev", "prod"])
        self.assertNotIn("service_connection_identity", project)
        self.assertEqual(project["contributors"], ["erika@example.org"])
        self.assertFalse(project["create_project"])

    def test_fehlender_schritt(self):
        self.env["SEED_ENVIRONMENT_IDENTITIES"] = "$(seedEnvironmentIdentities)"
        with self.assertRaisesRegex(ValueError, "SEED_ENVIRONMENT_IDENTITIES"):
            self.tfvars.merge(self.static, self.env)

    def test_identitaet_einer_umgebung_fehlt(self):
        self.env["SEED_ENVIRONMENT_IDENTITIES"] = json.dumps({"dev": IDENTITIES["dev"]})
        with self.assertRaisesRegex(ValueError, "Umgebung prod"):
            self.tfvars.merge(self.static, self.env)

    def test_kein_json(self):
        self.env["SEED_ENVIRONMENT_IDENTITIES"] = "{kaputt"
        with self.assertRaisesRegex(ValueError, "kein JSON"):
            self.tfvars.merge(self.static, self.env)

    def test_ohne_mailadresse_keine_contributors(self):
        self.env["SEED_REQUESTER_EMAIL"] = "$(Build.RequestedForEmail)"
        self.assertEqual(self.tfvars.merge(self.static, self.env)["project"]["contributors"], [])

    def test_schon_mitglied_keine_contributors(self):
        # Vorhandenes Projekt: check hat die Mitgliedschaft bestätigt. Das Opt-in darf keine
        # Mitglieder aufnehmen, und azuredevops_group_membership riefe das Hinzufügen trotzdem auf.
        self.env["SEED_REQUESTER_IS_MEMBER"] = "true"
        self.assertEqual(self.tfvars.merge(self.static, self.env)["project"]["contributors"], [])

    def test_neues_projekt_nimmt_person_auf(self):
        # createProject: check setzt false, das Scaffold ist im neuen Projekt Projektadministrator.
        # Ohne die Variable (nicht gesetzt) bleibt es beim Aufnehmen wie bisher.
        for value in ("false", "$(seedRequesterIsMember)", ""):
            with self.subTest(value=value):
                self.env["SEED_REQUESTER_IS_MEMBER"] = value
                self.assertEqual(self.tfvars.merge(self.static, self.env)["project"]["contributors"], ["erika@example.org"])

    def test_variable_aus_check(self):
        config = (embedded.ROOT / CONFIG).read_text(encoding="utf-8")
        self.assertIn("SEED_REQUESTER_IS_MEMBER: $(seedRequesterIsMember)", config)


def bash():
    """bash von Git unter Windows (nicht das von WSL), sonst das erste auf PATH."""
    git = shutil.which("git")
    if os.name == "nt" and git:
        for candidate in (Path(git).parents[1] / "bin" / "bash.exe", Path(git).parents[1] / "usr" / "bin" / "bash.exe"):
            if candidate.exists():
                return str(candidate)
    return shutil.which("bash")


MEMBERSHIP = "module.project.azuredevops_group_membership.contributors[0]"
FAKE_TERRAFORM = """#!/usr/bin/env bash
case "$1 $2" in
  "state list")
    if [ -f "$FAKE_DIR/state" ]; then cat "$FAKE_DIR/state"; else echo "No state file was found!" >&2; exit 1; fi ;;
  "state rm") echo "$3" >> "$FAKE_DIR/removed" ;;
  *) echo "unerwartet: $*" >&2; exit 1 ;;
esac
"""


@unittest.skipUnless(bash(), "bash fehlt")
class MembershipStateTests(unittest.TestCase):
    """Vor apply: Eine Mitgliedschaft aus früheren Läufen verlässt nur den State. Löschte apply
    die Ressource (mode add), nähme der Provider die Person aus Contributors."""

    def snippet(self):
        start = position("# Mitgliedschaft der startenden Person (README, Scaffold)")
        end = position("terraform apply -auto-approve", start)
        lines = SCAFFOLD[start:end].splitlines()
        indent = len(lines[0]) - len(lines[0].lstrip())
        return "\n".join(line[indent:] for line in lines) + "\n"

    def run_snippet(self, contributors, state):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            for name, text in (("terraform", FAKE_TERRAFORM),
                               ("python3", f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n')):
                (root / "bin" / name).write_text(text, encoding="utf-8", newline="\n")
                (root / "bin" / name).chmod(0o755)
            (root / "terraform.tfvars.json").write_text(json.dumps({"project": {"contributors": contributors}}), encoding="utf-8")
            if state is not None:
                (root / "state").write_text("".join(f"{line}\n" for line in state), encoding="utf-8", newline="\n")
            env = dict(os.environ, FAKE_DIR=root.as_posix(), PATH=str(root / "bin") + os.pathsep + os.environ.get("PATH", ""))
            result = subprocess.run([bash(), "-c", "set -euo pipefail\n" + self.snippet()], cwd=root, env=env,
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            removed = root / "removed"
            return removed.read_text(encoding="utf-8").splitlines() if removed.exists() else []

    def test_mitgliedschaft_nur_aus_dem_state(self):
        state = ["module.project.azuredevops_project_pipeline_settings.this", MEMBERSHIP,
                 "module.project.azuredevops_group_membership.project_administrators[0]"]
        self.assertEqual(self.run_snippet([], state), [MEMBERSHIP])

    def test_nichts_im_state(self):
        self.assertEqual(self.run_snippet([], ["module.project.azuredevops_build_definition.this"]), [])
        self.assertEqual(self.run_snippet([], None), [])

    def test_neues_projekt_behaelt_die_mitgliedschaft(self):
        self.assertEqual(self.run_snippet(["erika@example.org"], [MEMBERSHIP]), [])


class HardeningTests(unittest.TestCase):
    """Parameter für ein gehärtetes Scaffold; ohne sie bleibt alles beim Alten."""

    def test_standardwerte_aendern_nichts(self):
        for name, default in (("scriptSource", "seed"), ("policyPath", "''"), ("handOver", "false"), ("permitRepository", "false"),
                              ("resultArtifact", "false"), ("operationId", "''")):
            with self.subTest(name=name):
                self.assertRegex(SCAFFOLD, rf"- name: {name}\n    type: \w+\n    default: {default}\n")
        for step, condition in (("Regeln prüfen", "if ne(parameters.policyPath, '')"),
                                ("Abgegebenes Projekt erkennen", "if or(parameters.handOver, eq(parameters.mode, 'createProject'))"),
                                ("Rechte im Zielprojekt abgeben", "if parameters.handOver"),
                                ("Repo für den nächsten Lauf freigeben", "if and(parameters.permitRepository"),
                                ("Ergebnis zusammenfassen", "if parameters.resultArtifact")):
            with self.subTest(step=step):
                self.assertGreater(SCAFFOLD.rfind(condition, 0, position(f"displayName: {step}")), 0)

    def test_skripte_nur_ueber_seed_root(self):
        self.assertNotIn("$(Pipeline.Workspace)/seed/", SCAFFOLD)
        self.assertEqual(SCAFFOLD.count("scripts/scaffold/scaffold.py\""), SCAFFOLD.count('"$(seedRoot)/scripts/scaffold/scaffold.py"'))
        self.assertIn('"$(seedRoot)/onboarding/Initialize-SeedProject.ps1"', SCAFFOLD)

    def test_mit_self_kein_checkout_der_ressource(self):
        choice = position("${{ if eq(parameters.scriptSource, 'self') }}:\n              - checkout: self\n                path: self\n")
        self.assertIn("- ${{ else }}:\n              - checkout: seed\n", SCAFFOLD[choice:choice + 400])
        self.assertEqual(SCAFFOLD.count("checkout: seed\n"), 1)
        # Auch die eingebundenen Schritte dürfen die Ressource nicht brauchen.
        for name in re.findall(r"- template: (steps/[\w-]+\.yml)", SCAFFOLD):
            with self.subTest(name=name):
                self.assertNotIn("Workspace)/seed", (embedded.ROOT / "templates" / name).read_text(encoding="utf-8"))

    def test_regeln_vor_jeder_aenderung(self):
        policy = position("displayName: Regeln prüfen")
        for later in ("displayName: Abgegebenes Projekt erkennen", "displayName: Zielprojekt, Person und Repo prüfen", " create-project ", " reserve "):
            with self.subTest(later=later):
                self.assertLess(policy, position(later))
        self.assertLess(position("displayName: Abgegebenes Projekt erkennen"), position("displayName: Zielprojekt, Person und Repo prüfen"))

    def test_lock_datei_nur_mit_kopie_im_eigenen_repo(self):
        step = SCAFFOLD[position("displayName: Ergebnis zusammenfassen"):position("displayName: Artefakt scaffold-result")]
        self.assertIn("${{ if and(eq(parameters.scriptSource, 'self'), eq(parameters.scriptPath, 'seed')) }}:\n"
                      "                    SEED_LOCK_FILE: $(Pipeline.Workspace)/self/seed.lock.json\n", step)
        self.assertEqual(SCAFFOLD.count("SEED_LOCK_FILE"), 1)

    def test_abgabe_zuletzt_bei_new(self):
        hand_over = position("displayName: Rechte im Zielprojekt abgeben")
        self.assertLess(position("displayName: Pipeline berechtigen und ersten Lauf starten"), hand_over)
        rest = SCAFFOLD[hand_over:position("# ---", hand_over)]
        # Danach nur noch der Vermerk in der Registry, auch wenn etwas übrig blieb.
        self.assertEqual(re.findall(r"displayName: (.+)", rest), ["Rechte im Zielprojekt abgeben", "Abgabe festhalten"])
        self.assertIn("in(variables['seedHandOver'], 'done', 'partial')", rest)

    def test_ergebnis_auch_nach_einem_abbruch(self):
        rest = SCAFFOLD[position("# --- Ergebnis für Programme"):]
        self.assertEqual(re.findall(r"condition: (.+)", rest), ["always()", "and(always(), ne(variables['seedResultArtifact'], ''))"])
        # Der Abbruch wartet höchstens fünf Minuten auf Schritte mit always().
        self.assertEqual(re.findall(r"timeoutInMinutes: (\d+)", rest), ["2", "5"])
        # Sonst läuft nach einem Abbruch nichts mehr, schon gar nichts, das etwas ändert.
        self.assertNotIn("always()", SCAFFOLD[:position("# --- Ergebnis für Programme")])
        self.assertIn("SEED_CREATED_BY_SCAFFOLD: $(seedCreatedByScaffold)", rest)

    def test_belegte_werte_kann_beim_start_niemand_vorgeben(self):
        first = SCAFFOLD[position("        steps:\n"):position("displayName: Name prüfen")]
        self.assertEqual(first.count("- bash: |"), 1)
        for name in ("seedCreatedByScaffold", "seedHandOver"):
            self.assertLess(first.index(f'echo "##vso[task.setvariable variable={name}]"'), first.index("exit 1"))

    def test_abgabe_kennt_die_werte_des_laufs(self):
        end = position("displayName: Rechte im Zielprojekt abgeben")
        step = SCAFFOLD[SCAFFOLD.rfind("- bash: |", 0, end):position("displayName: Abgabe festhalten")]
        for option, variable, value in (("name", "SEED_NAME", "parameters.name"),
                                        ("environments-json", "SEED_ENVIRONMENTS", "convertToJson(parameters.environments)"),
                                        ("project-administrators-json", "SEED_PROJECT_ADMINISTRATORS", "convertToJson(parameters.projectAdministrators)")):
            with self.subTest(option=option):
                self.assertIn(f'--{option} "${variable}"', step)
                self.assertIn(f"{variable}: ${{{{ {value} }}}}\n", step)

    @unittest.skipUnless(shutil.which("bash"), "ohne bash")
    def test_vorgangskennung(self):
        start = position("if [[ ! \"$SEED_OPERATION_ID\"")
        script = SCAFFOLD[start:position("displayName: Vorgangskennung prüfen")]
        for value, code in (("01JGABCDEFGHJKMNPQRSTVWXYZ", 0), ("01JGABCDEFGHJKMNPQRSTVWXY", 1), ("01JG$(id)", 1), ("01JGABCDEFGHJKMNPQRSTVWXYZ\nx", 1)):
            with self.subTest(value=value):
                result = subprocess.run(["bash", "-c", script], env={**os.environ, "SEED_OPERATION_ID": value}, capture_output=True, text=True)
                self.assertEqual(result.returncode, code, result.stdout)
                if code:
                    self.assertNotIn(value, result.stdout)


if __name__ == "__main__":
    unittest.main()
