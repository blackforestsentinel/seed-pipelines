"""vendor.py gegen echte Git-Repos in einem Temp-Ordner, ohne Netz."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("seed_vendor", Path(__file__).with_name("vendor.py"))
vendor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vendor)

IDENTITY = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.org", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class VendorTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        saved, cwd = dict(os.environ), os.getcwd()
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        self.addCleanup(os.chdir, cwd)
        os.environ.update(IDENTITY)
        self.seed, self.repo = Path(work.name, "seed-pipelines"), Path(work.name, "seed-scaffold")
        for path in (self.seed, self.repo):
            path.mkdir()
            self.git(path, "init", "-q", "-b", "main")
        self.release("v1.0.0", {"templates/scaffold.yml": "eins\n", "scripts/alt.py": "alt\n", ".gitattributes": "* text=auto eol=lf\n"})
        (self.repo / "scaffold-lauf.yml").write_text("extends:\n", encoding="utf-8")
        self.commit(self.repo)
        os.chdir(self.repo)

    def git(self, path, *args):
        return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, path):
        self.git(path, "add", "-A")
        self.git(path, "commit", "-q", "-m", "Stand")

    def release(self, tag, files, remove=(), force=False):
        for name in remove:
            (self.seed / name).unlink()
        for name, text in files.items():
            (self.seed / name).parent.mkdir(parents=True, exist_ok=True)
            (self.seed / name).write_text(text, encoding="utf-8", newline="\n")
        self.commit(self.seed)
        self.git(self.seed, "tag", "-a", "-m", tag, *(["-f"] if force else []), tag)

    def vendor(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as error:
            code = vendor.main(["--url", str(self.seed), *args])
        return code, out.getvalue() + error.getvalue()

    def updated(self, tag="v1.0.0"):
        code, out = self.vendor("update", "--ref", tag)
        self.assertEqual(code, 0, out)
        self.commit(self.repo)
        return out

    def test_uebernimmt_genau_den_inhalt_des_tags(self):
        self.updated()
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD:seed"), self.git(self.seed, "rev-parse", "v1.0.0^{tree}"))
        lock = json.loads((self.repo / "seed.lock.json").read_text(encoding="utf-8"))
        # Der Commit, nicht das Tag-Objekt.
        self.assertEqual((lock["tag"], lock["commit"]), ("v1.0.0", self.git(self.seed, "rev-parse", "v1.0.0^{commit}")))
        self.assertEqual((self.repo / "scaffold-lauf.yml").read_text(encoding="utf-8"), "extends:\n")
        self.assertEqual(self.vendor("verify", "--remote")[0], 0)

    def test_neues_release_entfernt_alte_dateien(self):
        self.updated()
        self.release("v1.1.0", {"templates/scaffold.yml": "zwei\n"}, remove=["scripts/alt.py"])
        self.assertIn("/compare/", self.updated("v1.1.0"))
        self.assertFalse((self.repo / "seed/scripts/alt.py").exists())
        self.assertEqual((self.repo / "seed/templates/scaffold.yml").read_text(encoding="utf-8"), "zwei\n")
        self.assertEqual(self.vendor("verify", "--remote")[0], 0)

    def test_aenderung_von_hand_faellt_auf(self):
        self.updated()
        (self.repo / "seed/templates/scaffold.yml").write_text("anders\n", encoding="utf-8")
        code, out = self.vendor("update", "--ref", "v1.0.0")
        self.assertEqual(code, 1)
        self.assertIn("nicht committet", out)
        self.commit(self.repo)
        code, out = self.vendor("verify")
        self.assertEqual(code, 1)
        self.assertIn("weicht von seed.lock.json ab", out)
        self.assertEqual(self.vendor("verify", "--at", "HEAD~1")[0], 0)

    def test_zusaetzliche_datei_faellt_auf(self):
        self.updated()
        (self.repo / "seed/neu.py").write_text("neu\n", encoding="utf-8")
        self.commit(self.repo)
        self.assertEqual(self.vendor("verify")[0], 1)

    def test_angepasste_lock_datei_faellt_nur_gegen_github_auf(self):
        self.updated()
        (self.repo / "seed/templates/scaffold.yml").write_text("anders\n", encoding="utf-8")
        self.commit(self.repo)
        path = self.repo / "seed.lock.json"
        lock = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**lock, "tree": self.git(self.repo, "rev-parse", "HEAD:seed")}), encoding="utf-8")
        self.commit(self.repo)
        self.assertEqual(self.vendor("verify")[0], 0)
        code, out = self.vendor("verify", "--remote")
        self.assertEqual(code, 1)
        self.assertIn("anderen Inhalt", out)
        path.write_text(json.dumps({**lock, "repository": "https://example.org/fremd.git"}), encoding="utf-8")
        self.commit(self.repo)
        self.assertIn("anderes Repo", self.vendor("verify")[1])

    def test_verschobener_tag(self):
        self.updated()
        self.release("v1.0.0", {"templates/scaffold.yml": "untergeschoben\n"}, force=True)
        for args in (("update", "--ref", "v1.0.0"), ("verify", "--remote")):
            with self.subTest(args=args):
                code, out = self.vendor(*args)
                self.assertEqual(code, 1)
                self.assertIn("nie verschoben", out)
        self.assertEqual((self.repo / "seed/templates/scaffold.yml").read_text(encoding="utf-8"), "eins\n")

    def test_nur_release_tags(self):
        for ref in ("main", "v1.0", "v1.0.0 --upload-pack=x", "--all"):
            with self.subTest(ref=ref):
                self.assertEqual(self.vendor("update", f"--ref={ref}")[0], 1)
        self.assertEqual(self.vendor("update", "--ref", "v9.9.9")[0], 1)
        self.assertFalse((self.repo / "seed").exists())

    def test_nicht_in_seed_pipelines_und_nur_im_wurzelordner(self):
        (self.repo / "unter").mkdir()
        os.chdir(self.repo / "unter")
        self.assertIn("Wurzelordner", self.vendor("update", "--ref", "v1.0.0")[1])
        os.chdir(self.seed)
        self.assertIn("seed-pipelines selbst", self.vendor("update", "--ref", "v1.0.0")[1])

    def test_ohne_lock(self):
        self.assertIn("fehlt", self.vendor("verify")[1])


if __name__ == "__main__":
    unittest.main()
