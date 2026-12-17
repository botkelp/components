#!/usr/bin/env python3
"""Fail if catalog.json drifts from components/*/manifest.json.

`catalog.json` is the published index agents read, and a component's version is
the tpl cache key - `check_version_bump.py` exists precisely so that changed
templates force a new version "so tpl cache cannot reuse a stale hash". That
guarantee is only worth anything if the version agents actually SEE is the
bumped one. Nothing regenerated or checked catalog.json, so a bumped manifest
left the catalog advertising the old version, and the cache-busting the version
gate enforces was silently defeated for exactly the components that changed.

The catalog also duplicates the manifest's description, dependency lists,
compatibility ranges, env variables, and file destinations. Those used to drift
too (e.g. an Angular compatibility range left at >=18 <19 after the manifest
moved to >=22 <23). This gate compares every manifest-derived field and the
derived file list, not just the version.

Run with --fix to copy manifest versions and manifest-derived fields into
catalog.json (existing formatting and release history are preserved). Add a
missing current version to the component's releases list and rerun the gate.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "catalog.json"

# Fields the catalog copies verbatim from the manifest.
SYNCED_FIELDS = (
    "name",
    "version",
    "description",
    "requires",
    "provides",
    "dependencies",
    "devDependencies",
    "envVariables",
    "compatibility",
    "status",
)


def load_manifests() -> dict[str, dict]:
    manifests: dict[str, dict] = {}
    for path in sorted((ROOT / "components").glob("*/manifest.json")):
        data = json.loads(path.read_bytes().decode("utf-8"))
        manifests[data["id"]] = data
    return manifests


def derived_files(manifest: dict) -> list[dict[str, str]]:
    """The files list the catalog publishes for a component.

    Only create_file actions produce files; their order matches the manifest.
    """
    return [
        {"destination": action["destination"], "template": action["templatePath"]}
        for action in manifest.get("actions", [])
        if action.get("type") == "create_file"
    ]


def expected_entry(manifest: dict, existing: dict | None) -> dict:
    """The catalog entry for a manifest, preserving fields not derived from it."""
    entry = dict(existing or {})
    entry["id"] = manifest["id"]
    for field in SYNCED_FIELDS:
        if field in manifest or field in entry:
            entry[field] = manifest.get(field, entry.get(field))
    entry["files"] = derived_files(manifest)
    if existing is None:
        entry["status"] = manifest.get("status", "stable")
    return entry


def sync_current_release(entry: dict, manifest: dict) -> None:
    """Keep the release entry for the current version consistent with the manifest.

    Historical releases keep their own compatibility/status; only the entry
    whose version equals the manifest's current version is derived from it.
    """
    for release in entry.get("releases", []):
        if isinstance(release, dict) and release.get("version") == manifest["version"]:
            release["status"] = manifest.get("status", release.get("status", "stable"))
            if manifest.get("compatibility") is not None:
                release["compatibility"] = manifest["compatibility"]


def field_diffs(manifest: dict, entry: dict) -> list[str]:
    expected = expected_entry(manifest, entry)
    diffs: list[str] = []
    for field in SYNCED_FIELDS:
        if entry.get(field) != expected.get(field):
            diffs.append(field)
    if entry.get("files") != expected["files"]:
        diffs.append("files")
    for release in entry.get("releases", []):
        if isinstance(release, dict) and release.get("version") == manifest["version"]:
            if manifest.get("compatibility") is not None and release.get("compatibility") != manifest["compatibility"]:
                diffs.append("current release compatibility")
            if release.get("status") != manifest.get("status", release.get("status")):
                diffs.append("current release status")
    return diffs


def main() -> int:
    fix = "--fix" in sys.argv[1:]
    manifests = load_manifests()
    catalog_text = CATALOG.read_bytes().decode("utf-8").replace("\r\n", "\n")
    catalog = json.loads(catalog_text)

    by_id = {entry.get("id"): entry for entry in catalog}
    drift: list[tuple[str, list[str]]] = []
    missing_current_release: list[tuple[str, str]] = []

    for cid, manifest in manifests.items():
        entry = by_id.get(cid)
        if entry is None:
            drift.append((cid, ["<absent from catalog.json>"]))
            continue
        diffs = field_diffs(manifest, entry)
        if diffs:
            drift.append((cid, diffs))
        released_versions = {
            release.get("version")
            for release in entry.get("releases", [])
            if isinstance(release, dict)
        }
        if manifest["version"] not in released_versions:
            missing_current_release.append((cid, manifest["version"]))

    unknown = sorted(set(by_id) - set(manifests))

    if fix and drift:
        for cid, diffs in drift:
            if diffs == ["<absent from catalog.json>"]:
                catalog.append(expected_entry(manifests[cid], None))
            else:
                existing = by_id[cid]
                updated = expected_entry(manifests[cid], existing)
                sync_current_release(updated, manifests[cid])
                existing.clear()
                existing.update(updated)
            print(f"fixed {cid}: {', '.join(diffs)}")
        # Formatting matches the committed catalog byte-for-byte (indent=2,
        # ensure_ascii=False, trailing newline) and stays UTF-8 with LF endings
        # regardless of the host platform's default text encoding.
        CATALOG.write_bytes((json.dumps(catalog, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        drift = []

    for cid, diffs in drift:
        if diffs == ["<absent from catalog.json>"]:
            print(f"  - {cid}: in components/ but absent from catalog.json")
        else:
            print(f"  - {cid}: catalog.json differs from manifest.json in: {', '.join(diffs)}")
    for cid in unknown:
        print(f"  - {cid}: in catalog.json but has no components/{cid}/manifest.json")
    for cid, version in missing_current_release:
        print(f"  - {cid}: current version {version} is absent from catalog releases")

    if drift or unknown or missing_current_release:
        print(
            f"{len(drift) + len(unknown) + len(missing_current_release)} "
            "catalog drift failure(s). Run --fix for version/field mismatches and "
            "add missing current versions to catalog.json releases."
        )
        return 1

    print(f"catalog sync gate passed ({len(manifests)} components)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
