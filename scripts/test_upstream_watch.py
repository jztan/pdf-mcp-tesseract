"""Offline tests for upstream_watch.py: python3 -m unittest scripts/test_upstream_watch.py"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import upstream_watch as uw  # noqa: E402

PORTS = """\
giflib:arm64-osx-release                          6.1.3               A library
leptonica:arm64-osx-release                       1.87.0              An open
libwebp:arm64-osx-release                         1.6.0#2             WebP codec
libwebp[simd]:arm64-osx-release                                       Enable SIMD
tesseract:arm64-osx-release                       5.5.2               An OCR Engine
vcpkg-cmake:arm64-osx                             2024-04-23
zlib:arm64-osx-release                            1.3.2#1             A compression
"""


def adv(ghsa, rng, patched, name="tesseract"):
    return {
        "ghsa_id": ghsa,
        "severity": "high",
        "summary": "s",
        "vulnerabilities": [
            {
                "package": {"name": name},
                "vulnerable_version_range": rng,
                "patched_versions": patched,
            }
        ],
    }


class ParsePorts(unittest.TestCase):
    def test_drops_features_helpers_and_port_revisions(self):
        self.assertEqual(
            uw.parse_ports(PORTS),
            {
                "giflib": "6.1.3",
                "leptonica": "1.87.0",
                "libwebp": "1.6.0",
                "tesseract": "5.5.2",
                "zlib": "1.3.2",
            },
        )


class TesseractFindings(unittest.TestCase):
    def test_fix_in_a_newer_release_is_a_finding(self):
        self.assertEqual(
            len(uw.tesseract_findings("5.5.2", [adv("A", "<= 5.5.4", "5.5.5")])), 1
        )

    def test_already_fixed_is_not(self):
        self.assertEqual(uw.tesseract_findings("5.5.5", [adv("A", "<= 5.5.4", "5.5.5")]), [])

    def test_range_that_starts_after_ours_is_not(self):
        # GHSA-5vh6: introduced in 5.5.3, so 5.5.2 is unaffected.
        a = adv("A", ">= 5.5.3, <= 5.5.4", "5.5.5")
        self.assertEqual(uw.tesseract_findings("5.5.2", [a]), [])

    def test_owner_qualified_package_name_counts(self):
        # GHSA-fxpc names the package "tesseract-ocr/tesseract".
        a = adv("A", "<= 5.5.4", "5.5.5", name="tesseract-ocr/tesseract")
        self.assertEqual(len(uw.tesseract_findings("5.5.2", [a])), 1)

    def test_other_packages_are_ignored(self):
        a = adv("A", "<= 5.5.4", "5.5.5", name="leptonica")
        self.assertEqual(uw.tesseract_findings("5.5.2", [a]), [])

    def test_unparseable_range_counts_as_affected(self):
        a = adv("A", "everything before the fix", "5.5.5")
        self.assertEqual(len(uw.tesseract_findings("5.5.2", [a])), 1)


class Run(unittest.TestCase):
    def _run(
        self, ports, advisories=(), cves=None, latest="5.5.2", canary=(uw.CANARY_HIT,)
    ):
        cves = cves or {}

        def nvd(cpe, version):
            if (cpe, version) == uw.CANARY:
                return list(canary)
            return cves.get(cpe, [])

        def github(path):
            if path.endswith("releases/latest"):
                return {"tag_name": latest}
            return list(advisories)

        return uw.run(
            None,
            fetch_ports=lambda tag: ("rel-1", ports),
            fetch_github=github,
            fetch_nvd=nvd,
            pause=0,
        )

    def test_clean(self):
        code, report = self._run({"tesseract": "5.5.5", "zlib": "1.3.2"})
        self.assertEqual(code, 0)
        self.assertIn("clean", report)

    def test_newer_release_alone_is_a_note_not_a_failure(self):
        code, report = self._run({"tesseract": "5.5.5"}, latest="5.5.6")
        self.assertEqual(code, 0)
        self.assertIn("5.5.6 is out", report)

    def test_cve_in_a_linked_library_fails(self):
        code, report = self._run(
            {"tesseract": "5.5.5", "zlib": "1.3.2"}, cves={"zlib:zlib": ["CVE-1"]}
        )
        self.assertEqual(code, 1)
        self.assertIn("CVE-1", report)

    def test_tesseract_advisory_fails(self):
        code, _ = self._run({"tesseract": "5.5.2"}, [adv("A", "<= 5.5.4", "5.5.5")])
        self.assertEqual(code, 1)

    def test_nvd_returning_too_little_is_a_setup_error_not_clean(self):
        code, report = self._run({"tesseract": "5.5.5", "zlib": "1.3.2"}, canary=())
        self.assertEqual(code, 2)
        self.assertIn(uw.CANARY_HIT, report)

    def test_nvd_ignoring_the_version_is_a_setup_error_not_a_finding(self):
        # December 2026: every zlib version returned the 1.1.4-era CVEs.
        stale = [uw.CANARY_HIT, uw.CANARY_MISS]
        code, report = self._run(
            {"tesseract": "5.5.5", "zlib": "1.3.2"},
            cves={"zlib:zlib": [uw.CANARY_MISS]},
            canary=stale,
        )
        self.assertEqual(code, 2)
        self.assertIn("not filtering by version", report)

    def test_unreviewed_port_is_a_setup_error_not_clean(self):
        code, report = self._run({"tesseract": "5.5.5", "libnew": "1.0"})
        self.assertEqual(code, 2)
        self.assertIn("libnew", report)

    def test_network_failure_is_a_setup_error(self):
        def boom(tag):
            raise uw.SetupError("offline")

        code, _ = uw.run(None, fetch_ports=boom)
        self.assertEqual(code, 2)


class NvdQuery(unittest.TestCase):
    def test_asks_for_the_full_cpe_name(self):
        seen = []
        real = uw.http_json
        uw.http_json = lambda url, headers=None: seen.append(url) or {}
        try:
            self.assertEqual(uw.nvd_cves("zlib:zlib", "1.3.2"), [])
        finally:
            uw.http_json = real
        self.assertTrue(
            seen[0].endswith("?cpeName=cpe:2.3:a:zlib:zlib:1.3.2:*:*:*:*:*:*:*")
        )


if __name__ == "__main__":
    unittest.main()
