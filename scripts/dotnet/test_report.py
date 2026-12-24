"""Tests für den Seed-Bericht und das Ablaufdatum von Ausnahmen (checks.py report, --report-file, expires).

Die Fälle unter fixtures/verdict sind auch für andere Programme gedacht, die den Bericht auswerten: Pakete,
Advisories, Ausnahmen und Stichtag, dazu das erwartete Urteil. fixtures/seed-report.json ist ein
vollständiger Musterbericht.

Vom Repo-Root: python3 -m unittest discover -s scripts -p "test_*.py"
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

# Laden über den Pfad wie in test_checks.py; die Testdateien teilen sich das Modul.
checks = sys.modules.get("seed_dotnet_checks")
if checks is None:
    _spec = importlib.util.spec_from_file_location("seed_dotnet_checks", Path(__file__).with_name("checks.py"))
    checks = importlib.util.module_from_spec(_spec)
    sys.modules["seed_dotnet_checks"] = checks
    _spec.loader.exec_module(checks)

os.environ.pop("TF_BUILD", None)

FIXTURES = Path(__file__).with_name("fixtures")
TODAY = date(2027, 3, 15)
SEED = "https://registry.npmjs.org/"


def nuget_listing(rows, advisories=()):
    """JSON wie dotnet list package --include-transitive aus Zeilen [Name, Version, Art, Projekte]."""
    projects = {}
    for name, version, kind, used in rows:
        item = {"id": name, "resolvedVersion": version}
        gaps = [{"severity": a["severity"].capitalize(), "advisoryurl": a["url"]} for a in advisories
                if a["ecosystem"] == "nuget" and a["package"].lower() == name.lower() and version in a["affects"]]
        if gaps:
            item["vulnerabilities"] = gaps
        for project in used:
            lists = projects.setdefault(project, {"topLevelPackages": [], "transitivePackages": []})
            lists["topLevelPackages" if kind == "direct" else "transitivePackages"].append(item)
    return json.dumps({"version": 1, "projects": [
        {"path": f"/agent/api/{name}/{name}.csproj", "frameworks": [{"framework": "net10.0", **lists}]}
        for name, lists in projects.items()]})


def npm_project(rows, folder, advisories=()):
    """(Lock-Datei, Bericht von npm audit) für die Zeilen eines Ordners; jede Version an einem eigenen Ort."""
    packages = {"": {"dependencies": {name: version for name, version, kind, _ in rows if kind == "direct"}}}
    nodes = {}
    for index, (name, version, kind, used) in enumerate(rows):
        if folder not in used:
            continue
        key = f"node_modules/{name}" if kind == "direct" else f"node_modules/parent-{index}/node_modules/{name}"
        packages[key] = {"version": version, "resolved": f"{SEED}{name}/-/x.tgz"}
        nodes.setdefault(name, []).append((key, version))
    vulnerabilities = {}
    for name, places in nodes.items():
        gaps = [a for a in advisories if a["ecosystem"] == "npm" and a["package"] == name
                and any(version in a["affects"] for _, version in places)]
        if gaps:
            vulnerabilities[name] = {
                "name": name, "isDirect": True,
                "nodes": [key for key, version in places if any(version in a["affects"] for a in gaps)],
                "via": [{"source": 1, "url": a["url"], "severity": a["severity"], "title": "Titel", "range": a["range"]}
                        for a in gaps]}
    return {"lockfileVersion": 3, "packages": packages}, json.dumps({"auditReportVersion": 2,
                                                                     "vulnerabilities": vulnerabilities})


class Work(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.project_yaml = self.root / "project.yaml"
        self.project_yaml.write_text("project: my-app\n", encoding="utf-8")

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def nuget(self, plain, vulnerable, today=TODAY, state=None):
        def runner(args, timeout):
            output = vulnerable if "--vulnerable" in args else nuget_listing([]) if "--outdated" in args else plain
            return output if isinstance(output, checks.Result) else checks.Result(0, output, "")

        log, part = checks.Log(), checks.Part()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            checks.check_packages("dotnet", "a.slnx", str(self.project_yaml), runner, log, state, part, today)
        return log, out.getvalue(), part

    def npm(self, audits=None, today=TODAY, npm="npm", state=None):
        def runner(args, timeout, cwd=None):
            if "audit" not in args:
                return checks.Result(0, SEED, "")
            output = (audits or {}).get(Path(cwd).relative_to(self.root).as_posix(),
                                        '{"auditReportVersion": 2, "vulnerabilities": {}}')
            return output if isinstance(output, checks.Result) else checks.Result(1, output, "")

        log, part = checks.Log(), checks.Part()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            checks.check_npm(self.root, str(self.project_yaml), npm, runner, log, state, part, today)
        return log, out.getvalue(), part


class VerdictTests(Work):
    """Gemeinsame Testfälle: Urteil der Prüfungen, im Bericht wie im Log."""

    def test_fixtures(self):
        cases = sorted((FIXTURES / "verdict").glob("*.json"))
        self.assertGreaterEqual(len(cases), 6)
        for path in cases:
            with self.subTest(case=path.stem):
                self.check_case(json.loads(path.read_text(encoding="utf-8")))

    def check_case(self, case):
        lists = {"advisory": ("ignoreAdvisories", "id"), "prerelease": ("prereleasePackages", "name")}
        build = {}
        for entry in case["exceptions"]:
            key, name = lists[entry["kind"]]
            build.setdefault(key, []).append({name: entry["id"], "reason": entry["reason"], "expires": entry["expires"]})
        # JSON ist gültiges YAML; das Datum kommt damit als Text an.
        self.project_yaml.write_text(json.dumps({"project": "my-app", "build": build}), encoding="utf-8")
        rows, advisories = case["packages"], case["advisories"]
        audits = {}
        for lock in self.root.glob("*/package-lock.json"):   # vom vorigen Fall
            lock.unlink()
        for folder in {name for row in rows["npm"] for name in row[3]}:
            lock, audits[folder] = npm_project(rows["npm"], folder, advisories)
            self.write(f"{folder}/package-lock.json", lock)
        today, expected = date.fromisoformat(case["today"]), case["expected"]

        with mock.patch.dict(checks.RULES, case["rules"]):
            nuget_log, nuget_out, nuget = self.nuget(nuget_listing(rows["nuget"]),
                                                     nuget_listing(rows["nuget"], advisories), today)
            npm_log, npm_out, npm = self.npm(audits, today)

        self.assertEqual((nuget.result, npm.result), (expected["nuget"], expected["npm"]))
        order = lambda item: json.dumps(item, sort_keys=True)
        self.assertEqual(sorted(nuget.findings + npm.findings, key=order), sorted(expected["findings"], key=order))
        self.assertEqual(sorted(nuget.packages), sorted(rows["nuget"]))
        self.assertEqual(sorted(npm.packages), sorted(rows["npm"]))
        # Der Bericht sagt dasselbe wie die Fehler im Log. Vorabversionen sind ein eigener Fehler.
        for part, out in ((nuget, nuget_out), (npm, npm_out)):
            errors = [line for line in out.splitlines() if line.startswith("Fehler") and "Vorabversion" not in line]
            for item in part.findings:
                named = any(item["advisory"] in line and f"{item['package']} " in line for line in errors)
                self.assertEqual(named, item["blocks"], (item, out))
            self.assertEqual(bool(errors), any(item["blocks"] for item in part.findings), out)


class ExpiresTests(Work):
    def config(self, expires):
        line = "" if expires is None else f"      expires: {expires}\n"
        self.project_yaml.write_text("project: x\nbuild:\n  ignoreAdvisories:\n    - id: GHSA-aaaa-aaaa-aaaa\n"
                                     "      reason: Betrifft uns hier nicht.\n" + line, encoding="utf-8")
        config = checks.load_build_config(str(self.project_yaml), TODAY)
        log = checks.Log()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            checks.warn_expiry(config, log)
        return config, log, out.getvalue()

    def test_warnings_around_the_date(self):
        for expires, accepted, text in (
            ("2027-03-14", False, "ist am 2027-03-14 abgelaufen. Sie gilt nicht mehr"),
            ("2027-03-15", True, "gilt nur noch bis 2027-03-15 (heute)"),
            ("2027-03-16", True, "(morgen)"),
            ("2027-03-29", True, "(in 14 Tagen)"),
            ("2027-03-30", True, None),
            ('"2027-03-14"', False, "abgelaufen"),
            ('"2027-03-30"', True, None),
            (None, True, "hat kein Ablaufdatum"),
            ("", True, "hat kein Ablaufdatum"),
        ):
            with self.subTest(expires=expires):
                config, log, out = self.config(expires)
                self.assertEqual(config.problems, [])
                self.assertEqual(config.accepts(config.advisories["ghsa-aaaa-aaaa-aaaa"]), accepted)
                self.assertEqual((log.errors, log.warnings), (0, 0 if text is None else 1), out)
                self.assertIn(text or "", out)
                if text:
                    self.assertIn(":4: ", out)

    def test_unreadable_date_is_an_error_and_no_exception(self):
        # 2027-02-30 hält YAML für ein Datum und scheitert daran; die Meldung nennt trotzdem den Eintrag.
        for expires in ("2027-02-30", "31.12.2027", "bald", "20270315", "2027-3-5", "2027-03-15T10:00:00Z", "true", "[1]"):
            with self.subTest(expires=expires):
                config, _, _ = self.config(expires)
                self.assertEqual(config.advisories, {})
                self.assertEqual([line for _, line in config.problems], [4])
                self.assertIn("expires von GHSA-aaaa-aaaa-aaaa ist kein Datum", config.problems[0][0])

    def test_expired_prerelease_is_an_error_again(self):
        text = ("project: x\nbuild:\n  prereleasePackages:\n    - name: {}\n      reason: Nur die Vorabversion kann X.\n"
                "      expires: {}\n")
        rows = [["Example.Preview", "1.0.0-rc.1", "direct", ["Api"]]]
        self.write("frontend/package-lock.json", npm_project([["beta", "2.0.0-beta.1", "direct", ["frontend"]]], "frontend")[0])
        for expires, errors in (("2027-03-15", 0), ("2027-03-14", 1)):
            with self.subTest(expires=expires):
                self.project_yaml.write_text(text.format("Example.Preview", expires), encoding="utf-8")
                log, out, _ = self.nuget(nuget_listing(rows), nuget_listing([]))
                self.assertEqual(log.errors, errors, out)
                self.assertEqual("Die Ausnahme in" in out and "ist am 2027-03-14 abgelaufen" in out, bool(errors))
                self.project_yaml.write_text(text.format("beta", expires), encoding="utf-8")
                log, out, _ = self.npm()
                self.assertEqual(log.errors, errors, out)
                self.assertNotIn("nennt beta", out)

    def test_expired_exception_without_finding_only_warns(self):
        self.config("2027-03-14")
        log, out, part = self.nuget(nuget_listing([]), nuget_listing([]))
        self.assertEqual((log.errors, part.result), (0, "ok"), out)

    def test_npm_step_does_not_repeat_the_warning(self):
        self.config(None)
        state = str(self.root / "state.json")
        log, out, _ = self.nuget(nuget_listing([]), nuget_listing([]), state=state)
        self.assertEqual(out.count("hat kein Ablaufdatum"), 1)
        _, out, _ = self.npm(state=state)
        self.assertNotIn("hat kein Ablaufdatum", out)


class NugetPartTests(Work):
    ROWS = [["Example.Json", "1.0.0", "direct", ["Api"]]]

    def test_unreachable_source_is_failed(self):
        error = checks.Result(1, "error: Unable to load the service index", "")
        log, _, part = self.nuget(nuget_listing(self.ROWS), error)
        self.assertEqual((log.errors, part.result, part.packages, part.findings), (0, "failed", self.ROWS, []))
        # Ohne Paketliste null statt leer: leer hieße „keine Pakete“.
        _, _, part = self.nuget(error, nuget_listing([]))
        self.assertIsNone(part.packages)

    def test_problem_in_answer_is_failed(self):
        for level, result in (("error", "failed"), ("warning", "ok")):
            answer = json.loads(nuget_listing([]))
            answer["problems"] = [{"level": level, "text": "Quelle nicht erreichbar"}]
            _, _, part = self.nuget(nuget_listing([]), json.dumps(answer))
            self.assertEqual(part.result, result)

    def test_broken_project_yaml_is_failed(self):
        self.project_yaml.write_text("a: [", encoding="utf-8")
        log, _, part = self.nuget(nuget_listing(self.ROWS), nuget_listing([]))
        self.assertEqual((log.errors, part.result, part.packages), (1, "failed", None))

    def test_error_in_package_list_does_not_change_the_verdict(self):
        with mock.patch.object(checks, "package_rows", side_effect=RuntimeError("kaputt")):
            log, out, part = self.nuget(nuget_listing(self.ROWS), nuget_listing([]))
        self.assertEqual((log.errors, log.warnings, part.result, part.packages), (0, 0, "ok", None), out)


class NpmPackageTests(Work):
    def packages(self, lock, folder="frontend"):
        self.write(f"{folder}/package-lock.json", lock)
        return self.npm()[2].packages

    def test_same_selection_as_omit_dev(self):
        found = self.packages({"lockfileVersion": 3, "packages": {
            "": {"dependencies": {"a": "1", "alias": "npm:real@1", "ws": "*"}, "optionalDependencies": {"opt": "1"},
                 "devDependencies": {"tool": "1"}},
            "node_modules/a": {"version": "1.0.0"},
            "node_modules/a/node_modules/b": {"version": "1.0.0"},
            "node_modules/b": {"version": "2.0.0", "peer": True},
            "node_modules/alias": {"name": "real", "version": "3.0.0"},
            "node_modules/opt": {"version": "4.0.0", "optional": True},
            "node_modules/both": {"version": "5.0.0", "devOptional": True},
            "node_modules/tool": {"version": "6.0.0", "dev": True},
            "node_modules/tool-opt": {"version": "6.0.0", "dev": True, "optional": True},
            "node_modules/ws": {"resolved": "packages/ws", "link": True},
            "packages/ws": {"version": "7.0.0", "dependencies": {"@scope/deep": "1"}},
            "packages/ws/node_modules/@scope/deep": {"version": "8.0.0"},
        }})
        at = ["frontend"]
        self.assertEqual(found, [["@scope/deep", "8.0.0", "direct", at], ["a", "1.0.0", "direct", at],
                                 ["b", "1.0.0", "transitive", at], ["b", "2.0.0", "transitive", at],
                                 ["both", "5.0.0", "transitive", at], ["opt", "4.0.0", "direct", at],
                                 ["real", "3.0.0", "direct", at]])

    def test_lockfile_version_1(self):
        self.write("legacy/package.json", {"dependencies": {"a": "1", "alias": "npm:@scope/real@2"}})
        found = self.packages({"lockfileVersion": 1, "dependencies": {
            "a": {"version": "1.0.0", "dependencies": {"b": {"version": "1.5.0"}}},
            "alias": {"version": "npm:@scope/real@2.0.0"},
            "tool": {"version": "3.0.0", "dev": True},
        }}, "legacy")
        self.assertEqual(found, [["@scope/real", "2.0.0", "direct", ["legacy"]], ["a", "1.0.0", "direct", ["legacy"]],
                                 ["b", "1.5.0", "transitive", ["legacy"]]])

    def test_without_npm_projects(self):
        _, _, part = self.npm()
        self.assertEqual((part.result, part.packages), ("none", []))

    def test_unreadable_lock_makes_the_list_unknown(self):
        self.write("frontend/package-lock.json", {"packages": {"node_modules/a": {"version": "1.0.0"}}})
        self.write("extension/package-lock.json", "{ kaputt")
        _, _, part = self.npm()
        self.assertEqual((part.result, part.packages), ("failed", None))

    def test_failed_audit_keeps_the_list(self):
        self.write("frontend/package-lock.json", {"packages": {"node_modules/a": {"version": "1.0.0"}}})
        for kwargs in ({"audits": {"frontend": checks.Result(1, "", "ECONNREFUSED")}}, {"npm": None}):
            _, _, part = self.npm(**kwargs)
            self.assertEqual((part.result, part.packages), ("failed", [["a", "1.0.0", "transitive", ["frontend"]]]))

    def test_unreadable_range_counts_every_version(self):
        rows = [["a", "1.0.0", "direct", ["frontend"]], ["a", "2.0.0", "transitive", ["frontend"]]]
        advisory = {"ecosystem": "npm", "package": "a", "url": "https://github.com/advisories/GHSA-aaaa-aaaa-aaaa",
                    "severity": "high", "range": "latest", "affects": ["1.0.0", "2.0.0"]}
        lock, audit = npm_project(rows, "frontend", [advisory])
        self.write("frontend/package-lock.json", lock)
        _, _, part = self.npm({"frontend": audit})
        self.assertEqual([item["version"] for item in part.findings], ["1.0.0", "2.0.0"])


class ReportTests(Work):
    ENV = {"SEED_PIPELINES_REF": "refs/tags/v1.2.3", "BUILD_SOURCEVERSION": "0123456789abcdef0123456789abcdef01234567",
           "BUILD_BUILDID": "4711"}

    def report(self, *extra, env=None):
        output = self.root / "out.json"
        output.unlink(missing_ok=True)
        with mock.patch.dict(os.environ, self.ENV if env is None else env), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = checks.main(["report", "--root", str(self.root), "--project-yaml", str(self.project_yaml),
                                "--output", str(output), *extra])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(output.read_text(encoding="utf-8")) if output.exists() else None, out.getvalue()

    def test_sample_report(self):
        """Der Musterbericht entsteht aus diesen Eingaben; er ist der Vertrag mit Programmen, die ihn lesen."""
        self.project_yaml.write_text("""\
project: my-app
owner: team@example.org
build:
  prereleasePackages:
    - name: Example.Preview
      reason: Nur die Vorabversion kann X.
  ignoreAdvisories:
    - id: GHSA-aaaa-aaaa-aaaa
      reason: Betrifft nur Eingaben, die die API nicht annimmt.
      expires: 2027-06-01
""", encoding="utf-8")
        advisories = [
            {"ecosystem": "nuget", "package": "Example.Json", "url": "https://github.com/advisories/GHSA-aaaa-aaaa-aaaa",
             "severity": "high", "affects": ["12.0.1"]},
            {"ecosystem": "npm", "package": "example-lib", "url": "https://github.com/advisories/GHSA-bbbb-bbbb-bbbb",
             "severity": "critical", "range": "<2.0.0", "affects": ["1.0.0"]}]
        nuget = [["Bfs.Seed.Auth", "0.14.0", "direct", ["Api"]], ["Example.Json", "12.0.1", "direct", ["Api"]],
                 ["Example.Json", "12.0.1", "transitive", ["Api.Tests"]],
                 ["Example.Preview", "1.0.0-rc.1", "direct", ["Api"]]]
        npm = [["@blackforestsentinel/seed-web-core", "0.14.0", "direct", ["frontend"]],
               ["example-lib", "1.0.0", "transitive", ["frontend"]]]
        lock, audit = npm_project(npm, "frontend", advisories)
        self.write("frontend/package-lock.json", lock)
        self.write("infra/main.tf", 'source = "git::https://github.com/example/seed-terraform.git//core?ref=v0.22.0"\n')
        self.write("infra/.terraform/modules/x/main.tf",
                   'source = "git::https://github.com/example/seed-terraform.git//core?ref=v0.1.0"\n')
        _, _, nuget_part = self.nuget(nuget_listing(nuget), nuget_listing(nuget, advisories))
        _, _, npm_part = self.npm({"frontend": audit})
        now = datetime(2027, 3, 15, 8, 30, tzinfo=timezone.utc)
        with contextlib.redirect_stdout(io.StringIO()):
            report = checks.build_report(self.root, str(self.project_yaml), nuget_part, npm_part, self.ENV, now, checks.Log())
        self.assertEqual(report, json.loads((FIXTURES / "seed-report.json").read_text(encoding="utf-8")))

    def test_missing_parts_are_failed_not_empty(self):
        # Scheitert „NuGet-Pakete prüfen“, läuft der npm-Schritt nicht mehr; seine Pakete stehen in der Lock-Datei.
        self.write("frontend/package-lock.json", {"packages": {"node_modules/a": {"version": "1.0.0"}}})
        self.write("kaputt.json", "{")
        report, _ = self.report("--nuget-part", str(self.root / "kaputt.json"), "--npm-part", str(self.root / "fehlt.json"))
        self.assertEqual(report["build"], {"nuget": "failed", "npm": "failed", "findings": []})
        self.assertEqual(report["packages"], {"nuget": None, "npm": [["a", "1.0.0", "transitive", ["frontend"]]]})
        self.assertIsNone(report["versions"]["nuget"])

    def test_without_npm_project(self):
        report, _ = self.report()
        self.assertEqual((report["build"]["npm"], report["packages"]["npm"]), ("none", []))

    def test_broken_project_yaml(self):
        for text in ("a: [", "- liste\n", ""):
            self.project_yaml.write_text(text, encoding="utf-8")
            report, _ = self.report()
            self.assertEqual((report["project"], report["exceptions"]), ("", []))

    def test_without_pipeline_variables(self):
        report, _ = self.report(env={"SEED_PIPELINES_REF": "$(seedPipelinesRef)", "BUILD_BUILDID": "$(x)"})
        self.assertEqual((report["versions"]["pipelines"], report["runId"]), (None, None))

    def test_errors_never_fail_the_build(self):
        with mock.patch.object(checks, "build_report", side_effect=RuntimeError("##vso[task.complete result=Failed]")):
            report, out = self.report()
        self.assertIsNone(report)
        self.assertIn("Kein Seed-Bericht geschrieben", out)
        self.assertNotIn("##vso[", out)
        log = checks.Log()
        with contextlib.redirect_stdout(io.StringIO()):
            checks.save_part(str(self.root / "gibt/es/nicht.json"), checks.Part(), log)
        self.assertEqual((log.errors, log.warnings), (0, 0))

    def test_logging_commands_in_values(self):
        evil = "##vso[task.setvariable variable=x]1"
        self.project_yaml.write_text(json.dumps({"project": evil, "owner": evil, "build": {"ignoreAdvisories": [
            {"id": evil, "reason": evil + "\n" + evil}]}}), encoding="utf-8")
        self.write("frontend/package-lock.json", {"packages": {f"node_modules/{evil}": {"version": "1.0.0" + evil}}})
        report, out = self.report()
        self.assertNotIn("##vso[", out)
        self.assertNotIn("##vso[", json.dumps(report))

    def test_lowest_seed_version_wins(self):
        self.assertEqual(checks.lowest_versions([("b", "0.10.0"), ("a", "1.0.0"), ("b", "0.9.0"), ("b", "0.11.0")]),
                         {"a": "1.0.0", "b": "0.9.0"})

    def test_part_is_written_when_the_check_fails(self):
        def runner(args, timeout):
            return checks.Result(0, nuget_listing([["A", "1.0.0-rc.1", "direct", ["Api"]]]), "")

        part = self.root / "part.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = checks.main(["packages", "--solution", "a.slnx", "--project-yaml", str(self.project_yaml),
                                "--report-file", str(part)], runner=runner)
        self.assertEqual(code, 1)
        self.assertEqual(checks.load_part(str(part)).packages, [["A", "1.0.0-rc.1", "direct", ["Api"]]])


if __name__ == "__main__":
    unittest.main()
