#!/usr/bin/env python3
"""Sentinel Seed: zentrales Scaffold, die Schritte gegen Azure DevOps, Azure und den Terraform-State.

  check           prüft vor jeder Änderung die Eingaben (auch Umgebungen und environmentTargets),
                  das Zielprojekt (Muster; erreichbar heißt freigeschaltet), die Mitgliedschaft der
                  startenden Person, das Repo je Modus und die Namen der Service Connections im
                  zentralen Projekt und im Zielprojekt. Setzt in Azure Pipelines die Variablen
                  seedProjectId, seedProjectName, seedRepository, seedRepositoryId,
                  seedDefaultBranch und seedRequesterIsMember (true: Mitgliedschaft in memberGroup
                  geprüft; Terraform nimmt die Person dann nicht auf).
  prepare         createProject, vor create-project: prüft wie reserve, dass der Name frei ist, und
                  merkt ihn mit einer zufälligen Kennung vor; mit dryRun prüft es nur. Setzt
                  seedCreationToken (geheim) und seedCreation.
  create-project  legt ein Azure-DevOps-Projekt an (Modus createProject) und nimmt die startende
                  Person als Contributor auf; gibt es das Projekt schon, prüft es nur. Stammt es aus
                  einem abgebrochenen Lauf derselben Person, führt es diesen zu Ende.
  release         nimmt die Vormerkung zurück, wenn Azure DevOps das Anlegen abgelehnt hat.
  reserve         prüft, dass der Projektname frei ist (auch in den Ziel-Subscriptions), und trägt
                  ihn in die Registry im Container des Terraform-States ein
                  (scaffold/registry/<name>.json).
  identity        legt in Azure je Umgebung eine Identität des Projekts an: Managed Identity
                  id-<name>-<env>, Resource Group rg-<name>-<env> in der Ziel-Subscription der
                  Umgebung (environmentTargets, sonst die der Scaffold-Identität), Rollen nur
                  darauf, State nur <name>/<env>.tfstate und plans/<name>/<env>/, Graph-Rolle nur
                  mit sso. Setzt seedEnvironmentIdentities (JSON je Umgebung) und seedTenantId.
                  identity federate hängt danach je Umgebung das Federated Credential für die
                  Service Connection sc-<name>-<env> an.
  fill            bringt seed-template an einem Tag als einen Commit nach main des Zielrepos.
  connection      legt im Modus migrate je Umgebung die Service Connection sc-<name>-<env> mit
                  Prüfungen an (bei new übernimmt das Terraform) und nennt den Ausschnitt für
                  azure-pipelines.yml. Setzt seedFederation (JSON je Umgebung).
  verify          prüft vor dem Berechtigen, dass main nur den Scaffold-Commit und die Commits von
                  Terraform enthält.
  share           teilt die GitHub-Service-Connection des zentralen Projekts ins Zielprojekt.
  run             berechtigt die neue Pipeline für ihre Service Connections (je Umgebung und
                  GitHub) und startet den ersten Lauf.

Nur mit den zugehörigen Parametern von templates/scaffold.yml (README, Scaffold, Regeln, Ergebnis
und Rechteabgabe):

  policy          vergleicht die Eingaben mit der Regeldatei auf main des Scaffold-Repos und bricht
                  bei lockereren Werten ab (policyPath).
  permit          erteilt dieser Pipeline nach createProject die Freigabe (Permit) für das Repo des
                  neuen Projekts; geht das nicht, nennt es den Klick (permitRepository).
  state           liest aus der Registry, ob das Projekt schon abgegeben ist (seedHandedOver, für
                  handOver) und ob ein createProject derselben Person offen ist (seedCreationToken).
  hand-over       gibt nach new die Rechte des Scaffolds in einem Projekt ab, das es selbst angelegt
                  hat (handOver); setzt seedHandOver.
  mark            hält die Abgabe in der Registry fest (handOver).
  result          schreibt scaffold-result.json, das Ergebnis des Laufs (resultArtifact).

Anmeldung bei Azure DevOps mit einem Bearer-Token aus SEED_AZDO_TOKEN (sonst SYSTEM_ACCESSTOKEN):
dem Job-Token (azureDevOpsAuth jobToken) oder einem Entra-Token der Scaffold-Identität
(servicePrincipal). Organisation aus SYSTEM_COLLECTIONURI, zentrales Projekt aus
SYSTEM_TEAMPROJECTID. Azure über az, angemeldet mit der Scaffold-Identität. Code aus dem Zielrepo
oder aus seed-template führt das Skript nie aus. Eingaben der startenden Person kommen als
Argumente aus Umgebungsvariablen, nie als Text im Skript. Nur Standardbibliothek, Python ab 3.10.

  python3 scripts/scaffold/scaffold.py check --name kundenportal --mode new --ado-project Projekt-0042 \\
      --repository kundenportal --connection github-example
"""

from __future__ import annotations

import argparse
import datetime
import json
import operator
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, TypeVar

MODES = ("createProject", "new", "migrate", "enableBranchPolicy")
AUTH_MODES = ("jobToken", "servicePrincipal")
NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,18}[a-z0-9]")
# Präfixe im State-Container, die nicht einem Projekt gehören: Ein Projekt "plans" bekäme mit
# seinem Pfad <name>/ sonst die Pläne aller Projekte, eines namens "scaffold" die Registry.
RESERVED_NAMES = frozenset({"scaffold", "plans", "registry"})
ENVIRONMENT_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")
# Repo-Namen in Azure Repos sind freier; das Scaffold nimmt nur unverfängliche.
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Projektnamen in Azure DevOps: ohne \ / : * ? " < > ; # $ { } , + = [ ] | und Steuerzeichen
PROJECT_PATTERN = re.compile(r"[^\\/:*?\"<>;#${},+=\[\]|\x00-\x1f]{1,64}")
# Neue Projekte (createProject): nur Zeichen, die überall gleich ankommen (URLs, Shell, YAML), einzelne
# Leerzeichen, kein Leerzeichen oder Punkt am Rand, kein Unterstrich am Anfang.
_WORD = "[A-Za-z0-9äöüÄÖÜß._-]+"
NEW_PROJECT_PATTERN = re.compile(rf"(?=.{{1,64}}\Z)(?![._]){_WORD}(?: {_WORD})*(?<!\.)")
NEW_PROJECT_RULE = ("adoProject: Name eines neuen Azure-DevOps-Projekts mit höchstens 64 Zeichen: Buchstaben (auch Umlaute und ß), "
                    "Ziffern, Punkt, Unterstrich, Bindestrich und einzelne Leerzeichen; kein Leerzeichen oder Punkt am Rand, "
                    "kein Unterstrich am Anfang.")
TEMPLATE_REF_PATTERN = re.compile(r"v\d+\.\d+\.\d+")
# createProject: Kennung, mit der das Scaffold sein eigenes Projekt nach einem Abbruch wiedererkennt.
CREATION_TOKEN = re.compile(r"[0-9a-f]{32}")
# So lange führt eine Wiederholung derselben Person einen abgebrochenen Lauf zu Ende.
CREATION_DAYS = 7
CREATION_HELP = ("Eine Wiederholung hilft hier nicht; die Administration prüft Projekt und Eintrag in der Registry "
                 "(README, Abgebrochenes createProject).")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
GUID_PATTERN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
SCAFFOLD_MARKER = "seed-scaffold:"
TEMPLATE_MARKER = "seed-scaffold: seed-template"
# Was "Initialize" in Azure Repos anlegt (README, .gitignore) und eine Lizenz: Mehr darf main bei
# new nicht enthalten, sonst ist es ein bestehendes Projekt (migrate).
INITIAL_FILES = frozenset({"readme", "readme.md", "readme.txt", "license", "license.md", "license.txt", ".gitignore"})
# Dateien, die Terraform (ado-project) nach dem Scaffold-Commit auf main schreibt.
TERRAFORM_FILES = ("/project.yaml", "/azure-pipelines.yml")
REGISTRY_PREFIX = "scaffold/registry/"
API = "api-version=7.1"
API_PREVIEW = "api-version=7.1-preview.1"
SEED_PIPELINES_REPOSITORY = "blackforestsentinel/seed-pipelines"
WEB_APP_TEMPLATE = "templates/web-app.yml"
BRANCH_CONTROL_CHECK = "fe1de3ee-a436-41b4-bb20-f6eb4cb879a7"
BRANCH_CONTROL_DEFINITION = "86b05a0c-73e6-4f7d-b3cf-e38f3b39a75b"
REQUIRED_TEMPLATE_CHECK = "4020e66e-b0f3-47e1-bc88-48f3cc59b5f3"
PROJECT_ADMINISTRATORS = "Project Administrators"
# Gruppe aus onboarding/Grant-SeedScaffoldAccess.ps1
OPT_IN_GROUP = "Sentinel Seed Scaffold"
# Rollen an Environments und Service Connections: Bereiche der Rollen-API
ENVIRONMENT_ROLE = "distributedtask.environmentreferencerole"
ENDPOINT_ROLE = "distributedtask.serviceendpointrole"
ENDPOINT_COLLECTION_ROLE = "distributedtask.collection.serviceendpointrole"

# Azure
GRAPH_APP_ID = "00000003-0000-0000-c000-000000000000"
GRAPH_OWNED_BY = "Application.ReadWrite.OwnedBy"
ROLE_CONTRIBUTOR = "b24988ac-6180-42a0-ab88-20f7382dd24c"
ROLE_RBAC_ADMIN = "f58310d9-a9f6-439a-9e8d-f62e7b41a168"
ROLE_BLOB_DATA_CONTRIBUTOR = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
LOCK_ROLE_NAME = "Sentinel Seed Lock Contributor"
# Rollen, die die Projektidentität in ihren Resource Groups vergeben darf; dieselbe Liste wie
# $AssignableRoles in onboarding/Initialize-SeedTenant.ps1 (geteilte Deployment-Identität).
SEED_ASSIGNABLE_ROLES = (
    "b7e6dc6d-f1e8-4753-8033-0f276bb0955b",  # Storage Blob Data Owner
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88",  # Storage Queue Data Contributor
    "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3",  # Storage Table Data Contributor
    "ba92f5b4-2d11-453d-a403-e96b0029c9fe",  # Storage Blob Data Contributor
    "4633458b-17de-408a-b874-0445c86b69e6",  # Key Vault Secrets User
    "b86a8fe4-44ce-4948-aee5-eccb2c155cd7",  # Key Vault Secrets Officer
    "3913510d-42f4-4e42-8a64-420c390055eb",  # Monitoring Metrics Publisher
)
FEDERATION_AUDIENCE = "api://AzureADTokenExchange"
NOT_FOUND = re.compile(r"ResourceNotFound|ResourceGroupNotFound|NotFound|could not be found|was not found|does not exist", re.I)
PRINCIPAL_NOT_READY = re.compile(r"PrincipalNotFound|does not exist in the directory", re.I)


class ScaffoldError(Exception):
    pass


def clean(value: object) -> str:
    """Für Meldungen: ohne Zeilenumbrüche, Steuerzeichen und ##vso[, damit keine Logging-Befehle
    entstehen. Der Agent erkennt sie in jeder Zeile, auch mitten im Text, etwa in "Fehler: …"."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value))[:200].replace("##vso[", "##vso_[")


def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    prefix = "##vso[task.logissue type=warning]" if os.environ.get("TF_BUILD") else "Warnung: "
    print(prefix + message, flush=True)


def fail(*messages: str) -> None:
    """Meldet jeden Fehler einzeln (in Azure Pipelines als Annotation) und bricht ab."""
    if os.environ.get("TF_BUILD"):
        for message in messages:
            print(f"##vso[task.logissue type=error]{message}", flush=True)
    raise ScaffoldError("\n".join(messages))


def set_variable(name: str, value: str) -> None:
    if os.environ.get("TF_BUILD"):
        print(f"##vso[task.setvariable variable={name}]{clean(value)}", flush=True)


def set_secret(name: str, value: str) -> None:
    """Geheime Variable: Der Agent maskiert den Wert im Log, Skripte bekommen sie nur über env."""
    if os.environ.get("TF_BUILD"):
        print(f"##vso[task.setvariable variable={name};issecret=true]{clean(value)}", flush=True)


def json_value(data: object) -> str:
    """JSON in einer Zeile für eine Pipeline-Variable: ohne Zeilenumbrüche (json.dumps maskiert
    Steuerzeichen), nur ASCII, und % als \\u0025, weil der Agent %0A, %5D und ähnliche Folgen im
    Wert eines Logging-Befehls zurückübersetzt. Das Ergebnis liest json.loads unverändert."""
    return json.dumps(data, separators=(",", ":"), ensure_ascii=True).replace("%", "\\u0025")


def set_json_variable(name: str, data: object) -> None:
    """Wie set_variable, aber für JSON beliebiger Länge (clean kürzt auf 200 Zeichen)."""
    if os.environ.get("TF_BUILD"):
        print(f"##vso[task.setvariable variable={name}]{json_value(data)}", flush=True)


def check_auth(auth: str) -> None:
    if auth == "pat":
        fail("azureDevOpsAuth pat gibt es ab v0.20.0 nicht mehr: Ein PAT im Scaffold war für jede Person lesbar, "
             "die die Pipeline ändern kann. Das Scaffold meldet sich mit dem Job-Token an (jobToken, Standard) "
             "oder mit der Scaffold-Identität (servicePrincipal); README, Scaffold, Umstieg.")
    if auth not in AUTH_MODES:
        fail(f"azureDevOpsAuth: einer von {', '.join(AUTH_MODES)}.")


# --- Azure DevOps ------------------------------------------------------------------------------

class AzureDevOps:
    def __init__(self, organization_url: str, token: str) -> None:
        self.org = organization_url.rstrip("/")
        name = self.org.rsplit("/", 1)[-1]
        self.vssps = f"https://vssps.dev.azure.com/{name}"
        self.token = token
        # Antwort auf den letzten Aufruf, wenn missing_ok sie zu None gemacht hat: Status und Text; sonst leer
        self.refusal = ""
        # Zahl der Versuche beim letzten Aufruf: Nach einem unklaren Fehler wiederholt request auch Schreibendes.
        self.attempts = 0

    @classmethod
    def from_environment(cls) -> "AzureDevOps":
        org = os.environ.get("SYSTEM_COLLECTIONURI", "")
        token = os.environ.get("SEED_AZDO_TOKEN") or os.environ.get("SYSTEM_ACCESSTOKEN", "")
        if not org or not token or token.startswith("$("):
            fail("SYSTEM_COLLECTIONURI und SEED_AZDO_TOKEN (oder SYSTEM_ACCESSTOKEN) fehlen.")
        return cls(org, token)

    def request(self, method: str, url: str, body: object | None = None, missing_ok: bool = False):
        data = None if body is None else json.dumps(body).encode("utf-8")
        self.refusal = ""
        for attempt in range(1, 6):
            self.attempts = attempt
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            })
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    raw = response.read()
                    if response.status == 203:
                        fail(f"Azure DevOps {method} {url.split('?')[0]}: nicht angemeldet (203).")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as error:
                if missing_ok and error.code in (400, 401, 403, 404):
                    self.refusal = f"{error.code} {clean(error.read().decode('utf-8', errors='replace')[:200])}".strip()
                    return None
                if error.code in (429, 500, 502, 503, 504) and attempt < 5:
                    time.sleep(int(error.headers.get("Retry-After") or 5 * attempt))
                    continue
                detail = error.read().decode("utf-8", errors="replace")[:400]
                fail(f"Azure DevOps {method} {url.split('?')[0]}: {error.code} {clean(detail)}")
            except urllib.error.URLError as error:
                if attempt < 5:
                    time.sleep(5 * attempt)
                    continue
                fail(f"Azure DevOps {method} {url.split('?')[0]}: nicht erreichbar ({error.reason})")


def q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def descriptor(value: object) -> str:
    if isinstance(value, dict):
        return f"{value.get('identityType')};{value.get('identifier')}".lower()
    return str(value).lower()


def handed_over_message(project: str, since: str) -> str:
    return (f"Das Projekt {clean(project)} ist eingerichtet und seit {clean(since)} abgegeben: Das zentrale Scaffold hat "
            "dort keine Rechte mehr, dieser Lauf hat nichts geändert. Änderungen macht jetzt ein Projektadmin im Projekt "
            "selbst. Soll das Scaffold dort noch einmal arbeiten, schaltet ein Projektadmin es vorher wieder frei "
            "(README, Opt-in).")


def opt_in_hint(project: str) -> str:
    return (f"Ein Projektadmin von {clean(project)} nimmt die Build-Service-Identität des zentralen Projekts "
            "einmal in Project Administrators auf (Project settings, Permissions; README, Opt-in) oder führt "
            "onboarding/Grant-SeedScaffoldAccess.ps1 aus.")


def name_problems(name: str) -> list[str]:
    if not NAME_PATTERN.fullmatch(name):
        return ["name: 3-20 Zeichen, Kleinbuchstaben, Ziffern und Bindestriche, beginnt mit einem Buchstaben."]
    if name in RESERVED_NAMES:
        return [f"name: {name} ist reserviert ({', '.join(sorted(RESERVED_NAMES))})."]
    return []


# --- Umgebungen und Ziel-Subscriptions ---------------------------------------------------------

def environment_problems(environments: list[str]) -> list[str]:
    if not environments or not all(isinstance(e, str) and ENVIRONMENT_PATTERN.fullmatch(e) for e in environments):
        return ["environments: mindestens eine Umgebung, Kleinbuchstaben, Ziffern und Bindestriche, höchstens 20 Zeichen."]
    if len(set(environments)) != len(environments):
        return ["environments: jede Umgebung nur einmal."]
    return []


def target_problems(environments: list[str], targets: dict[str, str]) -> list[str]:
    """environmentTargets (Umgebung -> Subscription-ID): leer heißt alle Umgebungen in der
    Subscription der Scaffold-Identität. Sonst braucht jede gewählte Umgebung einen Eintrag; eine
    fehlende bricht ab, bevor irgendetwas angelegt wird."""
    problems = []
    for env, subscription in targets.items():
        if not ENVIRONMENT_PATTERN.fullmatch(env):
            problems.append(f"environmentTargets: {clean(env)} ist kein gültiger Name einer Umgebung.")
        elif not GUID_PATTERN.fullmatch(subscription):
            problems.append(f"environmentTargets.{env}.subscriptionId: eine Subscription-ID (GUID), "
                            "etwa 00000000-0000-0000-0000-000000000000.")
    if targets and not problems:
        unknown = [env for env in environments if env not in targets]
        if unknown:
            problems.append(f"Für die Umgebung(en) {', '.join(unknown)} ist keine Ziel-Subscription hinterlegt "
                            f"(environmentTargets). Hinterlegt sind: {', '.join(targets)}. Eine davon wählen, oder "
                            "ein Admin ergänzt environmentTargets in azure-pipelines.yml von seed-scaffold "
                            "(Onboarding mit -EnvironmentTargets).")
    return problems


def environment_connection(name: str, env: str) -> str:
    return f"sc-{name}-{env}"


def environment_identity(name: str, env: str) -> str:
    return f"id-{name}-{env}"


# --- check -------------------------------------------------------------------------------------

@dataclass
class CheckOptions:
    name: str
    mode: str
    ado_project: str
    repository: str
    allowed_projects: str
    member_group: str
    requester_id: str
    connections: list[str]
    auth: str = "jobToken"
    environments: list[str] = field(default_factory=list)
    targets: dict[str, str] = field(default_factory=dict)
    # Zeitpunkt der Abgabe laut Registry (state, nur mit handOver); leer: nicht abgegeben
    handed_over: str = ""
    # createProject: Kennung des offenen Laufs derselben Person (state); leer: keiner
    creation_token: str = ""


def input_problems(options: CheckOptions) -> list[str]:
    problems = name_problems(options.name)
    environments = environment_problems(options.environments)
    problems += environments or target_problems(options.environments, options.targets)
    if options.mode not in MODES:
        problems.append(f"mode: einer von {', '.join(MODES)}.")
    if options.mode == "createProject":
        if not NEW_PROJECT_PATTERN.fullmatch(options.ado_project):
            problems.append(NEW_PROJECT_RULE)
    elif not PROJECT_PATTERN.fullmatch(options.ado_project) or options.ado_project.startswith(("_", ".")):
        problems.append("adoProject: Name eines Azure-DevOps-Projekts.")
    if options.mode != "createProject" and not REPOSITORY_PATTERN.fullmatch(options.repository):
        problems.append("repository: Name des Repos im Zielprojekt (Buchstaben, Ziffern, Punkt, Bindestrich, Unterstrich).")
    if options.allowed_projects:
        try:
            re.compile(options.allowed_projects)
        except re.error as error:
            problems.append(f"allowedProjects ist kein gültiger regulärer Ausdruck: {error}")
    return problems


def find_project(ado: AzureDevOps, name: str) -> dict:
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(name)}?{API}", missing_ok=True)
    if not project:
        fail(f"Azure-DevOps-Projekt {clean(name)} nicht gefunden, oder das zentrale Scaffold ist dort nicht "
             f"freigeschaltet. {opt_in_hint(name)}")
    return project


def is_member(ado: AzureDevOps, requester_id: str, group_name: str) -> bool:
    people = ado.request("GET", f"{ado.vssps}/_apis/identities?identityIds={q(requester_id)}&queryMembership=ExpandedUp&{API}")
    person = (people or {}).get("value") or []
    if not person or person[0] is None:
        fail("Die Person, die den Lauf gestartet hat, ist in Azure DevOps nicht zu finden (Build.RequestedForId).")
    member_of = {descriptor(d) for d in person[0].get("memberOf") or []}
    groups = ado.request("GET", f"{ado.vssps}/_apis/identities?searchFilter=General&filterValue={q(group_name)}&queryMembership=None&{API}")
    matches = [g for g in (groups or {}).get("value") or []
               if g and g.get("isContainer") and str(g.get("providerDisplayName", "")).lower() == group_name.lower()]
    if len(matches) != 1:
        fail(f"Gruppe {clean(group_name)} nicht eindeutig gefunden ({len(matches)} Treffer).")
    return descriptor(matches[0]["descriptor"]) in member_of


def repositories_api(ado: AzureDevOps, project_id: str) -> str:
    return f"{ado.org}/{project_id}/_apis/git/repositories"


def top_level_entries(ado: AzureDevOps, project_id: str, repo_id: str) -> list[dict]:
    """Einträge der obersten Ebene von main (Baum per API, ohne Checkout)."""
    data = ado.request("GET", f"{repositories_api(ado, project_id)}/{repo_id}/items?scopePath=%2F&recursionLevel=OneLevel"
                              f"&versionDescriptor.version=main&versionDescriptor.versionType=branch&{API}") or {}
    return [item for item in data.get("value") or [] if item.get("path") not in ("/", "")]


def unexpected_entries(items: list[dict]) -> list[str]:
    return sorted(str(item.get("path")) for item in items
                  if item.get("isFolder") or str(item.get("path", "")).lstrip("/").lower() not in INITIAL_FILES)


def scaffold_commit(ado: AzureDevOps, project_id: str, repo_id: str) -> str | None:
    """Der Commit, mit dem ein früherer Lauf seed-template eingeführt hat, oder None."""
    commits = ado.request("GET", f"{repositories_api(ado, project_id)}/{repo_id}/commits?searchCriteria.itemVersion.version=main"
                                 f"&searchCriteria.$top=100&{API}") or {}
    found = [c for c in commits.get("value") or [] if str(c.get("comment", "")).startswith(TEMPLATE_MARKER)]
    return found[-1].get("commitId") if found else None


def check_repository(ado: AzureDevOps, project: dict, repository: str, mode: str, can_create: bool = False) -> dict | None:
    repo = ado.request("GET", f"{repositories_api(ado, project['id'])}/{q(repository)}?{API}", missing_ok=True)
    if not repo:
        if mode == "new" and can_create:
            log(f"Repo {repository} gibt es noch nicht; das Scaffold legt es an (servicePrincipal).")
            return None
        hint = ("Bei new zuerst das Repo im Zielprojekt anlegen (Repos, New repository, mit README); "
                "mit dem Job-Token darf das Scaffold keine Repos anlegen.") if mode == "new" else ""
        fail(f"Repo {clean(repository)} gibt es im Projekt {clean(project['name'])} nicht. {hint}".strip())
    branch = repo.get("defaultBranch") or ""
    if not branch:
        if mode == "new" and can_create:
            log(f"Repo {repository} ist leer; das Scaffold füllt es (servicePrincipal).")
            return repo
        fail(f"Repo {clean(repository)} ist leer. Es braucht mindestens einen Commit: in Repos auf Initialize "
             "klicken (mit README), dann den Lauf wiederholen.")
    if mode == "new":
        if branch != "refs/heads/main":
            fail(f"Repo {clean(repository)}: Default-Branch ist {clean(branch)}, erwartet ist main.")
        extra = unexpected_entries(top_level_entries(ado, project["id"], repo["id"]))
        if extra:
            if not scaffold_commit(ado, project["id"], repo["id"]):
                fail(f"Repo {clean(repository)} enthält auf main schon mehr als README, LICENSE und .gitignore "
                     f"({clean(', '.join(extra[:5]))}). Ein bestehendes Projekt mit mode migrate einrichten.")
            log(f"Repo {repository}: seed-template ist schon eingeführt (früherer Lauf).")
    elif branch != "refs/heads/main":
        warn(f"Repo {clean(repository)}: Default-Branch ist {clean(branch)}. Die Branch-Prüfung an der Service "
             "Connection erlaubt dann diesen Branch; der Lauf auf main gilt nicht.")
    return repo


Found = TypeVar("Found")

# Pausen beim Nachsehen, zusammen 60 Sekunden: Nach dem Schreiben oder Entfernen liest Azure DevOps
# mitunter noch kurz den alten Stand.
SETTLE_DELAYS = (2, 3, 5, 10, 20, 20)


def settled(look: Callable[[], Found], sleep: Callable[[float], None], done: Callable[[Found], object] = operator.not_) -> Found:
    """Was look findet, sobald done zutrifft (Standard: nichts mehr da), spätestens nach SETTLE_DELAYS.
    Ob es am Ende zutrifft, prüft der Aufrufer."""
    found = look()
    for delay in SETTLE_DELAYS:
        if done(found):
            break
        sleep(delay)
        found = look()
    return found


def endpoint_named(ado: AzureDevOps, project_id: str, name: str) -> dict | None:
    data = ado.request("GET", f"{ado.org}/{project_id}/_apis/serviceendpoint/endpoints?endpointNames={q(name)}&{API}")
    return next((e for e in (data or {}).get("value") or [] if e.get("name") == name), None)


def connection_problems(ado: AzureDevOps, central_id: str, target_id: str, names: list[str]) -> list[str]:
    problems = []
    for name in names:
        central = endpoint_named(ado, central_id, name)
        if not central:
            problems.append(f"Service Connection {name} fehlt im zentralen Projekt.")
            continue
        if target_id == central_id:
            continue
        target = endpoint_named(ado, target_id, name)
        if target and target.get("id") != central.get("id"):
            problems.append(f"Im Zielprojekt heißt schon eine andere Service Connection {name}; "
                            "sie umbenennen oder das Projekt ohne Selbstbedienung einrichten.")
    return problems


def environment_connection_problems(ado: AzureDevOps, target_id: str, name: str, environments: list[str]) -> list[str]:
    """Die Service Connections sc-<name>-<env> legt das Scaffold an. Gibt es eine schon, muss sie
    eine Azure-Service-Connection per Workload Identity Federation sein (früherer Lauf); ob sie zur
    Identität der Umgebung gehört, prüfen connection (migrate) bzw. Terraform (new)."""
    problems = []
    for env in environments:
        connection = environment_connection(name, env)
        endpoint = endpoint_named(ado, target_id, connection)
        if not endpoint:
            continue
        scheme = (endpoint.get("authorization") or {}).get("scheme", "")
        if str(endpoint.get("type", "")).lower() != "azurerm" or scheme != "WorkloadIdentityFederation":
            problems.append(f"Im Zielprojekt heißt schon eine andere Service Connection {connection} "
                            f"({clean(endpoint.get('type', '?'))}, {clean(scheme or '?')}); sie umbenennen oder löschen.")
        else:
            log(f"Service Connection {connection} gibt es schon (früherer Lauf).")
    return problems


def has_scaffold_access(ado: AzureDevOps, project: dict) -> bool:
    """Ist das Scaffold im Projekt Projektadministrator oder in der Gruppe aus dem Opt-in-Skript?"""
    own = own_identity(ado)
    return any(is_direct_member(ado, own["subject"], group["descriptor"])
               for group in project_groups(ado, project)
               if group_name(group) in (PROJECT_ADMINISTRATORS.lower(), OPT_IN_GROUP.lower()))


def check_not_handed_over(ado: AzureDevOps, options: CheckOptions) -> None:
    """Ein abgegebenes Projekt sieht das Scaffold meist gar nicht mehr. Ohne diese Prüfung meldete
    createProject es als neu, und die übrigen Modi scheiterten erst mitten in der Arbeit."""
    if not options.handed_over:
        return
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(options.ado_project)}?{API}", missing_ok=True)
    try:
        access = bool(project) and has_scaffold_access(ado, project)
    except ScaffoldError:
        access = False
    if not access:
        fail(handed_over_message(options.ado_project, options.handed_over))
    log(f"Projekt {project['name']} war abgegeben und ist wieder freigeschaltet.")


def run_check(ado: AzureDevOps, options: CheckOptions, central_id: str, sleep: Callable[[float], None] = time.sleep) -> int:
    check_auth(options.auth)
    problems = input_problems(options)
    if problems:
        fail(*problems)
    check_not_handed_over(ado, options)
    if options.mode == "createProject":
        if options.allowed_projects and not re.fullmatch(options.allowed_projects, options.ado_project):
            fail(f"Projekt {clean(options.ado_project)} ist für das zentrale Scaffold nicht vorgesehen (allowedProjects).")
        return check_new_project(ado, options, central_id, sleep)
    project = find_project(ado, options.ado_project)
    if options.allowed_projects and not re.fullmatch(options.allowed_projects, project["name"]):
        fail(f"Projekt {clean(project['name'])} ist für das zentrale Scaffold nicht vorgesehen (allowedProjects).")
    group = f"[{project['name']}]\\{options.member_group}"
    if not is_member(ado, options.requester_id, group):
        fail(f"Wer den Lauf startet, muss im Zielprojekt Mitglied von {clean(group)} sein.")
    log(f"Zielprojekt {project['name']}, Mitgliedschaft in {group}: ja")
    repo = check_repository(ado, project, options.repository, options.mode,
                            can_create=options.auth == "servicePrincipal")
    problems = connection_problems(ado, central_id, project["id"], options.connections)
    problems += environment_connection_problems(ado, project["id"], options.name, options.environments)
    if problems:
        fail(*problems)
    branch = (repo or {}).get("defaultBranch") or "refs/heads/main"
    log(f"Repo {options.repository} ({branch}), Service Connections: {', '.join(options.connections) or '-'}")
    log("Umgebungen: " + ", ".join(f"{env} ({options.targets.get(env, 'Subscription des Scaffolds')})"
                                    for env in options.environments))
    set_variable("seedProjectId", project["id"])
    # Der Name aus der API darf in Skripte (Terraform-Werte): Azure DevOps lässt in Projektnamen
    # weder Anführungszeichen noch Steuerzeichen zu.
    set_variable("seedProjectName", project["name"])
    set_variable("seedRepositoryId", (repo or {}).get("id", ""))
    set_variable("seedRepository", options.repository)
    set_variable("seedDefaultBranch", branch.removeprefix("refs/heads/"))
    # Mitglied ist die Person schon, direkt oder über eine Gruppe: Terraform nimmt sie nicht auf
    # (steps/scaffold-config.yml). Im Opt-in (Grant-SeedScaffoldAccess.ps1) darf das Scaffold
    # keine Mitglieder aufnehmen, und der Aufruf scheiterte auch für schon Aufgenommene.
    set_variable("seedRequesterIsMember", "true")
    return 0


def check_new_project(ado: AzureDevOps, options: CheckOptions, central_id: str, sleep: Callable[[float], None]) -> int:
    """createProject: Gibt es das Projekt schon, muss die Person dort schon Mitglied sein; sonst
    nähme das Scaffold sie in ein fremdes Projekt auf. Ausnahme: Es stammt nachweislich aus ihrem
    eigenen abgebrochenen Lauf."""
    problems = connection_problems(ado, central_id, central_id, options.connections)
    if problems:
        fail(*problems)
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(options.ado_project)}?{API}", missing_ok=True)
    if not project:
        log(f"Projekt {options.ado_project} gibt es noch nicht; das Scaffold legt es an.")
        set_variable("seedProjectExists", "false")
        # Das Scaffold legt das Projekt an und ist dort Projektadministrator; es nimmt die Person
        # auf (create-project, bei servicePrincipal im selben Lauf auch Terraform).
        set_variable("seedRequesterIsMember", "false")
        return 0
    if options.creation_token:
        require_own_creation(ado, project, options.name, options.creation_token, sleep)
        log(f"Projekt {project['name']} stammt aus dem abgebrochenen Lauf derselben Person; dieser Lauf führt ihn zu Ende.")
        set_variable("seedProjectExists", "true")
        set_variable("seedRequesterIsMember", "false")
        set_variable("seedProjectId", project["id"])
        set_variable("seedProjectName", project["name"])
        return 0
    group = f"[{project['name']}]\\{options.member_group}"
    if not is_member(ado, options.requester_id, group):
        fail(f"Das Projekt {clean(project['name'])} gibt es schon, und wer den Lauf startet, ist dort nicht Mitglied "
             f"von {clean(group)}. Einen anderen Namen wählen oder ein Mitglied des Projekts bitten.")
    log(f"Projekt {project['name']} gibt es schon; Mitgliedschaft in {group}: ja")
    set_variable("seedProjectExists", "true")
    set_variable("seedRequesterIsMember", "true")
    set_variable("seedProjectId", project["id"])
    set_variable("seedProjectName", project["name"])
    return 0


# --- create-project ----------------------------------------------------------------------------

@dataclass
class CreateProjectOptions:
    project: str
    name: str
    requester_id: str
    auth: str = "jobToken"
    process: str = "Basic"
    dry_run: bool = False
    timeout: int = 300
    # Kennung aus der Vormerkung (prepare)
    token: str = ""


def project_groups(ado: AzureDevOps, project: dict, missing_ok: bool = False) -> list[dict]:
    scope = ado.request("GET", f"{ado.vssps}/_apis/graph/descriptors/{project['id']}?{API_PREVIEW}", missing_ok=missing_ok)
    if not scope:
        return []
    groups = ado.request("GET", f"{ado.vssps}/_apis/graph/groups?scopeDescriptor={q(scope['value'])}&{API_PREVIEW}", missing_ok=missing_ok)
    return (groups or {}).get("value") or []


def group_name(group: dict) -> str:
    """Name ohne das Projekt davor, klein: "[Projekt]\\Contributors" wird "contributors"."""
    return str(group.get("principalName", "")).rsplit("\\", 1)[-1].lower()


def graph_group(ado: AzureDevOps, project: dict, group: str, sleep: Callable[[float], None]) -> dict:
    wanted = f"[{project['name']}]\\{group}".lower()

    def look() -> dict | None:
        # Ein neues Projekt kennt Graph mitunter erst nach einigen Sekunden.
        return next((g for g in project_groups(ado, project, missing_ok=True) if str(g.get("principalName", "")).lower() == wanted), None)

    match = settled(look, sleep, bool)
    if not match:
        fail(f"Gruppe [{clean(project['name'])}]\\{group} nicht gefunden.")
    return match


def add_member(ado: AzureDevOps, project: dict, requester_id: str, group: str, sleep: Callable[[float], None]) -> None:
    container = graph_group(ado, project, group, sleep)["descriptor"]
    subject = ado.request("GET", f"{ado.vssps}/_apis/graph/descriptors/{q(requester_id)}?{API_PREVIEW}")["value"]
    url = f"{ado.vssps}/_apis/graph/memberships/{q(subject)}/{q(container)}?{API_PREVIEW}"
    if ado.request("GET", url, missing_ok=True):
        log(f"Startende Person ist schon in {group}.")
        return
    ado.request("PUT", url)
    log(f"Startende Person in {group} aufgenommen.")


def creation_description(name: str, token: str) -> str:
    return f"Sentinel Seed: {name}, angelegt von seed-scaffold (Vorgang {token})"


def block_creation(*messages: str) -> None:
    """Hier hilft keine Wiederholung: Die Administration entscheidet (scaffold-result.json, creation)."""
    set_variable("seedCreation", "blocked")
    fail(*messages)


def require_own_creation(ado: AzureDevOps, project: dict, name: str, token: str, sleep: Callable[[float], None]) -> None:
    """Stammt das Projekt aus dem Lauf, der es vorgemerkt hat? Die Kennung entsteht vor dem Anlegen
    zufällig und kommt mit demselben Aufruf ins Projekt, der es anlegt: Ein anderes Projekt gleichen
    Namens hat sie nicht. Außerdem muss das Scaffold noch der einzige Projektadministrator sein; sonst
    hat inzwischen jemand anderes das Projekt übernommen."""
    if not CREATION_TOKEN.fullmatch(token):
        fail("Kennung der Vormerkung fehlt oder ist ungültig (scaffold.py prepare).")
    expected = creation_description(name, token)

    def look() -> dict:
        return ado.request("GET", f"{ado.org}/_apis/projects/{q(project['id'])}?{API}", missing_ok=True) or {}

    def ready(found: dict) -> bool:
        return found.get("state") == "wellFormed"

    # Während des Anlegens und kurz danach kann die Beschreibung noch fehlen: erst dann urteilen.
    current = settled(look, sleep, lambda found: ready(found) and found.get("description") == expected)
    if not current:
        fail(f"Projekt {clean(project['name'])} ist gerade nicht lesbar ({ado.refusal}). Den Lauf später wiederholen.")
    if not ready(current):
        fail(f"Projekt {clean(project['name'])} ist noch nicht fertig angelegt ({clean(current.get('state', '?'))}). "
             "Den Lauf später wiederholen.")
    if current.get("description") != expected:
        block_creation(f"Das Projekt {clean(project['name'])} gibt es, es stammt aber nicht erkennbar aus dem vorgemerkten Lauf. "
                       f"Das Scaffold ändert daran nichts. {CREATION_HELP}")
    me = own_identity(ado)["subject"]
    container = graph_group(ado, project, PROJECT_ADMINISTRATORS, sleep)["descriptor"]
    if settled(lambda: set(group_members(ado, container)), sleep, lambda found: found == {me}) != {me}:
        block_creation(f"Das Projekt {clean(project['name'])} hat inzwischen andere Projektadministratoren als das Scaffold. "
                       f"Das Scaffold ändert daran nichts. {CREATION_HELP}")


def process_template(ado: AzureDevOps, name: str) -> str:
    processes = (ado.request("GET", f"{ado.org}/_apis/process/processes?{API}") or {}).get("value") or []
    match = next((p for p in processes if p.get("name") == name), None) or next((p for p in processes if p.get("isDefault")), None)
    if not match:
        fail("Keine Prozessvorlage gefunden (Basic oder Standard der Organisation).")
    return match["id"]


def wait_for_operation(ado: AzureDevOps, operation: dict, timeout: int, sleep: Callable[[float], None]) -> None:
    deadline = timeout
    while True:
        state = ado.request("GET", f"{ado.org}/_apis/operations/{operation['id']}?{API}") or {}
        status = str(state.get("status", "")).lower()
        if status == "succeeded":
            return
        if status in ("failed", "cancelled"):
            fail(f"Projekt anlegen: {status} ({clean(state.get('resultMessage') or '')})")
        if deadline <= 0:
            fail("Projekt anlegen: Die Operation ist nach fünf Minuten nicht fertig. Den Lauf später mit denselben Angaben wiederholen; er macht hier weiter.")
        sleep(3)
        deadline -= 3


def repository_web_url(ado: AzureDevOps, project_name: str) -> str:
    # Das Standard-Repo heißt wie das Projekt.
    return f"{ado.org}/{q(project_name)}/_git/{q(project_name)}"


def run_create_project(ado: AzureDevOps, options: CreateProjectOptions,
                       sleep: Callable[[float], None] = time.sleep) -> int:
    check_auth(options.auth)
    if not NEW_PROJECT_PATTERN.fullmatch(options.project):
        fail(NEW_PROJECT_RULE)
    problems = name_problems(options.name)
    if problems:
        fail(*problems)
    set_variable("seedProjectCreated", "false")
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(options.project)}?{API}", missing_ok=True)
    created = False
    if project and options.token:
        require_own_creation(ado, project, options.name, options.token, sleep)
        if options.dry_run:
            log(f"Projekt {project['name']}: Der abgebrochene Lauf würde zu Ende geführt (dryRun).")
            return 0
        log(f"Projekt {project['name']} stammt aus dem abgebrochenen Lauf; es geht dort weiter.")
        created = True
    elif project:
        # Nur prüfen: Mitglied ist die Person schon (check); ein fremdes Projekt fasst das Scaffold nicht an.
        log(f"Projekt {project['name']} gibt es schon; nichts angelegt.")
    elif options.dry_run:
        log(f"Projekt {options.project} würde angelegt (dryRun).")
        return 0
    else:
        if not CREATION_TOKEN.fullmatch(options.token):
            fail("Vormerkung des Namens fehlt (scaffold.py prepare); nichts angelegt.")
        log("Azure DevOps kennt ein Projekt mit diesem Namen auch dann, wenn das Scaffold es nicht (mehr) sehen darf, etwa "
            "nach der Abgabe; das Anlegen scheitert dann, ohne etwas zu ändern.")
        template = process_template(ado, options.process)
        operation = ado.request("POST", f"{ado.org}/_apis/projects?{API}", {
            "name": options.project,
            "description": creation_description(options.name, options.token),
            "visibility": "private",
            "capabilities": {
                "versioncontrol": {"sourceControlType": "Git"},
                "processTemplate": {"templateTypeId": template},
            },
        }, missing_ok=True)
        if operation is None:
            # Nur eine Ablehnung im ersten Versuch belegt, dass nichts entstanden ist.
            if ado.attempts <= 1:
                set_variable("seedCreationRefused", "true")
            fail(f"Azure DevOps hat das Anlegen von {clean(options.project)} abgelehnt: {ado.refusal}. Ist gerade ein Lauf "
                 "abgebrochen, legt Azure DevOps das Projekt vielleicht noch an; dann den Lauf in einigen Minuten wiederholen.")
        wait_for_operation(ado, operation, options.timeout, sleep)
        project = settled(lambda: ado.request("GET", f"{ado.org}/_apis/projects/{q(options.project)}?{API}", missing_ok=True), sleep, bool)
        if not project:
            fail(f"Projekt {clean(options.project)} ist nach dem Anlegen nicht zu sehen ({ado.refusal}). Den Lauf wiederholen.")
        log(f"Projekt {project['name']} angelegt; das Scaffold ist dort Projektadministrator.")
        created = True
    if created:
        # Für reserve: Nur Projekte mit diesem Vermerk in der Registry gibt hand-over später ab.
        set_variable("seedProjectCreated", "true")
        try:
            add_member(ado, project, options.requester_id, "Contributors", sleep)
        except ScaffoldError:
            fail(f"Projekt {clean(project['name'])} ist angelegt, aber die startende Person ließ sich nicht als "
                 "Contributor aufnehmen. Den Lauf mit denselben Angaben wiederholen; er macht hier weiter.")
    url = repository_web_url(ado, project["name"])
    set_variable("seedProjectId", project["id"])
    set_variable("seedProjectName", project["name"])
    set_variable("seedRepository", project["name"])
    set_variable("seedRepositoryUrl", url)
    if options.auth == "jobToken":
        # Unter "Protect access to repositories" sieht das Job-Token das leere Standard-Repo nicht
        # und kann es nicht füllen (README, Weg J). Ein Klick der Person macht es sichtbar.
        warn(f"Projekt {clean(project['name'])} ist bereit. Nächster Schritt: Im Repo {clean(url)} auf Initialize "
             f"klicken (mit README), dann diese Pipeline erneut starten, mit mode new und adoProject "
             f"{clean(project['name'])}.")
    else:
        log("servicePrincipal: Der Lauf füllt das Repo gleich weiter.")
    return 0


# --- share -------------------------------------------------------------------------------------

def run_share(ado: AzureDevOps, central_id: str, target_id: str, names: list[str],
              sleep: Callable[[float], None] = time.sleep) -> int:
    if target_id == central_id:
        log("Zielprojekt ist das zentrale Projekt; nichts zu teilen.")
        return 0
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(target_id)}?{API}")
    for name in names:
        central = endpoint_named(ado, central_id, name)
        if not central:
            fail(f"Service Connection {name} fehlt im zentralen Projekt.")
        target = endpoint_named(ado, target_id, name)
        if target:
            if target.get("id") != central.get("id"):
                fail(f"Im Zielprojekt heißt schon eine andere Service Connection {name}.")
            log(f"{name}: schon geteilt")
            continue
        ado.request("PATCH", f"{ado.org}/_apis/serviceendpoint/endpoints/{central['id']}?{API}", [{
            "name": name,
            "description": "Sentinel Seed: geteilt vom zentralen Scaffold",
            "projectReference": {"id": target_id, "name": project["name"]},
        }])
        if not settled(lambda: endpoint_named(ado, target_id, name), sleep, bool):
            fail(f"{name} ist nach dem Teilen im Zielprojekt nicht zu sehen.")
        log(f"{name}: geteilt")
    return 0


# --- run ---------------------------------------------------------------------------------------

def run_first_run(ado: AzureDevOps, target_id: str, pipeline_id: str, authorize: tuple[str, ...] | list[str] = (),
                  start: bool = True, sleep: Callable[[float], None] = time.sleep) -> int:
    if not pipeline_id.isdigit():
        fail(f"Pipeline-ID fehlt oder ist ungültig: {clean(pipeline_id)}")
    for name in authorize:
        # Terraform und share haben sie gerade erst angelegt oder geteilt.
        endpoint = settled(lambda: endpoint_named(ado, target_id, name), sleep, bool)
        if not endpoint:
            fail(f"Service Connection {name} fehlt im Zielprojekt.")
        ado.request("PATCH", f"{ado.org}/{target_id}/_apis/pipelines/pipelinePermissions/endpoint/{endpoint['id']}?{API_PREVIEW}",
                    {"pipelines": [{"id": int(pipeline_id), "authorized": True}]})
        log(f"Pipeline {pipeline_id} für {name} berechtigt.")
    if start:
        run = ado.request("POST", f"{ado.org}/{target_id}/_apis/pipelines/{pipeline_id}/runs?{API}", {})
        log(f"Erster Lauf: {run['_links']['web']['href']}")
        set_variable("seedFirstRunId", str(run.get("id", "")))
        set_variable("seedFirstRunUrl", run["_links"]["web"]["href"])
    return 0


# --- fill --------------------------------------------------------------------------------------

GitRunner = Callable[[list[str], "str | None", "dict[str, str]"], "subprocess.CompletedProcess[str]"]


def git_runner(args: list[str], cwd: str | None, env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


@dataclass
class FillOptions:
    project_id: str
    repository: str
    template_url: str
    template_ref: str
    create_repository: bool = False
    dry_run: bool = False


def template_url_problems(url: str) -> list[str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query:
        return ["templateUrl: eine https-URL ohne Anmeldedaten, etwa https://github.com/blackforestsentinel/seed-template.git."]
    return []


def overlay(source: str, target: str) -> None:
    """Dateien aus seed-template über das Repo legen; .git bleibt draußen, Links bleiben Links."""
    top = os.path.abspath(source)

    def ignore(directory: str, names: list[str]) -> set[str]:
        return {".git"} & set(names) if os.path.abspath(directory) == top else set()

    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True, ignore=ignore)


def run_fill(ado: AzureDevOps, options: FillOptions, git: GitRunner = git_runner) -> int:
    if not TEMPLATE_REF_PATTERN.fullmatch(options.template_ref):
        fail("templateRef: ein Release-Tag von seed-template, etwa v0.19.0; Branches nimmt das Scaffold nicht.")
    api = repositories_api(ado, options.project_id)
    repo = ado.request("GET", f"{api}/{q(options.repository)}?{API}", missing_ok=True)
    if not repo:
        if not options.create_repository:
            fail(f"Repo {clean(options.repository)} gibt es im Zielprojekt nicht (oder das Job-Token sieht es nicht).")
        if options.dry_run:
            log(f"Repo {options.repository} würde angelegt (dryRun).")
            return 0
        repo = ado.request("POST", f"{api}?{API}", {"name": options.repository})
        log(f"Repo {options.repository} angelegt.")
    refs = ado.request("GET", f"{api}/{repo['id']}/refs?filter=heads/main&{API}") or {}
    head = next((r.get("objectId") for r in refs.get("value") or [] if r.get("name") == "refs/heads/main"), None)
    if head:
        existing = scaffold_commit(ado, options.project_id, repo["id"])
        if existing:
            log(f"seed-template ist schon eingeführt ({existing[:8]}).")
            set_variable("seedScaffoldCommit", existing)
            return 0
        extra = unexpected_entries(top_level_entries(ado, options.project_id, repo["id"]))
        if extra:
            fail(f"main enthält schon mehr als README, LICENSE und .gitignore ({clean(', '.join(extra[:5]))}). "
                 "Ein bestehendes Projekt mit mode migrate einrichten.")
    elif not options.create_repository:
        fail(f"Repo {clean(options.repository)} ist leer: in Repos auf Initialize klicken (mit README).")
    if options.dry_run:
        log(f"seed-template {options.template_ref} würde als ein Commit nach main kommen (dryRun).")
        return 0

    with tempfile.TemporaryDirectory() as work:
        # Ohne Konfiguration des Agents (global, system) und ohne Hooks: Weder seed-template noch
        # das Zielrepo bringen Code mit, der hier läuft.
        empty_config = os.path.join(work, "gitconfig")
        no_hooks = os.path.join(work, "no-hooks")
        os.makedirs(no_hooks)
        open(empty_config, "w", encoding="utf-8").close()
        base_env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": empty_config}
        # Das Token geht nur an Azure DevOps, über die Umgebung statt als Argument (ps).
        ado_env = {**base_env, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader",
                   "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {ado.token}"}
        settings = ["-c", f"core.hooksPath={no_hooks}", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false",
                    "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "-c", "protocol.file.allow=user"]

        def run(args: list[str], cwd: str | None, env: dict[str, str], what: str) -> str:
            result = git([*settings, *args], cwd, env)
            if result.returncode:
                fail(f"{what}: {clean(result.stderr.strip())}")
            return result.stdout.strip()

        template = os.path.join(work, "template")
        run(["clone", "--quiet", "--depth", "1", "--branch", options.template_ref, "--", options.template_url, template],
            None, base_env, f"seed-template {options.template_ref} nicht lesbar")
        template_commit = run(["rev-parse", "HEAD"], template, base_env, "seed-template")
        target = os.path.join(work, "target")
        if head:
            run(["clone", "--quiet", "--branch", "main", "--single-branch", "--", repo["remoteUrl"], target],
                None, ado_env, "Zielrepo nicht lesbar")
            current = run(["rev-parse", "HEAD"], target, base_env, "Zielrepo")
            if current != head:
                fail("main hat sich während des Laufs verändert; den Lauf wiederholen.")
        else:
            os.makedirs(target)
            run(["init", "--quiet", "--initial-branch", "main"], target, base_env, "Zielrepo")
            run(["remote", "add", "origin", repo["remoteUrl"]], target, base_env, "Zielrepo")
        overlay(template, target)
        run(["add", "--all"], target, base_env, "Zielrepo")
        run(["-c", "user.name=Sentinel Seed Scaffold", "-c", "user.email=seed-scaffold@users.noreply.dev.azure.com",
             "commit", "--quiet", "-m", f"{TEMPLATE_MARKER} {options.template_ref} eingeführt",
             "-m", f"Quelle: {options.template_url} {options.template_ref} ({template_commit})"],
            target, base_env, "Commit")
        commit = run(["rev-parse", "HEAD"], target, base_env, "Zielrepo")
        # Kein Force-Push: Hat jemand main inzwischen bewegt, lehnt Azure DevOps ab.
        run(["push", "--quiet", "origin", "HEAD:refs/heads/main"], target, ado_env,
            "Push nach main abgelehnt (main inzwischen verändert?)")
    log(f"seed-template {options.template_ref} eingeführt: {commit[:8]}")
    set_variable("seedScaffoldCommit", commit)
    return 0


# --- verify ------------------------------------------------------------------------------------

def run_verify(ado: AzureDevOps, project_id: str, repository: str, commit: str, limit: int = 20,
               sleep: Callable[[float], None] = time.sleep) -> int:
    """main darf seit dem Scaffold-Commit nur Pushes des Scaffolds enthalten, und deren Commits nur
    project.yaml und azure-pipelines.yml ändern (Terraform). Sonst bekäme die Pipeline gleich
    die Service Connection für Inhalt, den niemand geprüft hat."""
    if not COMMIT_PATTERN.fullmatch(commit):
        fail(f"Scaffold-Commit fehlt oder ist ungültig: {clean(commit)}")
    api = repositories_api(ado, project_id)
    repo = ado.request("GET", f"{api}/{q(repository)}?{API}")
    me = (ado.request("GET", f"{ado.org}/_apis/connectionData?{API_PREVIEW}") or {}).get("authenticatedUser", {}).get("id")
    if not me:
        fail("Eigene Identität nicht lesbar (connectionData).")

    def look() -> tuple[str | None, str | None, dict]:
        """Stand von main, Ergebnis des letzten Pushes und die Pushes nach ihrem Ergebnis."""
        refs = ado.request("GET", f"{api}/{repo['id']}/refs?filter=heads/main&{API}") or {}
        head = next((r.get("objectId") for r in refs.get("value") or [] if r.get("name") == "refs/heads/main"), None)
        pushes = (ado.request("GET", f"{api}/{repo['id']}/pushes?searchCriteria.refName=refs%2Fheads%2Fmain"
                                     f"&searchCriteria.includeRefUpdates=true&$top=100&{API}") or {}).get("value") or []
        by_new, latest = {}, None
        for push in sorted(pushes, key=lambda p: p.get("pushId") or 0, reverse=True):
            for update in push.get("refUpdates") or []:
                if update.get("name", "refs/heads/main") == "refs/heads/main":
                    latest = latest or update.get("newObjectId")
                    by_new.setdefault(update.get("newObjectId"), (push, update))
        return head, latest, by_new

    # Terraform hat gerade gepusht. Geprüft wird erst, wenn main und die Liste der Pushes denselben
    # Stand zeigen; sonst bliebe ein Push ungeprüft, den nur eine der beiden Antworten schon kennt.
    head, latest, by_new = settled(look, sleep, lambda found: found[0] and found[0] == found[1])
    if not head:
        fail("main fehlt im Zielrepo.")
    if head != latest:
        fail("main: Aktueller Stand und letzter Push passen nicht zusammen, der Weg vom Scaffold-Commit ist nicht "
             "nachvollziehbar. Die Pipeline wird nicht berechtigt; den Lauf wiederholen.")

    # Kette der Pushes von main rückwärts bis zu dem, der den Scaffold-Commit gebracht hat.
    current = head
    for _ in range(limit):
        if current not in by_new:
            fail("main: Der Weg vom Scaffold-Commit zum aktuellen Stand ist nicht nachvollziehbar (fremder Push oder "
                 "zu viele Pushes). Die Pipeline wird nicht berechtigt; README, Scaffold, verify.")
        push, update = by_new[current]
        pusher = (push.get("pushedBy") or {}).get("id")
        if pusher != me:
            fail(f"main: Push {push.get('pushId')} kam nicht vom Scaffold ({clean((push.get('pushedBy') or {}).get('displayName', '?'))}). "
                 "Die Pipeline wird nicht berechtigt; README, Scaffold, verify.")
        if current == commit:
            break
        current = update.get("oldObjectId")
    else:
        fail("main: Scaffold-Commit nicht unter den letzten Pushes gefunden.")

    # Inhalt: jeder Commit nach dem Scaffold-Commit einzeln, ohne Merges, nur Dateien von Terraform.
    current, steps = head, 0
    while current != commit:
        steps += 1
        if steps > limit:
            fail("main: Scaffold-Commit nicht in den letzten Commits gefunden.")
        detail = ado.request("GET", f"{api}/{repo['id']}/commits/{current}?{API}") or {}
        parents = detail.get("parents") or []
        if len(parents) != 1:
            fail(f"main: Commit {current[:8]} hat {len(parents)} Eltern; erwartet sind nur Commits des Scaffolds.")
        changes = (ado.request("GET", f"{api}/{repo['id']}/commits/{current}/changes?{API}") or {}).get("changes") or []
        paths = sorted({c.get("item", {}).get("path", "") for c in changes if not c.get("item", {}).get("isFolder")})
        foreign = [p for p in paths if p not in TERRAFORM_FILES]
        if foreign:
            fail(f"main: Commit {current[:8]} ändert {clean(', '.join(foreign[:5]))}; erwartet sind nur "
                 f"{', '.join(TERRAFORM_FILES)} von Terraform.")
        current = parents[0]
    log(f"main: Scaffold-Commit {commit[:8]} und {steps} Commit(s) von Terraform, keine fremden Pushes.")
    return 0


# --- connection (migrate) ----------------------------------------------------------------------

@dataclass
class ConnectionOptions:
    project_id: str
    name: str
    tenant_id: str
    environments: list[str]
    # Umgebung -> {clientId, subscriptionId, subscriptionName} aus identity (seedEnvironmentIdentities)
    identities: dict[str, dict]
    allowed_branches: list[str]
    pipelines_version: str
    dry_run: bool = False


def endpoint_body(project: dict, connection: str, options: ConnectionOptions, env: str) -> dict:
    identity = options.identities[env]
    return {
        "name": connection,
        "type": "azurerm",
        "url": "https://management.azure.com/",
        "description": f"Sentinel Seed: Projektidentität {environment_identity(options.name, env)} "
                       "(Workload Identity Federation)",
        "authorization": {"scheme": "WorkloadIdentityFederation",
                          "parameters": {"tenantid": options.tenant_id, "serviceprincipalid": identity["clientId"]}},
        "data": {"environment": "AzureCloud", "scopeLevel": "Subscription", "subscriptionId": identity["subscriptionId"],
                 "subscriptionName": identity["subscriptionName"], "creationMode": "Manual"},
        "isShared": False,
        "isReady": True,
        "serviceEndpointProjectReferences": [{"projectReference": {"id": project["id"], "name": project["name"]},
                                              "name": connection}],
    }


def template_entry(ref: str) -> dict:
    return {"repositoryType": "github", "repositoryName": SEED_PIPELINES_REPOSITORY,
            "repositoryRef": f"refs/tags/{ref}", "templatePath": WEB_APP_TEMPLATE}


def identity_problems(environments: list[str], identities: dict, tenant_id: str) -> list[str]:
    """Werte aus dem Schritt identity (seedEnvironmentIdentities, seedTenantId)."""
    problems = []
    if not GUID_PATTERN.fullmatch(tenant_id or ""):
        problems.append("Tenant der Projektidentitäten fehlt (Schritt identity, seedTenantId).")
    for env in environments:
        identity = identities.get(env)
        if (not isinstance(identity, dict)
                or not all(GUID_PATTERN.fullmatch(str(identity.get(key, ""))) for key in ("clientId", "subscriptionId"))
                or not str(identity.get("subscriptionName", "")).strip()):
            problems.append(f"Identität der Umgebung {env} fehlt oder ist unvollständig (Schritt identity, "
                            "seedEnvironmentIdentities).")
    return problems


def pipeline_snippet(name: str, environments: list[str]) -> list[str]:
    """Der Teil von azure-pipelines.yml, der zu den Service Connections je Umgebung passt."""
    lines = ["extends:", "  template: templates/web-app.yml@seed", "  parameters:",
             f"    project: {name}", f"    serviceConnection: {environment_connection(name, environments[0])}",
             "    environments:"]
    for env in environments:
        lines += [f"      - name: {env}", f"        serviceConnection: {environment_connection(name, env)}"]
    return lines


def ensure_connection(ado: AzureDevOps, project: dict, options: ConnectionOptions, env: str,
                      sleep: Callable[[float], None]) -> dict | None:
    """Service Connection sc-<name>-<env> mit Branch-Prüfung und Required template; liefert Issuer
    und Subject für das Federated Credential, im dryRun ohne Service Connection None."""
    connection = environment_connection(options.name, env)
    identity_name = environment_identity(options.name, env)
    identity = options.identities[env]
    endpoint = endpoint_named(ado, project["id"], connection)
    if endpoint:
        principal = ((endpoint.get("authorization") or {}).get("parameters") or {}).get("serviceprincipalid", "")
        if principal.lower() != identity["clientId"].lower():
            fail(f"Service Connection {connection} gibt es schon, aber nicht für {identity_name}. Sie umbenennen "
                 "oder löschen und den Lauf wiederholen.")
        subscription = str((endpoint.get("data") or {}).get("subscriptionId", ""))
        if subscription and subscription.lower() != identity["subscriptionId"].lower():
            fail(f"Service Connection {connection} zeigt auf eine andere Subscription, als für {env} vorgesehen ist "
                 "(environmentTargets). Sie löschen und den Lauf wiederholen.")
        log(f"Service Connection {connection}: vorhanden")
    elif options.dry_run:
        log(f"Service Connection {connection} würde angelegt (dryRun).")
        return None
    else:
        ado.request("POST", f"{ado.org}/_apis/serviceendpoint/endpoints?{API}",
                    endpoint_body(project, connection, options, env))

        def federated(found: dict | None) -> bool:
            values = ((found or {}).get("authorization") or {}).get("parameters") or {}
            return bool(values.get("workloadIdentityFederationIssuer") and values.get("workloadIdentityFederationSubject"))

        endpoint = settled(lambda: endpoint_named(ado, project["id"], connection), sleep, federated)
        if not endpoint:
            fail(f"Service Connection {connection} ist nach dem Anlegen nicht zu sehen.")
        log(f"Service Connection {connection}: angelegt")
    parameters = (endpoint.get("authorization") or {}).get("parameters") or {}

    checks_url = f"{ado.org}/{project['id']}/_apis/pipelines/checks/configurations"
    existing = (ado.request("GET", f"{checks_url}?resourceType=endpoint&resourceId={endpoint['id']}&$expand=settings&{API_PREVIEW}")
                or {}).get("value") or []
    resource = {"type": "endpoint", "id": endpoint["id"], "name": connection}
    branches = ",".join(options.allowed_branches)
    branch_check = next((c for c in existing if (c.get("type") or {}).get("id") == BRANCH_CONTROL_CHECK
                         and ((c.get("settings") or {}).get("definitionRef") or {}).get("id") == BRANCH_CONTROL_DEFINITION), None)
    if branch_check:
        log(f"Branch-Prüfung an {connection}: {clean((branch_check['settings'].get('inputs') or {}).get('allowedBranches', ''))}")
    elif options.dry_run:
        log(f"Branch-Prüfung an {connection} würde angelegt: {branches} (dryRun)")
    else:
        ado.request("POST", f"{checks_url}?{API_PREVIEW}", {
            "type": {"id": BRANCH_CONTROL_CHECK, "name": "Task Check"},
            "resource": resource,
            "settings": {
                "definitionRef": {"id": BRANCH_CONTROL_DEFINITION, "name": "evaluatebranchProtection", "version": "0.0.1"},
                "displayName": "Sentinel Seed: nur freigegebene Branches",
                "inputs": {"allowedBranches": branches, "ensureProtectionOfBranch": "false", "allowUnknownStatusBranch": "false"},
            },
            "timeout": 1440,
        })
        log(f"Branch-Prüfung an {connection}: {branches}")
    wanted = template_entry(options.pipelines_version)
    template_check = next((c for c in existing if (c.get("type") or {}).get("id") == REQUIRED_TEMPLATE_CHECK), None)
    entries = list(((template_check or {}).get("settings") or {}).get("extendsChecks") or [])
    if any(all(str(e.get(k, "")).lower() == str(v).lower() for k, v in wanted.items()) for e in entries):
        log(f"Required template an {connection}: {WEB_APP_TEMPLATE}@{options.pipelines_version} vorhanden")
    elif options.dry_run:
        log(f"Required template an {connection} würde ergänzt: {WEB_APP_TEMPLATE}@{options.pipelines_version} (dryRun)")
    else:
        body = {"type": {"id": REQUIRED_TEMPLATE_CHECK, "name": "ExtendsCheck"}, "resource": resource,
                "settings": {"extendsChecks": [*entries, wanted]}, "timeout": 1440}
        if template_check:
            body["id"] = template_check["id"]
            ado.request("PATCH", f"{checks_url}/{template_check['id']}?{API_PREVIEW}", body)
        else:
            ado.request("POST", f"{checks_url}?{API_PREVIEW}", body)
        log(f"Required template an {connection}: {WEB_APP_TEMPLATE}@{options.pipelines_version}")
    return {"issuer": parameters.get("workloadIdentityFederationIssuer", ""),
            "subject": parameters.get("workloadIdentityFederationSubject", "")}


def run_connection(ado: AzureDevOps, options: ConnectionOptions, sleep: Callable[[float], None] = time.sleep) -> int:
    problems = name_problems(options.name) + environment_problems(options.environments)
    if not TEMPLATE_REF_PATTERN.fullmatch(options.pipelines_version):
        problems.append("pipelinesVersion: ein Release-Tag von seed-pipelines, etwa v0.20.0.")
    if not problems:
        problems += identity_problems(options.environments, options.identities, options.tenant_id)
    if problems:
        fail(*problems)
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(options.project_id)}?{API}")
    federation = {}
    for env in options.environments:
        result = ensure_connection(ado, project, options, env, sleep)
        if result:
            federation[env] = result
    set_json_variable("seedFederation", federation)
    # migrate schreibt keine Dateien: Die Person übernimmt die Namen per Pull Request.
    log("")
    log("In azure-pipelines.yml des Projekts übernehmen (migrate schreibt keine Dateien; übrige Parameter wie bisher):")
    for line in pipeline_snippet(options.name, options.environments):
        log(f"  {line}")
    return 0


# --- reserve -----------------------------------------------------------------------------------

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def az_runner(args: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["az", *args], capture_output=True, text=True)


@dataclass
class ReserveOptions:
    name: str
    mode: str
    account: str
    container: str
    project_id: str
    project_name: str
    repository: str
    environments: list[str]
    requested_by: str
    build_id: str
    dry_run: bool
    # environmentTargets: Umgebung -> Subscription-ID; leer: alle in der Subscription des Scaffolds
    targets: dict[str, str] = field(default_factory=dict)
    # true: create-project hat das Azure-DevOps-Projekt in diesem Lauf angelegt
    created: bool = False
    # Person, die den Lauf gestartet hat (prepare), und Kennung aus der Vormerkung (reserve)
    requester_id: str = ""
    token: str = ""


CONDITION_FAILED = re.compile(r"BlobAlreadyExists|ConditionNotMet|already exists|412")


class Storage:
    def __init__(self, runner: Runner, account: str, container: str) -> None:
        self.runner, self.account, self.container = runner, account, container

    def _az(self, *args: str) -> "subprocess.CompletedProcess[str]":
        return self.runner(["storage", "blob", *args, "--auth-mode", "login",
                            "--account-name", self.account, "--container-name", self.container])

    def exists(self, blob: str) -> bool:
        result = self._az("exists", "--name", blob, "--query", "exists", "-o", "tsv")
        if result.returncode:
            fail(f"State-Container nicht lesbar: {clean(result.stderr.strip())}")
        return result.stdout.strip().lower() == "true"

    def read(self, blob: str) -> str | None:
        if not self.exists(blob):
            return None
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "blob.json")
            result = self._az("download", "--name", blob, "--file", path, "--no-progress", "-o", "none")
            if result.returncode:
                fail(f"{blob} nicht lesbar: {clean(result.stderr.strip())}")
            with open(path, encoding="utf-8") as handle:
                return handle.read()

    def read_version(self, blob: str) -> tuple[str, str] | None:
        """Inhalt und ETag. Das ETag zuerst: Ändert sich der Blob dazwischen, scheitert das bedingte Schreiben."""
        if not self.exists(blob):
            return None
        result = self._az("show", "--name", blob, "--query", "properties.etag", "-o", "tsv")
        etag = result.stdout.strip()
        if result.returncode or not etag:
            fail(f"{blob} nicht lesbar: {clean(result.stderr.strip())}")
        content = self.read(blob)
        return None if content is None else (content, etag)

    def any_with_prefix(self, prefix: str) -> bool:
        result = self._az("list", "--prefix", prefix, "--num-results", "1", "--query", "[].name", "-o", "tsv")
        if result.returncode:
            fail(f"State-Container nicht lesbar: {clean(result.stderr.strip())}")
        return bool(result.stdout.strip())

    def replace(self, blob: str, content: str) -> None:
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "blob.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            result = self._az("upload", "--name", blob, "--file", path, "--overwrite", "true",
                              "--content-type", "application/json", "--no-progress", "-o", "none")
        if result.returncode:
            fail(f"{blob} nicht schreibbar: {clean(result.stderr.strip())}")

    def create(self, blob: str, content: str) -> bool:
        """Legt den Blob nur an, wenn es ihn nicht gibt; False, wenn ihn jemand gleichzeitig angelegt hat."""
        return self._upload_if(blob, content, "--if-none-match", "*")

    def replace_version(self, blob: str, content: str, etag: str) -> bool:
        """Ersetzt genau diesen Stand; False, wenn ihn jemand inzwischen geändert hat."""
        return self._upload_if(blob, content, "--overwrite", "true", "--if-match", etag)

    def delete_version(self, blob: str, etag: str) -> bool:
        """Löscht genau diesen Stand; False, wenn ihn jemand inzwischen geändert hat."""
        result = self._az("delete", "--name", blob, "--if-match", etag, "-o", "none")
        if result.returncode == 0:
            return True
        if CONDITION_FAILED.search(result.stderr):
            return False
        fail(f"{blob} nicht löschbar: {clean(result.stderr.strip())}")

    def _upload_if(self, blob: str, content: str, *condition: str) -> bool:
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "blob.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            result = self._az("upload", "--name", blob, "--file", path, *condition,
                              "--content-type", "application/json", "--no-progress", "-o", "none")
        if result.returncode == 0:
            return True
        if CONDITION_FAILED.search(result.stderr):
            return False
        fail(f"{blob} nicht schreibbar: {clean(result.stderr.strip())}")


def resource_groups(runner: Runner, name: str, environments: list[str], subscription: str | None = None) -> list[str]:
    names = json.dumps([f"rg-{name}-{env}" for env in environments]).replace('"', "'")
    query = f"[?tags.\"seed:project\"=='{name}' || contains({names}, name)].name"
    args = ["group", "list", "--query", query, "-o", "tsv"]
    if subscription:
        args += ["--subscription", subscription]
    result = runner(args)
    if result.returncode:
        if subscription:
            fail(f"Resource Groups in der Subscription {subscription} (environmentTargets) nicht lesbar: Die "
                 "Scaffold-Identität braucht dort Reader. Onboarding mit -EnvironmentTargets ausführen "
                 f"(onboarding/Initialize-SeedTenant.ps1 -CentralScaffold). {clean(result.stderr.strip())}")
        fail(f"Resource Groups nicht lesbar (Reader auf der Subscription?): {clean(result.stderr.strip())}")
    return [line for line in result.stdout.split() if line]


def environments_by_subscription(environments: list[str], targets: dict[str, str]) -> dict[str | None, list[str]]:
    """Umgebungen je Ziel-Subscription, in Reihenfolge; None ist die Subscription des Scaffolds."""
    groups: dict[str | None, list[str]] = {}
    for env in environments:
        groups.setdefault(targets.get(env), []).append(env)
    return groups


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def registry_owner(entry: str) -> dict:
    try:
        data = json.loads(entry)
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def open_creation(owner: dict) -> dict | None:
    """Vormerkung eines createProject, das noch nicht zu Ende ist: ein Eintrag ohne projectId."""
    creation = owner.get("creation")
    return creation if isinstance(creation, dict) and not owner.get("projectId") else None


def creation_until(owner: dict) -> "datetime.datetime | None":
    try:
        created = datetime.datetime.strptime(str(owner.get("created")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return created + datetime.timedelta(days=CREATION_DAYS)


def resume_creation(owner: dict, ado_project: str, requester_id: str, now: "datetime.datetime") -> str:
    """Kennung der offenen Vormerkung, wenn dieser Lauf sie fortsetzen darf: dieselbe Person, dasselbe
    Projekt und nicht älter als CREATION_DAYS. Sonst Abbruch mit Hinweis für die Administration."""
    creation = open_creation(owner) or {}
    token, until = str(creation.get("token", "")), creation_until(owner)
    what = f"Der Name {clean(owner.get('name', '?'))} ist seit {clean(owner.get('created', '?'))} vorgemerkt (Lauf {clean(owner.get('buildId', '?'))})"
    if not CREATION_TOKEN.fullmatch(token) or until is None or until - datetime.timedelta(days=CREATION_DAYS) > now + datetime.timedelta(minutes=5):
        block_creation(f"{what}, der Eintrag ist aber unvollständig. {CREATION_HELP}")
    if not GUID_PATTERN.fullmatch(requester_id) or str(creation.get("requesterId", "")).lower() != requester_id.lower():
        block_creation(f"{what}, und zwar von einer anderen Person. Nur sie kann den Lauf wiederholen; sonst einen anderen "
                       f"Namen wählen. {CREATION_HELP}")
    if str(owner.get("adoProject", "")).lower() != ado_project.lower():
        block_creation(f"{what}, und zwar für das Azure-DevOps-Projekt {clean(owner.get('adoProject', '?'))}. Den Lauf mit "
                       f"diesem adoProject wiederholen oder einen anderen Namen wählen. {CREATION_HELP}")
    if until <= now:
        block_creation(f"{what}; nach {CREATION_DAYS} Tagen führt das Scaffold einen abgebrochenen Lauf nicht mehr zu Ende. {CREATION_HELP}")
    set_variable("seedCreation", "open")
    set_variable("seedCreationUntil", until.strftime("%Y-%m-%dT%H:%M:%SZ"))
    set_secret("seedCreationToken", token)
    return token


def now_utc() -> "datetime.datetime":
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def fail_if_taken(storage: Storage, options: ReserveOptions, runner: Runner) -> None:
    taken = []
    if storage.any_with_prefix(f"{options.name}/"):
        taken.append(f"Terraform-State unter {options.name}/")
    if storage.exists(f"scaffold/{options.name}.tfstate"):
        taken.append(f"Scaffold-State scaffold/{options.name}.tfstate")
    groups = [group for subscription, environments in environments_by_subscription(options.environments, options.targets).items()
              for group in resource_groups(runner, options.name, environments, subscription)]
    if groups:
        taken.append("Resource Groups " + ", ".join(groups))
    if taken:
        fail(f"Der Name {options.name} ist schon vergeben: " + "; ".join(taken) + ".")


def run_prepare(options: ReserveOptions, runner: Runner = az_runner, now: Callable[[], "datetime.datetime"] = now_utc) -> int:
    """createProject, bevor das Azure-DevOps-Projekt entsteht: Name frei? Dann vormerken. Die Vormerkung
    sagt nur, wer welches Projekt anlegen wollte. createdByScaffold vergibt erst reserve, wenn das
    Projekt da ist und die Kennung trägt."""
    problems = name_problems(options.name)
    problems += environment_problems(options.environments) or target_problems(options.environments, options.targets)
    if problems:
        fail(*problems)
    # Immer setzen: Beim Start mitgegebene Werte dürfen nicht stehen bleiben.
    set_secret("seedCreationToken", "")
    set_variable("seedCreationRefused", "false")
    storage = Storage(runner, options.account, options.container)
    blob = f"{REGISTRY_PREFIX}{options.name}.json"
    found = storage.read_version(blob)
    if found is None:
        fail_if_taken(storage, options, runner)
        if options.project_id or options.dry_run:
            # Ein vorhandenes Projekt trägt reserve ein; vorzumerken gibt es nur eines, das noch entsteht.
            log(f"Name {options.name} ist frei{' (dryRun: nicht vorgemerkt)' if options.dry_run else ''}.")
            return 0
        if not GUID_PATTERN.fullmatch(options.requester_id):
            fail("Die Person, die den Lauf gestartet hat, ist nicht bekannt (Build.RequestedForId).")
        owner = {"name": options.name, "adoProject": options.project_name, "mode": options.mode, "requestedBy": options.requested_by,
                 "buildId": options.build_id, "created": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "creation": {"token": secrets.token_hex(16), "requesterId": options.requester_id}}
        if not storage.create(blob, json.dumps(owner, indent=2)):
            fail(f"Den Namen {options.name} hat gerade ein anderer Lauf eingetragen. Den Lauf wiederholen.")
        resume_creation(owner, options.project_name, options.requester_id, now())
        log(f"Name {options.name} für {options.project_name} vorgemerkt ({blob}).")
        return 0
    content, etag = found
    owner = registry_owner(content)
    if open_creation(owner) is None:
        if not options.project_id or owner.get("projectId") != options.project_id:
            fail(f"Der Name {options.name} gehört schon zum Azure-DevOps-Projekt {clean(owner.get('adoProject', '?'))}.")
        log(f"Name {options.name} ist schon für {options.project_name} eingetragen.")
        return 0
    resume_creation(owner, options.project_name, options.requester_id, now())
    # Der Vermerk hält release davon ab, die Vormerkung unter diesem Lauf wegzunehmen.
    if not options.dry_run and not storage.replace_version(blob, json.dumps({**owner, "resumedBuildId": options.build_id}, indent=2), etag):
        fail("Ein anderer Lauf hat die Vormerkung gerade geändert. Den Lauf wiederholen.")
    log(f"Name {options.name} ist für {options.project_name} vorgemerkt, aus einem abgebrochenen Lauf derselben Person; dieser Lauf führt ihn zu Ende.")
    return 0


def run_release(storage: Storage, name: str, build_id: str, token: str) -> int:
    """Azure DevOps hat das Anlegen abgelehnt: Dann gibt der Lauf nur seine eigene, neue Vormerkung zurück.
    Eine übernommene bleibt, denn aus dem früheren Lauf kann noch ein Projekt entstehen."""
    problems = name_problems(name)
    if problems:
        fail(*problems)
    blob = f"{REGISTRY_PREFIX}{name}.json"
    content, etag = storage.read_version(blob) or ("", "")
    owner = registry_owner(content)
    creation = open_creation(owner)
    if (not creation or not CREATION_TOKEN.fullmatch(token) or creation.get("token") != token or not build_id
            or owner.get("buildId") != build_id or "resumedBuildId" in owner or not storage.delete_version(blob, etag)):
        log("Die Vormerkung bleibt.")
        return 0
    set_variable("seedCreation", "released")
    log(f"Vormerkung von {name} zurückgenommen; es ist kein Projekt entstanden.")
    return 0


def run_reserve(options: ReserveOptions, runner: Runner = az_runner) -> int:
    problems = name_problems(options.name)
    problems += environment_problems(options.environments) or target_problems(options.environments, options.targets)
    if problems:
        fail(*problems)
    storage = Storage(runner, options.account, options.container)
    blob = f"{REGISTRY_PREFIX}{options.name}.json"
    # Immer setzen: Ein beim Start mitgegebener Wert darf nicht stehen bleiben (hand-over).
    created = options.created and options.mode == "createProject"
    set_variable("seedProjectCreated", "true" if created else "false")

    set_variable("seedCreatedByScaffold", "")

    def finish(owner: dict) -> int:
        """owner: der Eintrag, wie er jetzt in der Registry steht."""
        if options.mode == "createProject" and not options.dry_run:
            set_variable("seedCreation", "done")
            # Für projectCreated im Ergebnis: die Projekt-ID, wenn das Scaffold es angelegt hat. Alles andere
            # als true oder ein fehlender Vermerk bleibt unklar (leer).
            by_scaffold = owner.get("createdByScaffold", False)
            set_variable("seedCreatedByScaffold", options.project_id if by_scaffold is True else "false" if by_scaffold is False else "")
        return 0

    def accept_existing(entry: str) -> int:
        owner = registry_owner(entry)
        if open_creation(owner):
            fail(f"Der Name {options.name} ist für ein createProject vorgemerkt, das nicht zu Ende gelaufen ist (Azure-DevOps-Projekt "
                 f"{clean(owner.get('adoProject', '?'))}, Lauf {clean(owner.get('buildId', '?'))}). Dieselbe Person wiederholt es mit denselben Angaben.")
        if owner.get("projectId") != options.project_id:
            fail(f"Der Name {options.name} gehört schon zum Azure-DevOps-Projekt {clean(owner.get('adoProject', '?'))}.")
        log(f"Name {options.name} ist schon für {options.project_name} eingetragen.")
        # Nach einer Abgabe hat ein Projektadmin das Scaffold bewusst wieder freigeschaltet; die
        # Freischaltung nimmt er auch selbst zurück, hand-over fasst das Projekt nicht noch einmal an.
        if owner.get("createdByScaffold") is True and not owner.get("handedOver"):
            set_variable("seedProjectCreated", "true")
        return finish(owner)

    if created and not options.dry_run:
        # create-project hat das Projekt angelegt oder als das eigene erkannt: aus der Vormerkung den Eintrag machen.
        content, etag = storage.read_version(blob) or ("", "")
        owner = registry_owner(content)
        creation = open_creation(owner)
        if creation and CREATION_TOKEN.fullmatch(options.token) and creation.get("token") == options.token:
            entry = {k: v for k, v in owner.items() if k not in ("creation", "resumedBuildId")}
            entry.update(adoProject=options.project_name, projectId=options.project_id, repository=options.repository,
                         buildId=options.build_id, createdByScaffold=True)
            if storage.replace_version(blob, json.dumps(entry, indent=2), etag):
                log(f"Name {options.name} für {options.project_name} eingetragen ({blob}).")
                return finish(entry)
            # Ein zweiter Lauf derselben Person war schneller; gilt nur, wenn er dasselbe Projekt eingetragen hat.

    existing = storage.read(blob)
    if existing is not None:
        return accept_existing(existing)
    if options.mode == "enableBranchPolicy":
        warn(f"Name {options.name} steht nicht in der Registry (Projekt ohne zentrales Scaffold eingerichtet?).")
        return 0
    fail_if_taken(storage, options, runner)
    if options.dry_run:
        log(f"Name {options.name} ist frei (dryRun: nicht eingetragen).")
        return 0
    entry = {
        "name": options.name,
        "adoProject": options.project_name,
        "projectId": options.project_id,
        "repository": options.repository,
        "mode": options.mode,
        "requestedBy": options.requested_by,
        "buildId": options.build_id,
        "created": utc_now(),
        **({"createdByScaffold": True} if created else {}),
    }
    if not storage.create(blob, json.dumps(entry, indent=2)):
        return accept_existing(storage.read(blob) or "")
    log(f"Name {options.name} für {options.project_name} eingetragen ({blob}).")
    return finish(entry)


# --- identity ----------------------------------------------------------------------------------

def rbac_condition(role_ids: tuple[str, ...] | list[str]) -> str:
    """Role Based Access Control Administrator nur für diese Rollen, wie im Tenant-Onboarding."""
    ids = ", ".join(role_ids)
    return ("((!(ActionMatches{'Microsoft.Authorization/roleAssignments/write'})) OR "
            f"(@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {{{ids}}})) AND "
            "((!(ActionMatches{'Microsoft.Authorization/roleAssignments/delete'})) OR "
            f"(@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {{{ids}}}))")


def blob_condition(paths: list[str], prefixes: list[str]) -> str:
    """Storage Blob Data Contributor nur für genau diese Blobs und Blobs unter diesen Präfixen;
    auflisten darf die Identität den ganzen Container (eine Liste nennt nur Namen), wie die
    Scaffold-Identität für scaffold/."""
    blobs = "Microsoft.Storage/storageAccounts/blobServices/containers/blobs"
    allowed = ([f"(@Resource[{blobs}:path] StringEquals '{p}')" for p in paths]
               + [f"(@Resource[{blobs}:path] StringStartsWith '{p}')" for p in prefixes])
    return (f"(((!(ActionMatches{{'{blobs}/read'}} AND NOT SubOperationMatches{{'Blob.List'}})) AND "
            f"(!(ActionMatches{{'{blobs}/write'}})) AND (!(ActionMatches{{'{blobs}/add/action'}})) AND "
            f"(!(ActionMatches{{'{blobs}/delete'}}))) OR {' OR '.join(allowed)})")


def state_paths(name: str, env: str) -> tuple[list[str], list[str]]:
    """Blobs der Projekt-Pipeline für eine Umgebung (web-app.yml): der State genau unter
    <name>/<env>.tfstate (Sperre per Lease auf demselben Blob) und Pläne unter
    plans/<name>/<env>/<BuildId>.tfplan. Der Schrägstrich am Präfix trennt dev von dev2."""
    return [f"{name}/{env}.tfstate"], [f"plans/{name}/{env}/"]


class Az:
    def __init__(self, runner: Runner, sleep: Callable[[float], None] = time.sleep) -> None:
        self.runner, self.sleep = runner, sleep

    def json(self, *args: str, missing_ok: bool = False):
        result = self.runner([*args, "-o", "json"])
        if result.returncode:
            if missing_ok and NOT_FOUND.search(result.stderr):
                return None
            fail(f"az {' '.join(args[:2])}: {clean(result.stderr.strip())}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def run(self, *args: str, retry: "re.Pattern[str] | None" = None) -> None:
        for attempt in range(1, 13):
            result = self.runner([*args, "-o", "none"])
            if result.returncode == 0:
                return
            # Eine neue Managed Identity kennen die Rollenverwaltung und ARM oft erst nach einigen Sekunden.
            if retry and attempt < 12 and retry.search(result.stderr):
                self.sleep(10)
                continue
            fail(f"az {' '.join(args[:3])}: {clean(result.stderr.strip())}")


@dataclass
class IdentityOptions:
    name: str
    environments: list[str]
    location: str
    identity_resource_group: str
    state_resource_group: str
    state_account: str
    container: str
    sso: bool = False
    dry_run: bool = False
    owner: str = ""
    # environmentTargets: Umgebung -> Subscription-ID; leer: alle in der Subscription des Scaffolds
    targets: dict[str, str] = field(default_factory=dict)


@dataclass
class Target:
    environment: str
    subscription_id: str
    subscription_name: str


@dataclass
class RoleWanted:
    scope: str
    role_id: str
    title: str
    condition: str | None = None
    # Subscription des Scopes, wenn sie nicht die der Anmeldung ist (environmentTargets)
    subscription: str | None = None


def subscription_args(subscription: str | None) -> list[str]:
    return ["--subscription", subscription] if subscription else []


def ensure_role(az: Az, principal_id: str, wanted: RoleWanted, dry_run: bool) -> None:
    extra = subscription_args(wanted.subscription)
    assignments = az.json("role", "assignment", "list", "--scope", wanted.scope, "--role", wanted.role_id, *extra) or []
    mine = [a for a in assignments if a.get("principalId") == principal_id
            and str(a.get("scope", "")).lower() == wanted.scope.lower()]
    if mine and (mine[0].get("condition") or None) == wanted.condition:
        log(f"  [ok]    {wanted.title}")
        return
    if dry_run:
        log(f"  [fehlt] {wanted.title}{' (Bedingung)' if mine else ''}")
        return
    if mine:
        # Neue Seed-Versionen erlauben weitere Rollen: die Bedingung ersetzen, nicht ergänzen.
        updated = {**mine[0], "condition": wanted.condition, "conditionVersion": "2.0" if wanted.condition else None}
        with tempfile.TemporaryDirectory() as work:
            path = os.path.join(work, "assignment.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(updated, handle)
            az.run("role", "assignment", "update", "--role-assignment", f"@{path}", *extra)
        log(f"  [neu]   {wanted.title}: Bedingung aktualisiert")
        return
    # Mit --subscription der Ziel-Subscription: az bildet aus einer Rollen-ID die Definition unter
    # der Subscription seiner Anmeldung, und die muss zum Scope passen.
    args = ["role", "assignment", "create", "--assignee-object-id", principal_id, "--assignee-principal-type",
            "ServicePrincipal", "--role", wanted.role_id, "--scope", wanted.scope,
            "--description", f"Sentinel Seed: {wanted.title}", *extra]
    if wanted.condition:
        args += ["--condition", wanted.condition, "--condition-version", "2.0"]
    az.run(*args, retry=PRINCIPAL_NOT_READY)
    log(f"  [neu]   {wanted.title}")


def ensure_graph_role(az: Az, principal_id: str, dry_run: bool, label: str = "") -> None:
    graph = az.json("ad", "sp", "show", "--id", GRAPH_APP_ID)
    role = next((r for r in graph.get("appRoles") or [] if r.get("value") == GRAPH_OWNED_BY), None)
    if not role:
        fail(f"Graph-Rolle {GRAPH_OWNED_BY} nicht gefunden.")
    url = f"https://graph.microsoft.com/v1.0/servicePrincipals/{principal_id}/appRoleAssignments"
    assigned = (az.json("rest", "--method", "get", "--url", url) or {}).get("value") or []
    title = f"Graph {GRAPH_OWNED_BY}{label}"
    if any(a.get("appRoleId") == role["id"] and a.get("resourceId") == graph["id"] for a in assigned):
        log(f"  [ok]    {title}")
        return
    if dry_run:
        log(f"  [fehlt] {title}")
        return
    body = json.dumps({"principalId": principal_id, "resourceId": graph["id"], "appRoleId": role["id"]})
    az.run("rest", "--method", "post", "--url", url, "--headers", "Content-Type=application/json", "--body", body,
           retry=PRINCIPAL_NOT_READY)
    log(f"  [neu]   {title}")


ONBOARDING_HINT = "Onboarding mit -EnvironmentTargets ausführen (onboarding/Initialize-SeedTenant.ps1 -CentralScaffold)."


def subscription_name(az: Az, subscription: str, env: str, tenant_id: str) -> str:
    """Name einer Ziel-Subscription; Reader darauf gibt das Onboarding (-EnvironmentTargets)."""
    result = az.runner(["rest", "--method", "get", "--url",
                        f"https://management.azure.com/subscriptions/{subscription}?api-version=2022-12-01", "-o", "json"])
    if result.returncode:
        fail(f"Subscription {subscription} (environmentTargets, Umgebung {env}) ist für die Scaffold-Identität nicht "
             f"lesbar. {ONBOARDING_HINT} ({clean(result.stderr.strip())})")
    data = json.loads(result.stdout or "{}")
    if str(data.get("tenantId", "")).lower() != tenant_id.lower():
        fail(f"Subscription {subscription} (Umgebung {env}) liegt nicht im Tenant der Scaffold-Identität.")
    if data.get("state") in ("Disabled", "Deleted"):
        fail(f"Subscription {subscription} (Umgebung {env}) ist {clean(data.get('state'))}.")
    return str(data.get("displayName") or subscription)


def resolve_targets(az: Az, account: dict, environments: list[str], targets: dict[str, str]) -> list[Target]:
    names: dict[str, str] = {}
    result = []
    for env in environments:
        subscription = targets.get(env, account["id"])
        if subscription.lower() == str(account["id"]).lower():
            result.append(Target(env, account["id"], account["name"]))
            continue
        if subscription not in names:
            names[subscription] = subscription_name(az, subscription, env, account["tenantId"])
        result.append(Target(env, subscription, names[subscription]))
    return result


def lock_role(az: Az, targets: list[Target], home: str) -> str:
    """Die Rolle für Löschsperren muss in jeder Ziel-Subscription zuweisbar sein (assignableScopes)."""
    roles = az.json("role", "definition", "list", "--name", LOCK_ROLE_NAME, "--custom-role-only", "true") or []
    if not roles:
        fail(f"Rolle {LOCK_ROLE_NAME} fehlt: zuerst onboarding/Initialize-SeedTenant.ps1.")
    scopes = [str(s).lower() for s in roles[0].get("assignableScopes") or []]
    # Unter einer Management Group lässt sich die Subscription hier nicht prüfen; dann gilt sie.
    broad = "/" in scopes or any(s.startswith("/providers/microsoft.management/managementgroups/") for s in scopes)
    for target in targets:
        if target.subscription_id.lower() == home.lower() or broad:
            continue
        if f"/subscriptions/{target.subscription_id.lower()}" not in scopes:
            fail(f"Rolle {LOCK_ROLE_NAME} ist in der Subscription {target.subscription_id} (Umgebung "
                 f"{target.environment}) nicht zuweisbar. {ONBOARDING_HINT}")
    return roles[0]["name"]


def ensure_identity(az: Az, options: IdentityOptions, env: str) -> dict | None:
    identity_name = environment_identity(options.name, env)
    identity = az.json("identity", "show", "--name", identity_name, "--resource-group", options.identity_resource_group,
                       missing_ok=True)
    if identity:
        tags = identity.get("tags") or {}
        if tags.get("seed:project") != options.name or tags.get("seed:environment") != env:
            fail(f"{identity_name} gibt es schon, aber nicht für das Projekt {options.name} und die Umgebung {env} "
                 "(Tags seed:project, seed:environment).")
        log(f"  [ok]    Managed Identity {identity_name}")
        return identity
    if options.dry_run:
        log(f"  [fehlt] Managed Identity {identity_name}")
        return None
    # Tags getrennt: az identity create (Azure CLI ab 2.9x, Shorthand-Syntax) nimmt Tag-Namen mit
    # Doppelpunkt nicht mehr an; az resource tag versteht sie weiter.
    identity = az.json("identity", "create", "--name", identity_name, "--resource-group", options.identity_resource_group,
                       "--location", options.location)
    tags = {"seed:project": options.name, "seed:environment": env, "seed:purpose": "project-identity"}
    az.run("resource", "tag", "--ids", identity["id"], "--tags", *[f"{k}={v}" for k, v in tags.items()], retry=NOT_FOUND)
    identity["tags"] = tags
    log(f"  [neu]   Managed Identity {identity_name}")
    return identity


def ensure_group(az: Az, options: IdentityOptions, target: Target) -> dict:
    env = target.environment
    group_name = f"rg-{options.name}-{env}"
    extra = subscription_args(target.subscription_id)
    group = az.json("group", "show", "--name", group_name, *extra, missing_ok=True)
    if group:
        if (group.get("tags") or {}).get("seed:project") != options.name:
            fail(f"Resource Group {group_name} gibt es schon, aber nicht für das Projekt {options.name} (Tag seed:project).")
        log(f"  [ok]    Resource Group {group_name}")
        return group
    if options.dry_run:
        log(f"  [fehlt] Resource Group {group_name}")
        return {"id": f"/subscriptions/{target.subscription_id}/resourceGroups/{group_name}", "name": group_name}
    # Tags wie im Modul core (seed-terraform); mit create_resource_group = false setzt core keine.
    tags = [f"seed:project={options.name}", f"seed:environment={env}"]
    if options.owner:
        tags.append(f"owner={options.owner}")
    group = az.json("group", "create", "--name", group_name, "--location", options.location, *extra, "--tags", *tags)
    log(f"  [neu]   Resource Group {group_name}")
    return group


def run_identity(options: IdentityOptions, runner: Runner = az_runner, sleep: Callable[[float], None] = time.sleep) -> int:
    problems = name_problems(options.name)
    if options.owner and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", options.owner):
        problems.append("owner: eine E-Mail-Adresse, z. B. team@example.org, oder leer.")
    problems += environment_problems(options.environments) or target_problems(options.environments, options.targets)
    if problems:
        fail(*problems)
    az = Az(runner, sleep)
    account = az.json("account", "show")
    # Erst alles prüfen (Ziel-Subscriptions, Rolle für Löschsperren), dann anlegen.
    targets = resolve_targets(az, account, options.environments, options.targets)
    lock_role_id = lock_role(az, targets, account["id"])
    container = (f"/subscriptions/{account['id']}/resourceGroups/{options.state_resource_group}/providers/"
                 f"Microsoft.Storage/storageAccounts/{options.state_account}/blobServices/default/containers/{options.container}")
    log(f"Identitäten je Umgebung in {options.identity_resource_group}{' (dryRun)' if options.dry_run else ''}")

    identities = {}
    for target in targets:
        env = target.environment
        log(f"Umgebung {env}: Subscription {clean(target.subscription_name)} ({target.subscription_id})")
        identity = ensure_identity(az, options, env)
        group = ensure_group(az, options, target)
        if not identity:
            log("  Rollen, State und Graph folgen, sobald es die Identität gibt.")
            continue
        principal = identity["principalId"]
        sub = None if target.subscription_id.lower() == str(account["id"]).lower() else target.subscription_id
        paths, prefixes = state_paths(options.name, env)
        wanted = [
            RoleWanted(group["id"], ROLE_CONTRIBUTOR, f"Contributor auf {group['name']}", subscription=sub),
            RoleWanted(group["id"], ROLE_RBAC_ADMIN, f"Role Based Access Control Administrator (nur Seed-Rollen) auf {group['name']}",
                       rbac_condition(SEED_ASSIGNABLE_ROLES), subscription=sub),
            RoleWanted(group["id"], lock_role_id, f"{LOCK_ROLE_NAME} auf {group['name']}", subscription=sub),
            RoleWanted(container, ROLE_BLOB_DATA_CONTRIBUTOR,
                       f"Storage Blob Data Contributor auf {options.container} (nur {', '.join(paths + prefixes)})",
                       blob_condition(paths, prefixes)),
        ]
        for role in wanted:
            ensure_role(az, principal, role, options.dry_run)
        if options.sso:
            ensure_graph_role(az, principal, options.dry_run)
        identities[env] = {"clientId": identity["clientId"], "principalId": principal,
                           "subscriptionId": target.subscription_id, "subscriptionName": target.subscription_name}

    set_json_variable("seedEnvironmentIdentities", identities)
    set_variable("seedTenantId", account["tenantId"])
    return 0


@dataclass
class FederateOptions:
    name: str
    identity_resource_group: str
    environments: list[str]
    # Umgebung -> {issuer, subject} der Service Connection sc-<name>-<env>
    federation: dict[str, dict]
    dry_run: bool = False


def federation_problems(environments: list[str], federation: dict) -> list[str]:
    problems = []
    for env in environments:
        entry = federation.get(env)
        issuer = str((entry or {}).get("issuer", "")) if isinstance(entry, dict) else ""
        subject = str((entry or {}).get("subject", "")) if isinstance(entry, dict) else ""
        if not issuer.startswith("https://") or re.search(r"\s", issuer):
            problems.append(f"issuer für {env}: https-URL aus der Service Connection (Terraform-Ausgabe "
                            "workload_identity_federation bzw. scaffold.py connection).")
        if not subject or re.search(r"[\s\x00-\x1f]", subject) or len(subject) > 600:
            problems.append(f"subject für {env}: aus der Service Connection (Terraform-Ausgabe "
                            "workload_identity_federation bzw. scaffold.py connection).")
    return problems


def run_federate(options: FederateOptions, runner: Runner = az_runner) -> int:
    problems = name_problems(options.name) + environment_problems(options.environments)
    if not problems:
        problems += federation_problems(options.environments, options.federation)
    if problems:
        fail(*problems)
    az = Az(runner)
    for env in options.environments:
        identity_name = environment_identity(options.name, env)
        credential = f"ado-{environment_connection(options.name, env)}"
        issuer, subject = options.federation[env]["issuer"], options.federation[env]["subject"]
        existing = az.json("identity", "federated-credential", "list", "--identity-name", identity_name,
                           "--resource-group", options.identity_resource_group) or []
        if any(c.get("subject") == subject and c.get("issuer") == issuer for c in existing):
            log(f"  [ok]    Federated Credential an {identity_name}")
            continue
        named = any(c.get("name") == credential for c in existing)
        if options.dry_run:
            log(f"  [fehlt] Federated Credential {credential} an {identity_name}")
            continue
        az.run("identity", "federated-credential", "update" if named else "create", "--name", credential,
               "--identity-name", identity_name, "--resource-group", options.identity_resource_group,
               "--issuer", issuer, "--subject", subject, "--audiences", FEDERATION_AUDIENCE)
        log(f"  [neu]   Federated Credential {credential} an {identity_name}")
    return 0


# --- policy ------------------------------------------------------------------------------------

POLICY_SCHEMA = 1
POLICY_VERSIONS = ("seed-pipelines", "seed-template", "seed-terraform")
POLICY_RULES = {"approvals": {"required": int, "requesterCanApprove": bool},
                "pullRequests": {"minReviewers": int, "creatorVoteCounts": bool}}
# Das Modul ado-project und Initialize-SeedProject.ps1 setzen an einem Environment genau eine Freigabe.
MAX_APPROVALS = 1


@dataclass
class PolicyOptions:
    path: str
    repository_id: str
    ado_project: str
    approvers: list[str]
    approver_groups: list[str]
    requester_can_approve: bool
    min_reviewers: int
    # Repo -> Tag, den dieser Lauf verwendet
    versions: dict[str, str]


def rules_problems(rules: object, where: str, complete: bool) -> list[str]:
    """Form von rules. Unbekannte Schlüssel sind Fehler: Eine Regel, die dieses Scaffold nicht kennt,
    darf es nicht stillschweigend übergehen."""
    if not isinstance(rules, dict):
        return [f"{where}: ein Objekt erwartet."]
    problems = [f"{where}.{clean(key)}: unbekannt." for key in rules if key not in POLICY_RULES]
    for group, fields in POLICY_RULES.items():
        values = rules.get(group)
        if values is None and not complete:
            continue
        if not isinstance(values, dict):
            problems.append(f"{where}.{group}: ein Objekt erwartet.")
            continue
        problems += [f"{where}.{group}.{clean(key)}: unbekannt." for key in values if key not in fields]
        for key, kind in fields.items():
            value = values.get(key)
            if value is None and key not in values and not complete:
                continue
            # bool ist in Python auch int; type() trennt beides.
            if type(value) is not kind or (kind is int and value < 0):
                problems.append(f"{where}.{group}.{key}: {'true oder false' if kind is bool else 'eine ganze Zahl ab 0'} erwartet.")
    return problems


def policy_problems(policy: object) -> list[str]:
    """Form der Regeldatei (README, Regeldatei)."""
    if not isinstance(policy, dict):
        return ["ein JSON-Objekt erwartet."]
    if type(policy.get("schema")) is not int or policy["schema"] != POLICY_SCHEMA:
        return [f"schema: {POLICY_SCHEMA} erwartet."]
    problems = rules_problems(policy.get("rules"), "rules", complete=True)
    versions = policy.get("versions")
    if not isinstance(versions, dict):
        problems.append("versions: ein Objekt erwartet.")
    else:
        for repository in POLICY_VERSIONS:
            entry = versions.get(repository)
            if not isinstance(entry, dict) or not TEMPLATE_REF_PATTERN.fullmatch(str(entry.get("default", ""))):
                problems.append(f"versions.{repository}.default: ein Release-Tag erwartet, etwa v0.26.0.")
                continue
            if not isinstance(entry.get("allowed", []), list):
                problems.append(f"versions.{repository}.allowed: eine Liste von Tags erwartet.")
            expiring = entry.get("expiring", {})
            if not isinstance(expiring, dict) or not all(parse_date(day) for day in expiring.values()):
                problems.append(f"versions.{repository}.expiring: Tags mit letztem Tag als JJJJ-MM-TT erwartet.")
    projects = policy.get("projects", {})
    if not isinstance(projects, dict):
        problems.append("projects: ein Objekt erwartet.")
    else:
        for name, entry in projects.items():
            where = f"projects.{clean(name)}"
            if not isinstance(entry, dict) or set(entry) - {"rules"}:
                problems.append(f"{where}: ein Objekt mit rules erwartet.")
            else:
                problems += rules_problems(entry.get("rules", {}), f"{where}.rules", complete=False)
    return problems


def parse_date(value: object) -> "datetime.date | None":
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def effective_rules(policy: dict, project: str) -> dict:
    """rules, darüber die Angaben des Projekts unter projects (Name ohne Groß- und Kleinschreibung)."""
    own = next((entry.get("rules", {}) for name, entry in policy.get("projects", {}).items() if name.lower() == project.lower()), {})
    return {group: {**policy["rules"][group], **(own.get(group) or {})} for group in POLICY_RULES}


def violations(policy: dict, options: PolicyOptions, today: "datetime.date") -> list[str]:
    """Wo dieser Lauf lockerer wäre als die Regeldatei. Strenger darf er immer sein."""
    rules = effective_rules(policy, options.ado_project)
    approvals, reviews = rules["approvals"], rules["pullRequests"]
    found = []
    if approvals["required"] > MAX_APPROVALS:
        found.append(f"approvals.required ist {approvals['required']}: Das Scaffold richtet je Umgebung höchstens "
                     f"{MAX_APPROVALS} Freigabe ein. Das Projekt von Hand einrichten oder für dieses Projekt eine Ausnahme "
                     "unter projects eintragen.")
    elif approvals["required"] and not any(a.strip() for a in options.approvers + options.approver_groups):
        found.append("approvers: Die Regeln verlangen eine Freigabe für Infrastruktur-Änderungen; ohne approvers gäbe es keine.")
    if options.requester_can_approve and not approvals["requesterCanApprove"]:
        found.append("requesterCanApprove: Die Regeln verlangen false (niemand gibt den eigenen Lauf frei).")
    # creatorVoteCounts braucht keinen Vergleich: Das Scaffold zählt die eigene Stimme nie.
    if options.min_reviewers < reviews["minReviewers"]:
        found.append(f"minReviewers: Die Regeln verlangen mindestens {reviews['minReviewers']}, der Lauf hat {options.min_reviewers}.")
    for repository in POLICY_VERSIONS:
        entry, version = policy["versions"][repository], options.versions.get(repository, "")
        last_day = parse_date(entry.get("expiring", {}).get(version))
        if version == entry["default"] or version in entry.get("allowed", []) or (last_day and today <= last_day):
            continue
        ended = f" (abgelaufen am {last_day.isoformat()})" if last_day else ""
        found.append(f"{repository} {clean(version) or '(leer)'} ist nicht freigegeben{ended}; Standard ist {entry['default']}.")
    return found


def run_policy(ado: AzureDevOps, central_id: str, options: PolicyOptions, today: "datetime.date | None" = None) -> int:
    """Liest die Regeldatei vom aktuellen main, nicht aus dem Checkout: Auch ein Lauf auf einem
    älteren Commit misst sich an den geltenden Regeln. Ohne lesbare Datei bricht der Lauf ab."""
    if not GUID_PATTERN.fullmatch(options.repository_id):
        fail("Repo des Scaffolds unbekannt (Build.Repository.ID): Die Regeldatei liegt nur in Azure Repos.")
    path = "/" + options.path.lstrip("/")
    item = ado.request("GET", f"{repositories_api(ado, central_id)}/{options.repository_id}/items?path={q(path)}&includeContent=true"
                              f"&$format=json&versionDescriptor.version=main&versionDescriptor.versionType=branch&{API}", missing_ok=True)
    if not item or not isinstance(item.get("content"), str):
        fail(f"Regeldatei {clean(path)} auf main des Scaffold-Repos nicht lesbar. Ohne sie legt das Scaffold nichts an.")
    try:
        policy = json.loads(item["content"].removeprefix("\ufeff"))
    except ValueError as error:
        fail(f"Regeldatei {clean(path)} ist kein gültiges JSON: {clean(error)}")
    problems = policy_problems(policy)
    if problems:
        fail(*[f"Regeldatei {clean(path)}: {problem}" for problem in problems])
    found = violations(policy, options, today or datetime.datetime.now(datetime.timezone.utc).date())
    if found:
        fail(*[f"Lockerer als die Regeln: {message}" for message in found])
    commit = clean(item.get("commitId", ""))
    log(f"Regeln aus {clean(path)} auf main ({commit[:8] or '?'}): eingehalten.")
    set_variable("seedPolicyCommit", commit)
    return 0


# --- permit ------------------------------------------------------------------------------------

def run_permit(ado: AzureDevOps, central_id: str, project_id: str, repository: str, pipeline_id: str,
               sleep: Callable[[float], None] = time.sleep) -> int:
    """Gibt dieser Pipeline das Repo des neuen Projekts frei, damit der Lauf mit mode new nicht auf den
    Klick View, Permit wartet. Scheitert nie: Dann bleibt es bei dem Klick, mit einer Warnung im Lauf und
    permit manual im Ergebnis. Unter "Protect access to repositories in YAML pipelines" ist das der
    Normalfall: Das Job-Token gilt nur für Repos, die der Lauf referenziert, und das neue Repo kann er
    nicht referenzieren, weil es beim Start noch nicht da war. Warten oder weitere Rechte ändern daran
    nichts."""
    if not pipeline_id.isdigit():
        fail(f"Pipeline-ID fehlt oder ist ungültig: {clean(pipeline_id)}")

    def manual(reason: str) -> int:
        warn(f"Ein Handgriff bleibt: Das Repo {clean(repository)} ist für diese Pipeline noch nicht freigegeben ({reason}). "
             "Der Lauf mit mode new hält einmal an; dort auf View, Permit klicken.")
        set_variable("seedPermit", "manual")
        return 0

    repo = ado.request("GET", f"{repositories_api(ado, project_id)}/{q(repository)}?{API}", missing_ok=True)
    if not repo:
        return manual("das Job-Token sieht nur Repos, die der Lauf selbst referenziert")
    url = f"{ado.org}/{central_id}/_apis/pipelines/pipelinePermissions/repository/{project_id}.{repo['id']}?{API_PREVIEW}"
    if ado.request("PATCH", url, {"pipelines": [{"id": int(pipeline_id), "authorized": True}]}, missing_ok=True) is None:
        return manual("Azure DevOps lehnt sie für das Scaffold ab")

    def granted() -> bool:
        state = ado.request("GET", url, missing_ok=True) or {}
        return any(str(p.get("id")) == pipeline_id and p.get("authorized") for p in state.get("pipelines") or [])

    if not settled(granted, sleep, bool):
        return manual("nach dem Erteilen nicht zu sehen")
    log(f"Repo {clean(repository)} für diese Pipeline freigegeben; der Lauf mit mode new braucht keinen Klick auf Permit.")
    set_variable("seedPermit", "granted")
    return 0


# --- hand-over ---------------------------------------------------------------------------------

# Namespaces, in denen das Scaffold durch Anlegen von Projekt, Repo, Pipeline, Environments und
# Service Connections eigene Einträge bekommt, mit dem Token des Projekts.
CORE_ACLS = (
    ("52d39943-cb85-4d7f-8fa8-c6baac873819", "Projekt", "$PROJECT:vstfs:///Classification/TeamProject/{project}"),
    ("2e9eb7ed-3c0a-47d4-87c1-0ffdd275fd87", "Git", "repoV2/{project}"),
    ("33344d9c-fc72-4d6f-aba5-fa317101a7e9", "Pipelines", "{project}"),
    ("5a27515b-ccd7-42c9-84f1-54c998f03866", "Gruppen und Teams", "{project}"),
    ("83d4c2e6-e57d-4d6e-892b-b87222b7ad20", "Environments", "Environments/{project}"),
    ("49b48001-ca20-4adc-8111-5b60c903a50c", "Service Connections", "endpoints/{project}"),
)
OTHER_ACLS = (
    ("b7e84409-6553-448a-bbb2-af228e07cbeb", "Library", "Library/{project}"),
    ("101eae8c-1709-47f9-b228-0e476c35b3ba", "Agent-Queues", "AgentQueues/{project}"),
    ("f6a4de49-dbe2-4704-86dc-f8ec1a294436", "Task Groups", "{project}"),
    ("bb50f182-8e5e-40b8-bc21-e8752a1e7ae2", "Tags", "/{project}"),
)
ENVIRONMENT_NAMESPACE = CORE_ACLS[4][0]
ENDPOINT_NAMESPACE = CORE_ACLS[5][0]
AREA_NAMESPACE = "83e28ad4-2d72-4ceb-97b0-c7726d5502c3"
ITERATION_NAMESPACE = "bf7bfa03-b2b7-47db-8113-fa2e002cc5b1"


def own_identity(ado: AzureDevOps) -> dict:
    """Die Identität hinter dem Token: id (Rollen), subject (Mitgliedschaften), descriptor (ACLs)."""
    own_id = (ado.request("GET", f"{ado.org}/_apis/connectionData?{API_PREVIEW}") or {}).get("authenticatedUser", {}).get("id")
    found = (ado.request("GET", f"{ado.vssps}/_apis/identities?identityIds={q(own_id)}&{API}") or {}).get("value") if own_id else None
    identity = (found or [None])[0] or {}
    value = identity.get("descriptor")
    text = f"{value.get('identityType')};{value.get('identifier')}" if isinstance(value, dict) else value
    if not own_id or not text or not identity.get("subjectDescriptor"):
        fail("Eigene Identität nicht lesbar (connectionData, identities).")
    return {"id": own_id, "subject": identity["subjectDescriptor"], "descriptor": text}


def is_direct_member(ado: AzureDevOps, subject: str, container: str) -> bool:
    return ado.request("GET", f"{ado.vssps}/_apis/graph/memberships/{q(subject)}/{q(container)}?{API_PREVIEW}",
                       missing_ok=True) is not None


def group_members(ado: AzureDevOps, container: str) -> list[str]:
    data = ado.request("GET", f"{ado.vssps}/_apis/graph/memberships/{q(container)}?direction=Down&{API_PREVIEW}") or {}
    return [m["memberDescriptor"] for m in data.get("value") or [] if m.get("memberDescriptor")]


def role_url(ado: AzureDevOps, scope: str, resource: str) -> str:
    return f"{ado.org}/_apis/securityroles/scopes/{scope}/roleassignments/resources/{resource}?{API_PREVIEW}"


def assigned_roles(ado: AzureDevOps, scope: str, resource: str) -> dict[str, str]:
    """Identität -> Rolle, nur direkt vergebene (ohne geerbte)."""
    data = ado.request("GET", role_url(ado, scope, resource)) or {}
    return {str((a.get("identity") or {}).get("id", "")).lower(): (a.get("role") or {}).get("name", "")
            for a in data.get("value") or [] if a.get("access") != "inherited"}


def classification_tokens(ado: AzureDevOps, project_id: str) -> list[tuple[str, str, str]]:
    data = ado.request("GET", f"{ado.org}/{project_id}/_apis/wit/classificationnodes?$depth=0&{API}", missing_ok=True) or {}
    namespaces = {"area": (AREA_NAMESPACE, "Bereiche"), "iteration": (ITERATION_NAMESPACE, "Iterationen")}
    return [(*namespaces[n["structureType"]], f"vstfs:///Classification/Node/{n['identifier']}")
            for n in data.get("value") or [] if n.get("structureType") in namespaces and n.get("identifier")]


def own_entries(ado: AzureDevOps, identity: dict, namespace: str, token: str) -> list[str] | None:
    """Tokens unter token mit einem eigenen Eintrag; None: nicht lesbar. Zu einer angefragten
    Identität ohne Eintrag liefert Azure DevOps allow 0 und deny 0."""
    data = ado.request("GET", f"{ado.org}/_apis/accesscontrollists/{namespace}?token={q(token)}&descriptors={q(identity['descriptor'])}"
                              f"&recurse=true&{API}", missing_ok=True)
    if data is None:
        return None
    return [acl["token"] for acl in data.get("value") or []
            if any(str(name).lower() == identity["descriptor"].lower() and (ace.get("allow") or ace.get("deny"))
                   for name, ace in (acl.get("acesDictionary") or {}).items())]


def own_groups(ado: AzureDevOps, identity: dict, groups: list[dict]) -> list[dict] | None:
    """Gruppen des Projekts, in denen das Scaffold direkt Mitglied ist; None: nicht lesbar."""
    data = ado.request("GET", f"{ado.vssps}/_apis/graph/memberships/{q(identity['subject'])}?direction=Up&{API_PREVIEW}",
                       missing_ok=True)
    if data is None:
        return None
    mine = {m.get("containerDescriptor") for m in data.get("value") or []}
    return [g for g in groups if g.get("descriptor") in mine]


def ensure_other_administrator(ado: AzureDevOps, identity: dict, administrators: str, requester: str,
                               named: int, sleep: Callable[[float], None]) -> bool:
    """Vor jeder Abgabe muss ein anderer Projektadministrator da sein, sonst bliebe das Projekt ohne.
    Gibt es schon einen (projectAdministrators), bleibt es dabei; sonst wird es die startende Person.
    named: Zahl der projectAdministrators, die Terraform gerade aufgenommen hat; auf sie wird gewartet,
    damit die startende Person nicht nur wegen eines alten Stands Projektadministrator wird. Liefert, ob sie Projektadministrator ist."""
    others = settled(lambda: [m for m in group_members(ado, administrators) if m != identity["subject"]], sleep,
                     lambda found: len(found) >= named)
    if others:
        return requester in others
    if named:
        fail(f"Von den projectAdministrators ist niemand in {PROJECT_ADMINISTRATORS} zu sehen. Das Scaffold behält seine "
             "Rechte; den Lauf wiederholen.")
    if requester == identity["subject"]:
        fail("Die Rechte gibt das Scaffold nicht ab: Den Lauf hat keine Person gestartet, und das Projekt hätte dann "
             "keinen Projektadministrator. projectAdministrators setzen.")
    ado.request("PUT", f"{ado.vssps}/_apis/graph/memberships/{q(requester)}/{q(administrators)}?{API_PREVIEW}")
    if settled(lambda: requester in group_members(ado, administrators), sleep, bool):
        log("Startende Person ist jetzt Projektadministrator.")
        return True
    fail("Die startende Person ist nach dem Aufnehmen nicht als Projektadministrator zu sehen. Das Scaffold behält seine "
         "Rechte; den Lauf wiederholen.")


def run_hand_over(ado: AzureDevOps, central_id: str, project_id: str, requester_id: str, created: bool,
                  sleep: Callable[[float], None] = time.sleep, name: str = "", environments: list[str] | None = None,
                  project_administrators: list[str] | None = None) -> int:
    """Gibt die Rechte des Scaffolds im Projekt ab. Reihenfolge:
      1  ein anderer Projektadministrator (geprüft)
      2  Administrator an jedem Environment des Scaffolds an die Gruppe Project Administrators
      3  eigene Rollen an Environments und Service Connections
      4  eigene Mitgliedschaften außer Project Administrators (Team)
      5  eigene Einträge in den Zugriffslisten (Pipeline, Repo, Team, Bereiche)
      6  startende Person aus Contributors, wenn sie Projektadministrator ist: Die Verbote dort
         (etwa Edit policies am Repo) gälten sonst auch für sie
      7  nachsehen, was geblieben ist
      8  die eigene Mitgliedschaft in Project Administrators, danach nachsehen
    Scheitern 1 oder 2, ist noch nichts abgegeben, und der Lauf lässt sich wiederholen. Danach geht es
    auch nach einem Fehler weiter bis 8: Der Rest ist dann kleiner und steht in der Meldung.
    name, environments und project_administrators: die Werte des Laufs. Sie sagen, was Terraform gerade
    angelegt hat und deshalb zu sehen sein muss."""
    if not created or project_id == central_id:
        warn("Die Rechte des Scaffolds in diesem Projekt bleiben: Laut Registry hat es das Projekt nicht selbst angelegt, oder "
             "ein Projektadmin hat es nach der Abgabe wieder freigeschaltet. Zurücknehmen kann sie ein Projektadmin (README, Opt-in).")
        set_variable("seedHandOver", "skipped")
        return 0
    identity = own_identity(ado)
    project = ado.request("GET", f"{ado.org}/_apis/projects/{q(project_id)}?{API}")
    groups = project_groups(ado, project)
    by_name = {group_name(g): g["descriptor"] for g in groups}
    administrators = by_name.get(PROJECT_ADMINISTRATORS.lower())
    if not administrators:
        fail(f"Gruppe [{clean(project['name'])}]\\{PROJECT_ADMINISTRATORS} nicht gefunden; das Scaffold behält seine Rechte.")
    requester = ado.request("GET", f"{ado.vssps}/_apis/graph/descriptors/{q(requester_id)}?{API_PREVIEW}")["value"]

    # 1
    requester_is_admin = ensure_other_administrator(ado, identity, administrators, requester,
                                                    len({p.lower() for p in project_administrators or []}), sleep)

    # 2
    own_id = identity["id"].lower()
    group_id = ado.request("GET", f"{ado.vssps}/_apis/graph/storagekeys/{q(administrators)}?{API_PREVIEW}")["value"]

    def created_here(what: str, url: str, expected: set[str]) -> list[dict]:
        """Alles unter url; was dieser Lauf angelegt hat (expected), muss dabei sein."""
        def missing(found: list[dict]) -> set[str]:
            return expected - {str(e.get("name", "")) for e in found}

        found = settled(lambda: (ado.request("GET", url) or {}).get("value") or [], sleep, lambda f: not missing(f))
        if missing(found):
            fail(f"{what} {', '.join(sorted(missing(found)))} nicht zu sehen. Das Scaffold behält seine Rechte; den Lauf wiederholen.")
        return found

    own_environments = {f"{name}-{env}{suffix}" for env in environments or [] for suffix in ("", "-app")}
    project_environments = created_here("Environment", f"{ado.org}/{project_id}/_apis/distributedtask/environments?$top=1000&{API_PREVIEW}",
                                        own_environments)
    roles, given = [], {}
    for environment in project_environments:
        resource = f"{project_id}_{environment['id']}"
        # Die eigenen gelten auch dann, wenn die Rolle des Scaffolds dort noch nicht zu sehen ist.
        if environment.get("name") not in own_environments and own_id not in assigned_roles(ado, ENVIRONMENT_ROLE, resource):
            continue
        ado.request("PUT", role_url(ado, ENVIRONMENT_ROLE, resource), [{"roleName": "Administrator", "userId": group_id}])
        given[resource] = clean(environment.get("name"))
        roles.append((ENVIRONMENT_ROLE, resource))
    without = settled(lambda: [label for resource, label in given.items()
                               if assigned_roles(ado, ENVIRONMENT_ROLE, resource).get(group_id.lower()) != "Administrator"], sleep)
    if without:
        fail(*[f"Environment {label}: {PROJECT_ADMINISTRATORS} ist dort nach dem Vergeben nicht Administrator. "
               "Das Scaffold behält seine Rechte; den Lauf wiederholen." for label in without])
    for label in given.values():
        log(f"Environment {label}: Administrator ist jetzt {PROJECT_ADMINISTRATORS}.")

    # Die geteilte GitHub-Service-Connection gehört dem zentralen Projekt: Dort (Collection) bleibt
    # die Rolle, abgegeben wird nur die im Zielprojekt.
    central = {e["id"] for e in (ado.request("GET", f"{ado.org}/{central_id}/_apis/serviceendpoint/endpoints?{API}") or {}).get("value") or []}
    endpoints = [e["id"] for e in created_here("Service Connection", f"{ado.org}/{project_id}/_apis/serviceendpoint/endpoints?{API}",
                                              {environment_connection(name, env) for env in environments or []})]
    own_endpoints = [e for e in endpoints if e not in central]
    roles += [(ENDPOINT_ROLE, f"{project_id}_{e}") for e in endpoints]
    roles += [(ENDPOINT_COLLECTION_ROLE, f"collection_{e}") for e in own_endpoints]
    core = [(namespace, label, token.format(project=project_id)) for namespace, label, token in CORE_ACLS]
    core += [(ENVIRONMENT_NAMESPACE, "Environments", f"Environments/{e['id']}") for e in project_environments]
    core += [(ENDPOINT_NAMESPACE, "Service Connections", f"endpoints/Collection/{e}") for e in own_endpoints]
    other = [(namespace, label, token.format(project=project_id)) for namespace, label, token in OTHER_ACLS]
    other += classification_tokens(ado, project_id)

    refused: list[str] = []

    def step(what: str, action: Callable[[], object]) -> bool:
        # Ab hier zählt nur, was am Ende geblieben ist (7). Eine Ablehnung nennt die Meldung nur dann:
        # Oft gab es nichts zu entfernen, oder ein späterer Schritt hat es erledigt.
        try:
            if action() is not None:
                return True
            reason = ado.refusal
        except ScaffoldError as error:
            reason = clean(error)
        if not reason.startswith("404"):  # 404: gab es dort nicht
            refused.append(f"Entfernen abgelehnt, {what}: {reason}")
        return False

    # 3
    set_variable("seedHandOver", "partial")
    for scope, resource in roles:
        step(f"Rolle an {resource}", lambda: ado.request("PATCH", role_url(ado, scope, resource), [identity["id"]], missing_ok=True))
    # 4
    try:
        member_of = own_groups(ado, identity, groups) or []
    except ScaffoldError:
        member_of = []  # nicht lesbar: meldet 7
    for group in member_of:
        if group["descriptor"] != administrators:
            step(clean(group.get("principalName")), lambda: ado.request("DELETE", f"{ado.vssps}/_apis/graph/memberships/{q(identity['subject'])}/{q(group['descriptor'])}"
                                               f"?{API_PREVIEW}", missing_ok=True))
    # 5
    def remove_entries(namespace: str, label: str, token: str) -> None:
        for entry in own_entries(ado, identity, namespace, token) or []:
            step(f"{label} {clean(entry)}", lambda: ado.request(
                "DELETE", f"{ado.org}/_apis/accesscontrolentries/{namespace}?token={q(entry)}"
                          f"&descriptors={q(identity['descriptor'])}&{API}", missing_ok=True))

    for namespace, label, token in core + other:
        try:
            remove_entries(namespace, label, token)
        except ScaffoldError:
            pass  # nicht lesbar: meldet 7
    # 6
    contributors = by_name.get("contributors")
    if requester_is_admin and contributors:
        step("startende Person aus Contributors", lambda: ado.request("DELETE", f"{ado.vssps}/_apis/graph/memberships/{q(requester)}/{q(contributors)}?{API_PREVIEW}",
                                 missing_ok=True))

    # 7
    unread: list[str] = []

    def look_all() -> list[str]:
        found = []
        unread.clear()
        for required, tokens in ((True, core), (False, other)):
            for namespace, label, token in tokens:
                entries = own_entries(ado, identity, namespace, token)
                if entries is None:
                    (found if required else unread).append(f"{label} (nicht prüfbar)")
                else:
                    found.extend(f"{label}: {clean(entry)}" for entry in entries)
        mine = own_groups(ado, identity, groups)
        if mine is None:
            found.append("Gruppen (nicht prüfbar)")
        found.extend(f"Mitglied von {clean(g.get('principalName'))}" for g in mine or [] if g["descriptor"] != administrators)
        if requester_is_admin and contributors and is_direct_member(ado, requester, contributors):
            found.append("startende Person noch in Contributors")
        return found

    try:
        left = settled(look_all, sleep)
    except ScaffoldError:
        left = ["Prüfung abgebrochen"]
    if left:
        left += refused

    # 8
    own_membership = f"Mitglied von {PROJECT_ADMINISTRATORS}"

    def look_membership() -> list[str]:
        # Ohne Rechte im Projekt antwortet Azure DevOps hier mit 401, 403 oder 404: nicht mehr Mitglied.
        return [own_membership] if is_direct_member(ado, identity["subject"], administrators) else []

    if step(PROJECT_ADMINISTRATORS, lambda: ado.request(
            "DELETE", f"{ado.vssps}/_apis/graph/memberships/{q(identity['subject'])}/{q(administrators)}?{API_PREVIEW}", missing_ok=True)):
        left += settled(look_membership, sleep)
    elif ado.refusal.startswith("404"):
        left += look_membership()  # nichts zu entfernen
    else:
        # Abgelehnt: Warten hilft nicht, und eine abgelehnte Abfrage danach belegte nichts.
        left.append(f"{own_membership} (Entfernen abgelehnt: {refused[-1].split(': ', 1)[1]})")
    if unread:
        warn(f"Nicht prüfbar, dort vergibt das Scaffold selbst keine Rechte: {', '.join(sorted(set(unread)))}.")
    if left:
        fail(f"Das Projekt {clean(project['name'])} ist eingerichtet, die Rechte des Scaffolds sind aber nicht vollständig "
             "abgegeben. Ein Projektadmin entfernt den Rest von Hand (README, Rechteabgabe):", *dict.fromkeys(left))
    set_variable("seedHandOver", "done")
    log(f"Rechte in {clean(project['name'])} abgegeben: Das Scaffold ist dort in keiner Gruppe und hat keine eigenen Einträge.")
    return 0


def run_state(storage: Storage, name: str, ado_project: str, mode: str = "new", requester_id: str = "",
              now: Callable[[], "datetime.datetime"] = now_utc) -> int:
    """Vor check, nur lesend. Gehört der Name einem anderen Projekt, melden das später prepare und reserve."""
    problems = name_problems(name)
    if problems:
        fail(*problems)
    if mode == "createProject":
        # Immer setzen: Beim Start mitgegebene Werte dürfen nicht stehen bleiben.
        set_secret("seedCreationToken", "")
        set_variable("seedCreation", "")
        set_variable("seedCreationUntil", "")
    owner = registry_owner(storage.read(f"{REGISTRY_PREFIX}{name}.json") or "")
    if mode == "createProject" and open_creation(owner) is not None:
        resume_creation(owner, ado_project, requester_id, now())
        log("Ein createProject derselben Person ist noch offen.")
    if owner.get("handedOver") and str(owner.get("adoProject", "")).lower() == ado_project.lower():
        set_variable("seedHandedOver", str(owner["handedOver"]))
        log(f"Projekt {clean(owner['adoProject'])} ist laut Registry seit {clean(owner['handedOver'])} abgegeben.")
    else:
        log("Laut Registry nicht abgegeben.")
    return 0


def run_mark(storage: Storage, name: str, project_id: str, build_id: str) -> int:
    blob = f"{REGISTRY_PREFIX}{name}.json"
    owner = registry_owner(storage.read(blob) or "")
    if owner.get("projectId") != project_id:
        fail(f"Registry: Eintrag {clean(name)} fehlt oder gehört zu einem anderen Projekt.")
    storage.replace(blob, json.dumps({**owner, "handedOver": utc_now(), "handedOverBuildId": build_id}, indent=2))
    log(f"Abgabe in der Registry festgehalten ({blob}).")
    return 0


# --- result ------------------------------------------------------------------------------------

def scaffold_version(path: str | None) -> str | None:
    """Tag der ausgeführten Kopie von seed-pipelines aus seed.lock.json (vendor.py). Nur eine Auskunft:
    Was sich nicht lesen lässt, ergibt None und nie einen Fehler."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            lock = json.load(handle)
    except (OSError, ValueError):
        return None
    tag = lock.get("tag") if isinstance(lock, dict) else None
    return tag if isinstance(tag, str) and re.fullmatch(r"v\d+\.\d+\.\d+", tag) else None


def run_result(path: str, env: "dict[str, str] | os._Environ[str]") -> int:
    """scaffold-result.json: was der Lauf angelegt hat, für Programme. Ohne Namen von Personen und ohne
    Geheimnisse. Nur eine Zusammenfassung; maßgeblich ist, was in Azure DevOps steht."""
    def value(name: str) -> str | None:
        text = env.get(name, "")
        # Eine nicht gesetzte Pipeline-Variable bleibt als "$(name)" stehen.
        return None if not text or text.startswith("$(") else text

    name, environments = value("SEED_NAME"), environments_from_json(value("SEED_ENVIRONMENTS") or "[]")
    # Bei new stehen sie, sobald Terraform die Pipeline angelegt hat; migrate nennt keine Pipeline.
    connected = value("SEED_PIPELINE_ID") is not None or (
        value("SEED_MODE") == "migrate" and value("SEED_DRY_RUN") != "true" and str(value("AGENT_JOBSTATUS")).startswith("Succeeded"))
    project_id, created_by_scaffold = value("SEED_PROJECT_ID"), value("SEED_CREATED_BY_SCAFFOLD")
    # Nur nach createProject. true heißt: Genau dieses Projekt hat das Scaffold angelegt und so eingetragen;
    # im Zweifel null.
    project_created = None
    if value("SEED_MODE") == "createProject" and value("SEED_DRY_RUN") == "false" and project_id and created_by_scaffold:
        project_created = {project_id: True, "false": False}.get(created_by_scaffold)
    hand_over = value("SEED_HAND_OVER")
    if hand_over == "partial" and value("AGENT_JOBSTATUS") == "Canceled":
        # Der Schritt hat angefangen, ist aber nicht bis zum Nachsehen gekommen.
        hand_over = "unknown"
    data = {
        "schema": 1,
        "operationId": value("SEED_OPERATION_ID"),
        "buildId": value("BUILD_BUILDID"),
        "commit": value("BUILD_SOURCEVERSION"),
        "policyCommit": value("SEED_POLICY_COMMIT"),
        "scaffoldVersion": scaffold_version(value("SEED_LOCK_FILE")),
        "generatedAt": utc_now(),
        "status": value("AGENT_JOBSTATUS"),
        "mode": value("SEED_MODE"),
        "dryRun": value("SEED_DRY_RUN") == "true",
        "name": name,
        "project": {"id": project_id, "name": value("SEED_PROJECT_NAME") or value("SEED_ADO_PROJECT")},
        "projectCreated": project_created,
        "repository": value("SEED_REPOSITORY"),
        "environments": environments,
        "serviceConnections": [environment_connection(name or "", e) for e in environments] if connected else [],
        "pipelineId": value("SEED_PIPELINE_ID"),
        "firstRun": {"id": value("SEED_FIRST_RUN_ID"), "url": value("SEED_FIRST_RUN_URL")} if value("SEED_FIRST_RUN_ID") else None,
        "permit": value("SEED_PERMIT"),
        "handOver": hand_over,
        "creation": {"state": value("SEED_CREATION"), "retryUntil": value("SEED_CREATION_UNTIL") if value("SEED_CREATION") == "open" else None}
                    if value("SEED_CREATION") else None,
        "versions": {"seed-pipelines": value("SEED_PIPELINES_VERSION"), "seed-template": value("SEED_TEMPLATE_REF"),
                     "seed-terraform": value("SEED_TERRAFORM_VERSION")},
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    log(f"Ergebnis geschrieben: {os.path.basename(path)}")
    return 0


# --- Aufruf ------------------------------------------------------------------------------------

def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    auth_default = os.environ.get("SEED_AZDO_AUTH", "jobToken")

    check = sub.add_parser("check", help="Eingaben, Zielprojekt, Mitgliedschaft, Repo, Service Connections")
    check.add_argument("--name", required=True)
    check.add_argument("--mode", required=True)
    check.add_argument("--ado-project", required=True)
    check.add_argument("--repository", default="")
    check.add_argument("--allowed-projects", default="", help="Regulärer Ausdruck für erlaubte Zielprojekte")
    check.add_argument("--member-group", default="Contributors", help="Gruppe im Zielprojekt, Standard Contributors")
    check.add_argument("--requester-id", default=os.environ.get("BUILD_REQUESTEDFORID", ""))
    check.add_argument("--connection", action="append", default=[], help="Name einer Service Connection (mehrfach)")
    check.add_argument("--auth", default=auth_default)
    check.add_argument("--environments-json", default="[]")
    check.add_argument("--environment-targets-json", default="{}", help="environmentTargets: {env: {subscriptionId}}")
    check.add_argument("--creation-token", default=os.environ.get("SEED_CREATION_TOKEN", ""), help="offenes createProject derselben Person (state)")
    check.add_argument("--handed-over", default=os.environ.get("SEED_HANDED_OVER", ""),
                       help="Zeitpunkt der Abgabe laut Registry (state)")

    create = sub.add_parser("create-project", help="Azure-DevOps-Projekt anlegen (createProject)")
    create.add_argument("--ado-project", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--requester-id", default=os.environ.get("BUILD_REQUESTEDFORID", ""))
    create.add_argument("--process", default="Basic")
    create.add_argument("--auth", default=auth_default)
    create.add_argument("--token", default=os.environ.get("SEED_CREATION_TOKEN", ""), help="Kennung aus der Vormerkung (prepare)")
    create.add_argument("--dry-run", action="store_true")

    prepare = sub.add_parser("prepare", help="createProject: Namen prüfen und vormerken, bevor das Projekt entsteht")
    prepare.add_argument("--name", required=True)
    prepare.add_argument("--ado-project", required=True)
    prepare.add_argument("--project-id", default="", help="vorhandenes Projekt (check); leer: entsteht erst")
    prepare.add_argument("--storage-account", required=True)
    prepare.add_argument("--container", required=True)
    prepare.add_argument("--environments-json", default="[]")
    prepare.add_argument("--environment-targets-json", default="{}")
    prepare.add_argument("--requested-by", default=os.environ.get("BUILD_REQUESTEDFOR", ""))
    prepare.add_argument("--requester-id", default=os.environ.get("BUILD_REQUESTEDFORID", ""))
    prepare.add_argument("--build-id", default=os.environ.get("BUILD_BUILDID", ""))
    prepare.add_argument("--dry-run", action="store_true")

    release = sub.add_parser("release", help="eigene Vormerkung zurücknehmen, wenn das Anlegen abgelehnt wurde")
    release.add_argument("--name", required=True)
    release.add_argument("--storage-account", required=True)
    release.add_argument("--container", required=True)
    release.add_argument("--build-id", default=os.environ.get("BUILD_BUILDID", ""))
    release.add_argument("--token", default=os.environ.get("SEED_CREATION_TOKEN", ""))

    reserve = sub.add_parser("reserve", help="Projektname prüfen und in der Registry eintragen")
    reserve.add_argument("--name", required=True)
    reserve.add_argument("--mode", required=True, choices=MODES)
    reserve.add_argument("--storage-account", required=True)
    reserve.add_argument("--container", required=True)
    reserve.add_argument("--project-id", required=True)
    reserve.add_argument("--project-name", required=True)
    reserve.add_argument("--repository", default="")
    reserve.add_argument("--environments-json", default="[]")
    reserve.add_argument("--environment-targets-json", default="{}")
    reserve.add_argument("--requested-by", default=os.environ.get("BUILD_REQUESTEDFOR", ""))
    reserve.add_argument("--build-id", default=os.environ.get("BUILD_BUILDID", ""))
    reserve.add_argument("--project-created", default=os.environ.get("SEED_PROJECT_CREATED", ""),
                         help="true: create-project hat das Projekt in diesem Lauf angelegt")
    reserve.add_argument("--token", default=os.environ.get("SEED_CREATION_TOKEN", ""), help="Kennung aus der Vormerkung (prepare)")
    reserve.add_argument("--dry-run", action="store_true")

    identity = sub.add_parser("identity", help="Projektidentität in Azure (identity) oder ihr Federated Credential (identity federate)")
    identity.add_argument("action", nargs="?", default="create", choices=("create", "federate"))
    identity.add_argument("--name", required=True)
    identity.add_argument("--identity-resource-group", default="rg-seed-identities")
    identity.add_argument("--environments-json", default="[]")
    identity.add_argument("--environment-targets-json", default="{}")
    identity.add_argument("--location", default="westeurope")
    identity.add_argument("--state-resource-group", default="")
    identity.add_argument("--storage-account", default="")
    identity.add_argument("--container", default="")
    identity.add_argument("--sso", default="false")
    identity.add_argument("--owner", default="", help="E-Mail für den Tag owner der Resource Groups")
    identity.add_argument("--federation-json", default="{}", help="identity federate: {env: {issuer, subject}}")
    identity.add_argument("--dry-run", action="store_true")

    fill = sub.add_parser("fill", help="seed-template am Tag als einen Commit nach main")
    fill.add_argument("--project-id", required=True)
    fill.add_argument("--repository", required=True)
    fill.add_argument("--template-url", required=True)
    fill.add_argument("--template-ref", required=True)
    fill.add_argument("--auth", default=auth_default)
    fill.add_argument("--dry-run", action="store_true")

    connection = sub.add_parser("connection", help="Service Connections sc-<name>-<env> mit Prüfungen (migrate)")
    connection.add_argument("--project-id", required=True)
    connection.add_argument("--name", required=True)
    connection.add_argument("--tenant-id", default="")
    connection.add_argument("--environments-json", default="[]")
    connection.add_argument("--identities-json", default="{}", help="seedEnvironmentIdentities aus identity")
    connection.add_argument("--default-branch", default="main")
    connection.add_argument("--pipelines-version", required=True)
    connection.add_argument("--dry-run", action="store_true")

    verify = sub.add_parser("verify", help="main enthält nur Scaffold- und Terraform-Commits")
    verify.add_argument("--project-id", required=True)
    verify.add_argument("--repository", required=True)
    verify.add_argument("--commit", required=True)

    share = sub.add_parser("share", help="GitHub-Service-Connection ins Zielprojekt teilen")
    share.add_argument("--project-id", required=True)
    share.add_argument("--connection", action="append", default=[])

    run = sub.add_parser("run", help="Pipeline berechtigen und ersten Lauf im Zielprojekt starten")
    run.add_argument("--project-id", required=True)
    run.add_argument("--pipeline-id", required=True)
    run.add_argument("--authorize", action="append", default=[], help="Service Connection im Zielprojekt (mehrfach)")
    run.add_argument("--name", default="", help="mit --environments-json: sc-<name>-<env> je Umgebung berechtigen")
    run.add_argument("--environments-json", default="[]")
    run.add_argument("--no-start", action="store_true")

    policy = sub.add_parser("policy", help="Eingaben gegen die Regeldatei auf main des Scaffold-Repos")
    policy.add_argument("--path", required=True, help="Pfad der Regeldatei im Scaffold-Repo, etwa policy.json")
    policy.add_argument("--repository-id", default=os.environ.get("BUILD_REPOSITORY_ID", ""))
    policy.add_argument("--ado-project", required=True)
    policy.add_argument("--approvers-json", default="[]")
    policy.add_argument("--approver-groups-json", default="[]")
    policy.add_argument("--requester-can-approve", required=True, choices=("true", "false"))
    policy.add_argument("--min-reviewers", required=True, type=int)
    policy.add_argument("--pipelines-version", required=True)
    policy.add_argument("--template-version", required=True)
    policy.add_argument("--terraform-version", required=True, help="Tag von seed-terraform (terraformModuleVersion)")

    permit = sub.add_parser("permit", help="Permit dieser Pipeline für das Repo des neuen Projekts")
    permit.add_argument("--project-id", required=True)
    permit.add_argument("--repository", required=True)
    permit.add_argument("--pipeline-id", default=os.environ.get("SYSTEM_DEFINITIONID", ""))

    state = sub.add_parser("state", help="Ist das Projekt laut Registry schon abgegeben?")
    mark = sub.add_parser("mark", help="Abgabe in der Registry festhalten")
    for command in (state, mark):
        command.add_argument("--name", required=True)
        command.add_argument("--storage-account", required=True)
        command.add_argument("--container", required=True)
    state.add_argument("--ado-project", required=True)
    state.add_argument("--mode", default="new", choices=MODES)
    state.add_argument("--requester-id", default=os.environ.get("BUILD_REQUESTEDFORID", ""))
    mark.add_argument("--project-id", required=True)
    mark.add_argument("--build-id", default=os.environ.get("BUILD_BUILDID", ""))

    hand_over = sub.add_parser("hand-over", help="Rechte des Scaffolds im selbst angelegten Projekt abgeben")
    hand_over.add_argument("--project-id", required=True)
    hand_over.add_argument("--requester-id", default=os.environ.get("BUILD_REQUESTEDFORID", ""))
    hand_over.add_argument("--project-created", default=os.environ.get("SEED_PROJECT_CREATED", ""))
    hand_over.add_argument("--name", default="", help="mit --environments-json: Diese Environments und Service Connections müssen zu sehen sein")
    hand_over.add_argument("--environments-json", default="[]")
    hand_over.add_argument("--project-administrators-json", default="[]")

    result = sub.add_parser("result", help="scaffold-result.json schreiben, Werte aus der Umgebung")
    result.add_argument("--output", required=True)
    return parser.parse_args(argv)


def environments_from_json(text: str) -> list[str]:
    try:
        data = json.loads(text or "[]")
    except ValueError as error:
        fail(f"environments ist kein JSON: {error}")
    if not isinstance(data, list) or not all(isinstance(e, str) for e in data):
        fail("environments: erwartet eine Liste von Namen, z. B. [dev, prod].")
    return data


def string_list(text: str, what: str) -> list[str]:
    try:
        data = json.loads(text or "[]")
    except ValueError as error:
        fail(f"{what} ist kein JSON: {error}")
    if not isinstance(data, list) or not all(isinstance(e, str) for e in data):
        fail(f"{what}: erwartet eine Liste von Texten.")
    return data


def json_object(text: str, what: str) -> dict:
    """Ein JSON-Objekt aus einer Umgebungsvariablen; eine nicht gesetzte Pipeline-Variable bleibt
    als "$(name)" stehen und gilt als fehlend."""
    if not text or text.startswith("$("):
        return {}
    try:
        data = json.loads(text)
    except ValueError as error:
        fail(f"{what} ist kein JSON: {error}")
    if not isinstance(data, dict):
        fail(f"{what}: erwartet ein Objekt.")
    return data


def unset(text: str) -> str:
    """Eine nicht gesetzte Pipeline-Variable bleibt als "$(name)" stehen."""
    return "" if text.startswith("$(") else text


def targets_from_json(text: str) -> dict[str, str]:
    """environmentTargets ({dev: {subscriptionId: ...}}) als Umgebung -> Subscription-ID."""
    targets = {}
    for env, entry in json_object(text, "environmentTargets").items():
        if not isinstance(entry, dict) or not isinstance(entry.get("subscriptionId"), str):
            fail(f"environmentTargets.{clean(env)}: erwartet {{subscriptionId: <GUID>}}.")
        targets[str(env)] = entry["subscriptionId"].strip()
    return targets


def main(argv: list[str], ado_factory: Callable[[], AzureDevOps] = AzureDevOps.from_environment,
         runner: Runner = az_runner, git: GitRunner = git_runner) -> int:
    args = parse_args(argv)
    if args.command == "result":
        return run_result(args.output, os.environ)
    if args.command == "state":
        return run_state(Storage(runner, args.storage_account, args.container), args.name, args.ado_project, args.mode, args.requester_id)
    if args.command == "prepare":
        return run_prepare(ReserveOptions(
            args.name, "createProject", args.storage_account, args.container, unset(args.project_id), args.ado_project, "",
            environments_from_json(args.environments_json), args.requested_by, args.build_id, args.dry_run,
            targets_from_json(args.environment_targets_json), requester_id=args.requester_id), runner)
    if args.command == "release":
        return run_release(Storage(runner, args.storage_account, args.container), args.name, args.build_id, unset(args.token))
    if args.command == "mark":
        return run_mark(Storage(runner, args.storage_account, args.container), args.name, args.project_id, args.build_id)
    if args.command == "reserve":
        return run_reserve(ReserveOptions(
            args.name, args.mode, args.storage_account, args.container, args.project_id, args.project_name,
            args.repository, environments_from_json(args.environments_json), args.requested_by, args.build_id,
            args.dry_run, targets_from_json(args.environment_targets_json), args.project_created == "true",
            token=unset(args.token)), runner)
    if args.command == "identity":
        if args.action == "federate":
            return run_federate(FederateOptions(args.name, args.identity_resource_group,
                                                environments_from_json(args.environments_json),
                                                json_object(args.federation_json, "federation"), args.dry_run), runner)
        return run_identity(IdentityOptions(
            args.name, environments_from_json(args.environments_json), args.location, args.identity_resource_group,
            args.state_resource_group, args.storage_account, args.container, args.sso.lower() == "true",
            args.dry_run, args.owner, targets_from_json(args.environment_targets_json)), runner)
    check_auth(getattr(args, "auth", "jobToken"))
    if args.command == "fill":
        problems = template_url_problems(args.template_url)
        if problems:
            fail(*problems)
    ado = ado_factory()
    if args.command == "create-project":
        return run_create_project(ado, CreateProjectOptions(args.ado_project, args.name, args.requester_id, args.auth,
                                                            args.process, args.dry_run, token=unset(args.token)))
    if args.command == "fill":
        return run_fill(ado, FillOptions(args.project_id, args.repository, args.template_url, args.template_ref,
                                         create_repository=args.auth == "servicePrincipal", dry_run=args.dry_run), git)
    if args.command == "verify":
        return run_verify(ado, args.project_id, args.repository, args.commit)
    if args.command == "connection":
        branch = args.default_branch if args.default_branch.startswith("refs/") else f"refs/heads/{args.default_branch}"
        return run_connection(ado, ConnectionOptions(
            args.project_id, args.name, args.tenant_id, environments_from_json(args.environments_json),
            json_object(args.identities_json, "seedEnvironmentIdentities"), [branch, "refs/tags/v*"],
            args.pipelines_version, args.dry_run))
    if args.command == "run":
        environments = environments_from_json(args.environments_json)
        problems = (name_problems(args.name) + environment_problems(environments)) if environments else []
        if problems:
            fail(*problems)
        authorize = [environment_connection(args.name, env) for env in environments] + args.authorize
        return run_first_run(ado, args.project_id, args.pipeline_id, authorize, start=not args.no_start)
    central_id = os.environ.get("SYSTEM_TEAMPROJECTID", "")
    if not central_id:
        fail("SYSTEM_TEAMPROJECTID fehlt.")
    if args.command == "policy":
        return run_policy(ado, central_id, PolicyOptions(
            args.path, args.repository_id, args.ado_project, string_list(args.approvers_json, "approvers"),
            string_list(args.approver_groups_json, "approverGroups"), args.requester_can_approve == "true",
            args.min_reviewers, {"seed-pipelines": args.pipelines_version, "seed-template": args.template_version,
                                 "seed-terraform": args.terraform_version}))
    if args.command == "permit":
        return run_permit(ado, central_id, args.project_id, args.repository, args.pipeline_id)
    if args.command == "hand-over":
        environments = environments_from_json(args.environments_json)
        problems = (name_problems(args.name) + environment_problems(environments)) if environments else []
        if problems:
            fail(*problems)
        return run_hand_over(ado, central_id, args.project_id, args.requester_id, args.project_created == "true",
                             name=args.name, environments=environments,
                             project_administrators=string_list(args.project_administrators_json, "projectAdministrators"))
    if args.command == "check":
        return run_check(ado, CheckOptions(args.name, args.mode, args.ado_project, args.repository,
                                           args.allowed_projects, args.member_group, args.requester_id,
                                           args.connection, args.auth, environments_from_json(args.environments_json),
                                           targets_from_json(args.environment_targets_json),
                                           unset(args.handed_over), unset(args.creation_token)), central_id)
    return run_share(ado, central_id, args.project_id, args.connection)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except ScaffoldError as error:
        print(f"Fehler: {error}", file=sys.stderr)
        sys.exit(1)
