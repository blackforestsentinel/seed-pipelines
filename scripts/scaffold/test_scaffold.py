"""Tests für scaffold.py, nur Standardbibliothek.

Vom Repo-Root: python3 -m unittest discover -s scripts -p "test_*.py"
"""

import contextlib
import datetime
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

# Laden über den Pfad: Bei der Suche ab scripts/ heißt das Paket dieses Ordners schon „scaffold“.
_spec = importlib.util.spec_from_file_location("seed_scaffold", Path(__file__).with_name("scaffold.py"))
scaffold = importlib.util.module_from_spec(_spec)
sys.modules["seed_scaffold"] = scaffold
_spec.loader.exec_module(scaffold)

# Fehler sind hier gewollt; ohne TF_BUILD erscheinen sie nicht als Annotation im Lauf.
os.environ.pop("TF_BUILD", None)

ORG = "https://dev.azure.com/org"
VSSPS = "https://vssps.dev.azure.com/org"
CENTRAL = "c0000000-0000-0000-0000-000000000000"
TARGET = "t0000000-0000-0000-0000-000000000000"
PERSON = "p0000000-0000-0000-0000-000000000000"
CONTRIBUTORS = {"identityType": "Microsoft.TeamFoundation.Identity", "identifier": "S-1-9-contributors"}
OTHER_GROUP = {"identityType": "Microsoft.TeamFoundation.Identity", "identifier": "S-1-9-other"}


class FakeAzureDevOps(scaffold.AzureDevOps):
    """Antworten je (Methode, URL ohne Abfrage-Teil); fehlende GETs gelten als nicht vorhanden."""

    def __init__(self, routes: dict) -> None:
        super().__init__(ORG, "token")
        self.routes = routes
        self.calls = []

    def request(self, method, url, body=None, missing_ok=False):
        self.calls.append((method, url, body))
        path = url.split("?")[0]
        for (m, prefix), answer in self.routes.items():
            if m == method and (path == prefix or (prefix.endswith("*") and path.startswith(prefix[:-1]))):
                result = answer(url, body) if callable(answer) else answer
                if result is None and not missing_ok:
                    scaffold.fail(f"404 {path}")
                return result
        if missing_ok:
            return None
        scaffold.fail(f"unerwartet: {method} {path}")


def endpoints(*items):
    return lambda url, body: {"value": [e for e in items if f"endpointNames={e['name']}" in url]}


def tree(*paths, folders=()):
    return {"value": [{"path": "/", "isFolder": True}] + [{"path": p} for p in paths]
            + [{"path": f, "isFolder": True} for f in folders]}


def base_routes(member_of=(CONTRIBUTORS,), repo=None, target_endpoints=(), items=None, commits=()):
    repo = repo if repo is not None else {"id": "r1", "name": "kundenportal", "defaultBranch": "refs/heads/main"}
    items = items if items is not None else tree("/README.md")
    central_endpoints = ({"id": "e-azure", "name": "sc-seed"}, {"id": "e-github", "name": "github-example"})
    return {
        ("GET", f"{ORG}/_apis/projects/Projekt-0042"): {"id": TARGET, "name": "Projekt-0042"},
        ("GET", f"{ORG}/_apis/projects/{TARGET}"): {"id": TARGET, "name": "Projekt-0042"},
        ("GET", f"{VSSPS}/_apis/identities"): lambda url, body: (
            {"value": [{"descriptor": "user", "memberOf": list(member_of), "providerDisplayName": "Erika"}]}
            if "identityIds=" in url else
            {"value": [{"isContainer": True, "providerDisplayName": "[Projekt-0042]\\Contributors", "descriptor": CONTRIBUTORS}]}),
        ("GET", f"{ORG}/{TARGET}/_apis/git/repositories/kundenportal"): repo or None,
        ("GET", f"{ORG}/{TARGET}/_apis/git/repositories/r1/items"): items,
        ("GET", f"{ORG}/{TARGET}/_apis/git/repositories/r1/commits"): {"value": list(commits)},
        ("GET", f"{ORG}/{CENTRAL}/_apis/serviceendpoint/endpoints"): endpoints(*central_endpoints),
        ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): endpoints(*target_endpoints),
    }


def options(**overrides):
    values = dict(name="kundenportal", mode="new", ado_project="Projekt-0042", repository="kundenportal",
                  allowed_projects=r"Projekt-\d{4}", member_group="Contributors", requester_id=PERSON,
                  connections=["github-example"], environments=["dev", "prod"])
    values.update(overrides)
    return scaffold.CheckOptions(**values)


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = function(*args)
    return result, out.getvalue()


def late(answer, reads, before=None):
    """Eine Antwort, die Azure DevOps erst beim reads-ten Lesen danach zeigt; vorher before. None: nie."""
    seen = []

    def read(url, body):
        seen.append(url)
        if reads is None or len(seen) <= reads:
            return before(url, body) if callable(before) else before
        return answer(url, body) if callable(answer) else answer
    return read


class CheckTest(unittest.TestCase):
    def check(self, routes, **overrides):
        return quiet(scaffold.run_check, FakeAzureDevOps(routes), options(**overrides), CENTRAL)

    def test_alles_in_ordnung(self):
        result, out = self.check(base_routes())
        self.assertEqual(result, 0)
        self.assertIn("Mitgliedschaft in [Projekt-0042]\\Contributors: ja", out)

    def test_mitgliedschaft_als_variable(self):
        # Mitglied (direkt oder über eine Gruppe, ExpandedUp): Terraform nimmt die Person nicht
        # auf (steps/scaffold-config.yml); im Opt-in darf das Scaffold das nicht.
        cases = {"new": base_routes(),
                 "migrate": base_routes(items=tree("/project.yaml"), commits=[{"comment": "Initial commit"}])}
        for mode, routes in cases.items():
            with self.subTest(mode=mode):
                result, out = pipeline_output(scaffold.run_check, FakeAzureDevOps(routes), options(mode=mode), CENTRAL)
                self.assertEqual(result, 0)
                self.assertEqual(variables(out, "seedRequesterIsMember"), "true")

    def test_neues_projekt_mitgliedschaft_als_variable(self):
        # Legt der Lauf das Projekt an, nimmt er die Person auf; gibt es es schon, ist sie Mitglied.
        routes = base_routes()
        routes[("GET", f"{ORG}/_apis/projects/Projekt-0099")] = None
        for project, expected in (("Projekt-0099", "false"), ("Projekt-0042", "true")):
            with self.subTest(project=project):
                result, out = pipeline_output(scaffold.run_check, FakeAzureDevOps(routes),
                                              options(mode="createProject", ado_project=project, repository=""), CENTRAL)
                self.assertEqual(result, 0)
                self.assertEqual(variables(out, "seedRequesterIsMember"), expected)

    def test_eingaben_werden_vor_jedem_aufruf_geprueft(self):
        fake = FakeAzureDevOps({})
        with self.assertRaises(scaffold.ScaffoldError) as error:
            scaffold.run_check(fake, options(name='x"; echo INJIZIERT; "', repository="a b", mode="neu"), CENTRAL)
        self.assertEqual(fake.calls, [])
        self.assertEqual(len(str(error.exception).splitlines()), 3)

    def test_projektname_ohne_steuerzeichen(self):
        with self.assertRaises(scaffold.ScaffoldError):
            self.check(base_routes(), ado_project="Projekt-0042\n##vso[task.setvariable variable=x]1")

    def test_projekt_ausserhalb_des_musters(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht vorgesehen"):
            self.check(base_routes(), allowed_projects=r"X\d{4}")

    def test_nicht_freigeschaltet(self):
        routes = base_routes()
        routes[("GET", f"{ORG}/_apis/projects/Projekt-0042")] = None
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Grant-SeedScaffoldAccess"):
            self.check(routes)

    def test_keine_mitgliedschaft(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Mitglied von"):
            self.check(base_routes(member_of=(OTHER_GROUP,)))

    def test_repo_fehlt(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "New repository"):
            self.check(base_routes(repo={}))

    def test_leeres_repo(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "leer.*Initialize"):
            self.check(base_routes(repo={"id": "r1", "name": "kundenportal"}))

    def test_service_principal_darf_fehlendes_und_leeres_repo_fuellen(self):
        for repo in ({}, {"id": "r1", "name": "kundenportal"}):
            with self.subTest(repo=repo):
                result, out = self.check(base_routes(repo=repo), auth="servicePrincipal")
                self.assertEqual(result, 0)
                self.assertIn("servicePrincipal", out)

    def test_pat_modus_bricht_mit_hinweis_ab(self):
        fake = FakeAzureDevOps({})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "ab v0.20.0 nicht mehr"):
            scaffold.run_check(fake, options(auth="pat"), CENTRAL)
        self.assertEqual(fake.calls, [])

    def test_reservierte_namen(self):
        for name in ("plans", "scaffold"):
            with self.subTest(name=name), self.assertRaisesRegex(scaffold.ScaffoldError, "reserviert"):
                self.check(base_routes(), name=name)

    def test_new_braucht_main(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "erwartet ist main"):
            self.check(base_routes(repo={"id": "r1", "name": "kundenportal", "defaultBranch": "refs/heads/master"}))

    def test_migrate_warnt_bei_anderem_default_branch(self):
        repo = {"id": "r1", "name": "kundenportal", "defaultBranch": "refs/heads/master"}
        result, out = self.check(base_routes(repo=repo), mode="migrate")
        self.assertEqual(result, 0)
        self.assertIn("Default-Branch ist refs/heads/master", out)

    def test_initialisiertes_repo_ist_in_ordnung(self):
        result, _ = self.check(base_routes(items=tree("/README.md", "/.gitignore", "/LICENSE")))
        self.assertEqual(result, 0)

    def test_bestehendes_projekt_nur_mit_migrate(self):
        for items in (tree("/README.md", "/project.yaml"), tree("/README.md", folders=("/src",))):
            with self.subTest(items=items), self.assertRaisesRegex(scaffold.ScaffoldError, "mode migrate"):
                self.check(base_routes(items=items, commits=[{"comment": "Initial commit"}]))

    def test_migrate_mit_inhalt(self):
        result, _ = self.check(base_routes(items=tree("/project.yaml"), commits=[{"comment": "Initial commit"}]), mode="migrate")
        self.assertEqual(result, 0)

    def test_erneuter_lauf_nach_dem_scaffold_commit(self):
        result, out = self.check(base_routes(items=tree("/README.md", "/project.yaml"),
                                             commits=[{"comment": "seed-scaffold: seed-template v0.19.0 eingeführt", "commitId": "a" * 40}]))
        self.assertEqual(result, 0)
        self.assertIn("schon eingeführt", out)

    def test_andere_service_connection_mit_gleichem_namen(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "andere Service Connection github-example"):
            self.check(base_routes(target_endpoints=({"id": "fremd", "name": "github-example"},)))

    def test_schon_geteilte_service_connection(self):
        result, _ = self.check(base_routes(target_endpoints=({"id": "e-github", "name": "github-example"},)))
        self.assertEqual(result, 0)

    def test_neues_projekt_noch_nicht_vorhanden(self):
        routes = base_routes()
        routes[("GET", f"{ORG}/_apis/projects/Projekt-0099")] = None
        result, out = self.check(routes, mode="createProject", ado_project="Projekt-0099", repository="")
        self.assertEqual(result, 0)
        self.assertIn("legt es an", out)

    def test_neues_projekt_ausserhalb_des_musters(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht vorgesehen"):
            self.check(base_routes(), mode="createProject", ado_project="Fremd")

    def test_neues_projekt_gibt_es_schon_ohne_mitgliedschaft(self):
        # Sonst nähme das Scaffold die Person in ein fremdes Projekt auf.
        with self.assertRaisesRegex(scaffold.ScaffoldError, "gibt es schon"):
            self.check(base_routes(member_of=(OTHER_GROUP,)), mode="createProject")

    def test_neues_projekt_gibt_es_schon_mit_mitgliedschaft(self):
        result, out = self.check(base_routes(), mode="createProject")
        self.assertEqual(result, 0)
        self.assertIn("gibt es schon", out)

    def test_umgebung_ohne_ziel_subscription_bricht_vor_jedem_aufruf_ab(self):
        fake = FakeAzureDevOps(base_routes())
        targets = {"dev": "22222222-2222-2222-2222-222222222222", "test": "44444444-4444-4444-4444-444444444444"}
        with self.assertRaisesRegex(scaffold.ScaffoldError, r"prod .*Hinterlegt sind: dev, test"):
            scaffold.run_check(fake, options(targets=targets), CENTRAL)
        self.assertEqual(fake.calls, [])

    def test_ziel_subscriptions_fuer_alle_umgebungen(self):
        targets = {"dev": "22222222-2222-2222-2222-222222222222", "prod": "44444444-4444-4444-4444-444444444444"}
        result, out = self.check(base_routes(), targets=targets)
        self.assertEqual(result, 0)
        self.assertIn("prod (44444444-4444-4444-4444-444444444444)", out)

    def test_ungueltige_umgebungen_und_ziele(self):
        for overrides in ({"environments": []}, {"environments": ["Dev"]}, {"environments": ["dev", "dev"]},
                          {"targets": {"dev": "keine-guid", "prod": "44444444-4444-4444-4444-444444444444"}}):
            fake = FakeAzureDevOps(base_routes())
            with self.subTest(overrides=overrides), self.assertRaises(scaffold.ScaffoldError):
                scaffold.run_check(fake, options(**overrides), CENTRAL)
            self.assertEqual(fake.calls, [])

    def test_service_connection_der_umgebung_belegt(self):
        foreign = {"id": "fremd", "name": "sc-kundenportal-prod", "type": "github", "authorization": {"scheme": "Token"}}
        with self.assertRaisesRegex(scaffold.ScaffoldError, "andere Service Connection sc-kundenportal-prod"):
            self.check(base_routes(target_endpoints=(foreign,)))

    def test_service_connection_der_umgebung_aus_frueherem_lauf(self):
        earlier = {"id": "e1", "name": "sc-kundenportal-dev", "type": "azurerm", "authorization": {"scheme": "WorkloadIdentityFederation"}}
        result, out = self.check(base_routes(target_endpoints=(earlier,)))
        self.assertEqual(result, 0)
        self.assertIn("sc-kundenportal-dev gibt es schon (früherer Lauf)", out)


class ShareTest(unittest.TestCase):
    def test_teilt_nur_was_fehlt_unter_demselben_namen(self):
        shared = {"sc-seed"}
        target = [{"id": "e-azure", "name": "sc-seed"}]
        routes = base_routes()

        def target_endpoints(url, body):
            return {"value": [e for e in target if f"endpointNames={e['name']}" in url]}

        def share(url, body):
            target.append({"id": url.split("/endpoints/")[1].split("?")[0], "name": body[0]["name"]})
            shared.add(body[0]["name"])
            return {}

        routes[("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints")] = target_endpoints
        routes[("PATCH", f"{ORG}/_apis/serviceendpoint/endpoints/*")] = share
        fake = FakeAzureDevOps(routes)
        result, out = quiet(scaffold.run_share, fake, CENTRAL, TARGET, ["sc-seed", "github-example"])
        self.assertEqual(result, 0)
        patches = [(url, body) for method, url, body in fake.calls if method == "PATCH"]
        self.assertEqual(len(patches), 1)
        self.assertIn("/endpoints/e-github?", patches[0][0])
        self.assertEqual(patches[0][1], [{"name": "github-example", "description": "Sentinel Seed: geteilt vom zentralen Scaffold",
                                          "projectReference": {"id": TARGET, "name": "Projekt-0042"}}])
        self.assertIn("sc-seed: schon geteilt", out)

    def test_geteilte_kommt_nach(self):
        for reads in (3, None):
            routes = base_routes()
            routes[("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints")] = late(
                {"value": [{"id": "e-github", "name": "github-example"}]}, reads, {"value": []})
            routes[("PATCH", f"{ORG}/_apis/serviceendpoint/endpoints/*")] = {}
            fake, slept = FakeAzureDevOps(routes), []
            with self.subTest(reads=reads):
                if reads:
                    # Das erste Lesen liegt vor dem Teilen.
                    self.assertEqual(quiet(scaffold.run_share, fake, CENTRAL, TARGET, ["github-example"], slept.append)[0], 0)
                    self.assertEqual(len(slept), 2)
                else:
                    with self.assertRaisesRegex(scaffold.ScaffoldError, "nach dem Teilen"):
                        quiet(scaffold.run_share, fake, CENTRAL, TARGET, ["github-example"], slept.append)
                    self.assertEqual(sum(slept), 60)
                self.assertEqual(sum(c[0] == "PATCH" for c in fake.calls), 1)

    def test_eigenes_projekt(self):
        fake = FakeAzureDevOps({})
        result, _ = quiet(scaffold.run_share, fake, CENTRAL, CENTRAL, ["sc-seed"])
        self.assertEqual((result, fake.calls), (0, []))


class FakeAz:
    """az-Aufrufe gegen einen Container im Speicher und eine Liste von Resource Groups."""

    def __init__(self, blobs=None, groups=(), race=None, unreadable=()):
        self.blobs = dict(blobs or {})
        self.groups = list(groups)
        self.race = race
        self.unreadable = set(unreadable)
        self.calls = []

    def condition(self, args, name):
        """Wie Azure Storage: --if-match gilt genau diesem Stand."""
        wanted = args[args.index("--if-match") + 1] if "--if-match" in args else None
        return wanted is None or (name in self.blobs and wanted == self.etag(name))

    def etag(self, name):
        return f'"0x{hashlib.sha256(self.blobs[name].encode()).hexdigest()[:12]}"'

    def __call__(self, args):
        self.calls.append(args)
        value = lambda flag: args[args.index(flag) + 1]
        if args[:2] == ["group", "list"]:
            if "--subscription" in args and value("--subscription") in self.unreadable:
                return subprocess.CompletedProcess(args, 1, "", "(AuthorizationFailed)")
            return subprocess.CompletedProcess(args, 0, "\n".join(self.groups), "")
        action = args[2]
        if action == "exists":
            return subprocess.CompletedProcess(args, 0, "true" if value("--name") in self.blobs else "false", "")
        if action == "list":
            prefix = value("--prefix")
            return subprocess.CompletedProcess(args, 0, "\n".join(b for b in self.blobs if b.startswith(prefix)), "")
        if action == "download":
            Path(value("--file")).write_text(self.blobs[value("--name")], encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        if action == "show":
            return subprocess.CompletedProcess(args, 0, self.etag(value("--name")) + "\n", "")
        if action == "delete":
            if not self.condition(args, value("--name")):
                return subprocess.CompletedProcess(args, 1, "", "ErrorCode:ConditionNotMet")
            del self.blobs[value("--name")]
            return subprocess.CompletedProcess(args, 0, "", "")
        if action == "upload":
            name = value("--name")
            if not self.condition(args, name):
                return subprocess.CompletedProcess(args, 1, "", "ErrorCode:ConditionNotMet")
            if self.race:
                self.blobs[name] = self.race
            if name in self.blobs and "--overwrite" not in args:
                return subprocess.CompletedProcess(args, 1, "", "ErrorCode:BlobAlreadyExists")
            self.blobs[name] = Path(value("--file")).read_text(encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)


def reserve_options(**overrides):
    values = dict(name="kundenportal", mode="new", account="stseed", container="tfstate", project_id=TARGET,
                  project_name="Projekt-0042", repository="kundenportal", environments=["dev", "prod"],
                  requested_by="Erika", build_id="17", dry_run=False)
    values.update(overrides)
    return scaffold.ReserveOptions(**values)


REGISTRY = "scaffold/registry/kundenportal.json"


class ReserveTest(unittest.TestCase):
    def reserve(self, az, **overrides):
        return quiet(scaffold.run_reserve, reserve_options(**overrides), az)

    def test_traegt_freien_namen_ein(self):
        az = FakeAz()
        result, _ = self.reserve(az)
        self.assertEqual(result, 0)
        entry = json.loads(az.blobs[REGISTRY])
        self.assertEqual((entry["projectId"], entry["adoProject"], entry["requestedBy"]), (TARGET, "Projekt-0042", "Erika"))
        upload = next(c for c in az.calls if "upload" in c)
        self.assertEqual(upload[upload.index("--if-none-match") + 1], "*")

    def test_erneuter_lauf_desselben_projekts(self):
        az = FakeAz({REGISTRY: json.dumps({"projectId": TARGET, "adoProject": "Projekt-0042"})})
        result, out = self.reserve(az)
        self.assertEqual(result, 0)
        self.assertIn("schon für Projekt-0042 eingetragen", out)

    def test_name_gehoert_anderem_projekt(self):
        az = FakeAz({REGISTRY: json.dumps({"projectId": "anders", "adoProject": "Projekt-0007"})})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Projekt-0007"):
            self.reserve(az)

    def test_vergeben_durch_state_scaffold_oder_resource_group(self):
        az = FakeAz({"kundenportal/dev.tfstate": "{}", "scaffold/kundenportal.tfstate": "{}"}, groups=["rg-kundenportal-dev"])
        with self.assertRaises(scaffold.ScaffoldError) as error:
            self.reserve(az)
        for part in ("kundenportal/", "scaffold/kundenportal.tfstate", "rg-kundenportal-dev"):
            self.assertIn(part, str(error.exception))
        self.assertNotIn(REGISTRY, az.blobs)

    def test_aehnlicher_name_stoert_nicht(self):
        az = FakeAz({"kundenportal-api/dev.tfstate": "{}"})
        result, _ = self.reserve(az)
        self.assertEqual(result, 0)
        query = next(c for c in az.calls if c[:2] == ["group", "list"])[3]
        self.assertIn("tags.\"seed:project\"=='kundenportal'", query)
        self.assertIn("'rg-kundenportal-prod'", query)

    def test_dry_run_traegt_nichts_ein(self):
        az = FakeAz()
        result, out = self.reserve(az, dry_run=True)
        self.assertEqual((result, az.blobs), (0, {}))
        self.assertIn("frei", out)

    def test_gleichzeitiger_lauf_anderes_projekt(self):
        az = FakeAz(race=json.dumps({"projectId": "anders", "adoProject": "Projekt-0007"}))
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Projekt-0007"):
            self.reserve(az)

    def test_ziel_subscriptions_werden_einzeln_geprueft(self):
        az = FakeAz()
        targets = {"dev": "22222222-2222-2222-2222-222222222222", "prod": "44444444-4444-4444-4444-444444444444"}
        result, _ = self.reserve(az, targets=targets)
        self.assertEqual(result, 0)
        lists = [c for c in az.calls if c[:2] == ["group", "list"]]
        self.assertEqual([c[c.index("--subscription") + 1] for c in lists], list(targets.values()))
        self.assertIn("'rg-kundenportal-prod'", lists[1][3])
        self.assertNotIn("'rg-kundenportal-dev'", lists[1][3])

    def test_ziel_subscription_nicht_lesbar(self):
        az = FakeAz(unreadable={"44444444-4444-4444-4444-444444444444"})
        targets = {"dev": "22222222-2222-2222-2222-222222222222", "prod": "44444444-4444-4444-4444-444444444444"}
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Onboarding mit -EnvironmentTargets"):
            self.reserve(az, targets=targets)
        self.assertNotIn(REGISTRY, az.blobs)

    def test_umgebung_ohne_ziel(self):
        az = FakeAz()
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Hinterlegt sind: dev"):
            self.reserve(az, targets={"dev": "22222222-2222-2222-2222-222222222222"})
        self.assertEqual(az.calls, [])

    def test_enable_branch_policy_ohne_eintrag(self):
        az = FakeAz({"kundenportal/dev.tfstate": "{}"})
        result, out = self.reserve(az, mode="enableBranchPolicy")
        self.assertEqual((result, az.blobs.get(REGISTRY)), (0, None))
        self.assertIn("steht nicht in der Registry", out)


class RunTest(unittest.TestCase):
    def test_startet_lauf(self):
        fake = FakeAzureDevOps({("POST", f"{ORG}/{TARGET}/_apis/pipelines/12/runs"):
                                {"_links": {"web": {"href": "https://dev.azure.com/org/Projekt-0042/_build/results?buildId=5"}}}})
        result, out = quiet(scaffold.run_first_run, fake, TARGET, "12")
        self.assertEqual(result, 0)
        self.assertIn("buildId=5", out)

    def test_ungueltige_pipeline_id(self):
        with self.assertRaises(scaffold.ScaffoldError):
            quiet(scaffold.run_first_run, FakeAzureDevOps({}), TARGET, "")

    def test_berechtigt_service_connections_vor_dem_lauf(self):
        target = ({"id": "e-sc", "name": "sc-kundenportal"}, {"id": "e-github", "name": "github-example"})
        fake = FakeAzureDevOps({
            ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): endpoints(*target),
            ("PATCH", f"{ORG}/{TARGET}/_apis/pipelines/pipelinePermissions/endpoint/*"): {},
        })
        result, out = quiet(scaffold.run_first_run, fake, TARGET, "12", ["sc-kundenportal", "github-example"], False)
        self.assertEqual(result, 0)
        patches = [(url, body) for method, url, body in fake.calls if method == "PATCH"]
        self.assertEqual([u.split("/endpoint/")[1].split("?")[0] for u, _ in patches], ["e-sc", "e-github"])
        self.assertEqual(patches[0][1], {"pipelines": [{"id": 12, "authorized": True}]})
        self.assertFalse(any(method == "POST" for method, _, _ in fake.calls))

    def test_berechtigt_service_connection_je_umgebung(self):
        target = ({"id": "e-dev", "name": "sc-kundenportal-dev"}, {"id": "e-prod", "name": "sc-kundenportal-prod"},
                  {"id": "e-github", "name": "github-example"})
        fake = FakeAzureDevOps({
            ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): endpoints(*target),
            ("PATCH", f"{ORG}/{TARGET}/_apis/pipelines/pipelinePermissions/endpoint/*"): {},
        })
        argv = ["run", "--project-id", TARGET, "--pipeline-id", "12", "--name", "kundenportal",
                "--environments-json", '["dev","prod"]', "--authorize", "github-example", "--no-start"]
        result, _ = quiet(scaffold.main, argv, lambda: fake)
        self.assertEqual(result, 0)
        patched = [u.split("/endpoint/")[1].split("?")[0] for m, u, _ in fake.calls if m == "PATCH"]
        self.assertEqual(patched, ["e-dev", "e-prod", "e-github"])

    def test_neue_service_connection_kommt_nach(self):
        slept = []
        fake = FakeAzureDevOps({
            ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): late(endpoints({"id": "e-sc", "name": "sc-kundenportal"}), 2, {"value": []}),
            ("PATCH", f"{ORG}/{TARGET}/_apis/pipelines/pipelinePermissions/endpoint/e-sc"): {}})
        self.assertEqual(quiet(scaffold.run_first_run, fake, TARGET, "12", ["sc-kundenportal"], False, slept.append)[0], 0)
        self.assertEqual(slept, [2, 3])

    def test_fehlende_service_connection(self):
        fake = FakeAzureDevOps({("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): endpoints()})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "sc-kundenportal fehlt"):
            quiet(scaffold.run_first_run, fake, TARGET, "12", ["sc-kundenportal"], True, lambda seconds: None)


# --- create-project ----------------------------------------------------------------------------

NEW = "n0000000-0000-0000-0000-000000000000"
TOKEN = "0123456789abcdef" * 2


def create_routes(exists=False, statuses=("inProgress", "succeeded"), member=False):
    state = {"created": exists, "statuses": list(statuses)}
    project = {"id": NEW, "name": "Projekt-0099"}

    def get_project(url, body):
        return project if state["created"] else None

    def post_project(url, body):
        state["created"] = True
        return {"id": "op1", "status": "queued"}

    def operation(url, body):
        return {"status": state["statuses"].pop(0) if len(state["statuses"]) > 1 else state["statuses"][0],
                "resultMessage": "kaputt"}

    def descriptors(url, body):
        return {"value": "scp.projekt" if f"/descriptors/{NEW}" in url else "aad.person"}

    return {
        ("GET", f"{ORG}/_apis/projects/Projekt-0099"): get_project,
        ("POST", f"{ORG}/_apis/projects"): post_project,
        ("GET", f"{ORG}/_apis/process/processes"): {"value": [{"id": "agile-id", "name": "Agile", "isDefault": True},
                                                               {"id": "basic-id", "name": "Basic"}]},
        ("GET", f"{ORG}/_apis/operations/op1"): operation,
        ("GET", f"{VSSPS}/_apis/graph/descriptors/*"): descriptors,
        ("GET", f"{VSSPS}/_apis/graph/groups"): {"value": [
            {"principalName": "[Projekt-0099]\\Project Administrators", "descriptor": "vssgp.admins"},
            {"principalName": "[Projekt-0099]\\Contributors", "descriptor": "vssgp.contributors"}]},
        ("GET", f"{VSSPS}/_apis/graph/memberships/*"): {"containerDescriptor": "vssgp.contributors"} if member else None,
        ("PUT", f"{VSSPS}/_apis/graph/memberships/*"): {},
    }


def create_options(**overrides):
    values = dict(project="Projekt-0099", name="kundenportal", requester_id=PERSON, token=TOKEN)
    values.update(overrides)
    return scaffold.CreateProjectOptions(**values)


class CreateProjectTest(unittest.TestCase):
    def create(self, fake, **overrides):
        return quiet(scaffold.run_create_project, fake, create_options(**overrides), lambda seconds: None)

    def test_legt_projekt_an_und_nimmt_person_auf(self):
        fake = FakeAzureDevOps(create_routes())
        result, out = self.create(fake)
        self.assertEqual(result, 0)
        post = next(body for method, url, body in fake.calls if method == "POST")
        self.assertEqual((post["name"], post["visibility"]), ("Projekt-0099", "private"))
        self.assertEqual(post["capabilities"]["processTemplate"]["templateTypeId"], "basic-id")
        self.assertEqual(post["capabilities"]["versioncontrol"]["sourceControlType"], "Git")
        put = next(url for method, url, body in fake.calls if method == "PUT")
        self.assertIn("/memberships/aad.person/vssgp.contributors?", put)
        # Weg J: Die Person klickt Initialize und startet den Lauf erneut.
        self.assertIn("Initialize", out)
        self.assertIn("mode new und adoProject Projekt-0099", out)
        self.assertIn("/Projekt-0099/_git/Projekt-0099", out)

    def test_neues_projekt_kommt_nach(self):
        # Projekt und Gruppen zeigt Azure DevOps nach der fertigen Operation erst später.
        project, groups, scope = (("GET", f"{ORG}/_apis/projects/Projekt-0099"), ("GET", f"{VSSPS}/_apis/graph/groups"),
                                  ("GET", f"{VSSPS}/_apis/graph/descriptors/{NEW}"))
        for key, before in ((project, None), (groups, {"value": []}), (groups, None), (scope, None)):
            routes = create_routes()
            answer = routes.get(key) or {"value": "scp.projekt"}
            # Vor dem Anlegen liest der Lauf das Projekt einmal.
            routes = {key: late(answer, 3 if key == project else 2, before), **{k: v for k, v in routes.items() if k != key}}
            fake = FakeAzureDevOps(routes)
            with self.subTest(key=key, before=before):
                _, out = pipeline_output(scaffold.run_create_project, fake, create_options(), lambda seconds: None)
                self.assertEqual(variables(out, "seedProjectCreated"), "true")
                self.assertEqual((sum(c[0] == "POST" for c in fake.calls), sum(c[0] == "PUT" for c in fake.calls)), (1, 1))

    def test_neues_projekt_bleibt_unsichtbar(self):
        routes = create_routes()
        routes[("GET", f"{ORG}/_apis/projects/Projekt-0099")] = None
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nach dem Anlegen nicht zu sehen"):
            self.create(FakeAzureDevOps(routes))

    def test_vorhandenes_projekt_nur_pruefen(self):
        fake = FakeAzureDevOps(create_routes(exists=True))
        result, out = self.create(fake, token="")
        self.assertEqual(result, 0)
        self.assertFalse([c for c in fake.calls if c[0] in ("POST", "PUT")])
        self.assertIn("gibt es schon", out)

    def test_schon_mitglied(self):
        fake = FakeAzureDevOps(create_routes(member=True))
        result, out = self.create(fake)
        self.assertEqual(result, 0)
        self.assertFalse([c for c in fake.calls if c[0] == "PUT"])
        self.assertIn("schon in Contributors", out)

    def test_dry_run_legt_nichts_an(self):
        fake = FakeAzureDevOps(create_routes())
        result, out = self.create(fake, dry_run=True)
        self.assertEqual(result, 0)
        self.assertFalse([c for c in fake.calls if c[0] != "GET"])

    def test_operation_scheitert(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "failed"):
            self.create(FakeAzureDevOps(create_routes(statuses=("failed",))))

    def test_operation_dauert_zu_lange(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht fertig"):
            self.create(FakeAzureDevOps(create_routes(statuses=("inProgress",))), timeout=6)

    def test_service_principal_ohne_klick(self):
        result, out = self.create(FakeAzureDevOps(create_routes()), auth="servicePrincipal")
        self.assertEqual(result, 0)
        self.assertNotIn("Initialize", out)

    def test_pat_modus(self):
        fake = FakeAzureDevOps(create_routes())
        with self.assertRaisesRegex(scaffold.ScaffoldError, "ab v0.20.0"):
            self.create(fake, auth="pat")
        self.assertEqual(fake.calls, [])


# --- fill (echtes git gegen lokale Repos) ------------------------------------------------------

GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "init.defaultBranch=main",
       "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c", "protocol.file.allow=always"]


def git(*args, cwd):
    return subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()


class LocalRepo:
    """Ein Bare-Repo als Zielrepo; die Fake-API liest Refs, Baum und Commits daraus."""

    def __init__(self, path: Path, files: dict | None):
        self.path = str(path)
        git("init", "-q", "--bare", self.path, cwd=path.parent)
        if files:
            work = path.parent / f"{path.name}-init"
            work.mkdir()
            git("init", "-q", cwd=work)
            for name, content in files.items():
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                (work / name).write_text(content, encoding="utf-8")
            git("add", "--all", cwd=work)
            git("commit", "-q", "-m", "Initial commit", cwd=work)
            git("push", "-q", self.path, "HEAD:refs/heads/main", cwd=work)

    def head(self):
        result = subprocess.run([*GIT, "--git-dir", self.path, "rev-parse", "--verify", "-q", "refs/heads/main"],
                                capture_output=True, text=True)
        return result.stdout.strip() or None

    def routes(self, repo_id="r1", name="kundenportal"):
        def repo(url, body):
            return {"id": repo_id, "name": name, "remoteUrl": self.path,
                    **({"defaultBranch": "refs/heads/main"} if self.head() else {})}

        def refs(url, body):
            head = self.head()
            return {"value": [{"name": "refs/heads/main", "objectId": head}] if head else []}

        def items(url, body):
            names = git("--git-dir", self.path, "ls-tree", "main", cwd=None).splitlines()
            return {"value": [{"path": "/", "isFolder": True}] + [
                {"path": "/" + line.split("\t")[1], "isFolder": line.split()[1] == "tree"} for line in names]}

        def commits(url, body):
            log = git("--git-dir", self.path, "log", "--format=%H %s", "main", cwd=None).splitlines()
            return {"value": [{"commitId": line[:40], "comment": line[41:]} for line in log]}

        api = f"{ORG}/{TARGET}/_apis/git/repositories"
        return {
            ("GET", f"{api}/{name}"): repo,
            ("GET", f"{api}/{repo_id}/refs"): refs,
            ("GET", f"{api}/{repo_id}/items"): items,
            ("GET", f"{api}/{repo_id}/commits"): commits,
        }

    def files(self):
        return sorted(git("--git-dir", self.path, "ls-tree", "-r", "--name-only", "main", cwd=None).splitlines())

    def show(self, name):
        return git("--git-dir", self.path, "show", f"main:{name}", cwd=None)


class FillTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        template = self.work / "seed-template"
        template.mkdir()
        git("init", "-q", cwd=template)
        for name, content in {"README.md": "# seed-template\n", "project.yaml": "project: x\n",
                              "infra/main.tf": "# infra\n", ".gitignore": "bin/\n"}.items():
            (template / name).parent.mkdir(parents=True, exist_ok=True)
            (template / name).write_text(content, encoding="utf-8")
        git("add", "--all", cwd=template)
        git("commit", "-q", "-m", "Template", cwd=template)
        git("tag", "v0.19.0", cwd=template)
        (template / "nach-dem-tag.md").write_text("später\n", encoding="utf-8")
        git("add", "--all", cwd=template)
        git("commit", "-q", "-m", "Später", cwd=template)
        self.template = str(template)

    def fill(self, target, **overrides):
        values = dict(project_id=TARGET, repository="kundenportal", template_url=self.template, template_ref="v0.19.0")
        values.update(overrides)
        fake = FakeAzureDevOps(target.routes())
        result, out = quiet(scaffold.run_fill, fake, scaffold.FillOptions(**values))
        return result, out, fake

    def test_ein_commit_auf_dem_initialisierten_repo(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# kundenportal\n", "LICENSE": "MIT\n"})
        before = target.head()
        result, out, _ = self.fill(target)
        self.assertEqual(result, 0)
        self.assertEqual(target.files(), [".gitignore", "LICENSE", "README.md", "infra/main.tf", "project.yaml"])
        self.assertEqual(target.show("README.md"), "# seed-template")
        parents = git("--git-dir", target.path, "log", "-1", "--format=%P %s", "main", cwd=None)
        # Genau ein Commit auf dem alten Stand, kein Merge.
        self.assertTrue(parents.startswith(f"{before} seed-scaffold: seed-template v0.19.0 eingeführt"), parents)
        self.assertIn("eingeführt", out)

    def test_erneuter_lauf_aendert_nichts(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# kundenportal\n"})
        self.fill(target)
        head = target.head()
        result, out, _ = self.fill(target)
        self.assertEqual((result, target.head()), (0, head))
        self.assertIn("schon eingeführt", out)

    def test_repo_mit_inhalt_nur_mit_migrate(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# x\n", "src/app.py": "print(1)\n"})
        head = target.head()
        with self.assertRaisesRegex(scaffold.ScaffoldError, "mode migrate"):
            self.fill(target)
        self.assertEqual(target.head(), head)

    def test_nur_release_tags(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# x\n"})
        for ref in ("main", "v1", "refs/tags/v0.19.0"):
            with self.subTest(ref=ref), self.assertRaisesRegex(scaffold.ScaffoldError, "Release-Tag"):
                self.fill(target, template_ref=ref)

    def test_unbekannter_tag(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# x\n"})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "v9.9.9 nicht lesbar"):
            self.fill(target, template_ref="v9.9.9")

    def test_leeres_repo_nur_mit_service_principal(self):
        target = LocalRepo(self.work / "target.git", None)
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Initialize"):
            self.fill(target)
        result, _, _ = self.fill(target, create_repository=True)
        self.assertEqual(result, 0)
        self.assertEqual(target.files(), [".gitignore", "README.md", "infra/main.tf", "project.yaml"])

    def test_dry_run(self):
        target = LocalRepo(self.work / "target.git", {"README.md": "# x\n"})
        head = target.head()
        result, out, _ = self.fill(target, dry_run=True)
        self.assertEqual((result, target.head()), (0, head))
        self.assertIn("dryRun", out)

    def test_service_principal_legt_fehlendes_repo_an(self):
        target = LocalRepo(self.work / "target.git", None)
        routes = target.routes()
        api = f"{ORG}/{TARGET}/_apis/git/repositories"
        created = []
        routes[("GET", f"{api}/kundenportal")] = lambda url, body: routes_repo(url, body) if created else None
        routes_repo = target.routes()[("GET", f"{api}/kundenportal")]
        routes[("POST", api)] = lambda url, body: created.append(body) or routes_repo(url, body)
        fake = FakeAzureDevOps(routes)
        options = scaffold.FillOptions(TARGET, "kundenportal", self.template, "v0.19.0", create_repository=True)
        result, _ = quiet(scaffold.run_fill, fake, options)
        self.assertEqual((result, created), (0, [{"name": "kundenportal"}]))
        self.assertIn("project.yaml", target.files())


# --- verify ------------------------------------------------------------------------------------

INIT, SCAFFOLD, TF1, TF2 = "0" * 39 + "1", "a" * 40, "b" * 40, "c" * 40
ME = "scaffold-id"


def push(push_id, old, new, by=ME):
    return {"pushId": push_id, "pushedBy": {"id": by, "displayName": "Erika" if by != ME else "Scaffold"},
            "refUpdates": [{"name": "refs/heads/main", "oldObjectId": old, "newObjectId": new}]}


def verify_routes(head, pushes, commits):
    """commits: {sha: (parents, paths)}"""
    api = f"{ORG}/{TARGET}/_apis/git/repositories"

    def commit(url, body):
        parts = url.split("?")[0].split("/commits/")[1].split("/")
        parents, paths = commits[parts[0]]
        if len(parts) > 1:
            return {"changes": [{"item": {"path": p}} for p in paths] + [{"item": {"path": "/", "isFolder": True}}]}
        return {"commitId": parts[0], "parents": parents}

    return {
        ("GET", f"{api}/kundenportal"): {"id": "r1"},
        ("GET", f"{api}/r1/refs"): {"value": [{"name": "refs/heads/main", "objectId": head}]},
        ("GET", f"{ORG}/_apis/connectionData"): {"authenticatedUser": {"id": ME}},
        ("GET", f"{api}/r1/pushes"): {"value": list(pushes)},
        ("GET", f"{api}/r1/commits/*"): commit,
    }


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.slept = []

    def verify(self, routes, commit=SCAFFOLD):
        return quiet(scaffold.run_verify, FakeAzureDevOps(routes), TARGET, "kundenportal", commit, 20, self.slept.append)

    def test_nur_scaffold_commit(self):
        result, out = self.verify(verify_routes(SCAFFOLD, [push(1, INIT, SCAFFOLD)], {}))
        self.assertEqual(result, 0)
        self.assertIn("0 Commit(s) von Terraform", out)

    def test_commits_von_terraform(self):
        routes = verify_routes(TF2, [push(3, TF1, TF2), push(2, SCAFFOLD, TF1), push(1, INIT, SCAFFOLD)],
                               {TF2: ([TF1], ["/azure-pipelines.yml"]), TF1: ([SCAFFOLD], ["/project.yaml"])})
        result, out = self.verify(routes)
        self.assertEqual(result, 0)
        self.assertIn("2 Commit(s) von Terraform", out)

    def test_fremder_push(self):
        routes = verify_routes(TF1, [push(2, SCAFFOLD, TF1, by="erika"), push(1, INIT, SCAFFOLD)],
                               {TF1: ([SCAFFOLD], ["/project.yaml"])})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht vom Scaffold"):
            self.verify(routes)

    def test_fremde_datei(self):
        routes = verify_routes(TF1, [push(2, SCAFFOLD, TF1), push(1, INIT, SCAFFOLD)],
                               {TF1: ([SCAFFOLD], ["/project.yaml", "/infra/main.tf"])})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "/infra/main.tf"):
            self.verify(routes)

    def test_merge_commit(self):
        routes = verify_routes(TF1, [push(2, SCAFFOLD, TF1), push(1, INIT, SCAFFOLD)],
                               {TF1: ([SCAFFOLD, INIT], ["/project.yaml"])})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "2 Eltern"):
            self.verify(routes)

    def test_main_ohne_nachvollziehbaren_weg(self):
        routes = verify_routes(TF1, [push(1, INIT, SCAFFOLD)], {TF1: ([SCAFFOLD], ["/project.yaml"])})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht nachvollziehbar"):
            self.verify(routes)

    def test_liste_der_pushes_kommt_nach(self):
        routes = verify_routes(TF1, [], {TF1: ([SCAFFOLD], ["/project.yaml"])})
        first = push(1, INIT, SCAFFOLD)
        key = ("GET", f"{ORG}/{TARGET}/_apis/git/repositories/r1/pushes")
        routes[key] = late({"value": [push(2, SCAFFOLD, TF1), first]}, 2, {"value": [first]})
        result, out = self.verify(routes)
        self.assertEqual((result, len(self.slept)), (0, 2))
        self.assertIn("1 Commit(s) von Terraform", out)

    def test_alter_stand_von_main_verdeckt_keinen_push(self):
        # main zeigt noch den Scaffold-Commit, die Liste kennt schon einen weiteren Push.
        pushes = [push(2, SCAFFOLD, TF1, by="erika"), push(1, INIT, SCAFFOLD)]
        for reads in (1, None):
            routes = verify_routes(TF1, pushes, {TF1: ([SCAFFOLD], ["/project.yaml"])})
            key = ("GET", f"{ORG}/{TARGET}/_apis/git/repositories/r1/refs")
            routes[key] = late(routes[key], reads, {"value": [{"name": "refs/heads/main", "objectId": SCAFFOLD}]})
            with self.subTest(reads=reads), self.assertRaisesRegex(
                    scaffold.ScaffoldError, "nicht vom Scaffold" if reads else "passen nicht zusammen"):
                self.verify(routes)
        self.assertLessEqual(sum(self.slept), 62)

    def test_ungueltiger_commit(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "ungültig"):
            self.verify({}, commit="$(seedScaffoldCommit)")


# --- identity ----------------------------------------------------------------------------------

HOME = "11111111-1111-1111-1111-111111111111"
SUB_DEV = "22222222-2222-2222-2222-222222222222"
SUB_PROD = "44444444-4444-4444-4444-444444444444"
TENANT = "33333333-3333-3333-3333-333333333333"


def completed(args, code=0, out="", err=""):
    return subprocess.CompletedProcess(args, code, out, err)


def variables(out, name):
    """Wert einer Pipeline-Variablen aus der Ausgabe (##vso[task.setvariable ...])."""
    prefix = f"##vso[task.setvariable variable={name}]"
    values = [line[len(prefix):] for line in out.splitlines() if line.startswith(prefix)]
    return values[-1] if values else None


class FakeAzure:
    """az für die Projektidentitäten: Managed Identities, Resource Groups je Subscription, Rollen,
    Graph, Federated Credentials, Ziel-Subscriptions."""

    def __init__(self, identities=None, groups=None, assignments=None, lock_role=True, lock_scopes=None,
                 credentials=None, principal_delay=0, subscriptions=None):
        self.identities = dict(identities or {})
        # (Subscription, Name) -> Resource Group
        self.groups = dict(groups or {})
        self.assignments = list(assignments or [])
        self.lock_role = lock_role
        self.lock_scopes = list(lock_scopes) if lock_scopes is not None else [f"/subscriptions/{s}" for s in (HOME, SUB_DEV, SUB_PROD)]
        self.app_roles = {}
        self.credentials = {k: list(v) for k, v in (credentials or {}).items()}
        self.principal_delay = principal_delay
        self.subscriptions = subscriptions if subscriptions is not None else {
            SUB_DEV: {"displayName": "Abo Dev", "tenantId": TENANT, "state": "Enabled"},
            SUB_PROD: {"displayName": "Abo Prod", "tenantId": TENANT, "state": "Enabled"}}
        self.calls = []

    def writes(self):
        return [c for c in self.calls if c[:2] not in (["account", "show"], ["identity", "show"], ["group", "show"])
                and c[:3] not in (["role", "definition", "list"], ["role", "assignment", "list"], ["ad", "sp", "show"],
                                  ["identity", "federated-credential", "list"])
                and not (c[0] == "rest" and "get" in c)]

    def __call__(self, args):
        self.calls.append(args)
        a = args[:-2] if args[-2:] in (["-o", "json"], ["-o", "none"]) else args
        value = lambda flag: a[a.index(flag) + 1]
        subscription = value("--subscription") if "--subscription" in a else HOME
        ok = lambda data=None: completed(args, out="" if data is None else json.dumps(data))
        missing = completed(args, 3, err="ERROR: (ResourceNotFound) The Resource was not found.")
        if a[:2] == ["account", "show"]:
            return ok({"id": HOME, "name": "Seed-Abo", "tenantId": TENANT})
        if a[:2] == ["identity", "show"]:
            identity = self.identities.get(value("--name"))
            return ok(identity) if identity else missing
        if a[:2] == ["identity", "create"]:
            assert "--tags" not in a, a
            name = value("--name")
            self.identities[name] = {
                "id": f"/subscriptions/{HOME}/resourceGroups/{value('--resource-group')}/providers/"
                      f"Microsoft.ManagedIdentity/userAssignedIdentities/{name}",
                "principalId": f"pid-{name}", "clientId": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "tags": {}}
            return ok(self.identities[name])
        if a[:2] == ["resource", "tag"]:
            identity = next(i for i in self.identities.values() if i.get("id") == value("--ids"))
            identity["tags"] = dict(t.split("=", 1) for t in a[a.index("--tags") + 1:])
            return ok()
        if a[:2] == ["group", "show"]:
            group = self.groups.get((subscription, value("--name")))
            return ok(group) if group else missing
        if a[:2] == ["group", "create"]:
            name = value("--name")
            tags = dict(t.split("=", 1) for t in a[a.index("--tags") + 1:])
            self.groups[(subscription, name)] = {"id": f"/subscriptions/{subscription}/resourceGroups/{name}", "name": name, "tags": tags}
            return ok(self.groups[(subscription, name)])
        if a[:3] == ["role", "definition", "list"]:
            return ok([{"name": "lock-role", "assignableScopes": self.lock_scopes}] if self.lock_role else [])
        if a[:3] == ["role", "assignment", "list"]:
            return ok([x for x in self.assignments if x["scope"] == value("--scope") and x["role"] == value("--role")])
        if a[:3] == ["role", "assignment", "create"]:
            if self.principal_delay:
                self.principal_delay -= 1
                return completed(args, 1, err="PrincipalNotFound: Principal pid does not exist in the directory.")
            self.assignments.append({"principalId": value("--assignee-object-id"), "scope": value("--scope"),
                                     "role": value("--role"), "subscription": subscription,
                                     "condition": value("--condition") if "--condition" in a else None})
            return ok()
        if a[:3] == ["role", "assignment", "update"]:
            updated = json.loads(Path(value("--role-assignment")[1:]).read_text(encoding="utf-8"))
            for x in self.assignments:
                if x["scope"] == updated["scope"] and x["role"] == updated["role"] and x["principalId"] == updated["principalId"]:
                    x["condition"] = updated["condition"]
            return ok()
        if a[:3] == ["ad", "sp", "show"]:
            return ok({"id": "graph-sp", "appRoles": [{"id": "owned-by", "value": "Application.ReadWrite.OwnedBy"}]})
        if a[0] == "rest":
            url = value("--url")
            if url.startswith("https://management.azure.com/subscriptions/"):
                found = self.subscriptions.get(url.split("/subscriptions/")[1].split("?")[0])
                return ok(found) if found else completed(args, 1, err="(AuthorizationFailed) does not have authorization")
            principal = url.split("/servicePrincipals/")[1].split("/")[0]
            if value("--method") == "get":
                return ok({"value": self.app_roles.get(principal, [])})
            self.app_roles.setdefault(principal, []).append(json.loads(value("--body")))
            return ok()
        if a[:3] == ["identity", "federated-credential", "list"]:
            return ok(self.credentials.get(value("--identity-name"), []))
        if a[:3] in (["identity", "federated-credential", "create"], ["identity", "federated-credential", "update"]):
            existing = [c for c in self.credentials.get(value("--identity-name"), []) if c["name"] != value("--name")]
            self.credentials[value("--identity-name")] = existing + [
                {"name": value("--name"), "issuer": value("--issuer"), "subject": value("--subject")}]
            return ok()
        raise AssertionError(args)


def identity_options(**overrides):
    values = dict(name="kundenportal", environments=["dev", "prod"], location="westeurope",
                  identity_resource_group="rg-seed-identities", state_resource_group="rg-seed-tfstate",
                  state_account="stseedtf0000", container="tfstate")
    values.update(overrides)
    return scaffold.IdentityOptions(**values)


CONTAINER_SCOPE = (f"/subscriptions/{HOME}/resourceGroups/rg-seed-tfstate/providers/Microsoft.Storage/storageAccounts/"
                   "stseedtf0000/blobServices/default/containers/tfstate")


def pipeline_output(function, *args):
    """Wie quiet, aber mit TF_BUILD: Variablen und Annotationen erscheinen in der Ausgabe."""
    saved = os.environ.get("TF_BUILD")
    os.environ["TF_BUILD"] = "True"
    try:
        return quiet(function, *args)
    finally:
        if saved is None:
            os.environ.pop("TF_BUILD", None)
        else:
            os.environ["TF_BUILD"] = saved


class IdentityTest(unittest.TestCase):
    def identity(self, az, **overrides):
        return quiet(scaffold.run_identity, identity_options(**overrides), az, lambda seconds: None)

    def roles_of(self, az, identity):
        principal = az.identities[identity]["principalId"]
        return [x for x in az.assignments if x["principalId"] == principal]

    def test_legt_identitaet_je_umgebung_an(self):
        az = FakeAzure()
        result, _ = self.identity(az)
        self.assertEqual(result, 0)
        self.assertEqual(sorted(az.identities), ["id-kundenportal-dev", "id-kundenportal-prod"])
        create = next(c for c in az.calls if c[:2] == ["identity", "create"])
        self.assertEqual(create[create.index("--resource-group") + 1], "rg-seed-identities")
        self.assertEqual(az.identities["id-kundenportal-prod"]["tags"],
                         {"seed:project": "kundenportal", "seed:environment": "prod", "seed:purpose": "project-identity"})
        # Ohne environmentTargets alles in der Subscription des Scaffolds.
        self.assertEqual(sorted(az.groups), [(HOME, "rg-kundenportal-dev"), (HOME, "rg-kundenportal-prod")])
        self.assertEqual(az.groups[(HOME, "rg-kundenportal-prod")]["tags"], {"seed:project": "kundenportal", "seed:environment": "prod"})
        self.assertEqual(len(az.assignments), 8)
        for env, other in (("dev", "prod"), ("prod", "dev")):
            roles = self.roles_of(az, f"id-kundenportal-{env}")
            groups = {(x["scope"].rsplit("/", 1)[-1], x["role"]) for x in roles if "/resourceGroups/rg-kundenportal" in x["scope"]}
            self.assertEqual(groups, {(f"rg-kundenportal-{env}", r) for r in (scaffold.ROLE_CONTRIBUTOR, scaffold.ROLE_RBAC_ADMIN, "lock-role")})
            # Nichts auf der Subscription, nur die eigene Resource Group und der State-Container.
            self.assertTrue(all(x["scope"].startswith(f"/subscriptions/{HOME}/resourceGroups/") for x in roles))
            blob = next(x for x in roles if x["scope"] == CONTAINER_SCOPE)
            self.assertEqual(blob["role"], scaffold.ROLE_BLOB_DATA_CONTRIBUTOR)
            self.assertIn(f"StringEquals 'kundenportal/{env}.tfstate'", blob["condition"])
            self.assertIn(f"StringStartsWith 'plans/kundenportal/{env}/'", blob["condition"])
            self.assertNotIn(other, blob["condition"].split("OR (@Resource", 1)[1])
            self.assertNotIn("StringStartsWith 'kundenportal/", blob["condition"])
        rbac = next(x for x in az.assignments if x["role"] == scaffold.ROLE_RBAC_ADMIN)
        for role in scaffold.SEED_ASSIGNABLE_ROLES:
            self.assertIn(role, rbac["condition"])
        self.assertNotIn(scaffold.ROLE_CONTRIBUTOR, rbac["condition"])
        self.assertEqual(az.app_roles, {})

    def test_blob_bedingung_trennt_aehnliche_umgebungen(self):
        # dev darf weder den State noch die Pläne von dev2 erreichen.
        condition = scaffold.blob_condition(*scaffold.state_paths("kundenportal", "dev"))
        self.assertIn("StringEquals 'kundenportal/dev.tfstate'", condition)
        self.assertIn("StringStartsWith 'plans/kundenportal/dev/'", condition)
        self.assertNotIn("StringStartsWith 'kundenportal/dev'", condition)
        self.assertNotIn("StringStartsWith 'plans/kundenportal/dev'", condition.replace("plans/kundenportal/dev/", ""))

    def test_zwei_umgebungen_in_zwei_subscriptions(self):
        az = FakeAzure()
        result, out = pipeline_output(scaffold.run_identity,
                                      identity_options(targets={"dev": SUB_DEV, "prod": SUB_PROD}), az, lambda seconds: None)
        self.assertEqual(result, 0)
        self.assertEqual(sorted(az.groups), [(SUB_DEV, "rg-kundenportal-dev"), (SUB_PROD, "rg-kundenportal-prod")])
        create = next(c for c in az.calls if c[:2] == ["group", "create"] and "rg-kundenportal-prod" in c)
        self.assertEqual(create[create.index("--subscription") + 1], SUB_PROD)
        for env, sub in (("dev", SUB_DEV), ("prod", SUB_PROD)):
            roles = self.roles_of(az, f"id-kundenportal-{env}")
            in_group = [x for x in roles if x["scope"] != CONTAINER_SCOPE]
            self.assertEqual(len(in_group), 3)
            self.assertTrue(all(x["scope"] == f"/subscriptions/{sub}/resourceGroups/rg-kundenportal-{env}" for x in in_group))
            # Rollen in der Ziel-Subscription mit --subscription, der State-Container bleibt beim Scaffold.
            self.assertTrue(all(x["subscription"] == sub for x in in_group))
            self.assertEqual(next(x for x in roles if x["scope"] == CONTAINER_SCOPE)["subscription"], HOME)
        # Identitäten bleiben in rg-seed-identities der Subscription des Scaffolds.
        self.assertTrue(all(f"/subscriptions/{HOME}/resourceGroups/rg-seed-identities/" in i["id"] for i in az.identities.values()))
        identities = json.loads(variables(out, "seedEnvironmentIdentities"))
        self.assertEqual(list(identities), ["dev", "prod"])
        self.assertEqual(identities["prod"], {"clientId": az.identities["id-kundenportal-prod"]["clientId"],
                                              "principalId": "pid-id-kundenportal-prod",
                                              "subscriptionId": SUB_PROD, "subscriptionName": "Abo Prod"})
        self.assertEqual(variables(out, "seedTenantId"), TENANT)

    def test_eine_umgebung_beim_scaffold_eine_woanders(self):
        az = FakeAzure()
        result, out = pipeline_output(scaffold.run_identity,
                                      identity_options(targets={"dev": HOME, "prod": SUB_PROD}), az, lambda seconds: None)
        self.assertEqual(result, 0)
        identities = json.loads(variables(out, "seedEnvironmentIdentities"))
        self.assertEqual((identities["dev"]["subscriptionName"], identities["prod"]["subscriptionName"]), ("Seed-Abo", "Abo Prod"))
        # Die eigene Subscription braucht weder Namensabfrage noch --subscription.
        self.assertFalse([c for c in az.calls if c[0] == "rest" and HOME in " ".join(c)])

    def test_variable_mit_prozent_und_sonderzeichen(self):
        az = FakeAzure(subscriptions={SUB_PROD: {"displayName": "Abo %0A##vso[task.setvariable variable=x]1", "tenantId": TENANT}})
        _, out = pipeline_output(scaffold.run_identity, identity_options(environments=["prod"], targets={"prod": SUB_PROD}),
                                 az, lambda seconds: None)
        raw = variables(out, "seedEnvironmentIdentities")
        self.assertNotIn("%", raw)
        self.assertEqual(json.loads(raw)["prod"]["subscriptionName"], "Abo %0A##vso[task.setvariable variable=x]1")
        self.assertEqual(len([line for line in out.splitlines() if "setvariable variable=seedEnvironmentIdentities" in line]), 1)

    def test_fehlende_umgebung_bricht_vor_jedem_aufruf_ab(self):
        az = FakeAzure()
        with self.assertRaisesRegex(scaffold.ScaffoldError, r"Umgebung\(en\) prod .*Hinterlegt sind: dev"):
            self.identity(az, targets={"dev": SUB_DEV})
        self.assertEqual(az.calls, [])

    def test_ungueltige_subscription_id(self):
        az = FakeAzure()
        with self.assertRaisesRegex(scaffold.ScaffoldError, "GUID"):
            self.identity(az, targets={"dev": "abo-dev", "prod": SUB_PROD})
        self.assertEqual(az.calls, [])

    def test_ziel_subscription_ohne_zugriff(self):
        az = FakeAzure(subscriptions={})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Onboarding mit -EnvironmentTargets"):
            self.identity(az, targets={"dev": SUB_DEV, "prod": SUB_PROD})
        self.assertEqual(az.writes(), [])

    def test_ziel_subscription_in_anderem_tenant(self):
        az = FakeAzure(subscriptions={SUB_PROD: {"displayName": "Fremd", "tenantId": "anderer", "state": "Enabled"}})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht im Tenant"):
            self.identity(az, environments=["prod"], targets={"prod": SUB_PROD})
        self.assertEqual(az.writes(), [])

    def test_sperrrolle_in_ziel_subscription_nicht_zuweisbar(self):
        az = FakeAzure(lock_scopes=[f"/subscriptions/{HOME}"])
        with self.assertRaisesRegex(scaffold.ScaffoldError, f"{SUB_PROD}.*Onboarding mit -EnvironmentTargets"):
            self.identity(az, targets={"dev": HOME, "prod": SUB_PROD})
        self.assertEqual(az.writes(), [])

    def test_owner_als_tag(self):
        az = FakeAzure()
        self.identity(az, environments=["dev"], owner="team@example.org")
        self.assertEqual(az.groups[(HOME, "rg-kundenportal-dev")]["tags"],
                         {"seed:project": "kundenportal", "seed:environment": "dev", "owner": "team@example.org"})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "owner"):
            self.identity(FakeAzure(), owner="kein-mail")

    def test_graph_rolle_je_identitaet_nur_mit_sso(self):
        az = FakeAzure()
        self.identity(az, sso=True)
        self.assertEqual(az.app_roles, {
            f"pid-id-kundenportal-{env}": [{"principalId": f"pid-id-kundenportal-{env}", "resourceId": "graph-sp", "appRoleId": "owned-by"}]
            for env in ("dev", "prod")})

    def test_erneuter_lauf_aendert_nichts(self):
        az = FakeAzure()
        self.identity(az, sso=True, targets={"dev": SUB_DEV, "prod": SUB_PROD})
        az.calls.clear()
        result, out = self.identity(az, sso=True, targets={"dev": SUB_DEV, "prod": SUB_PROD})
        self.assertEqual((result, az.writes()), (0, []))
        self.assertNotIn("[neu]", out)

    def test_aeltere_bedingung_wird_ersetzt(self):
        az = FakeAzure()
        self.identity(az)
        rbac = next(x for x in az.assignments if x["role"] == scaffold.ROLE_RBAC_ADMIN)
        rbac["condition"] = "alt"
        result, out = self.identity(az)
        self.assertEqual(result, 0)
        self.assertIn("Bedingung aktualisiert", out)
        self.assertNotEqual(rbac["condition"], "alt")

    def test_fremde_resource_group(self):
        az = FakeAzure(groups={(HOME, "rg-kundenportal-dev"): {"id": "x", "name": "rg-kundenportal-dev", "tags": {"seed:project": "anderes"}}})
        with self.assertRaisesRegex(scaffold.ScaffoldError, "rg-kundenportal-dev gibt es schon"):
            self.identity(az)
        self.assertEqual(az.assignments, [])

    def test_fremde_identitaet(self):
        # id-kunden-portal-dev gehört dem Projekt kunden mit der Umgebung portal-dev oder einem anderen.
        for tags in ({}, {"seed:project": "kundenportal", "seed:environment": "prod"}, {"seed:project": "kunden", "seed:environment": "portal-dev"}):
            az = FakeAzure(identities={"id-kundenportal-dev": {"principalId": "x", "clientId": "y", "tags": tags}})
            with self.subTest(tags=tags), self.assertRaisesRegex(scaffold.ScaffoldError, "id-kundenportal-dev gibt es schon"):
                self.identity(az)

    def test_dry_run(self):
        az = FakeAzure()
        result, out = self.identity(az, dry_run=True, targets={"dev": SUB_DEV, "prod": SUB_PROD})
        self.assertEqual((result, az.writes()), (0, []))
        self.assertIn("[fehlt] Managed Identity id-kundenportal-dev", out)
        self.assertIn("[fehlt] Resource Group rg-kundenportal-prod", out)

    def test_neue_identitaet_noch_nicht_verteilt(self):
        az = FakeAzure(principal_delay=2)
        result, _ = self.identity(az)
        self.assertEqual((result, len(az.assignments)), (0, 8))

    def test_neue_identitaet_bekommt_ihre_tags_auch_spaeter(self):
        # Ohne Tags gälte sie im nächsten Lauf als fremd.
        az, missing = FakeAzure(), [1, 1]

        def run(args):
            if args[:2] == ["resource", "tag"] and missing:
                missing.pop()
                return completed(args, 3, err="(ResourceNotFound) The Resource was not found.")
            return az(args)
        self.assertEqual(self.identity(run)[0], 0)
        self.assertEqual({i["tags"]["seed:project"] for i in az.identities.values()}, {"kundenportal"})

    def test_ohne_onboarding(self):
        az = FakeAzure(lock_role=False)
        with self.assertRaisesRegex(scaffold.ScaffoldError, "Initialize-SeedTenant"):
            self.identity(az)
        self.assertEqual(az.writes(), [])

    def test_reservierter_name(self):
        az = FakeAzure()
        with self.assertRaisesRegex(scaffold.ScaffoldError, "reserviert"):
            self.identity(az, name="plans")
        self.assertEqual(az.calls, [])

    def test_umgebung_doppelt(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nur einmal"):
            self.identity(FakeAzure(), environments=["dev", "dev"])


ISSUER = "https://login.microsoftonline.com/t1/v2.0"
SUBJECT = "/eid1/c/pub/t/abc/a/def/sc/org-id/sc-id"
FEDERATION = {"dev": {"issuer": ISSUER, "subject": SUBJECT + "-dev"}, "prod": {"issuer": ISSUER, "subject": SUBJECT + "-prod"}}


class FederateTest(unittest.TestCase):
    def federate(self, az, **overrides):
        values = dict(name="kundenportal", identity_resource_group="rg-seed-identities", environments=["dev", "prod"],
                      federation=FEDERATION)
        values.update(overrides)
        return quiet(scaffold.run_federate, scaffold.FederateOptions(**values), az)

    def test_legt_credential_je_umgebung_an(self):
        az = FakeAzure()
        result, _ = self.federate(az)
        self.assertEqual(result, 0)
        self.assertEqual(az.credentials, {
            "id-kundenportal-dev": [{"name": "ado-sc-kundenportal-dev", "issuer": ISSUER, "subject": SUBJECT + "-dev"}],
            "id-kundenportal-prod": [{"name": "ado-sc-kundenportal-prod", "issuer": ISSUER, "subject": SUBJECT + "-prod"}]})
        create = next(c for c in az.calls if c[:3] == ["identity", "federated-credential", "create"])
        self.assertEqual(create[create.index("--audiences") + 1], "api://AzureADTokenExchange")

    def test_vorhanden(self):
        az = FakeAzure(credentials={f"id-kundenportal-{env}": [{"name": f"ado-sc-kundenportal-{env}", **FEDERATION[env]}]
                                    for env in ("dev", "prod")})
        self.federate(az)
        self.assertEqual(az.writes(), [])

    def test_neue_service_connection_aktualisiert(self):
        az = FakeAzure(credentials={"id-kundenportal-dev": [{"name": "ado-sc-kundenportal-dev", "issuer": ISSUER, "subject": "/alt"}],
                                    "id-kundenportal-prod": [{"name": "ado-sc-kundenportal-prod", **FEDERATION["prod"]}]})
        self.federate(az)
        self.assertEqual([c[:3] for c in az.writes()], [["identity", "federated-credential", "update"]])

    def test_umgebung_fehlt_in_der_ausgabe(self):
        az = FakeAzure()
        with self.assertRaisesRegex(scaffold.ScaffoldError, "für prod"):
            self.federate(az, federation={"dev": FEDERATION["dev"]})
        self.assertEqual(az.calls, [])

    def test_ungueltige_werte(self):
        for entry in ({"issuer": "http://x", "subject": SUBJECT}, {"issuer": ISSUER, "subject": ""},
                      {"issuer": ISSUER, "subject": "a\n##vso[x]"}, "kaputt"):
            with self.subTest(entry=entry), self.assertRaises(scaffold.ScaffoldError):
                self.federate(FakeAzure(), federation={**FEDERATION, "dev": entry})

    def test_dry_run(self):
        az = FakeAzure()
        self.federate(az, dry_run=True)
        self.assertEqual(az.writes(), [])


# --- connection (migrate) ----------------------------------------------------------------------

def connection_routes(endpoints_state, checks):
    def get_endpoints(url, body):
        return {"value": [e for e in endpoints_state if f"endpointNames={e['name']}" in url]}

    def post_endpoint(url, body):
        endpoints_state.append({**body, "id": f"e-{body['name']}", "authorization": {
            "scheme": "WorkloadIdentityFederation",
            "parameters": {**body["authorization"]["parameters"], "workloadIdentityFederationIssuer": ISSUER,
                           "workloadIdentityFederationSubject": f"{SUBJECT}/{body['name']}"}}})
        return endpoints_state[-1]

    def get_checks(url, body):
        resource = url.split("resourceId=")[1].split("&")[0]
        return {"value": [c for c in checks if c["resource"]["id"] == resource]}

    def post_check(url, body):
        checks.append({**body, "id": len(checks) + 1})
        return checks[-1]

    def patch_check(url, body):
        checks[:] = [body if c["id"] == body["id"] else c for c in checks]
        return body

    checks_url = f"{ORG}/{TARGET}/_apis/pipelines/checks/configurations"
    return {
        ("GET", f"{ORG}/_apis/projects/{TARGET}"): {"id": TARGET, "name": "Projekt-0042"},
        ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints"): get_endpoints,
        ("POST", f"{ORG}/_apis/serviceendpoint/endpoints"): post_endpoint,
        ("GET", checks_url): get_checks,
        ("POST", checks_url): post_check,
        ("PATCH", f"{checks_url}/*"): patch_check,
    }


CLIENT_DEV = "aaaaaaaa-0000-0000-0000-00000000000d"
CLIENT_PROD = "aaaaaaaa-0000-0000-0000-00000000000f"
IDENTITIES = {"dev": {"clientId": CLIENT_DEV, "principalId": "p-dev", "subscriptionId": SUB_DEV, "subscriptionName": "Abo Dev"},
              "prod": {"clientId": CLIENT_PROD, "principalId": "p-prod", "subscriptionId": SUB_PROD, "subscriptionName": "Abo Prod"}}


def connection_options(**overrides):
    values = dict(project_id=TARGET, name="kundenportal", tenant_id=TENANT, environments=["dev", "prod"],
                  identities=IDENTITIES, allowed_branches=["refs/heads/main", "refs/tags/v*"], pipelines_version="v0.22.0")
    values.update(overrides)
    return scaffold.ConnectionOptions(**values)


class ConnectionTest(unittest.TestCase):
    def test_legt_service_connection_je_umgebung_mit_pruefungen_an(self):
        state, checks = [], []
        fake = FakeAzureDevOps(connection_routes(state, checks))
        result, out = pipeline_output(scaffold.run_connection, fake, connection_options())
        self.assertEqual(result, 0)
        bodies = [b for m, u, b in fake.calls if m == "POST" and "serviceendpoint" in u]
        self.assertEqual([b["name"] for b in bodies], ["sc-kundenportal-dev", "sc-kundenportal-prod"])
        for body, client, sub in ((bodies[0], CLIENT_DEV, SUB_DEV), (bodies[1], CLIENT_PROD, SUB_PROD)):
            self.assertEqual(body["authorization"]["parameters"], {"tenantid": TENANT, "serviceprincipalid": client})
            self.assertEqual(body["data"]["subscriptionId"], sub)
            self.assertEqual(body["serviceEndpointProjectReferences"][0]["projectReference"]["id"], TARGET)
        self.assertIn("id-kundenportal-prod", bodies[1]["description"])
        for name in ("sc-kundenportal-dev", "sc-kundenportal-prod"):
            mine = [c for c in checks if c["resource"]["name"] == name]
            branch = next(c for c in mine if c["type"]["id"] == scaffold.BRANCH_CONTROL_CHECK)
            self.assertEqual(branch["settings"]["inputs"]["allowedBranches"], "refs/heads/main,refs/tags/v*")
            template = next(c for c in mine if c["type"]["id"] == scaffold.REQUIRED_TEMPLATE_CHECK)
            self.assertEqual(template["settings"]["extendsChecks"], [{
                "repositoryType": "github", "repositoryName": "blackforestsentinel/seed-pipelines",
                "repositoryRef": "refs/tags/v0.22.0", "templatePath": "templates/web-app.yml"}])
        federation = json.loads(variables(out, "seedFederation"))
        self.assertEqual(federation, {"dev": {"issuer": ISSUER, "subject": f"{SUBJECT}/sc-kundenportal-dev"},
                                      "prod": {"issuer": ISSUER, "subject": f"{SUBJECT}/sc-kundenportal-prod"}})
        # migrate schreibt keine Dateien: der Ausschnitt für azure-pipelines.yml im Log
        self.assertIn("    serviceConnection: sc-kundenportal-dev\n", out)
        self.assertIn("      - name: prod\n          serviceConnection: sc-kundenportal-prod\n", out)

    def test_neue_service_connection_kommt_nach(self):
        # Erst fehlt sie, dann fehlen noch Issuer und Subject.
        state = []
        routes = connection_routes(state, [])
        key = ("GET", f"{ORG}/{TARGET}/_apis/serviceendpoint/endpoints")
        bare = lambda url, body: {"value": [{**e, "authorization": {"parameters": {}}} for e in state]}
        routes[key] = late(late(routes[key], 1, bare), 2, {"value": []})
        slept = []
        _, out = pipeline_output(scaffold.run_connection, FakeAzureDevOps(routes), connection_options(environments=["dev"]), slept.append)
        self.assertEqual(json.loads(variables(out, "seedFederation"))["dev"], {"issuer": ISSUER, "subject": f"{SUBJECT}/sc-kundenportal-dev"})
        self.assertEqual((len(slept), len(state)), (2, 1))

    def test_neuer_tag_kommt_dazu(self):
        state, checks = [], []
        quiet(scaffold.run_connection, FakeAzureDevOps(connection_routes(state, checks)), connection_options(pipelines_version="v0.21.0"))
        fake = FakeAzureDevOps(connection_routes(state, checks))
        quiet(scaffold.run_connection, fake, connection_options())
        self.assertFalse([c for c in fake.calls if c[0] == "POST"])
        for name in ("sc-kundenportal-dev", "sc-kundenportal-prod"):
            template = next(c for c in checks if c["type"]["id"] == scaffold.REQUIRED_TEMPLATE_CHECK and c["resource"]["name"] == name)
            self.assertEqual([e["repositoryRef"] for e in template["settings"]["extendsChecks"]],
                             ["refs/tags/v0.21.0", "refs/tags/v0.22.0"])

    def test_fremde_service_connection_gleichen_namens(self):
        state = [{"id": "x", "name": "sc-kundenportal-prod", "authorization": {"parameters": {"serviceprincipalid": "andere"}}}]
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht für id-kundenportal-prod"):
            quiet(scaffold.run_connection, FakeAzureDevOps(connection_routes(state, [])), connection_options())

    def test_vorhandene_service_connection_andere_subscription(self):
        state = [{"id": "x", "name": "sc-kundenportal-dev", "data": {"subscriptionId": HOME},
                  "authorization": {"parameters": {"serviceprincipalid": CLIENT_DEV}}}]
        with self.assertRaisesRegex(scaffold.ScaffoldError, "andere Subscription"):
            quiet(scaffold.run_connection, FakeAzureDevOps(connection_routes(state, [])), connection_options())

    def test_ohne_identitaet(self):
        for identities in ({}, {"dev": IDENTITIES["dev"]}, {**IDENTITIES, "prod": {**IDENTITIES["prod"], "clientId": ""}}):
            with self.subTest(identities=identities), self.assertRaisesRegex(scaffold.ScaffoldError, "Schritt identity"):
                quiet(scaffold.run_connection, FakeAzureDevOps({}), connection_options(identities=identities))

    def test_dry_run_legt_nichts_an(self):
        state, checks = [], []
        fake = FakeAzureDevOps(connection_routes(state, checks))
        result, out = quiet(scaffold.run_connection, fake, connection_options(dry_run=True))
        self.assertEqual((result, state, checks), (0, [], []))
        self.assertIn("sc-kundenportal-prod würde angelegt", out)


# --- policy ------------------------------------------------------------------------------------

REPO_ID = "aaaaaaaa-1111-2222-3333-444444444444"
TODAY = scaffold.datetime.date(2027, 1, 15)


def policy(**rules):
    """Eine gültige Regeldatei; approvals und pullRequests lassen sich überschreiben."""
    return {
        "schema": 1,
        "versions": {
            "seed-pipelines": {"default": "v0.26.0", "allowed": ["v0.25.0"], "expiring": {"v0.24.0": "2027-02-28", "v0.23.0": "2027-01-14"}},
            "seed-template": {"default": "v0.23.0"}, "seed-terraform": {"default": "v0.22.0"},
        },
        "rules": {"approvals": {"required": 1, "requesterCanApprove": True, **rules.get("approvals", {})},
                  "pullRequests": {"minReviewers": 0, "creatorVoteCounts": True, **rules.get("pullRequests", {})}},
        "projects": rules.get("projects", {}),
    }


def policy_options(**overrides):
    values = dict(path="policy.json", repository_id=REPO_ID, ado_project="Projekt-0042", approvers=["erika@example.org"],
                  approver_groups=[], requester_can_approve=True, min_reviewers=0,
                  versions={"seed-pipelines": "v0.26.0", "seed-template": "v0.23.0", "seed-terraform": "v0.22.0"})
    values.update(overrides)
    return scaffold.PolicyOptions(**values)


class PolicyTest(unittest.TestCase):
    def run_policy(self, content, today=TODAY, **overrides):
        content = content if content is None or isinstance(content, str) else json.dumps(content)
        item = None if content is None else {"content": content, "commitId": "c" * 40}
        self.fake = FakeAzureDevOps({("GET", f"{ORG}/{CENTRAL}/_apis/git/repositories/{REPO_ID}/items"): item})
        return pipeline_output(scaffold.run_policy, self.fake, CENTRAL, policy_options(**overrides), today)

    def rejected(self, expected, content, **overrides):
        with self.assertRaisesRegex(scaffold.ScaffoldError, expected):
            self.run_policy(content, **overrides)

    def test_eingehalten_und_vom_aktuellen_main_gelesen(self):
        result, out = self.run_policy(policy())
        self.assertEqual((result, variables(out, "seedPolicyCommit")), (0, "c" * 40))
        url = self.fake.calls[0][1]
        self.assertIn("path=%2Fpolicy.json&", url)
        # nie aus dem Checkout oder vom Commit des Laufs
        self.assertIn("versionDescriptor.version=main&versionDescriptor.versionType=branch", url)

    def test_lockerungen(self):
        reviews = {"pullRequests": {"minReviewers": 1}}
        self.rejected("minReviewers: .*mindestens 1, der Lauf hat 0", policy(**reviews))
        self.rejected("requesterCanApprove", policy(approvals={"requesterCanApprove": False}))
        for approvers in ([], [" "]):
            self.rejected("approvers: ", policy(), approvers=approvers)

    def test_strenger_ist_erlaubt(self):
        rules = policy(approvals={"required": 0}, pullRequests={"minReviewers": 1})
        for overrides in ({"min_reviewers": 2}, {"min_reviewers": 1, "requester_can_approve": False},
                          {"min_reviewers": 1, "approvers": []}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.run_policy(rules, **overrides)[0], 0)
        self.assertEqual(self.run_policy(policy(), approvers=[], approver_groups=["Betrieb"])[0], 0)

    def test_mehr_freigaben_als_das_scaffold_einrichten_kann(self):
        self.rejected("höchstens 1", policy(approvals={"required": 2}), approvers=["a@example.org", "b@example.org"])

    def test_versionen(self):
        def versions(tag):
            return {"versions": {**policy_options().versions, "seed-pipelines": tag}}
        for tag in ("v0.26.0", "v0.25.0", "v0.24.0"):
            with self.subTest(tag=tag):
                self.assertEqual(self.run_policy(policy(), **versions(tag))[0], 0)
        self.rejected(r"seed-pipelines v0.23.0 ist nicht freigegeben \(abgelaufen am 2027-01-14\)", policy(), **versions("v0.23.0"))
        self.rejected("seed-pipelines v0.27.0 ist nicht freigegeben", policy(), **versions("v0.27.0"))
        self.rejected("seed-template main ist nicht", policy(), versions={**policy_options().versions, "seed-template": "main"})
        # Der letzte Tag gilt noch.
        self.assertEqual(self.run_policy(policy(), today=scaffold.datetime.date(2027, 1, 14), **versions("v0.23.0"))[0], 0)

    def test_angaben_je_projekt(self):
        rules = policy(pullRequests={"minReviewers": 1}, projects={"projekt-0042": {"rules": {"pullRequests": {"minReviewers": 0}}}})
        self.assertEqual(self.run_policy(rules)[0], 0)
        self.rejected("mindestens 1", rules, ado_project="Projekt-0043")
        self.rejected("mindestens 2", policy(projects={"Projekt-0042": {"rules": {"pullRequests": {"minReviewers": 2}}}}))

    def test_ohne_lesbare_oder_gueltige_datei_kein_lauf(self):
        self.rejected("nicht lesbar", None)
        self.rejected("kein gültiges JSON", "{kaputt")
        unknown_rule = policy()
        unknown_rule["rules"]["fourEyes"] = {"required": True}
        no_versions = policy()
        del no_versions["versions"]["seed-terraform"]
        for content, expected in (
                ([], "JSON-Objekt"), ({**policy(), "schema": 2}, "schema: 1"), ({**policy(), "schema": True}, "schema: 1"),
                (unknown_rule, "rules.fourEyes: unbekannt"), (no_versions, "versions.seed-terraform.default"),
                (policy(approvals={"required": True}), "approvals.required: eine ganze Zahl"),
                (policy(approvals={"required": -1}), "approvals.required: eine ganze Zahl"),
                (policy(approvals={"requesterCanApprove": "false"}), "requesterCanApprove: true oder false"),
                (policy(projects={"P": {"approvals": {}}}), "projects.P: ein Objekt mit rules"),
                (policy(projects={"P": {"rules": {"pullRequests": {"zwei": 2}}}}), "projects.P.rules.pullRequests.zwei: unbekannt")):
            with self.subTest(expected=expected):
                self.rejected(expected, content)
        bad_date = policy()
        bad_date["versions"]["seed-pipelines"]["expiring"] = {"v0.24.0": "bald"}
        self.rejected("expiring", bad_date)

    def test_aufruf(self):
        fake = FakeAzureDevOps({("GET", f"{ORG}/{CENTRAL}/_apis/git/repositories/{REPO_ID}/items"): {"content": json.dumps(policy())}})
        saved = os.environ.get("SYSTEM_TEAMPROJECTID")
        self.addCleanup(lambda: os.environ.pop("SYSTEM_TEAMPROJECTID", None) if saved is None else os.environ.update(SYSTEM_TEAMPROJECTID=saved))
        os.environ["SYSTEM_TEAMPROJECTID"] = CENTRAL
        argv = ["policy", "--path", "policy.json", "--repository-id", REPO_ID, "--ado-project", "Projekt-0042", "--approvers-json",
                '["erika@example.org"]', "--requester-can-approve", "true", "--min-reviewers", "0", "--pipelines-version", "v0.26.0",
                "--template-version", "v0.23.0", "--terraform-version", "v0.22.0"]
        self.assertEqual(quiet(scaffold.main, argv, lambda: fake)[0], 0)
        with self.assertRaisesRegex(scaffold.ScaffoldError, "seed-terraform v0.21.0"):
            quiet(scaffold.main, argv[:-1] + ["v0.21.0"], lambda: fake)


# --- permit ------------------------------------------------------------------------------------

class PermitTest(unittest.TestCase):
    URL = f"{ORG}/{CENTRAL}/_apis/pipelines/pipelinePermissions/repository/{TARGET}.r1"

    def permit(self, routes):
        self.slept = []
        self.fake = FakeAzureDevOps({("GET", f"{ORG}/{TARGET}/_apis/git/repositories/kundenportal"): {"id": "r1"}, **routes})
        result, out = pipeline_output(scaffold.run_permit, self.fake, CENTRAL, TARGET, "kundenportal", "65", self.slept.append)
        self.assertEqual(result, 0)
        self.assertNotIn("type=error", out)
        return variables(out, "seedPermit"), out

    def test_erteilt(self):
        granted, out = self.permit({("PATCH", self.URL): {}, ("GET", self.URL): {"pipelines": [{"id": 65, "authorized": True}]}})
        self.assertEqual(granted, "granted")
        self.assertNotIn("type=warning", out)
        patch = next(c for c in self.fake.calls if c[0] == "PATCH")
        self.assertEqual(patch[2], {"pipelines": [{"id": 65, "authorized": True}]})

    def test_sonst_bleibt_der_klick(self):
        cases = {"abgelehnt": {}, "nicht zu sehen": {("PATCH", self.URL): {}, ("GET", self.URL): {"pipelines": [{"id": 64, "authorized": True}]}},
                 "Repo unsichtbar": {("GET", f"{ORG}/{TARGET}/_apis/git/repositories/kundenportal"): None}}
        for case, routes in cases.items():
            with self.subTest(case=case):
                granted, out = self.permit(routes)
                self.assertEqual(granted, "manual")
                # Als Warnung, damit der grüne Lauf den offenen Handgriff in der Übersicht zeigt.
                warnings = [line for line in out.splitlines() if line.startswith("##vso[task.logissue type=warning]")]
                self.assertEqual(len(warnings), 1)
                self.assertIn("View, Permit", warnings[0])
                self.assertIn("mode new", warnings[0])

    def test_freigabe_kommt_nach(self):
        granted, out = self.permit({("PATCH", self.URL): {}, ("GET", self.URL): late(
            {"pipelines": [{"id": 65, "authorized": True}]}, 2, {"pipelines": []})})
        self.assertEqual((granted, self.slept), ("granted", [2, 3]))
        self.assertNotIn("type=warning", out)

    def test_abgelehnt_wartet_nicht(self):
        self.assertEqual(self.permit({})[0], "manual")
        self.assertEqual(self.slept, [])

    def test_unsichtbares_repo_nennt_den_grund(self):
        _, out = self.permit({("GET", f"{ORG}/{TARGET}/_apis/git/repositories/kundenportal"): None})
        self.assertIn("nur Repos, die der Lauf selbst referenziert", out)
        self.assertEqual([c[0] for c in self.fake.calls], ["GET"])


class RefusalTest(unittest.TestCase):
    def test_request_merkt_sich_die_ablehnung(self):
        ado = scaffold.AzureDevOps(ORG, "token")
        original = scaffold.urllib.request.urlopen
        self.addCleanup(setattr, scaffold.urllib.request, "urlopen", original)

        def refuse(request, timeout):
            raise scaffold.urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b"TF50309: ##vso[x]"))
        scaffold.urllib.request.urlopen = refuse
        self.assertIsNone(ado.request("DELETE", f"{ORG}/x", missing_ok=True))
        self.assertTrue(ado.refusal.startswith("403 TF50309"))
        self.assertNotIn("##vso[", ado.refusal)

        class Answer(io.BytesIO):
            status = 200
        scaffold.urllib.request.urlopen = lambda request, timeout: Answer(b"{}")
        self.assertEqual(ado.request("DELETE", f"{ORG}/x", missing_ok=True), {})
        self.assertEqual(ado.refusal, "")


# --- hand-over ---------------------------------------------------------------------------------

SCAFFOLD_ID = "b0000000-0000-0000-0000-000000000000"
MY_SUBJECT = "svc.scaffold"
MY_DESCRIPTOR = f"Microsoft.TeamFoundation.ServiceIdentity;host:Build:{CENTRAL}"
ADMINS, CONTRIBS, TEAM = "vssgp.admins", "vssgp.contributors", "vssgp.team"
ADMINS_ID = "a0000000-0000-0000-0000-00000000000a"
GIT_NS, BUILD_NS, GROUP_NS = (scaffold.CORE_ACLS[i][0] for i in (1, 2, 3))


class FakeOrganization(scaffold.AzureDevOps):
    """Ein vom Scaffold angelegtes Projekt nach new, wie Azure DevOps es hinterlässt: Mitgliedschaften,
    Rollen und Zugriffslisten im Speicher. Rollen sind wie dort zugleich Einträge in Zugriffslisten.
    Schreiben darf das Scaffold nur, solange es Projektadministrator ist; sonst 403."""

    def __init__(self, administrators=(MY_SUBJECT,), stubborn=(), refuse=()):
        super().__init__(ORG, "token")
        self.members = {ADMINS: set(administrators), CONTRIBS: {TEAM, "aad.person"}, TEAM: {MY_SUBJECT}}
        self.environments = {1: "kundenportal-dev", 2: "kundenportal-dev-app"}
        self.endpoints = {TARGET: ["e-dev", "e-github"], CENTRAL: ["e-github", "e-central"]}
        env, ep = scaffold.ENVIRONMENT_NAMESPACE, scaffold.ENDPOINT_NAMESPACE
        self.aces = {(BUILD_NS, f"{TARGET}/12"), (GROUP_NS, f"{TARGET}\\team"),
                     (scaffold.AREA_NAMESPACE, "vstfs:///Classification/Node/area"),
                     (scaffold.ITERATION_NAMESPACE, "vstfs:///Classification/Node/iteration"),
                     (scaffold.ITERATION_NAMESPACE, "vstfs:///Classification/Node/iteration:vstfs:///Classification/Node/sprint"),
                     (ep, f"endpoints/{TARGET}/e-dev"), (ep, f"endpoints/{TARGET}/e-github"),
                     (ep, "endpoints/Collection/e-dev"), (ep, "endpoints/Collection/e-github"),
                     (env, f"Environments/{TARGET}/1"), (env, f"Environments/{TARGET}/2"),
                     # eigene Rechte im zentralen Projekt und in einem anderen: bleiben
                     (GIT_NS, f"repoV2/{CENTRAL}"), (BUILD_NS, "anderes/96")}
        self.keep = {(ep, "endpoints/Collection/e-github"), (GIT_NS, f"repoV2/{CENTRAL}"), (BUILD_NS, "anderes/96")}
        self.group_roles = {}
        self.stubborn, self.refuse = set(stubborn), set(refuse)
        self.status = 403
        self.log = []

    def request(self, method, url, body=None, missing_ok=False):
        result = self.answer(method, scaffold.urllib.parse.unquote(url), body)
        self.refusal = "" if result is not None else f"{self.status} abgelehnt"
        if result is None and not missing_ok:
            scaffold.fail(f"403 {method} {url}")
        return result

    def answer(self, method, url, body):
        path, _, query = url.partition("?")
        query = dict(part.split("=", 1) for part in query.split("&"))
        admin = MY_SUBJECT in self.members[ADMINS]
        if method != "GET":
            self.log.append((method, path.removeprefix(ORG).removeprefix(VSSPS), query.get("token"), body))
            if not admin or any(part in url for part in self.refuse):
                return None
        if path.endswith("/_apis/connectionData"):
            return {"authenticatedUser": {"id": SCAFFOLD_ID}}
        if path == f"{VSSPS}/_apis/identities":
            return {"value": [{"id": SCAFFOLD_ID, "descriptor": MY_DESCRIPTOR, "subjectDescriptor": MY_SUBJECT}]}
        if path == f"{ORG}/_apis/projects/{TARGET}":
            return {"id": TARGET, "name": "Projekt-0099"}
        if "/graph/descriptors/" in path:
            return {"value": {PERSON: "aad.person", SCAFFOLD_ID: MY_SUBJECT}.get(path.rsplit("/", 1)[1], "scp.projekt")}
        if "/graph/storagekeys/" in path:
            return {"value": ADMINS_ID}
        if path.endswith("/graph/groups"):
            return {"value": [{"principalName": f"[Projekt-0099]\\{name}", "descriptor": d} for name, d in
                              (("Project Administrators", ADMINS), ("Contributors", CONTRIBS), ("Projekt-0099 Team", TEAM))]}
        if "/graph/memberships/" in path:
            return self.membership(method, path.split("/memberships/")[1].split("/"), query, admin)
        if "/securityroles/" in path:
            return self.role(method, path, body)
        if "/accesscontrollists/" in path:
            namespace, token = path.rsplit("/", 1)[1], query["token"]
            tokens = [t for n, t in sorted(self.aces) if n == namespace and (t == token or t[:len(token) + 1] in (token + "/", token + "\\", token + ":"))]
            # Wie Azure DevOps: Zur angefragten Identität kommt auch ohne Eintrag eine Zeile mit 0 und 0.
            rows = [(token, 0)] + [(t, 3) for t in tokens]
            return {"value": [{"token": t, "acesDictionary": {MY_DESCRIPTOR: {"allow": a, "deny": 0}}} for t, a in rows]}
        if "/accesscontrolentries/" in path:
            entry = (path.rsplit("/", 1)[1], query["token"])
            if entry[1] not in self.stubborn:
                self.aces.discard(entry)
            return {}
        if path.endswith("/distributedtask/environments"):
            return {"value": [{"id": i, "name": n} for i, n in self.environments.items()]}
        if path.endswith("/serviceendpoint/endpoints"):
            return {"value": [{"id": e, "name": e.replace("e-", "sc-kundenportal-", 1)} for e in self.endpoints[path.split("/")[4]]]}
        if path.endswith("/wit/classificationnodes"):
            return {"value": [{"structureType": s, "identifier": s} for s in ("area", "iteration")]}
        raise AssertionError((method, url))

    def membership(self, method, parts, query, admin):
        if len(parts) == 1:
            if query["direction"] == "Up":
                return {"value": [{"containerDescriptor": c} for c, m in self.members.items() if parts[0] in m]}
            return {"value": [{"memberDescriptor": m} for m in sorted(self.members[parts[0]])]} if admin else None
        subject, container = parts
        if method == "PUT":
            self.members[container].add(subject)
        elif method == "DELETE":
            self.members[container].discard(subject)
        elif subject not in self.members[container] or not admin:
            return None
        return {}

    def role(self, method, path, body):
        scope, resource = path.split("/scopes/")[1].split("/roleassignments/resources/")
        project, _, item = resource.partition("_")
        namespace, token = {
            scaffold.ENVIRONMENT_ROLE: (scaffold.ENVIRONMENT_NAMESPACE, f"Environments/{project}/{item}"),
            scaffold.ENDPOINT_ROLE: (scaffold.ENDPOINT_NAMESPACE, f"endpoints/{project}/{item}"),
            scaffold.ENDPOINT_COLLECTION_ROLE: (scaffold.ENDPOINT_NAMESPACE, f"endpoints/Collection/{item}")}[scope]
        if method == "PUT":
            self.group_roles[token] = body[0]
        elif method == "PATCH" and body == [SCAFFOLD_ID] and token not in self.stubborn:
            self.aces.discard((namespace, token))
        rows = [{"identity": {"id": SCAFFOLD_ID}, "role": {"name": "Administrator"}, "access": "assigned"}] if (namespace, token) in self.aces else []
        rows.append({"identity": {"id": ADMINS_ID}, "role": {"name": "Reader"}, "access": "inherited"})
        if token in self.group_roles:
            rows.append({"identity": {"id": self.group_roles[token]["userId"]}, "role": {"name": self.group_roles[token]["roleName"]}, "access": "assigned"})
        return {"value": rows}


class HandOverTest(unittest.TestCase):
    def hand_over(self, org, created=True, requester=PERSON, **values):
        """Ausgabe und Fehlertext (None: in Ordnung). Pausen zählt slept, ohne zu warten."""
        self.slept = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            saved = os.environ.get("TF_BUILD")
            os.environ["TF_BUILD"] = "True"
            try:
                self.assertEqual(scaffold.run_hand_over(org, CENTRAL, TARGET, requester, created, self.slept.append, **values), 0)
                error = None
            except scaffold.ScaffoldError as caught:
                error = str(caught)
            finally:
                os.environ.pop("TF_BUILD") if saved is None else os.environ.update(TF_BUILD=saved)
        return out.getvalue(), error

    def test_danach_in_keiner_gruppe_und_ohne_eigene_rechte(self):
        org = FakeOrganization()
        out, error = self.hand_over(org)
        self.assertIsNone(error)
        self.assertEqual(variables(out, "seedHandOver"), "done")
        self.assertFalse([group for group, members in org.members.items() if MY_SUBJECT in members])
        # Nur im Zielprojekt: Rechte im zentralen Projekt und in anderen bleiben.
        self.assertEqual(org.aces, org.keep)
        self.assertEqual(org.members[ADMINS], {"aad.person"})
        self.assertEqual(org.members[CONTRIBS], {TEAM})
        self.assertEqual(org.group_roles, {f"Environments/{TARGET}/{i}": {"roleName": "Administrator", "userId": ADMINS_ID} for i in (1, 2)})

    def test_reihenfolge(self):
        org = FakeOrganization()
        self.hand_over(org)
        def first(method, part):
            return next(i for i, call in enumerate(org.log) if call[0] == method and part in call[1])
        add_admin = first("PUT", f"/memberships/aad.person/{ADMINS}")
        give_role = [i for i, call in enumerate(org.log) if call[0] == "PUT" and "/securityroles/" in call[1]]
        removals = [i for i, call in enumerate(org.log) if call[0] in ("PATCH", "DELETE")]
        self.assertEqual(add_admin, 0)
        self.assertLess(max(give_role), min(removals))
        # Zuletzt die eigene Mitgliedschaft in Project Administrators
        self.assertEqual(org.log[-1][:2], ("DELETE", f"/_apis/graph/memberships/{MY_SUBJECT}/{ADMINS}"))
        self.assertLess(first("DELETE", f"/memberships/{MY_SUBJECT}/{TEAM}"), len(org.log) - 1)

    def test_ohne_neuen_projektadmin_bleibt_alles(self):
        org = FakeOrganization(refuse=[f"/memberships/aad.person/{ADMINS}"])
        before = set(org.aces)
        out, error = self.hand_over(org)
        self.assertIsNotNone(error)
        self.assertIsNone(variables(out, "seedHandOver"))
        self.assertEqual((org.aces, org.members[ADMINS]), (before, {MY_SUBJECT}))

    def test_aufgenommen_aber_nicht_zu_sehen(self):
        class Lost(FakeOrganization):
            def membership(self, method, parts, query, admin):
                return {} if method == "PUT" else super().membership(method, parts, query, admin)
        org = Lost()
        _, error = self.hand_over(org)
        self.assertIn("behält seine Rechte", error)
        self.assertFalse([c for c in org.log if c[0] in ("PATCH", "DELETE")])

    def test_environment_ohne_neuen_administrator_bleibt_alles(self):
        class Lost(FakeOrganization):
            def role(self, method, path, body):
                return super().role("GET" if method == "PUT" else method, path, body)
        org = Lost()
        out, error = self.hand_over(org)
        self.assertIn("kundenportal-dev: Project Administrators ist dort", error)
        self.assertIsNone(variables(out, "seedHandOver"))
        self.assertFalse([c for c in org.log if c[0] in ("PATCH", "DELETE")])

    RUN = {"name": "kundenportal", "environments": ["dev"]}

    def late_read(self, part, reads, before):
        """GETs mit part im Pfad zeigen erst nach reads Antworten den neuen Stand; None: nie."""
        class Late(FakeOrganization):
            seen = 0

            def answer(self, method, url, body):
                current = super().answer(method, url, body)
                if method == "GET" and part in url and (reads is None or self.seen < reads):
                    self.seen += 1
                    return before(current)
                return current
        return Late()

    def nothing_given(self, org):
        self.assertFalse([c for c in org.log if c[0] in ("PATCH", "DELETE")])
        self.assertIn(MY_SUBJECT, org.members[ADMINS])

    def test_rolle_kommt_nach(self):
        class Late(FakeOrganization):
            old = 0

            def role(self, method, path, body):
                current = super().role(method, path, body)
                if method == "PUT":
                    self.old = 3
                elif method == "GET" and self.old:
                    self.old -= 1
                    return {"value": [a for a in current["value"] if a["identity"]["id"] != ADMINS_ID]}
                return current
        for values in ({}, self.RUN):
            org = Late()
            out, error = self.hand_over(org, **values)
            with self.subTest(values=values):
                self.assertIsNone(error)
                self.assertEqual((variables(out, "seedHandOver"), len(self.slept)), ("done", 2))
                self.assertEqual((sum(c[0] == "PUT" and "/securityroles/" in c[1] for c in org.log), org.aces), (2, org.keep))

    def test_rolle_bleibt_aus(self):
        class Lost(FakeOrganization):
            def role(self, method, path, body):
                return super().role("GET" if method == "PUT" else method, path, body)
        org = Lost()
        out, error = self.hand_over(org)
        self.assertEqual(error.count("nicht Administrator"), 2)
        self.assertEqual(sum(self.slept), 60)
        self.assertIsNone(variables(out, "seedHandOver"))
        self.nothing_given(org)

    def test_eigene_rolle_am_neuen_environment_noch_nicht_zu_sehen(self):
        # Ohne die Werte des Laufs bliebe das Environment ohne Administrator, und der Lauf wäre grün.
        org = self.late_read("/securityroles/", 2, lambda current: {"value": []})
        self.assertIsNone(self.hand_over(org, **self.RUN)[1])
        self.assertEqual(set(org.group_roles), {f"Environments/{TARGET}/{i}" for i in (1, 2)})

    def test_neue_environments_und_service_connections_kommen_nach(self):
        for part, label in ((f"/{TARGET}/_apis/distributedtask/environments", "Environment kundenportal-dev, kundenportal-dev-app"),
                            (f"/{TARGET}/_apis/serviceendpoint/endpoints", "Service Connection sc-kundenportal-dev")):
            with self.subTest(part=part):
                org = self.late_read(part, 2, lambda current: {"value": []})
                self.assertIsNone(self.hand_over(org, **self.RUN)[1])
                self.assertEqual((self.slept, org.aces, len(org.group_roles)), ([2, 3], org.keep, 2))
                org = self.late_read(part, None, lambda current: {"value": []})
                out, error = self.hand_over(org, **self.RUN)
                self.assertIn(f"{label} nicht zu sehen", error)
                self.assertIsNone(variables(out, "seedHandOver"))
                self.nothing_given(org)

    def test_genannte_projektadmins_kommen_nach(self):
        # Die startende Person wird nicht Projektadministrator, nur weil die genannten noch fehlen.
        def leitung(reads):
            org = self.late_read(f"/memberships/{ADMINS}?", reads, lambda current: {"value": [{"memberDescriptor": MY_SUBJECT}]})
            org.members[ADMINS].add("aad.leitung")
            return org
        named = {"project_administrators": ["leitung@example.org"]}
        org = leitung(2)
        self.assertIsNone(self.hand_over(org, **named)[1])
        self.assertEqual((org.members[ADMINS], self.slept), ({"aad.leitung"}, [2, 3]))
        org = leitung(None)
        self.assertIn("projectAdministrators ist niemand", self.hand_over(org, **named)[1])
        self.assertNotIn("aad.person", org.members[ADMINS])
        self.nothing_given(org)

    def test_aufruf_mit_den_werten_des_laufs(self):
        seen = {}
        original = scaffold.run_hand_over
        self.addCleanup(setattr, scaffold, "run_hand_over", original)
        scaffold.run_hand_over = lambda *args, **values: seen.update(values) or 0
        saved = os.environ.get("SYSTEM_TEAMPROJECTID")
        self.addCleanup(lambda: os.environ.pop("SYSTEM_TEAMPROJECTID", None) if saved is None else os.environ.update(SYSTEM_TEAMPROJECTID=saved))
        os.environ["SYSTEM_TEAMPROJECTID"] = CENTRAL
        argv = ["hand-over", "--project-id", TARGET, "--name", "kundenportal", "--environments-json", '["dev"]',
                "--project-administrators-json", '["leitung@example.org"]']
        self.assertEqual(scaffold.main(argv, lambda: FakeAzureDevOps({})), 0)
        self.assertEqual(seen, {**self.RUN, "project_administrators": ["leitung@example.org"]})

    def test_vorhandener_projektadmin_die_person_bekommt_keine_rechte(self):
        org = FakeOrganization(administrators=(MY_SUBJECT, "aad.leitung"))
        out, error = self.hand_over(org)
        self.assertIsNone(error)
        self.assertEqual(org.members[ADMINS], {"aad.leitung"})
        self.assertIn("aad.person", org.members[CONTRIBS])
        self.assertEqual(org.aces, org.keep)

    def test_person_schon_projektadmin_verlaesst_contributors(self):
        org = FakeOrganization(administrators=(MY_SUBJECT, "aad.person"))
        self.assertIsNone(self.hand_over(org)[1])
        self.assertNotIn("aad.person", org.members[CONTRIBS])

    def test_nicht_selbst_angelegtes_projekt_bleibt_unveraendert(self):
        org = FakeOrganization(administrators=(MY_SUBJECT, "aad.leitung"))
        out, error = self.hand_over(org, created=False)
        self.assertIsNone(error)
        self.assertEqual((variables(out, "seedHandOver"), org.log), ("skipped", []))

    def test_rollen_api_lehnt_ab_dann_ueber_die_zugriffsliste(self):
        org = FakeOrganization()
        original = org.role
        org.role = lambda method, path, body: None if method == "PATCH" else original(method, path, body)
        self.assertIsNone(self.hand_over(org)[1])
        self.assertEqual(org.aces, org.keep)

    def test_reste_werden_genannt_und_der_lauf_scheitert(self):
        org = FakeOrganization(stubborn=[f"{TARGET}\\team"])
        out, error = self.hand_over(org)
        self.assertEqual(variables(out, "seedHandOver"), "partial")
        self.assertIn(f"Gruppen und Teams: {TARGET}\\team", error)
        self.assertNotIn("Environments", error)
        # Trotz Rest nicht mehr Projektadministrator.
        self.assertNotIn(MY_SUBJECT, org.members[ADMINS])

    def test_eigene_mitgliedschaft_bleibt(self):
        org = FakeOrganization(refuse=[f"/memberships/{MY_SUBJECT}/{ADMINS}"])
        out, error = self.hand_over(org)
        self.assertEqual(variables(out, "seedHandOver"), "partial")
        self.assertIn("Mitglied von Project Administrators (Entfernen abgelehnt: 403 abgelehnt)", error)
        # Nach einer Ablehnung hilft Warten nicht.
        self.assertEqual(self.slept, [])

    def stale(self, path, reads):
        """Entfernte Mitgliedschaften unter path zeigt Azure DevOps noch reads-mal; None: für immer."""
        class Stale(FakeOrganization):
            def __init__(self):
                super().__init__()
                self.before, self.left = {}, reads

            def answer(self, method, url, body):
                current = super().answer(method, url, body)
                if path not in url or method not in ("GET", "DELETE"):
                    return current
                if method == "DELETE":
                    self.removed = True
                elif not getattr(self, "removed", False):
                    self.before[url] = current
                elif self.left is None or self.left > 0:
                    self.left = self.left and self.left - 1
                    return self.before.get(url, {})
                return current
        return Stale()

    def test_eigene_mitgliedschaft_noch_kurz_zu_sehen(self):
        org = self.stale(f"/memberships/{MY_SUBJECT}/{ADMINS}", 2)
        out, error = self.hand_over(org)
        self.assertIsNone(error)
        self.assertEqual((variables(out, "seedHandOver"), len(self.slept)), ("done", 2))
        self.assertEqual(sum(call[:2] == ("DELETE", f"/_apis/graph/memberships/{MY_SUBJECT}/{ADMINS}") for call in org.log), 1)

    def test_eigene_mitgliedschaft_dauerhaft_zu_sehen(self):
        out, error = self.hand_over(self.stale(f"/memberships/{MY_SUBJECT}/{ADMINS}", None))
        self.assertEqual(variables(out, "seedHandOver"), "partial")
        self.assertIn("Mitglied von Project Administrators", error)
        self.assertNotIn("Entfernen abgelehnt", error)
        self.assertTrue(30 <= sum(self.slept) <= 60, self.slept)

    def test_person_noch_kurz_in_contributors_zu_sehen(self):
        org = self.stale(f"/memberships/aad.person/{CONTRIBS}", 1)
        out, error = self.hand_over(org)
        self.assertIsNone(error)
        self.assertEqual((variables(out, "seedHandOver"), len(self.slept)), ("done", 1))

    def test_eintrag_noch_kurz_zu_sehen(self):
        class Late(FakeOrganization):
            looks = 0

            def answer(self, method, url, body):
                if method == "GET" and f"/accesscontrollists/{BUILD_NS}" in url:
                    self.looks += 1
                    if self.looks == 2:
                        return {"value": [{"token": f"{TARGET}/12", "acesDictionary": {MY_DESCRIPTOR: {"allow": 3, "deny": 0}}}]}
                return super().answer(method, url, body)
        out, error = self.hand_over(Late())
        self.assertIsNone(error)
        self.assertEqual((variables(out, "seedHandOver"), len(self.slept)), ("done", 1))

    def test_entfernen_beantwortet_mit_nicht_vorhanden(self):
        # 404 auf das DELETE: nichts zu entfernen, es zählt das Nachsehen.
        org = FakeOrganization()
        original = org.answer

        def answer(method, url, body):
            if method == "DELETE" and f"/memberships/{MY_SUBJECT}/{ADMINS}" in url:
                org.members[ADMINS].discard(MY_SUBJECT)
                org.status = 404
                return None
            return original(method, url, body)
        org.answer = answer
        self.assertIsNone(self.hand_over(org)[1])

    def test_entfernen_und_nachsehen_abgelehnt(self):
        # Weder entfernt noch lesbar ist kein Beleg für die Abgabe.
        class Closed(FakeOrganization):
            def answer(self, method, url, body):
                if f"/memberships/{MY_SUBJECT}/{ADMINS}" in url:
                    return None
                return super().answer(method, url, body)
        out, error = self.hand_over(Closed())
        self.assertEqual(variables(out, "seedHandOver"), "partial")
        self.assertIn("Entfernen abgelehnt", error)

    def test_eigene_gruppen_nicht_lesbar(self):
        class Blind(FakeOrganization):
            def answer(self, method, url, body):
                return None if "direction=Up" in url else super().answer(method, url, body)
        out, error = self.hand_over(Blind())
        self.assertEqual(variables(out, "seedHandOver"), "partial")
        self.assertIn("Gruppen (nicht prüfbar)", error)

    def test_abgelehntes_entfernen_steht_beim_rest(self):
        org = FakeOrganization(refuse=[f"/memberships/{MY_SUBJECT}/{TEAM}"])
        _, error = self.hand_over(org)
        self.assertIn("Mitglied von [Projekt-0099]\\Projekt-0099 Team", error)
        self.assertIn("Entfernen abgelehnt, [Projekt-0099]\\Projekt-0099 Team: 403 abgelehnt", error)
        org = FakeOrganization(refuse=[f"/memberships/{MY_SUBJECT}/{TEAM}"])
        org.status = 404
        self.assertNotIn("Entfernen abgelehnt", self.hand_over(org)[1])

    def test_unlesbare_zugriffsliste_gilt_nicht_als_leer(self):
        class Blind(FakeOrganization):
            def answer(self, method, url, body):
                return None if f"/accesscontrollists/{self.hidden}" in url else super().answer(method, url, body)
        org = Blind()
        org.hidden = GIT_NS
        out, error = self.hand_over(org)
        self.assertIn("Git (nicht prüfbar)", error)
        org = Blind()
        org.hidden = scaffold.OTHER_ACLS[0][0]
        out, error = self.hand_over(org)
        self.assertIsNone(error)
        self.assertIn("Nicht prüfbar", out)

    def test_lauf_ohne_person(self):
        _, error = self.hand_over(FakeOrganization(), requester=SCAFFOLD_ID)
        self.assertIn("projectAdministrators setzen", error)


class HandedOverTest(unittest.TestCase):
    """Ein erneuter Lauf gegen ein abgegebenes Projekt endet mit klarer Meldung, bevor er etwas ändert."""

    SINCE = "2027-01-15T10:00:00Z"

    def test_state_und_mark(self):
        az = FakeAz({REGISTRY: json.dumps({"projectId": TARGET, "adoProject": "Projekt-0042", "createdByScaffold": True})})
        storage = scaffold.Storage(az, "st", "c")
        _, out = pipeline_output(scaffold.run_state, storage, "kundenportal", "Projekt-0042")
        self.assertIsNone(variables(out, "seedHandedOver"))
        quiet(scaffold.run_mark, storage, "kundenportal", TARGET, "17")
        entry = json.loads(az.blobs[REGISTRY])
        self.assertEqual((entry["projectId"], entry["createdByScaffold"], entry["handedOverBuildId"]), (TARGET, True, "17"))
        _, out = pipeline_output(scaffold.run_state, storage, "kundenportal", "projekt-0042")
        self.assertEqual(variables(out, "seedHandedOver"), entry["handedOver"])
        # Derselbe Seed-Name für ein anderes Projekt: Das meldet reserve.
        _, out = pipeline_output(scaffold.run_state, storage, "kundenportal", "Projekt-0099")
        self.assertIsNone(variables(out, "seedHandedOver"))

    def test_mark_nur_am_eigenen_eintrag(self):
        for blobs in ({}, {REGISTRY: json.dumps({"projectId": "anders"})}):
            az = FakeAz(blobs)
            with self.subTest(blobs=blobs), self.assertRaisesRegex(scaffold.ScaffoldError, "gehört zu einem anderen"):
                scaffold.run_mark(scaffold.Storage(az, "st", "c"), "kundenportal", TARGET, "17")
            self.assertEqual(az.blobs, blobs)

    def test_projekt_nicht_mehr_sichtbar(self):
        for mode in scaffold.MODES:
            fake = FakeAzureDevOps({})
            with self.subTest(mode=mode), self.assertRaisesRegex(scaffold.ScaffoldError, f"seit {self.SINCE} abgegeben.*nichts geändert"):
                quiet(scaffold.run_check, fake, options(mode=mode, handed_over=self.SINCE), CENTRAL)
            self.assertEqual({method for method, _, _ in fake.calls}, {"GET"})

    def visible(self, member):
        routes = base_routes()
        routes.update({
            ("GET", f"{ORG}/_apis/connectionData"): {"authenticatedUser": {"id": SCAFFOLD_ID}},
            ("GET", f"{VSSPS}/_apis/graph/descriptors/*"): {"value": "scp.projekt"},
            ("GET", f"{VSSPS}/_apis/graph/groups"): {"value": [
                {"principalName": "[Projekt-0042]\\Project Administrators", "descriptor": ADMINS},
                {"principalName": "[Projekt-0042]\\Sentinel Seed Scaffold", "descriptor": "vssgp.optin"},
                {"principalName": "[Projekt-0042]\\Contributors", "descriptor": CONTRIBS}]},
            ("GET", f"{VSSPS}/_apis/graph/memberships/{MY_SUBJECT}/{member}"): {}})
        identities = routes[("GET", f"{VSSPS}/_apis/identities")]
        routes[("GET", f"{VSSPS}/_apis/identities")] = lambda url, body: (
            {"value": [{"descriptor": MY_DESCRIPTOR, "subjectDescriptor": MY_SUBJECT}]} if f"identityIds={SCAFFOLD_ID}" in url else identities(url, body))
        return FakeAzureDevOps(routes)

    def test_projekt_noch_sichtbar_aber_ohne_rechte(self):
        with self.assertRaisesRegex(scaffold.ScaffoldError, "abgegeben"):
            quiet(scaffold.run_check, self.visible(CONTRIBS), options(handed_over=self.SINCE), CENTRAL)

    def test_wieder_freigeschaltet(self):
        for group in (ADMINS, "vssgp.optin"):
            with self.subTest(group=group):
                result, out = quiet(scaffold.run_check, self.visible(group), options(handed_over=self.SINCE), CENTRAL)
                self.assertEqual(result, 0)
                self.assertIn("wieder freigeschaltet", out)

    def test_nicht_gesetzte_variable(self):
        # Ohne Vermerk bleibt $(seedHandedOver) stehen und gilt als nicht abgegeben.
        saved = os.environ.get("SYSTEM_TEAMPROJECTID")
        self.addCleanup(lambda: os.environ.pop("SYSTEM_TEAMPROJECTID", None) if saved is None else os.environ.update(SYSTEM_TEAMPROJECTID=saved))
        os.environ["SYSTEM_TEAMPROJECTID"] = CENTRAL
        argv = ["check", "--name", "kundenportal", "--mode", "new", "--ado-project", "Projekt-0042", "--repository", "kundenportal",
                "--requester-id", PERSON, "--environments-json", '["dev"]', "--handed-over"]
        self.assertEqual(quiet(scaffold.main, argv + ["$(seedHandedOver)"], lambda: FakeAzureDevOps(base_routes()))[0], 0)
        with self.assertRaisesRegex(scaffold.ScaffoldError, "abgegeben"):
            quiet(scaffold.main, argv + [self.SINCE], lambda: FakeAzureDevOps({}))


REQUESTER = "d1111111-1111-1111-1111-111111111111"
OTHER_PERSON = "e1111111-1111-1111-1111-111111111111"


class CreationWorld(FakeAzureDevOps):
    """Azure DevOps und Registry über mehrere Läufe mit createProject; run spielt die Schritte aus
    templates/scaffold.yml durch und reicht die Variablen weiter."""

    def __init__(self, groups=()):
        super().__init__({})
        self.az = FakeAz(groups=groups)
        self.projects, self.members = {}, {ADMINS: set(), CONTRIBS: set()}
        self.finished, self.refuse, self.stop_after, self.hidden = True, set(), None, False
        self.now = datetime.datetime(2027, 1, 10, 8, 0, 0)
        self.builds, self.posts = 0, 0

    def add_project(self, description="", admins=("aad.fremd",), project_id="f0000000-0000-0000-0000-000000000000"):
        self.projects["projekt-0099"] = {"id": project_id, "name": "Projekt-0099", "description": description, "state": "wellFormed"}
        self.members = {ADMINS: set(admins), CONTRIBS: set()}

    def request(self, method, url, body=None, missing_ok=False):
        self.calls.append((method, url, body))
        self.attempts = 1
        result = None if any(r[0] == method and r[1] in url for r in self.refuse) else self.answer(method, url.split("?")[0], url, body)
        self.refusal = "" if result is not None else "400 abgelehnt"
        if result is None and not missing_ok:
            scaffold.fail(f"403 {method} {url}")
        return result

    def answer(self, method, path, url, body):
        subjects = {REQUESTER: "aad.person", OTHER_PERSON: "aad.andere"}
        if (method, path) == ("POST", f"{ORG}/_apis/projects"):
            if body["name"].lower() in self.projects:
                return None
            self.posts += 1
            self.add_project(body["description"], {MY_SUBJECT}, f"{self.posts:08d}-0000-0000-0000-000000000000")
            return {"id": "op1"}
        if "/_apis/projects/" in path:
            wanted = path.rsplit("/", 1)[1].lower()
            return None if self.hidden else next((dict(p) for n, p in self.projects.items() if wanted in (n, p["id"])), None)
        if path.endswith("/_apis/operations/op1"):
            return {"status": "succeeded" if self.finished else "inProgress"}
        if path.endswith("/process/processes"):
            return {"value": [{"id": "basic-id", "name": "Basic"}]}
        if path.endswith("/serviceendpoint/endpoints"):
            return {"value": [{"id": "e-github", "name": "github-example"}]}
        if path.endswith("/_apis/connectionData"):
            return {"authenticatedUser": {"id": SCAFFOLD_ID}}
        if path == f"{VSSPS}/_apis/identities":
            if f"identityIds={SCAFFOLD_ID}" in url:
                return {"value": [{"descriptor": MY_DESCRIPTOR, "subjectDescriptor": MY_SUBJECT}]}
            if "identityIds=" in url:
                subject = next(s for p, s in subjects.items() if p in url)
                return {"value": [{"descriptor": subject, "memberOf": [c for c, m in self.members.items() if subject in m]}]}
            return {"value": [{"isContainer": True, "providerDisplayName": "[Projekt-0099]\\Contributors", "descriptor": CONTRIBS}]}
        if "/graph/descriptors/" in path:
            return {"value": subjects.get(path.rsplit("/", 1)[1], "scp.projekt")}
        if path.endswith("/graph/groups"):
            return {"value": [{"principalName": f"[Projekt-0099]\\{n}", "descriptor": d}
                              for n, d in (("Project Administrators", ADMINS), ("Contributors", CONTRIBS))]}
        if "/graph/memberships/" in path:
            parts = path.split("/memberships/")[1].split("/")
            if len(parts) == 1:
                return {"value": [{"memberDescriptor": m} for m in sorted(self.members[parts[0]])]}
            if method == "PUT":
                self.members[parts[1]].add(parts[0])
            return {"containerDescriptor": parts[1]} if parts[0] in self.members[parts[1]] else None
        raise AssertionError((method, url))

    def run(self, person=REQUESTER, project="Projekt-0099", dry_run=False, name="kundenportal"):
        """Ein Lauf mit createProject. Liefert Variablen und Fehlertext (None: in Ordnung)."""
        self.builds += 1
        build, values, storage = str(self.builds), {}, scaffold.Storage(self.az, "st", "c")

        def step(label, function, *args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                saved = os.environ.get("TF_BUILD")
                os.environ["TF_BUILD"] = "True"
                try:
                    function(*args)
                finally:
                    os.environ.pop("TF_BUILD") if saved is None else os.environ.update(TF_BUILD=saved)
                    self.log = getattr(self, "log", "") + out.getvalue()
                    values.update(re.findall(r"^##vso\[task\.setvariable variable=(\w+)(?:;issecret=true)?\](.*)$", out.getvalue(), re.M))
            if self.stop_after == label:
                raise KeyboardInterrupt

        def reservation(**extra):
            return reserve_options(name=name, mode="createProject", project_name=project, repository="", build_id=build, dry_run=dry_run,
                                   token=values.get("seedCreationToken", ""), **extra)
        token = lambda: values.get("seedCreationToken", "")
        try:
            step("state", scaffold.run_state, storage, name, project, "createProject", person, lambda: self.now)
            step("check", scaffold.run_check, self, options(name=name, mode="createProject", ado_project=project, repository="", requester_id=person,
                                                            creation_token=token()), CENTRAL, lambda seconds: None)
            known = values["seedProjectId"] if values["seedProjectExists"] == "true" else ""
            step("prepare", scaffold.run_prepare, reservation(project_id=known, requester_id=person), self.az, lambda: self.now)
            step("create", scaffold.run_create_project, self, create_options(name=name, project=project, requester_id=person, token=token(),
                                                                          dry_run=dry_run, timeout=6), lambda seconds: None)
            if not dry_run:
                step("reserve", scaffold.run_reserve, reservation(project_id=values["seedProjectId"], created=values["seedProjectCreated"] == "true"), self.az)
            return values, None
        except KeyboardInterrupt:
            return values, "abgebrochen"
        except scaffold.ScaffoldError as error:
            if values.get("seedCreationRefused") == "true":
                step("release", scaffold.run_release, storage, name, build, token())
            return values, str(error)

    def project_created(self, values, dry_run=False):
        """projectCreated im Ergebnis dieses Laufs."""
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "scaffold-result.json")
            quiet(scaffold.run_result, path, {"SEED_MODE": "createProject", "SEED_DRY_RUN": str(dry_run).lower(), "SEED_NAME": "kundenportal",
                                              "SEED_PROJECT_ID": values.get("seedProjectId", "$(seedProjectId)"),
                                              "SEED_CREATED_BY_SCAFFOLD": values.get("seedCreatedByScaffold", "")})
            return json.loads(Path(path).read_text(encoding="utf-8"))["projectCreated"]

    @property
    def entry(self):
        return json.loads(self.az.blobs[REGISTRY]) if REGISTRY in self.az.blobs else None


class RepeatedCreationTest(unittest.TestCase):
    """createProject nach einem Abbruch: dieselbe Person führt es zu Ende, sonst niemand."""

    def completed(self, world, values, error):
        self.assertIsNone(error)
        self.assertEqual((values["seedProjectCreated"], values["seedCreation"]), ("true", "done"))
        entry = world.entry
        self.assertEqual((entry["projectId"], entry["createdByScaffold"]), (world.projects["projekt-0099"]["id"], True))
        self.assertEqual((values["seedProjectId"], world.project_created(values)), (entry["projectId"], True))
        self.assertFalse({"creation", "resumedBuildId"} & set(entry))
        self.assertIn("aad.person", world.members[CONTRIBS])
        self.assertEqual(world.posts, 1)
        # new gibt die Rechte danach ab.
        _, out = pipeline_output(scaffold.run_reserve, reserve_options(project_id=entry["projectId"], project_name="Projekt-0099"), world.az)
        self.assertEqual(variables(out, "seedProjectCreated"), "true")

    def untouched(self, world, before):
        self.assertEqual((world.az.blobs, world.members), before)

    def snapshot(self, world):
        return dict(world.az.blobs), {k: set(v) for k, v in world.members.items()}

    def test_ohne_abbruch(self):
        world = CreationWorld()
        self.completed(world, *world.run())
        # Die Kennung steht nur in geheimen Variablen, sonst nirgends im Log.
        token = re.search(r"Vorgang ([0-9a-f]{32})", world.projects["projekt-0099"]["description"])[1]
        self.assertEqual({line for line in world.log.splitlines() if token in line},
                         {f"##vso[task.setvariable variable=seedCreationToken;issecret=true]{token}"})

    def test_zeitlimit_beim_anlegen(self):
        world = CreationWorld()
        world.finished = False
        values, error = world.run()
        self.assertIn("nicht fertig", error)
        self.assertEqual((values["seedCreation"], values["seedCreationUntil"], world.entry.get("projectId")), ("open", "2027-01-17T08:00:00Z", None))
        self.completed(world, *world.run())

    def test_projekt_entsteht_noch(self):
        world = CreationWorld()
        world.finished = False
        world.run()
        world.projects["projekt-0099"].update(state="createPending", description="")
        for hidden, expected in ((True, "abgelehnt"), (False, "noch nicht fertig")):
            world.hidden = hidden
            values, error = world.run()
            with self.subTest(hidden=hidden):
                self.assertIn(expected, error)
                # Die Vormerkung des ersten Laufs bleibt trotz der Ablehnung.
                self.assertEqual((values["seedCreation"], bool(world.entry["creation"])), ("open", True))
        token = world.entry["creation"]["token"]
        world.projects["projekt-0099"].update(state="wellFormed", description=scaffold.creation_description("kundenportal", token))
        self.completed(world, *world.run())

    def test_aufnahme_scheitert(self):
        for by_hand in (False, True):
            world = CreationWorld()
            world.refuse = {("PUT", "/graph/memberships/")}
            values, error = world.run()
            with self.subTest(by_hand=by_hand):
                self.assertIn("wiederholen; er macht hier weiter", error)
                self.assertEqual(values["seedCreation"], "open")
                if by_hand:
                    world.members[CONTRIBS].add("aad.person")
                else:
                    world.refuse = set()
                self.completed(world, *world.run())

    def test_abbruch_nach_jedem_schritt(self):
        for step in ("state", "check", "prepare", "create", "reserve"):
            world = CreationWorld()
            world.stop_after = step
            values, error = world.run()
            self.assertEqual(error, "abgebrochen")
            # Erst mit dem Eintrag in der Registry gilt das Projekt als angelegt.
            self.assertIs(world.project_created(values), True if step == "reserve" else None)
            world.stop_after = None
            with self.subTest(step=step):
                values, error = world.run()
                if step == "reserve":
                    # Schon fertig: Der Eintrag bleibt, wie er ist.
                    self.assertIsNone(error)
                    self.assertTrue(world.entry["createdByScaffold"])
                    self.assertIs(world.project_created(values), True)
                else:
                    self.completed(world, values, error)

    def test_new_vor_dem_abschluss(self):
        world = CreationWorld()
        world.stop_after = "create"
        world.run()
        for mode in ("new", "migrate", "enableBranchPolicy"):
            with self.subTest(mode=mode), self.assertRaisesRegex(scaffold.ScaffoldError, "nicht zu Ende gelaufen"):
                quiet(scaffold.run_reserve, reserve_options(mode=mode, project_id=world.projects["projekt-0099"]["id"]), world.az)

    def test_dry_run_prueft_den_namen_ohne_zu_schreiben(self):
        world = CreationWorld()
        self.assertIsNone(world.run(dry_run=True)[1])
        self.assertEqual((world.az.blobs, world.posts), ({}, 0))
        taken = {"Resource Groups": CreationWorld(groups=["rg-kundenportal-dev"]), "Terraform-State": CreationWorld(), "Projekt-0007": CreationWorld()}
        taken["Terraform-State"].az.blobs["kundenportal/dev.tfstate"] = "{}"
        taken["Projekt-0007"].az.blobs[REGISTRY] = json.dumps({"projectId": "anders", "adoProject": "Projekt-0007"})
        for part, world in taken.items():
            for dry_run in (True, False):
                with self.subTest(part=part, dry_run=dry_run):
                    before = self.snapshot(world)
                    self.assertIn(part, world.run(dry_run=dry_run)[1])
                    # Auch im echten Lauf, bevor das Projekt entsteht.
                    self.assertEqual((world.posts, world.projects), (0, {}))
                    self.untouched(world, before)

    def test_dry_run_waehrend_ein_lauf_offen_ist(self):
        world = CreationWorld()
        world.refuse = {("PUT", "/graph/memberships/")}
        world.run()
        before = self.snapshot(world)
        values, error = world.run(dry_run=True)
        self.assertEqual((error, values["seedCreation"]), (None, "open"))
        self.assertIsNone(world.project_created(values, dry_run=True))
        self.untouched(world, before)

    def test_ablehnung_gibt_den_namen_frei(self):
        world = CreationWorld()
        world.refuse = {("POST", "/_apis/projects")}
        values, error = world.run()
        self.assertIn("abgelehnt", error)
        self.assertEqual((values["seedCreation"], world.az.blobs), ("released", {}))
        self.assertIsNone(world.project_created(values))

    def test_ablehnung_nach_unklarem_fehler_behaelt_den_namen(self):
        world = CreationWorld()
        original = world.request

        def request(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "POST":
                world.attempts = 2
                world.refusal = "400 gibt es schon"
                return None
            return result
        world.request = request
        self.assertEqual(world.run()[0]["seedCreation"], "open")
        world.request = original
        self.completed(world, *world.run())

    def test_release_nur_die_eigene_neue_vormerkung(self):
        world = CreationWorld()
        world.stop_after = "prepare"
        world.run()
        token, storage = world.entry["creation"]["token"], scaffold.Storage(world.az, "st", "c")
        pending = world.az.blobs[REGISTRY]
        resumed = json.dumps({**json.loads(pending), "resumedBuildId": "2"})
        final = json.dumps({"projectId": TARGET, "buildId": "1"})
        for blob, build, given in ((pending, "2", token), (pending, "1", "f" * 32), (pending, "1", ""), (resumed, "1", token), (final, "1", token)):
            with self.subTest(blob=blob, build=build, given=given):
                world.az.blobs[REGISTRY] = blob
                quiet(scaffold.run_release, storage, "kundenportal", build, given)
                self.assertEqual(world.az.blobs[REGISTRY], blob)
        world.az.blobs[REGISTRY] = pending
        quiet(scaffold.run_release, storage, "kundenportal", "1", token)
        self.assertEqual(world.az.blobs, {})

    def test_release_nach_der_uebernahme_durch_einen_zweiten_lauf(self):
        world = self.interrupted("prepare")
        token = world.entry["creation"]["token"]
        world.stop_after = "prepare"
        world.run()
        # Der erste Lauf bekommt seine Ablehnung erst jetzt; der zweite legt das Projekt gerade an.
        quiet(scaffold.run_release, scaffold.Storage(world.az, "st", "c"), "kundenportal", "1", token)
        self.assertEqual(world.entry["resumedBuildId"], "2")
        world.stop_after = None
        self.completed(world, *world.run())

    def blocked(self, world, expected, **run):
        before, calls = self.snapshot(world), len(world.calls)
        values, error = world.run(**run)
        self.assertRegex(error, expected)
        self.assertIn("Administration", error)
        self.assertEqual(values["seedCreation"], "blocked")
        self.assertIsNone(world.project_created(values))
        self.assertNotEqual(values.get("seedProjectCreated"), "true")
        self.assertFalse([c for c in world.calls[calls:] if c[0] != "GET"])
        self.untouched(world, before)

    def interrupted(self, step="create"):
        world = CreationWorld()
        world.stop_after = step
        world.run()
        world.stop_after = None
        return world

    def test_andere_person(self):
        for step in ("prepare", "create"):
            with self.subTest(step=step):
                world = self.interrupted(step)
                self.blocked(world, "anderen Person", person=OTHER_PERSON)
                self.assertNotIn("aad.andere", world.members[CONTRIBS])
                self.completed(world, *world.run())

    def test_fremdes_projekt_gleichen_namens(self):
        # Nach dem Abbruch gelöscht, umbenannt oder nie entstanden; jemand anderes legt den Namen an.
        for description in ("", "Sentinel Seed: kundenportal, angelegt von seed-scaffold",
                            scaffold.creation_description("kundenportal", "f" * 32)):
            for admins in (("aad.fremd",), (MY_SUBJECT,)):
                for member in (False, True):
                    with self.subTest(description=description, admins=admins, member=member):
                        world = self.interrupted("prepare")
                        world.add_project(description, admins)
                        if member:
                            world.members[CONTRIBS].add("aad.person")
                        self.blocked(world, "nicht erkennbar aus dem vorgemerkten Lauf")

    def test_projekt_entsteht_zwischen_pruefung_und_anlegen(self):
        world = CreationWorld()
        prepare = scaffold.run_prepare
        self.addCleanup(setattr, scaffold, "run_prepare", prepare)

        def then_foreign(*args):
            prepare(*args)
            world.add_project()
        scaffold.run_prepare = then_foreign
        values, error = world.run()
        self.assertIn("nicht erkennbar", error)
        self.assertEqual((values["seedProjectCreated"], values["seedCreation"], world.members[CONTRIBS]), ("false", "blocked", set()))
        self.assertNotIn("projectId", world.entry)

    def test_uebernommenes_projekt(self):
        for admins in ({MY_SUBJECT, "aad.leitung"}, {"aad.leitung"}, set()):
            with self.subTest(admins=admins):
                world = self.interrupted()
                world.members[ADMINS] = admins
                self.blocked(world, "andere Projektadministratoren")

    def test_liegen_gebliebene_vormerkung(self):
        for step in ("prepare", "create"):
            with self.subTest(step=step):
                world = self.interrupted(step)
                world.now += datetime.timedelta(days=7)
                self.blocked(world, "nach 7 Tagen")
        world = self.interrupted()
        world.now += datetime.timedelta(days=6, hours=23)
        self.completed(world, *world.run())

    def test_fremder_eintrag(self):
        # Projekt vorhanden, Person Mitglied, der Name gehört aber einem anderen Projekt.
        world = CreationWorld()
        world.add_project()
        world.members[CONTRIBS].add("aad.person")
        world.az.blobs[REGISTRY] = json.dumps({"projectId": TARGET, "adoProject": "Projekt-0042", "createdByScaffold": True})
        self.assertIsNone(world.project_created(world.run()[0]))
        # Auch reserve selbst lehnt ab und lässt keinen Wert stehen.
        values = {}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            os.environ["TF_BUILD"] = "True"
            try:
                with self.assertRaisesRegex(scaffold.ScaffoldError, "gehört schon"):
                    scaffold.run_reserve(reserve_options(mode="createProject", project_id="anders"), world.az)
            finally:
                os.environ.pop("TF_BUILD")
        values["seedCreatedByScaffold"] = variables(out.getvalue(), "seedCreatedByScaffold")
        self.assertEqual(values["seedCreatedByScaffold"], "")

    def test_anderes_projekt(self):
        self.blocked(self.interrupted(), "für das Azure-DevOps-Projekt Projekt-0099", project="Projekt-0100")

    def test_unvollstaendige_vormerkung(self):
        for change in ({"creation": {}}, {"creation": {"token": "", "requesterId": REQUESTER}}, {"creation": {"token": "x" * 32, "requesterId": REQUESTER}},
                       {"created": "bald"}, {"created": None}, {"created": "2099-01-01T00:00:00Z"}):
            with self.subTest(change=change):
                world = self.interrupted()
                world.az.blobs[REGISTRY] = json.dumps({**world.entry, **change})
                self.blocked(world, "unvollständig")

    def test_ohne_bekannte_person(self):
        world = CreationWorld()
        self.assertIn("nicht bekannt", world.run(person="$(Build.RequestedForId)")[1])
        self.assertEqual((world.az.blobs, world.posts), ({}, 0))

    def test_gleichzeitige_laeufe(self):
        # Ein anderer Lauf ändert die Vormerkung zwischen Lesen und Schreiben.
        world = self.interrupted()
        fields = dict(mode="createProject", project_name="Projekt-0099", project_id="", requester_id=REQUESTER, build_id="2")
        entry = world.entry
        original = world.az.etag
        world.az.etag = lambda name: '"0xalt"' if world.az.calls[-1][2] == "show" else original(name)
        with self.assertRaisesRegex(scaffold.ScaffoldError, "gerade geändert"):
            quiet(scaffold.run_prepare, reserve_options(**fields), world.az, lambda: world.now)
        self.assertEqual(world.entry, entry)
        final = {**fields, "project_id": world.projects["projekt-0099"]["id"], "created": True, "token": entry["creation"]["token"]}
        with self.assertRaisesRegex(scaffold.ScaffoldError, "nicht zu Ende gelaufen"):
            quiet(scaffold.run_reserve, reserve_options(**final), world.az)
        self.assertEqual(world.entry, entry)

    def test_eintrag_nur_mit_der_kennung(self):
        world = self.interrupted()
        for token in ("", "f" * 32):
            with self.subTest(token=token), self.assertRaisesRegex(scaffold.ScaffoldError, "nicht zu Ende gelaufen"):
                quiet(scaffold.run_reserve, reserve_options(mode="createProject", project_id=TARGET, created=True, token=token), world.az)

    def test_ohne_vormerkung_kein_projekt(self):
        fake = FakeAzureDevOps(create_routes())
        for token in ("", "$(seedCreationToken)", "kurz"):
            with self.subTest(token=token), self.assertRaisesRegex(scaffold.ScaffoldError, "Vormerkung des Namens fehlt"):
                quiet(scaffold.run_create_project, fake, create_options(token=token), lambda s: None)
        self.assertEqual({c[0] for c in fake.calls}, {"GET"})

    def test_bisherige_eintraege_gelten_weiter(self):
        # Vorhandenes Projekt, Person ist Mitglied: wie bisher, mit und ohne Eintrag.
        for old, created in ((None, False), ({}, False), ({"createdByScaffold": True}, True), ({"createdByScaffold": False}, False),
                             ({"createdByScaffold": "true"}, None), ({"createdByScaffold": True, "handedOver": "2027-01-15T10:00:00Z"}, True)):
            world = CreationWorld()
            world.add_project()
            world.members[CONTRIBS].add("aad.person")
            if old is not None:
                world.az.blobs[REGISTRY] = json.dumps({"projectId": world.projects["projekt-0099"]["id"], "adoProject": "Projekt-0099", **old})
            before = world.entry
            values, error = world.run()
            with self.subTest(old=old):
                self.assertEqual((error, values["seedProjectCreated"], values["seedCreation"]), (None, "true" if old == {"createdByScaffold": True} else "false", "done"))
                self.assertIs(world.project_created(values), created)
                self.assertNotIn("creation", world.entry)
                self.assertEqual(world.entry if before else world.entry.get("createdByScaffold"), before)

    def test_beim_start_gesetzte_werte_bleiben_nicht_stehen(self):
        az = FakeAz()
        _, out = pipeline_output(scaffold.run_state, scaffold.Storage(az, "st", "c"), "kundenportal", "Projekt-0099", "createProject", REQUESTER)
        for name in ("seedCreationToken;issecret=true", "seedCreation", "seedCreationUntil"):
            self.assertIn(f"##vso[task.setvariable variable={name}]\n", out)
        _, out = pipeline_output(scaffold.run_prepare, reserve_options(mode="createProject", project_id="", requester_id=REQUESTER, dry_run=True), az)
        self.assertIn("##vso[task.setvariable variable=seedCreationToken;issecret=true]\n", out)
        self.assertEqual(variables(out, "seedCreationRefused"), "false")
        # Die übrigen Modi setzen keine dieser Variablen.
        _, out = pipeline_output(scaffold.run_state, scaffold.Storage(az, "st", "c"), "kundenportal", "Projekt-0099")
        self.assertNotIn("seedCreation", out)

    def test_aufruf_von_prepare_und_release(self):
        az = FakeAz()
        common = ["--name", "kundenportal", "--storage-account", "st", "--container", "c", "--build-id", "7"]
        argv = ["prepare", *common, "--ado-project", "Projekt-0099", "--environments-json", '["dev"]', "--requester-id", REQUESTER]
        _, out = pipeline_output(scaffold.main, argv, None, az)
        entry = json.loads(az.blobs[REGISTRY])
        self.assertEqual((entry["adoProject"], entry["buildId"], entry["creation"]["requesterId"]), ("Projekt-0099", "7", REQUESTER))
        quiet(scaffold.main, ["release", *common, "--token", entry["creation"]["token"]], None, az)
        self.assertEqual(az.blobs, {})


class NewProjectNameTest(unittest.TestCase):
    """Positivliste nur für neue Projekte; vorhandene behalten ihre Namen."""

    GOOD = ("Projekt-0099", "a", "7", "Größe Ä.1_x", "Müller und Söhne", "a_", "-a", "a..b", "x" * 64, " ".join(["ab"] * 21))
    BAD = ("", " a", "a ", "a  b", ".a", "a.", "_a", "x" * 65, "a\n", "a\tb", "a\u00a0b", "a\u200bb", "u\u0308ber", "Andr\u00e9", "\u0430bc",
           "a (b)", "a&b", "a%b", "a'b", "a`b", "a!b", "a@b", "a~b", "a^b", "a/b", "$(x)", "a\u2013b")
    # Bisher erlaubt und für vorhandene Projekte weiter in Ordnung
    EXISTING = ("a  b", "a.", "a (b)", "a&b", "Andr\u00e9", "a'b")

    def test_neue_projekte(self):
        for name in (*self.GOOD, *self.BAD):
            with self.subTest(name=name):
                problems = scaffold.input_problems(options(mode="createProject", ado_project=name, repository=""))
                self.assertEqual(problems, [] if name in self.GOOD else [scaffold.NEW_PROJECT_RULE])
                fake = FakeAzureDevOps({("GET", f"{ORG}/_apis/projects/*"): None})
                run = lambda: quiet(scaffold.run_create_project, fake, create_options(project=name, dry_run=True), lambda s: None)
                if name in self.GOOD:
                    self.assertEqual(run()[0], 0)
                else:
                    with self.assertRaisesRegex(scaffold.ScaffoldError, "Name eines neuen"):
                        run()
                    self.assertEqual(fake.calls, [])

    def test_vorhandene_projekte_wie_bisher(self):
        for mode in ("new", "migrate", "enableBranchPolicy"):
            for name in (*self.EXISTING, "_a", ".a", "a/b"):
                with self.subTest(mode=mode, name=name):
                    problems = scaffold.input_problems(options(mode=mode, ado_project=name))
                    self.assertEqual(problems, [] if name in self.EXISTING else ["adoProject: Name eines Azure-DevOps-Projekts."])


class CreatedMarkTest(unittest.TestCase):
    """createdByScaffold in der Registry entscheidet, ob hand-over ein Projekt anfasst."""

    def reserve(self, az, **overrides):
        _, out = pipeline_output(scaffold.run_reserve, reserve_options(**overrides), az)
        return variables(out, "seedProjectCreated")

    def test_nur_wenn_der_lauf_das_projekt_angelegt_hat(self):
        for mode, created, expected in (("createProject", True, True), ("createProject", False, None), ("new", True, None)):
            az = FakeAz()
            with self.subTest(mode=mode, created=created):
                self.assertEqual(self.reserve(az, mode=mode, created=created), "true" if expected else "false")
                self.assertEqual(json.loads(az.blobs[REGISTRY]).get("createdByScaffold"), expected)

    def test_new_liest_den_vermerk(self):
        entry = {"projectId": TARGET, "adoProject": "Projekt-0042"}
        for extra, expected in (({}, "false"), ({"createdByScaffold": True}, "true"), ({"createdByScaffold": "true"}, "false"),
                                ({"createdByScaffold": True, "handedOver": "2027-01-15T10:00:00Z"}, "false")):
            with self.subTest(extra=extra):
                self.assertEqual(self.reserve(FakeAz({REGISTRY: json.dumps({**entry, **extra})}), created=True), expected)

    def test_create_project_meldet_nur_eigene_anlage(self):
        for exists, expected in ((False, "true"), (True, "false")):
            with self.subTest(exists=exists):
                _, out = pipeline_output(scaffold.run_create_project, FakeAzureDevOps(create_routes(exists=exists)),
                                         create_options(token="" if exists else TOKEN), lambda s: None)
                self.assertEqual(variables(out, "seedProjectCreated"), expected)


# --- result ------------------------------------------------------------------------------------

class ResultTest(unittest.TestCase):
    def result(self, **env):
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "scaffold-result", "scaffold-result.json")
            self.assertEqual(quiet(scaffold.run_result, path, env)[0], 0)
            return json.loads(Path(path).read_text(encoding="utf-8"))

    def test_nach_new(self):
        data = self.result(
            SEED_OPERATION_ID="01JGABCDEFGHJKMNPQRSTVWXYZ", BUILD_BUILDID="3024", BUILD_SOURCEVERSION="d" * 40, AGENT_JOBSTATUS="Succeeded",
            SEED_MODE="new", SEED_DRY_RUN="false", SEED_NAME="kundenportal", SEED_ENVIRONMENTS='["dev","prod"]', SEED_PROJECT_ID=TARGET,
            SEED_PROJECT_NAME="Projekt-0042", SEED_REPOSITORY="kundenportal", SEED_PIPELINE_ID="12", SEED_FIRST_RUN_ID="5",
            SEED_FIRST_RUN_URL="https://dev.azure.com/org/x", SEED_PERMIT="$(seedPermit)", SEED_HAND_OVER="done",
            SEED_PIPELINES_VERSION="v0.26.0", SEED_TEMPLATE_REF="v0.23.0", SEED_TERRAFORM_VERSION="v0.22.0")
        self.assertRegex(data.pop("generatedAt"), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertEqual(data, {
            "schema": 1, "operationId": "01JGABCDEFGHJKMNPQRSTVWXYZ", "buildId": "3024", "commit": "d" * 40, "policyCommit": None,
            "scaffoldVersion": None, "status": "Succeeded", "mode": "new", "dryRun": False, "name": "kundenportal",
            "project": {"id": TARGET, "name": "Projekt-0042"}, "projectCreated": None, "repository": "kundenportal", "environments": ["dev", "prod"],
            "serviceConnections": ["sc-kundenportal-dev", "sc-kundenportal-prod"], "pipelineId": "12",
            "firstRun": {"id": "5", "url": "https://dev.azure.com/org/x"}, "permit": None, "handOver": "done", "creation": None,
            "versions": {"seed-pipelines": "v0.26.0", "seed-template": "v0.23.0", "seed-terraform": "v0.22.0"}})

    def test_version_der_ausgefuehrten_kopie(self):
        with tempfile.TemporaryDirectory() as work:
            lock = Path(work, "seed.lock.json")
            run = {"SEED_NAME": "kundenportal", "SEED_PIPELINES_VERSION": "v1.1.0", "SEED_LOCK_FILE": str(lock)}

            def version():
                data = self.result(**run)
                # Die Version für neue Projekte ist eine andere Angabe.
                self.assertEqual((data["schema"], data["versions"]["seed-pipelines"]), (1, "v1.1.0"))
                return data["scaffoldVersion"]
            self.assertIsNone(version())
            lock.write_text(json.dumps({"tag": "v1.2.3", "commit": "a" * 40}), encoding="utf-8")
            self.assertEqual(version(), "v1.2.3")
            for text in ("", "{kaputt", "[]", "null", "{}", '{"tag": null}', '{"tag": 1}', '{"tag": "main"}', '{"tag": "v1.2.3\\n"}', '{"tag": ["v1.2.3"]}'):
                with self.subTest(text=text):
                    lock.write_text(text, encoding="utf-8")
                    self.assertIsNone(version())
            lock.write_bytes(b"\xff\xfe\x00")
            self.assertIsNone(version())
            # Ein Ordner statt einer Datei: Lesefehler
            run["SEED_LOCK_FILE"] = work
            self.assertIsNone(version())

    def test_project_created_nur_mit_beleg(self):
        run = dict(SEED_MODE="createProject", SEED_DRY_RUN="false", SEED_NAME="kundenportal", SEED_PROJECT_ID=TARGET, SEED_CREATED_BY_SCAFFOLD=TARGET)
        self.assertIs(self.result(**run)["projectCreated"], True)
        self.assertIs(self.result(**{**run, "SEED_CREATED_BY_SCAFFOLD": "false"})["projectCreated"], False)
        for change in ({"SEED_CREATED_BY_SCAFFOLD": CENTRAL}, {"SEED_CREATED_BY_SCAFFOLD": "true"}, {"SEED_CREATED_BY_SCAFFOLD": ""},
                       {"SEED_CREATED_BY_SCAFFOLD": "$(seedCreatedByScaffold)"}, {"SEED_PROJECT_ID": ""}, {"SEED_PROJECT_ID": "$(seedProjectId)"},
                       {"SEED_PROJECT_ID": "false", "SEED_CREATED_BY_SCAFFOLD": ""}, {"SEED_DRY_RUN": "true"}, {"SEED_DRY_RUN": ""},
                       {"SEED_MODE": "new"}, {"SEED_MODE": "migrate"}, {"SEED_MODE": "enableBranchPolicy"}):
            with self.subTest(change=change):
                self.assertIsNone(self.result(**{**run, **change})["projectCreated"])

    def test_abgabe_abgebrochen(self):
        for status, value, expected in (("Canceled", "partial", "unknown"), ("Canceled", "done", "done"), ("Canceled", "skipped", "skipped"),
                                        ("Canceled", "", None), ("Failed", "partial", "partial"), ("Succeeded", "done", "done")):
            with self.subTest(status=status, value=value):
                data = self.result(SEED_MODE="new", SEED_NAME="kundenportal", AGENT_JOBSTATUS=status, SEED_HAND_OVER=value)
                self.assertEqual((data["status"], data["handOver"]), (status, expected))

    def test_abgebrochenes_create_project(self):
        for state, until, expected in (("open", "2027-01-08T10:00:00Z", {"state": "open", "retryUntil": "2027-01-08T10:00:00Z"}),
                                       ("done", "2027-01-08T10:00:00Z", {"state": "done", "retryUntil": None}),
                                       ("blocked", "", {"state": "blocked", "retryUntil": None}), ("", "", None), ("$(seedCreation)", "", None)):
            with self.subTest(state=state):
                data = self.result(SEED_MODE="createProject", SEED_NAME="kundenportal", SEED_CREATION=state, SEED_CREATION_UNTIL=until)
                self.assertEqual(data["creation"], expected)

    def test_offener_handgriff_nach_create_project(self):
        data = self.result(AGENT_JOBSTATUS="Succeeded", SEED_MODE="createProject", SEED_DRY_RUN="false", SEED_NAME="kundenportal",
                           SEED_ENVIRONMENTS='["dev"]', SEED_PROJECT_ID=TARGET, SEED_REPOSITORY="kundenportal", SEED_PERMIT="manual")
        self.assertEqual((data["status"], data["permit"], data["project"]["id"], data["repository"]),
                         ("Succeeded", "manual", TARGET, "kundenportal"))

    def test_nach_einem_fehler_im_ersten_schritt(self):
        data = self.result(AGENT_JOBSTATUS="Failed", SEED_MODE="new", SEED_DRY_RUN="true", SEED_NAME="kundenportal",
                           SEED_ENVIRONMENTS='["dev"]', SEED_ADO_PROJECT="Projekt-0042", SEED_PROJECT_ID="$(seedProjectId)",
                           SEED_PROJECT_NAME="$(seedProjectName)", SEED_PIPELINE_ID="$(pipelineId)")
        self.assertEqual((data["status"], data["dryRun"], data["project"], data["serviceConnections"], data["firstRun"]),
                         ("Failed", True, {"id": None, "name": "Projekt-0042"}, [], None))


# --- Aufruf ------------------------------------------------------------------------------------

class MainTest(unittest.TestCase):
    def boom(self):
        raise AssertionError("Azure DevOps darf nicht aufgerufen werden")

    def test_pat_modus_vor_jedem_aufruf(self):
        for argv in (["check", "--name", "kundenportal", "--mode", "new", "--ado-project", "P", "--auth", "pat"],
                     ["create-project", "--ado-project", "P", "--name", "kundenportal", "--auth", "pat"],
                     ["fill", "--project-id", TARGET, "--repository", "r", "--template-url", "https://github.com/x/y.git",
                      "--template-ref", "v0.19.0", "--auth", "pat"]):
            with self.subTest(argv=argv[0]), self.assertRaisesRegex(scaffold.ScaffoldError, "pat gibt es ab v0.20.0"):
                scaffold.main(argv, ado_factory=self.boom)

    def test_template_url_nur_https_ohne_anmeldedaten(self):
        for url in ("http://github.com/x/y.git", "https://user:geheim@github.com/x/y.git", "ext::sh -c id", "/tmp/repo"):
            with self.subTest(url=url), self.assertRaisesRegex(scaffold.ScaffoldError, "templateUrl"):
                scaffold.main(["fill", "--project-id", TARGET, "--repository", "r", "--template-url", url,
                               "--template-ref", "v0.19.0"], ado_factory=self.boom)

    def test_token_aus_seed_azdo_token(self):
        saved = {k: os.environ.get(k) for k in ("SYSTEM_COLLECTIONURI", "SEED_AZDO_TOKEN", "SYSTEM_ACCESSTOKEN")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in saved.items()])
        os.environ.update(SYSTEM_COLLECTIONURI=ORG + "/", SEED_AZDO_TOKEN="entra-token", SYSTEM_ACCESSTOKEN="job-token")
        self.assertEqual(scaffold.AzureDevOps.from_environment().token, "entra-token")
        del os.environ["SEED_AZDO_TOKEN"]
        self.assertEqual(scaffold.AzureDevOps.from_environment().token, "job-token")


class JsonTest(unittest.TestCase):
    def test_environment_targets(self):
        self.assertEqual(scaffold.targets_from_json('{"dev":{"subscriptionId":"22222222-2222-2222-2222-222222222222"}}'),
                         {"dev": "22222222-2222-2222-2222-222222222222"})
        self.assertEqual(scaffold.targets_from_json("{}"), {})
        for text in ('{"dev":"22222222-2222-2222-2222-222222222222"}', "[]", "kein json"):
            with self.subTest(text=text), self.assertRaises(scaffold.ScaffoldError):
                scaffold.targets_from_json(text)

    def test_nicht_gesetzte_pipeline_variable(self):
        self.assertEqual(scaffold.json_object("$(seedFederation)", "federation"), {})

    def test_json_wert_ohne_umbrueche_und_prozent(self):
        raw = scaffold.json_value({"a": "x\n%0A##vso[y]"})
        self.assertNotIn("\n", raw)
        self.assertNotIn("%", raw)
        self.assertEqual(json.loads(raw), {"a": "x\n%0A##vso[y]"})


class CleanTest(unittest.TestCase):
    def test_keine_zeilenumbrueche_in_meldungen(self):
        self.assertNotIn("\n", scaffold.clean("a\n##vso[task.setvariable variable=x]1"))

    def test_keine_logging_befehle_in_meldungen(self):
        # Der Agent erkennt ##vso[ auch mitten in einer Zeile, etwa in "Fehler: …" auf stderr.
        for value in ("a ##vso[task.setvariable variable=x]1", "###vso[task.prependpath]/tmp", "a\r##vso[x]"):
            with self.subTest(value=value):
                self.assertNotIn("##vso[", scaffold.clean(value))


if __name__ == "__main__":
    unittest.main()
