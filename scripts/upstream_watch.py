"""Weekly check: is the published Tesseract build behind on security fixes?

Usage: python3 upstream_watch.py [--release TAG]

Reads PORTS.txt (the `vcpkg list` of what is linked into the binary) from
the latest published release, or TAG, and fails (exit 1) when either:

- tesseract-ocr/tesseract has a security advisory whose patched version is
  newer than the Tesseract we ship (GitHub advisories: most Tesseract
  advisories carry no CVE, and NVD has no Tesseract version data), or
- NVD lists a CVE for the exact version of any other linked library.

A newer Tesseract release without an advisory is reported, not failed.
Exit 2 means the check itself could not run (network, API, a linked port
with no reviewed NVD name below, or NVD no longer filtering by version),
never that the build is clean.

pdf-mcp's pip-audit sees only Python packages, and Dependabot has no
vcpkg support, so before this nothing watched the C code in the zips:
the 5.5.2 build sat behind 29 Tesseract advisories for months.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from typing import Any, Callable

REPO = "jztan/pdf-mcp-tesseract"
ASSET = "pdf-mcp-tesseract-macos-arm64.zip"  # one vcpkg commit pins all three

# Build-time helpers; nothing of theirs is linked into the binary.
HELPERS = {
    "vcpkg-cmake",
    "vcpkg-cmake-config",
    "vcpkg-cmake-get-vars",
    "vcpkg-pkgconfig-get-modules",
}

# vcpkg port -> NVD CPE vendor:product. Reviewed 2026-11-30: each name
# returns CVEs for an older release with known ones (libpng 1.6.40, libtiff
# 4.5.0, zlib 1.2.13, giflib 5.2.1, libwebp 1.3.1, openjpeg 2.4.0, leptonica
# 1.79.0, xz 5.6.0, libjpeg-turbo 2.0.1), so a zero for ours means zero,
# not a misspelt name.
CPE = {
    "giflib": "giflib_project:giflib",
    "leptonica": "leptonica:leptonica",
    "libjpeg-turbo": "libjpeg-turbo:libjpeg-turbo",
    "liblzma": "tukaani:xz",
    "libpng": "libpng:libpng",
    "libwebp": "webmproject:libwebp",
    "openjpeg": "uclouvain:openjpeg",
    "tiff": "libtiff:libtiff",
    "zlib": "zlib:zlib",
}

# cpeName, not virtualMatchString: in December 2026 NVD began ignoring the
# version in virtualMatchString, so every version of a product, real or
# not, returned the same handful of old CVEs and the watch failed for three
# weeks on CVEs that do not apply. cpeName evaluates each CVE's version
# ranges (an unreleased in-range version such as zlib 1.2.12.7 matches).
NVD = "https://services.nvd.nist.gov/rest/json/cves/2.0?cpeName="
NVD_PAUSE = 7.0  # NVD allows 5 unauthenticated requests per 30 s

# Checked on every run, because the review above was done once by hand and
# NVD changed under it. zlib 1.2.13 must return CANARY_HIT (affects
# everything before 1.3.1) and must not return CANARY_MISS (recorded
# against 1.1.4 only). A missing hit means NVD returns too little, so a
# zero for ours proves nothing; a present miss means it ignores versions.
CANARY = ("zlib:zlib", "1.2.13")
CANARY_HIT = "CVE-2023-45853"
CANARY_MISS = "CVE-2003-0107"


class SetupError(Exception):
    """The check could not run; never report this as a clean result."""


def parse_ports(text: str) -> dict[str, str]:
    """`vcpkg list` -> {port: upstream version}, features and helpers
    dropped, vcpkg's `#n` port revision stripped."""
    ports: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^([a-z0-9-]+):\S+\s+(\S+)", line)
        if m and m.group(1) not in HELPERS:
            ports[m.group(1)] = m.group(2).split("#")[0]
    return ports


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", v))


def in_range(version: str, spec: str) -> bool:
    """Does `version` satisfy a GitHub advisory range such as
    ">= 5.0.0, <= 5.5.4"? An unparseable range counts as affected, so a
    format we do not understand fails the check instead of hiding a fix."""
    ops = {
        "<=": lambda a, b: a <= b,
        ">=": lambda a, b: a >= b,
        "<": lambda a, b: a < b,
        ">": lambda a, b: a > b,
        "=": lambda a, b: a == b,
    }
    ours = version_key(version)
    for part in filter(None, (p.strip() for p in spec.split(","))):
        m = re.fullmatch(r"(<=|>=|<|>|=)?\s*v?([0-9][0-9.]*)", part)
        if not m:
            return True
        if not ops[m.group(1) or "="](ours, version_key(m.group(2))):
            return False
    return True


def tesseract_findings(ours: str, advisories: list[dict[str, Any]]) -> list[str]:
    """Advisories that affect our version and are fixed in a newer one.
    Package names vary between advisories ("tesseract",
    "tesseract-ocr/tesseract"), so match on the last path part."""
    found = []
    for adv in advisories:
        for vuln in adv.get("vulnerabilities") or []:
            name = (vuln.get("package") or {}).get("name") or ""
            if name.rsplit("/", 1)[-1] != "tesseract":
                continue
            if not in_range(ours, vuln.get("vulnerable_version_range") or ""):
                continue
            patched = [
                p.strip() for p in (vuln.get("patched_versions") or "").split(",")
            ]
            fixes = [p for p in patched if p and version_key(p) > version_key(ours)]
            if fixes:
                found.append(
                    f"{adv['ghsa_id']} ({adv.get('severity', '?')}): fixed in "
                    f"{min(fixes, key=version_key)}: {adv.get('summary', '')}"
                )
                break
    return found


def http_json(url: str, headers: dict[str, str] | None = None) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except (urllib.error.URLError, ValueError) as exc:
        raise SetupError(f"{url}: {exc}") from exc


def github(path: str) -> Any:
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return http_json(f"https://api.github.com/{path}", headers)


def shipped_ports(tag: str | None) -> tuple[str, dict[str, str]]:
    rel = github(f"repos/{REPO}/releases/" + (f"tags/{tag}" if tag else "latest"))
    asset = next((a for a in rel["assets"] if a["name"] == ASSET), None)
    if asset is None:
        raise SetupError(f"{rel['tag_name']} has no {ASSET}")
    try:
        with urllib.request.urlopen(asset["browser_download_url"], timeout=120) as r:
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            name = next(n for n in zf.namelist() if n.endswith("PORTS.txt"))
            text = zf.read(name).decode()
    except (urllib.error.URLError, zipfile.BadZipFile, StopIteration) as exc:
        raise SetupError(f"cannot read PORTS.txt from {ASSET}: {exc}") from exc
    return rel["tag_name"], parse_ports(text)


def nvd_cves(cpe: str, version: str) -> list[str]:
    data = http_json(f"{NVD}cpe:2.3:a:{cpe}:{version}:*:*:*:*:*:*:*")
    return [v["cve"]["id"] for v in data.get("vulnerabilities", [])]


def check_canary(fetch_nvd: Callable[[str, str], list[str]]) -> None:
    cves = fetch_nvd(*CANARY)
    name = ":".join(CANARY)
    if CANARY_HIT not in cves:
        raise SetupError(
            f"NVD canary: {name} did not return {CANARY_HIT}, so a zero "
            "for a shipped library would prove nothing"
        )
    if CANARY_MISS in cves:
        raise SetupError(
            f"NVD canary: {name} returned {CANARY_MISS}, which affects "
            "1.1.4 only, so NVD is not filtering by version"
        )


def run(
    tag: str | None,
    fetch_ports: Callable[[str | None], tuple[str, dict[str, str]]] = shipped_ports,
    fetch_github: Callable[[str], Any] = github,
    fetch_nvd: Callable[[str, str], list[str]] = nvd_cves,
    pause: float = NVD_PAUSE,
) -> tuple[int, str]:
    """(exit code, Markdown report)."""
    try:
        release, ports = fetch_ports(tag)
        if "tesseract" not in ports:
            raise SetupError("PORTS.txt lists no tesseract port")
        unreviewed = sorted(set(ports) - set(CPE) - {"tesseract"})
        if unreviewed:
            raise SetupError(
                f"linked ports with no reviewed NVD name: {', '.join(unreviewed)}"
            )
        ours = ports["tesseract"]
        advisories = fetch_github(
            "repos/tesseract-ocr/tesseract/security-advisories?per_page=100"
        )
        latest = fetch_github("repos/tesseract-ocr/tesseract/releases/latest")
        lines = [f"## Upstream watch for {release}", ""]
        failures = tesseract_findings(ours, advisories)
        lines.append(f"- tesseract {ours}: {len(failures)} unfixed advisories")
        lines += [f"  - {f}" for f in failures]
        newest = latest["tag_name"].lstrip("v")
        if version_key(newest) > version_key(ours):
            lines.append(f"  - note: upstream release {newest} is out")
        libraries = sorted((p, v) for p, v in ports.items() if p != "tesseract")
        if libraries:
            check_canary(fetch_nvd)
        for port, version in libraries:
            time.sleep(pause)
            cves = fetch_nvd(CPE[port], version)
            lines.append(f"- {port} {version}: {len(cves)} CVEs in NVD")
            lines += [f"  - {c}" for c in cves]
            failures += [f"{port} {version}: {c}" for c in cves]
    except SetupError as exc:
        return 2, f"## Upstream watch could not run\n\n{exc}\n"
    verdict = "FAIL: rebuild against fixed versions" if failures else "clean"
    return (1 if failures else 0), "\n".join(lines + ["", f"**{verdict}**", ""])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", help="release tag (default: latest)")
    args = ap.parse_args()
    code, report = run(args.release)
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
