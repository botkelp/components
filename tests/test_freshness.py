#!/usr/bin/env python3
"""Unit tests for check_freshness.py helpers. No network required."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_freshness as cf  # noqa: E402


class VersionTests(unittest.TestCase):
    def test_compare_versions(self):
        self.assertEqual(cf.compare_versions("1.2.3", "1.2.3"), "current")
        self.assertEqual(cf.compare_versions("1.2.3", "1.2.4"), "outdated")
        self.assertEqual(cf.compare_versions("2.0.0", "1.9.9"), "ahead")
        self.assertEqual(cf.compare_versions("v1.0.0", "1.0.0"), "current")
        self.assertEqual(cf.compare_versions(None, "1.0.0"), "unknown")
        self.assertEqual(cf.compare_versions("not-a-version", "1.0.0"), "unknown")

    def test_version_core_and_tag_version(self):
        self.assertEqual(cf.version_core("^1.2.3"), "1.2.3")
        self.assertEqual(cf.version_core("~6.0.3"), "6.0.3")
        self.assertEqual(cf.version_core("==5.2.20"), "5.2.20")
        self.assertEqual(cf.version_core("24-alpine"), "24")
        self.assertEqual(cf.tag_version("v16.5.2", None), "16.5.2")
        self.assertEqual(cf.tag_version("@clerk/nextjs@7.9.22", "@clerk/nextjs"), "7.9.22")
        self.assertEqual(cf.tag_version("wrangler-v3.0.0", None), "3.0.0")


class UrlTests(unittest.TestCase):
    def test_declared_tag_plain_and_scoped(self):
        tag, package = cf.declared_tag("https://github.com/vercel/next.js/releases/tag/v16.5.1")
        self.assertEqual((tag, package), ("v16.5.1", None))
        tag, package = cf.declared_tag("https://github.com/clerk/javascript/releases/tag/@clerk/nextjs@7.9.22")
        self.assertEqual(package, "@clerk/nextjs")
        self.assertEqual(tag, "@clerk/nextjs@7.9.22")
        tag, package = cf.declared_tag(
            "https://github.com/paypal/paypal-js/releases/tag/%40paypal%2Freact-paypal-js%4010.4.0"
        )
        self.assertEqual(package, "@paypal/react-paypal-js")
        tag, package = cf.declared_tag("https://github.com/firebase/firebase-js-sdk/releases/tag/firebase%4012.18.0")
        self.assertEqual(package, "firebase")
        tag, package = cf.declared_tag("https://github.com/cloudflare/workers-sdk/releases/tag/wrangler-v3.0.0")
        self.assertEqual((tag, package), ("wrangler-v3.0.0", None))

    def test_github_repo(self):
        self.assertEqual(cf.github_repo("https://github.com/vercel/next.js/releases/tag/v16.5.1"), ("vercel", "next.js"))
        self.assertEqual(cf.github_repo("https://github.com/nestjs/nest/releases"), ("nestjs", "nest"))
        self.assertIsNone(cf.github_repo("https://example.com/x"))

    def test_host_allowlist(self):
        data, err = cf._get_json("https://evil.example/steal")
        self.assertIsNone(data)
        self.assertIn("not allow-listed", err)


class RuntimeTests(unittest.TestCase):
    ROWS = [
        {"cycle": "24", "latest": "24.24.0", "eol": "2028-04-30"},
        {"cycle": "22", "latest": "22.24.0", "eol": "2027-04-30"},
        {"cycle": "8.2", "latest": "8.2.36", "eol": "2026-12-31"},
        {"cycle": "8.1", "latest": "8.1.34", "eol": "2025-12-31"},
        {"cycle": "3.13", "latest": "3.13.18", "eol": "2029-10-31"},
        {"cycle": "3.11", "latest": "3.11.18", "eol": "2027-10-31"},
        {"cycle": "1.27", "latest": "1.27.5", "eol": "2025-06-24"},
        {"cycle": "7.4", "latest": "7.4.12", "eol": "2029-12-01"},
        {"cycle": "7.0", "latest": "7.0.15", "eol": "2024-07-29"},
    ]

    def test_cycle_mapping_strips_suffixes(self):
        self.assertEqual(cf.eol_cycle_for("nodejs", "24-alpine", self.ROWS), "24")
        self.assertEqual(cf.eol_cycle_for("python", "3.13-slim", self.ROWS), "3.13")
        self.assertEqual(cf.eol_cycle_for("php", "8.2-fpm-alpine", self.ROWS), "8.2")
        self.assertEqual(cf.eol_cycle_for("nginx", "1.27-alpine", self.ROWS), "1.27")
        self.assertEqual(cf.eol_cycle_for("mssql", "2022-latest", self.ROWS), "16.0")
        self.assertIsNone(cf.eol_cycle_for("nodejs", "latest", self.ROWS))

    def test_redis_single_major_picks_newest_patch_cycle(self):
        self.assertEqual(cf.eol_cycle_for("redis", "7", self.ROWS), "7.4")
        self.assertEqual(cf.eol_cycle_for("redis", "7-alpine", self.ROWS), "7.4")
        self.assertEqual(cf.eol_cycle_for("redis", "7.0", self.ROWS), "7.0")

    def test_product_for_image(self):
        self.assertEqual(cf.product_for_image("node"), "nodejs")
        self.assertEqual(cf.product_for_image("mcr.microsoft.com/dotnet/sdk"), "dotnet")
        self.assertEqual(cf.product_for_image("mcr.microsoft.com/mssql/server"), "mssql")
        self.assertEqual(cf.product_for_image("postgres"), "postgresql")
        self.assertIsNone(cf.product_for_image("ghcr.io/some/unknown"))


class ExtractionTests(unittest.TestCase):
    def test_github_release_sources_skipped_without_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "demo"
            (comp / "templates").mkdir(parents=True)
            (comp / "manifest.json").write_text(json.dumps({
                "id": "demo",
                "version": "1.0.0",
                "sources": [{"type": "github-releases", "url": "https://github.com/owner/repo/releases"}],
                "actions": [],
            }), encoding="utf-8")
            result = cf.audit_component(comp)
            self.assertEqual(result["overall"], "unverified")
            self.assertEqual(result["checks"], [])
            self.assertEqual(len(result["skipped_sources"]), 1)

    def test_docker_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "demo"
            (comp / "templates").mkdir(parents=True)
            (comp / "templates" / "Dockerfile.ejs").write_text(
                "FROM node:24-alpine AS builder\nRUN x\nFROM nginx:1.27-alpine\n", encoding="utf-8"
            )
            pins = cf.extract_docker_pins(comp)
            self.assertEqual([p["ref"] for p in pins], ["node:24-alpine", "nginx:1.27-alpine"])

    def test_package_json_pins_ignore_ejs_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "demo"
            (comp / "templates").mkdir(parents=True)
            (comp / "templates" / "package.json.ejs").write_text(
                '{"name": "<%= projectName %>", "dependencies": {"next": "16.5.1"}}', encoding="utf-8"
            )
            pins = cf.extract_package_json_pins(comp)
            self.assertEqual(pins, [("dependencies", "next", "16.5.1")])

    def test_pypi_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            comp = Path(tmp) / "demo"
            (comp / "templates").mkdir(parents=True)
            (comp / "templates" / "requirements.txt.ejs").write_text(
                "-r other.txt\nDjango==5.2.20\nuvicorn[standard]==0.54.0\n", encoding="utf-8"
            )
            pins = cf.extract_pypi_pins(comp)
            self.assertEqual([(p[1], p[2]) for p in pins], [("Django", "5.2.20"), ("uvicorn", "0.54.0")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
