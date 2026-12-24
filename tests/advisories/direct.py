"""Direkter Abgleich der Pakete aus einem Seed-Bericht mit den Quellen, die auch dotnet und npm fragen.

  NuGet  VulnerabilityInfo von nuget.org (base und update), Bereiche in der Schreibweise von NuGet
  npm    Bulk-Endpunkt von registry.npmjs.org, wie npm audit; er liefert nur passende Advisories

So rechnet auch ein Programm, das den Bericht später ohne Build bewertet. Der Vergleich in
test_against_tools.py zeigt, dass dabei dasselbe herauskommt wie mit den Werkzeugen. Nur
Standardbibliothek.
"""

import gzip
import json
import re
import urllib.request

NUGET_INDEX = "https://api.nuget.org/v3/index.json"
NPM_BULK = "https://registry.npmjs.org/-/npm/v1/security/advisories/bulk"
NUGET_SEVERITY = ("low", "moderate", "high", "critical")


def fetch(url, body=None):
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "seed-pipelines"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read()
    # nuget.org liefert gzip auch ohne Accept-Encoding.
    return json.loads(gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data)


def nuget_key(version):
    core, _, prerelease = version.strip().split("+", 1)[0].partition("-")
    numbers = [int(part) for part in core.split(".")]
    labels = tuple((0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in prerelease.split(".") if p)
    return tuple(numbers + [0] * (4 - len(numbers))), not labels, labels


def nuget_in_range(version, spec):
    """Intervalle wie [1.0.0, 2.0.0), (, 3.1.0] und [1.0.0]; eine Zahl allein heißt „ab dieser Version“."""
    match = re.fullmatch(r"([\[(])([^,]*)(,?)([^,]*)([\])])", spec.strip())
    current = nuget_key(version)
    if not match:
        return current >= nuget_key(spec)
    opening, low, comma, high, closing = (part.strip() for part in match.groups())
    if not comma:
        return current == nuget_key(low)
    above = not low or current > nuget_key(low) or (opening == "[" and current == nuget_key(low))
    below = not high or current < nuget_key(high) or (closing == "]" and current == nuget_key(high))
    return above and below


def advisory_id(url):
    return url.rstrip("/").rsplit("/", 1)[-1]


def nuget_findings(rows):
    """{(Paket klein, Version, Advisory, Schwere)} für Zeilen [Name, Version, …]."""
    resources = fetch(NUGET_INDEX)["resources"]
    index = next(r["@id"] for r in resources if str(r["@type"]).startswith("VulnerabilityInfo/"))
    pages = [fetch(page["@id"]) for page in fetch(index)]
    found = set()
    for name, version, *_ in rows:
        for page in pages:
            for item in {key.lower(): value for key, value in page.items()}.get(name.lower(), []):
                if nuget_in_range(version, item["versions"]):
                    found.add((name.lower(), version, advisory_id(item["url"]), NUGET_SEVERITY[int(item["severity"])]))
    return found


def npm_findings(rows):
    """Wie nuget_findings. Je Anfrage nur eine Version eines Pakets: Bei mehreren sagt die Antwort nicht,
    welche Advisory welche Version trifft."""
    versions = {}
    for name, version, *_ in rows:
        if version not in versions.setdefault(name, []):
            versions[name].append(version)
    found = set()
    while versions:
        batch = {name: [rest.pop()] for name, rest in versions.items()}
        versions = {name: rest for name, rest in versions.items() if rest}
        for name, advisories in fetch(NPM_BULK, batch).items():
            for item in advisories:
                found.add((name.lower(), batch[name][0], advisory_id(item["url"]), item["severity"]))
    return found
