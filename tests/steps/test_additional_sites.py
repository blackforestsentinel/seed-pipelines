"""Weitere Webseiten (Parameter additionalSites in templates/web-app.yml) und das Verwerfen des
Deployment-Tokens. Führt das Python der drei Schritte aus, nur Standardbibliothek (PyYAML, wenn
vorhanden); der Smoke-Test läuft gegen einen lokalen Webserver.
"""

import contextlib
import email.message
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path

import embedded

WEB_APP = (embedded.ROOT / "templates/web-app.yml").read_text(encoding="utf-8")
form = embedded.load("templates/web-app.yml", "additional-sites")
artifact = embedded.load("templates/web-app.yml", "site-artifact")
smoke = embedded.load("templates/steps/smoke-test.yml", "additional-site-smoke")

CSP = "default-src 'none'; script-src 'self'"
HEADERS = {"Content-Security-Policy": CSP, "X-Frame-Options": "DENY"}


def position(text, start=0):
    index = WEB_APP.find(text, start)
    if index < 0:
        raise AssertionError(f"web-app.yml enthält {text!r} nicht")
    return index


class TempTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def write(self, name, text=""):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class FormTests(TempTest):
    def check(self, *sites, frontend=True):
        for name in ("admin-seite", "zwei/seite", "frontend"):
            self.write(f"{name}/package-lock.json", "{}")
        return form.check(list(sites), frontend, "frontend", str(self.root))

    def test_in_ordnung(self):
        self.assertEqual(self.check({"name": "admin", "path": "admin-seite"}, {"name": "b2", "path": "zwei/seite", "outputPath": "out/web"}), [])
        self.assertEqual(self.check(), [])

    def test_name(self):
        for name in ("", "Admin", "ad-min", "a" * 17, "2admin", "42", "default", "production", "a\nb", "a$(x)"):
            with self.subTest(name=name):
                errors = self.check({"name": name, "path": "admin-seite"})
                self.assertEqual(len(errors), 1)
                self.assertNotIn("\n", errors[0])

    def test_doppelt(self):
        self.assertIn("kommt doppelt vor", self.check({"name": "a", "path": "admin-seite"}, {"name": "a", "path": "zwei/seite"})[0])
        self.assertIn("schon das Frontend oder eine andere", self.check({"name": "a", "path": "admin-seite"}, {"name": "b", "path": "admin-seite"})[0])
        self.assertIn("schon das Frontend", self.check({"name": "a", "path": "frontend"})[0])

    def test_pfade(self):
        for path in ("", "../aussen", "/etc", "a/../b", "./admin-seite", "admin-seite/", "a b", "$(x)"):
            with self.subTest(path=path):
                self.assertIn("path ist", self.check({"name": "a", "path": path})[0])
            if path:
                with self.subTest(output=path):
                    self.assertIn("outputPath ist", self.check({"name": "a", "path": "admin-seite", "outputPath": path})[0])
        self.assertIn("package-lock.json fehlt", self.check({"name": "a", "path": "neu"})[0])

    def test_form(self):
        self.assertIn("Liste", form.check({"name": "a"}, True, "frontend")[0])
        self.assertIn("Eintrag 1", self.check("a")[0])
        self.assertIn("unbekannt script", self.check({"name": "a", "path": "admin-seite", "script": "x"})[0])
        self.assertIn("braucht ein Frontend", self.check({"name": "a", "path": "admin-seite"}, frontend=False)[0])

    def test_werte_nur_bereinigt_im_log(self):
        self.write("admin-seite/package-lock.json", "{}")
        env = {**os.environ, "SEED_ADDITIONAL_SITES": json.dumps([{"name": "x\n##vso[task.setvariable variable=a]b", "path": "admin-seite"}]),
               "SEED_FRONTEND": "true", "SEED_FRONTEND_PATH": "frontend"}
        result = subprocess.run([sys.executable, "-c", embedded.source("templates/web-app.yml", "additional-sites")], env=env, cwd=self.root,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("##vso[task.setvariable", result.stdout)


class ArtifactTests(TempTest):
    def site(self, config=None):
        self.write("dist/index.html", "<p>")
        self.write("dist/assets/app.js", "x")
        if config is not None:
            self.write("dist/staticwebapp.config.json", config if isinstance(config, str) else json.dumps(config))
        return artifact.problems(self.root / "dist")

    def test_packt_jede_datei_mit_pruefsumme(self):
        self.assertEqual(self.site({"globalHeaders": HEADERS}), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(artifact.pack(self.root / "dist", self.root / "web_admin"), 3)
        result = subprocess.run(["sha256sum", "--check", "--strict", "../sha256sums.txt"], cwd=self.root / "web_admin/site", capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(smoke.expected_files(self.root / "web_admin")), {"index.html", "assets/app.js", "staticwebapp.config.json"})

    def test_was_erst_nach_dem_deploy_auffiele(self):
        self.assertIn("index.html fehlt", artifact.problems(self.root / "dist")[0])
        self.assertIn("staticwebapp.config.json fehlt", self.site()[0])
        self.assertIn("kein gültiges JSON", self.site("{")[0])
        for config in ({}, [], {"globalHeaders": {"X-Frame-Options": "DENY"}}, {"globalHeaders": {"Content-Security-Policy": ""}}):
            with self.subTest(config=config):
                self.assertIn("Content-Security-Policy", self.site(config)[0])
        self.assertIn("__API_ORIGIN__", self.site({"globalHeaders": {"content-security-policy": "connect-src __API_ORIGIN__"}})[0])


class SmokeTests(TempTest):
    FILES = {"index.html": b"<p>", "assets/app 1.js": b"js", "staticwebapp.config.json": json.dumps({"globalHeaders": HEADERS}).encode()}

    def setUp(self):
        super().setUp()
        for name, body in self.FILES.items():
            self.write(f"dist/{name}", body.decode())
        artifact.pack(self.root / "dist", self.root / "web")
        self.live = {"": b"<p>", "index.html": b"<p>", "assets/app%201.js": b"js"}
        self.headers = dict(HEADERS)
        self.slept = 0

    def fetch(self, url):
        name = url.removeprefix("https://seite.example.org/")
        if name not in self.live:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        message = email.message.Message()
        for key, value in self.headers.items():
            message[key] = value
        return self.live[name], message

    def run_smoke(self, sleep=None, host="seite.example.org"):
        def count(seconds):
            self.slept += 1
            if sleep:
                sleep()
        with contextlib.redirect_stdout(io.StringIO()):
            return smoke.run(host, self.root / "web", self.fetch, count, attempts=3)

    def test_wie_im_build(self):
        self.assertEqual((self.run_smoke(), self.slept), ([], 0))

    def test_abweichungen(self):
        for change, expected in (
                (lambda: self.live.update({"assets/app%201.js": b"anders"}), "/assets/app 1.js: Inhalt weicht"),
                (lambda: self.live.pop("assets/app%201.js"), "404"),
                (lambda: self.live.update({"": b"alte Startseite"}), "/: Inhalt weicht"),
                (lambda: self.headers.update({"Content-Security-Policy": CSP + " 'unsafe-inline'"}), "Header Content-Security-Policy"),
                (lambda: self.headers.pop("X-Frame-Options"), "Header X-Frame-Options ist „“")):
            with self.subTest(expected=expected):
                live, headers = dict(self.live), dict(self.headers)
                change()
                self.assertIn(expected, " ".join(self.run_smoke()))
                self.live, self.headers = live, headers

    def test_wartet_auf_die_neue_fassung(self):
        self.live["index.html"] = b"alt"
        self.assertEqual(self.run_smoke(lambda: self.live.update({"index.html": b"<p>"})), [])
        self.assertEqual(self.slept, 1)

    def test_header_einer_route(self):
        config = {"globalHeaders": {**HEADERS, "Cache-Control": "no-store"}, "routes": [{"route": "/assets/*", "headers": {"cache-control": "max-age=9"}}]}
        self.write("web/site/staticwebapp.config.json", json.dumps(config))
        self.assertEqual(self.run_smoke(), [])

    def test_ohne_adresse(self):
        for host in ("", "$(site_host_admin)", "a/b"):
            with self.subTest(host=host):
                self.assertIn("Adresse der Webseite unbekannt", self.run_smoke(host=host)[0])

    def test_weiterleitung_nur_auf_denselben_host(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                target = {"/index.html": "/", "/fremd": "http://example.invalid/"}.get(self.path)
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                self.end_headers()
                self.wfile.write(b"" if target else b"start")

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        self.assertEqual(smoke.fetch(f"{base}/index.html")[0], b"start")
        with self.assertRaisesRegex(urllib.error.URLError, "Weiterleitung auf"):
            smoke.fetch(f"{base}/fremd")


class WiringTests(unittest.TestCase):
    def test_ohne_parameter_nichts(self):
        self.assertIn("- name: additionalSites\n    type: object\n    default: []\n", WEB_APP)
        for part in ("- job: site_${{ site.name }}", "displayName: Webseite ${{ site.name }} deployen", "artifact: web_${{ site.name }}\n                        - download"):
            with self.subTest(part=part):
                self.assertIn("${{ each site in parameters.additionalSites }}:", WEB_APP[position(part) - 160:position(part)])

    def test_eigener_job_nach_build_ohne_schritte_des_projekts(self):
        job = WEB_APP[position("- job: site_${{ site.name }}"):position("# PR-Läufe enden nach dem Build")]
        self.assertIn("dependsOn: build\n", job)
        self.assertIn("npm ci --ignore-scripts\n", job)
        for text in ("extraBuildSteps", "preBuildSteps", "frontendPath", "azureSubscription", "SEED_AZ"):
            self.assertNotIn(text, job)
        publish = job.index("- publish:")
        self.assertIn("${{ if not(or(eq(variables['Build.Reason'], 'PullRequest'), parameters.validationOnly)) }}:", job[publish - 130:publish])

    def test_token_nach_allen_deploys_verworfen(self):
        reset = position("displayName: Deployment-Token der Static Web App verwerfen")
        self.assertLess(position("displayName: Static Web App deployen"), position("displayName: Webseite ${{ site.name }} deployen"))
        self.assertLess(position("displayName: Webseite ${{ site.name }} deployen"), reset)
        # Kein Schritt nach dem Verwerfen benutzt ihn, und der neue wird nicht gelesen.
        self.assertEqual(WEB_APP.count("api_token: $(swa_token)"), 2)
        self.assertEqual(WEB_APP[reset:].count("api_token: $(swa_token)"), 0)
        step = WEB_APP[reset:position("# Kudu-Status je Deployment")]
        self.assertIn("condition: and(always(), eq(variables['swa_token_issued'], 'true'))", step)
        self.assertNotIn("secrets list", step)
        # Die Kennzeichnung steht vor dem Token, damit auch ein Fehler dazwischen ihn verwirft.
        self.assertLess(position("variable=swa_token_issued]true"), position("variable=swa_token;issecret=true"))

    def test_ohne_frontend_kein_schritt_der_static_web_app(self):
        # Alle Schritte stehen unter dem if des Frontends, vier Zeichen tiefer als der Rest des Jobs.
        start = WEB_APP.rindex("- ${{ if parameters.frontend }}:", 0, position("displayName: Static Web App deployen"))
        for line in WEB_APP[start:position("# Kudu-Status je Deployment")].splitlines()[1:]:
            self.assertTrue(not line.strip() or line.startswith(" " * 28), line)

    def test_niemand_aendert_die_seite(self):
        config = position("displayName: Outputs, config.json und CSP")
        self.assertEqual(WEB_APP.count("$(Pipeline.Workspace)/web_"), 1)
        self.assertGreater(position("$(Pipeline.Workspace)/web_${{ site.name }}/site"), config)


if __name__ == "__main__":
    unittest.main()
