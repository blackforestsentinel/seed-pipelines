#!/usr/bin/env python3
"""Übernimmt ein Release von seed-pipelines als Kopie in das Repo des zentralen Scaffolds.

Mit scriptSource: self (templates/scaffold.yml) liegen Template und Skripte im Scaffold-Repo selbst,
im Ordner seed/. Geändert werden sie dort nie von Hand, sondern nur hiermit:

  python3 seed/scripts/scaffold/vendor.py update --ref v0.26.0
  python3 seed/scripts/scaffold/vendor.py verify --remote [--at origin/<branch>]

update holt den Tag, ersetzt seed/ durch genau den Inhalt seines Commits, schreibt seed.lock.json
(Repo, Tag, Commit, Tree) und stellt beides für den Commit bereit; es committet nicht. verify
vergleicht den Git-Tree von seed/ mit seed.lock.json und mit --remote auch mit dem Tag auf GitHub.
Der Tree ist ein Hash über Namen, Rechte und Inhalt aller Dateien: Stimmt er, ist die Kopie
vollständig und unverändert, ohne dass jemand den Diff von Hand lesen muss.

Beim ersten Mal gibt es seed/ noch nicht; dann das Skript aus einem Checkout von seed-pipelines
aufrufen, im Scaffold-Repo. Nur Standardbibliothek und git.
"""

import argparse
import json
import re
import subprocess
import sys

URL = "https://github.com/blackforestsentinel/seed-pipelines.git"
FOLDER = "seed"
LOCK = "seed.lock.json"
TAG_PATTERN = re.compile(r"v\d+\.\d+\.\d+")
HASH_PATTERN = re.compile(r"[0-9a-f]{40}")


class VendorError(Exception):
    pass


def git(*args: str, check: bool = True) -> str | None:
    result = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        if check:
            raise VendorError(f"git {args[0]}: {result.stderr.strip()}")
        return None
    return result.stdout.strip()


def fetch(url: str, tag: str) -> tuple[str, str]:
    """Commit und Tree des Tags, frisch vom Repo geholt (ein lokaler Tag zählt nicht)."""
    if not TAG_PATTERN.fullmatch(tag):
        raise VendorError(f"{tag}: ein Release-Tag erwartet, etwa v0.26.0.")
    git("fetch", "--quiet", "--no-tags", "--depth", "1", url, f"refs/tags/{tag}")
    commit = git("rev-parse", "FETCH_HEAD^{commit}")
    return commit, git("rev-parse", f"{commit}^{{tree}}")


def read_lock(revision: str) -> dict | None:
    text = git("show", f"{revision}:{LOCK}", check=False)
    if text is None:
        return None
    try:
        lock = json.loads(text)
    except ValueError as error:
        raise VendorError(f"{LOCK}: kein gültiges JSON ({error}).") from None
    if not isinstance(lock, dict) or not TAG_PATTERN.fullmatch(str(lock.get("tag"))) or not all(
            HASH_PATTERN.fullmatch(str(lock.get(key))) for key in ("commit", "tree")):
        raise VendorError(f"{LOCK}: tag, commit und tree erwartet.")
    return lock


def same_commit(lock: dict, tag: str, commit: str) -> None:
    if lock["tag"] == tag and lock["commit"] != commit:
        raise VendorError(f"Der Tag {tag} zeigt nicht mehr auf {lock['commit']}, sondern auf {commit}. Release-Tags werden nie "
                          "verschoben: erst klären, dann übernehmen.")


def update(url: str, tag: str) -> None:
    root = git("rev-parse", "--show-toplevel")
    if git("rev-parse", "--show-prefix"):
        raise VendorError(f"Im Wurzelordner des Repos aufrufen: {root}")
    if git("ls-files", "templates/scaffold.yml", "scripts/scaffold/vendor.py"):
        raise VendorError("Das ist seed-pipelines selbst. Im Repo des Scaffolds aufrufen.")
    if git("status", "--porcelain", "--", FOLDER, LOCK):
        raise VendorError(f"{FOLDER}/ oder {LOCK} hat Änderungen, die nicht committet sind.")
    commit, tree = fetch(url, tag)
    lock = read_lock("HEAD")
    if lock:
        same_commit(lock, tag, commit)
    if git("ls-files", FOLDER):
        git("rm", "-r", "-q", "--", FOLDER)
    git("read-tree", f"--prefix={FOLDER}/", "-u", commit)
    with open(LOCK, "w", encoding="utf-8", newline="\n") as handle:
        json.dump({"repository": url, "tag": tag, "commit": commit, "tree": tree}, handle, indent=2)
        handle.write("\n")
    git("add", "--", LOCK)
    if git("write-tree", f"--prefix={FOLDER}/") != tree:
        raise VendorError(f"{FOLDER}/ stimmt nach dem Übernehmen nicht mit {tag} überein.")
    print(f"{FOLDER}/ enthält jetzt {tag} ({commit}).")
    print(f"Prüfen mit git diff --cached --stat, dann committen: seed-pipelines {tag} übernehmen")
    if lock and lock["tag"] != tag:
        print(f"Änderungen im Release: {url.removesuffix('.git')}/compare/{lock['commit']}...{commit}")


def verify(url: str, revision: str, remote: bool) -> None:
    lock = read_lock(revision)
    if lock is None:
        raise VendorError(f"{LOCK} fehlt in {revision}.")
    if lock.get("repository") != url:
        raise VendorError(f"{LOCK} nennt ein anderes Repo: {lock.get('repository')}")
    tree = git("rev-parse", "--verify", "--quiet", f"{revision}:{FOLDER}", check=False)
    if tree != lock["tree"]:
        raise VendorError(f"{FOLDER}/ in {revision} weicht von {LOCK} ab ({tree or 'fehlt'} statt {lock['tree']}). Änderungen "
                          "gehören nach seed-pipelines; hierher kommen sie nur mit update.")
    if remote:
        commit, remote_tree = fetch(url, lock["tag"])
        same_commit(lock, lock["tag"], commit)
        if remote_tree != lock["tree"]:
            raise VendorError(f"{LOCK} nennt für {lock['tag']} einen anderen Inhalt als {url}.")
    print(f"{FOLDER}/ in {revision} ist {lock['tag']} ({lock['commit']}), unverändert"
          f"{', verglichen mit ' + url if remote else '; Vergleich mit GitHub: --remote'}.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=URL, help="Repo von seed-pipelines (für einen Spiegel)")
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("update", help="seed/ durch ein Release ersetzen")
    command.add_argument("--ref", required=True, help="Tag, etwa v0.26.0")
    command = sub.add_parser("verify", help="seed/ mit seed.lock.json vergleichen")
    command.add_argument("--at", default="HEAD", help="Commit oder Branch, Standard HEAD")
    command.add_argument("--remote", action="store_true", help="auch mit dem Tag auf GitHub vergleichen")
    args = parser.parse_args(argv)
    try:
        if args.command == "update":
            update(args.url, args.ref)
        else:
            verify(args.url, args.at, args.remote)
    except VendorError as error:
        print(f"Fehler: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
