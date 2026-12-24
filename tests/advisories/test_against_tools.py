"""Vergleich mit den echten Werkzeugen: checks.py (dotnet list, npm audit) gegen den direkten Abgleich.

Braucht Netz, das .NET SDK 10 und npm; in der CI ein eigener Job. Das Testprojekt mit absichtlich alten
Paketen entsteht im Temp-Ordner: Lägen seine Lock-Dateien im Repo, meldete Dependabot sie als Lücken.

Vom Repo-Root: python3 -m unittest discover -s tests/advisories -p "test_*.py"
"""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import direct

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("seed_dotnet_checks", ROOT / "scripts/dotnet/checks.py")
checks = importlib.util.module_from_spec(_spec)
sys.modules["seed_dotnet_checks"] = checks
_spec.loader.exec_module(checks)

CSPROJ = """\
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Newtonsoft.Json" Version="12.0.1" />
    <PackageReference Include="Azure.Identity" Version="1.10.0" />
  </ItemGroup>
</Project>
"""
# Alias, optional samt eigenem Baum, zwei Versionen von minimist, ein Paket auch als devDependency-Baum
PACKAGE_JSON = {
    "name": "old", "version": "1.0.0", "private": True,
    "dependencies": {"lodash": "4.17.0", "old-axios": "npm:axios@0.21.1", "react-router": "7.5.0", "mkdirp": "0.5.1"},
    "optionalDependencies": {"fsevents": "1.2.4", "minimist": "1.2.0"},
    "devDependencies": {"ws": "7.4.0", "minimatch": "3.0.4", "chokidar": "2.1.8"},
}


class RangeTests(unittest.TestCase):
    """Die gemeinsamen Testfälle nennen Bereich und betroffene Versionen; beides muss zusammenpassen."""

    def test_fixtures(self):
        seen = 0
        for path in sorted((ROOT / "scripts/dotnet/fixtures/verdict").glob("*.json")):
            case = json.loads(path.read_text(encoding="utf-8"))
            for advisory in case["advisories"]:
                in_range = direct.nuget_in_range if advisory["ecosystem"] == "nuget" else checks.npm_in_range
                versions = {version for name, version, *_ in case["packages"][advisory["ecosystem"]]
                            if name.lower() == advisory["package"].lower()}
                with self.subTest(case=path.stem, advisory=advisory["advisory"]):
                    self.assertEqual({v for v in versions if in_range(v, advisory["range"])}, set(advisory["affects"]))
                    seen += 1
        self.assertGreater(seen, 20)


class ToolTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory(prefix="seed-advisories-")
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        (cls.root / "api").mkdir()
        (cls.root / "web").mkdir()
        (cls.root / "project.yaml").write_text("project: old\n", encoding="utf-8")
        (cls.root / "api/Old.csproj").write_text(CSPROJ, encoding="utf-8")
        (cls.root / "Old.slnx").write_text('<Solution><Project Path="api/Old.csproj" /></Solution>\n', encoding="utf-8")
        (cls.root / "web/package.json").write_text(json.dumps(PACKAGE_JSON), encoding="utf-8")
        subprocess.run(["dotnet", "restore", "Old.slnx", "-p:NuGetAudit=false"], cwd=cls.root, check=True,
                       capture_output=True, timeout=300)
        subprocess.run(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit"], cwd=cls.root / "web",
                       check=True, capture_output=True, timeout=300)
        yaml = ["--project-yaml", str(cls.root / "project.yaml")]
        parts = [str(cls.root / "nuget.json"), str(cls.root / "npm.json")]
        cls.out = io.StringIO()
        with contextlib.redirect_stdout(cls.out):
            cls.codes = [
                checks.main(["packages", "--solution", str(cls.root / "Old.slnx"), *yaml, "--report-file", parts[0]]),
                checks.main(["npm", "--root", str(cls.root), *yaml, "--report-file", parts[1]]),
                checks.main(["report", "--root", str(cls.root), *yaml, "--nuget-part", parts[0], "--npm-part", parts[1],
                             "--output", str(cls.root / "seed-report.json")]),
            ]
        cls.report = json.loads((cls.root / "seed-report.json").read_text(encoding="utf-8"))

    def findings(self, ecosystem):
        return {(f["package"].lower(), f["version"], f["advisory"], f["severity"])
                for f in self.report["build"]["findings"] if f["ecosystem"] == ecosystem}

    def test_checks_stop_the_build(self):
        self.assertEqual(self.codes, [1, 1, 0], self.out.getvalue())
        self.assertEqual((self.report["build"]["nuget"], self.report["build"]["npm"]), ("findings", "findings"))

    def test_nuget(self):
        found = self.findings("nuget")
        self.assertEqual(found, direct.nuget_findings(self.report["packages"]["nuget"]))
        # Direkt und transitiv; sonst verglichen womöglich zwei leere Mengen.
        self.assertLessEqual({"newtonsoft.json", "microsoft.identity.client"}, {name for name, *_ in found})

    def test_npm(self):
        found = self.findings("npm")
        self.assertEqual(found, direct.npm_findings(self.report["packages"]["npm"]))
        self.assertLessEqual({"lodash", "axios", "turbo-stream", "tar"}, {name for name, *_ in found})
        self.assertNotIn("ws", {name for name, *_ in found})

    def test_npm_selection_equals_omit_dev(self):
        """Die Paketliste gegen npm selbst, nicht nur die Pakete mit Lücken."""
        result = subprocess.run(["npm", "ls", "--all", "--json", "--omit=dev", "--package-lock-only"], cwd=self.root / "web",
                                capture_output=True, text=True, timeout=120)
        expected = set()
        stack = [json.loads(result.stdout)]
        while stack:
            for name, item in (stack.pop().get("dependencies") or {}).items():
                if item.get("version"):
                    expected.add((PACKAGE_ALIASES.get(name, name), item["version"]))
                stack.append(item)
        self.assertEqual({(name, version) for name, version, *_ in self.report["packages"]["npm"]}, expected)


PACKAGE_ALIASES = {"old-axios": "axios"}


if __name__ == "__main__":
    unittest.main()
