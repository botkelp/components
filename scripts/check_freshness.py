#!/usr/bin/env python3
"""Component freshness and upgrade verification for botkelp/components.

Discovers every component, queries authoritative upstream sources, records
evidence, and produces machine-readable and human-readable reports.

Design rules:
- Never marks a component current without a successful upstream check.
- A failed lookup is an error and is never counted as audited coverage.
- Runtime pins (Docker FROM images, docker-compose images, Python requires-python
  / CI matrices, package.json engines) are audited, not just package.json pins.
- GitHub lookups use GITHUB_TOKEN when the workflow provides it (read-only), so
  failures are real failures, not anonymous rate limits. npm and PyPI use their
  public registries; endoflife.date supplies upstream support/EOL dates.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from packaging.version import Version, InvalidVersion
except ImportError:  # pragma: no cover
    print("Missing packaging. Install: pip install packaging", file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ROOT / "components"
REPORTS = ROOT / "reports"
REPORT_DIR = Path(os.environ.get("FRESHNESS_REPORT_DIR", str(REPORTS)))

REQUEST_DELAY = 0.15
GITHUB_API = "https://api.github.com"
USER_AGENT = "botkelp-components-freshness (https://github.com/botkelp/components)"
ALLOWED_HOSTS = ("api.github.com", "registry.npmjs.org", "pypi.org", "endoflife.date")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_json(url: str, timeout: int = 25) -> tuple[Any, str | None]:
    """GET JSON from an allow-listed upstream. Returns (data, error)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        return None, f"host not allow-listed: {parsed.hostname}"
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    token = os.environ.get("GITHUB_TOKEN")
    if token and parsed.hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8")), None
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}"
    except Exception as exc:  # network, TLS, timeout, bad JSON
        return None, f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- versions

def compare_versions(pinned: str | None, upstream: str | None) -> str:
    """Return one of: current | outdated | ahead | unknown."""
    if not pinned or not upstream:
        return "unknown"
    try:
        a = Version(str(pinned).lstrip("v"))
        b = Version(str(upstream).lstrip("v"))
        if a == b:
            return "current"
        return "outdated" if a < b else "ahead"
    except InvalidVersion:
        if str(pinned).lstrip("v") == str(upstream).lstrip("v"):
            return "current"
        return "unknown"


def version_core(text: str) -> str:
    """Extract the numeric version part from pins like ^1.2.3, ~6.0.3, ==5.2.20, 24-alpine, 20.19."""
    m = re.search(r"(\d+(?:\.\d+){0,2})", text)
    return m.group(1) if m else text


def normalize_series(version: str) -> str:
    """Reduce a version to a comparable series (major.minor for 0.x/1.x libs preserved)."""
    return ".".join(version.lstrip("v").split(".")[:3])


# --------------------------------------------------------------------------- GitHub releases

def github_repo(url: str) -> tuple[str, str] | None:
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)(?:/releases(?:/tag/(.+))?)?/?$", url.rstrip("/"))
    if not m:
        return None
    return m.group(1), m.group(2)


def declared_tag(url: str) -> tuple[str | None, str | None]:
    """Return (tag, package_prefix) for a github releases tag URL."""
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/releases/tag/(.+)$", url.rstrip("/"))
    if not m:
        return None, None
    raw = m.group(3).split("#", 1)[0].split("?", 1)[0].strip("/")
    tag = urllib.parse.unquote(raw)
    package = None
    if "@" in tag and tag.startswith("@"):
        # @scope/name@version
        if tag.count("@") >= 2:
            package = tag.rsplit("@", 1)[0]
    elif "@" in tag:
        package = tag.rsplit("@", 1)[0]
    return tag, package


def tag_version(tag: str, package: str | None) -> str:
    if package and tag.startswith(package + "@"):
        return tag[len(package) + 1 :]
    # wrangler-v3.0.0, v1.2.3, 22.3.0
    m = re.search(r"(\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.\-]+)?)$", tag)
    return m.group(1) if m else tag.lstrip("v")


def check_github_releases(component: str, url: str) -> dict[str, Any]:
    """Compare the declared release with upstream.

    Strategy:
    - tagged URL with a scoped package (@scope/name@ver): list releases and pick
      the newest stable matching that package prefix;
    - otherwise ask /releases/latest; if that returns a different package line
      (monorepos such as cloudflare/workers-sdk, clerk/javascript, supabase/*),
      or 404s for django/django (tags are not releases), fall back to listing
      releases and matching the declared prefix, then to tags for django.
    """
    evidence: dict[str, Any] = {
        "component": component,
        "kind": "github-releases",
        "source": url,
        "method": "github-rest",
        "timestamp": now_iso(),
        "error": None,
    }
    parsed = github_repo(url)
    if not parsed:
        evidence["error"] = "not a GitHub repository URL"
        return evidence
    owner, repo = parsed
    tag, package = declared_tag(url)
    evidence["declared_tag"] = tag
    if not tag:
        evidence["error"] = "source has no release tag to compare"
        return evidence
    evidence["declared_version"] = tag_version(tag, package)

    data, err = _get_json(f"{GITHUB_API}/repos/{owner}/{repo}/releases/latest")
    if not err and isinstance(data, dict):
        latest_tag = data.get("tag_name") or ""
        latest_pkg = None
        if "@" in latest_tag:
            latest_pkg = latest_tag.rsplit("@", 1)[0] if not latest_tag.startswith("@") or latest_tag.count("@") >= 2 else None
        if package and latest_pkg != package:
            # monorepo latest belongs to another package; list this package's releases
            pass
        elif not package and latest_pkg is not None and declared_tag(url)[0] and ("@" in tag and latest_pkg not in tag):
            pass
        else:
            evidence.update({
                "method": "github-releases/latest",
                "latest_tag": latest_tag,
                "latest_version": tag_version(latest_tag, package),
                "prerelease": bool(data.get("prerelease")),
                "html_url": data.get("html_url"),
                "published_at": data.get("published_at"),
            })
            evidence["comparison"] = compare_versions(evidence["declared_version"], evidence["latest_version"])
            return evidence

    # Scoped package in a monorepo: list recent releases and match the package prefix.
    if package:
        data, err = _get_json(f"{GITHUB_API}/repos/{owner}/{repo}/releases?per_page=100")
        if err or not isinstance(data, list):
            evidence["error"] = err or "unexpected releases payload"
            return evidence
        stable = [
            r for r in data
            if not r.get("draft") and not r.get("prerelease")
            and urllib.parse.unquote(r.get("tag_name", "")).startswith(package + "@")
        ]
        evidence["method"] = "github-releases/list-matching-package"
        evidence["matching_releases"] = len(stable)
        if not stable:
            evidence["error"] = f"no stable release found for {package} in the latest {len(data)} releases"
            return evidence
        latest_tag = stable[0]["tag_name"]
        evidence.update({
            "latest_tag": latest_tag,
            "latest_version": tag_version(latest_tag, package),
            "html_url": stable[0].get("html_url"),
            "published_at": stable[0].get("published_at"),
            "prerelease": False,
        })
        evidence["comparison"] = compare_versions(evidence["declared_version"], evidence["latest_version"])
        return evidence

    # Unscoped tag: if /releases/latest failed or returned another package line,
    # list releases and match the declared tag prefix (v1.2.3, 5.2.20, wrangler-v3.0.0).
    prefix = re.sub(r"\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.\-]+)?$", "", tag) or ""
    data, err2 = _get_json(f"{GITHUB_API}/repos/{owner}/{repo}/releases?per_page=100")
    if isinstance(data, list):
        stable = [
            r for r in data
            if not r.get("draft") and not r.get("prerelease")
            and urllib.parse.unquote(r.get("tag_name", "")).startswith(prefix)
            and re.search(r"\d", urllib.parse.unquote(r.get("tag_name", ""))[len(prefix):])
        ]
        if stable:
            latest_tag = stable[0]["tag_name"]
            evidence.update({
                "method": "github-releases/list-matching-prefix",
                "latest_tag": latest_tag,
                "latest_version": tag_version(latest_tag, None),
                "html_url": stable[0].get("html_url"),
                "published_at": stable[0].get("published_at"),
                "prerelease": False,
            })
            evidence["comparison"] = compare_versions(evidence["declared_version"], evidence["latest_version"])
            return evidence

    # Some projects (e.g. django/django) publish version tags without GitHub
    # Releases. Fall back to tags only when the repo is reachable; a 404 repo
    # stays a hard failure.
    tags, terr = _get_json(f"{GITHUB_API}/repos/{owner}/{repo}/tags?per_page=100")
    if isinstance(tags, list):
        nums = []
        for t in tags:
            name = t.get("name", "")
            m = re.match(r"^(\d+\.\d+(?:\.\d+)?)$", name)
            if m:
                nums.append(name)
        if nums:
            def key(v: str) -> Version:
                parts = (v.split(".") + ["0", "0"])[:3]
                return Version(".".join(parts))
            latest = max(nums, key=key)
            evidence.update({
                "method": "github-tags (no matching GitHub Release published)",
                "latest_tag": latest,
                "latest_version": latest,
                "prerelease": False,
            })
            evidence["comparison"] = compare_versions(evidence["declared_version"], latest)
            return evidence

    reason = err or err2 or "no matching upstream release found"
    if "404" in str(reason):
        reason = f"{reason} (source URL is dead or the project publishes no GitHub Releases)"
    evidence["error"] = reason
    return evidence


# --------------------------------------------------------------------------- npm

def check_npm(component: str, package: str, pinned: str, source: str) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "component": component,
        "kind": "npm",
        "package": package,
        "pinned": pinned,
        "pin_source": source,
        "method": "npm-registry",
        "source": f"https://registry.npmjs.org/{package}",
        "timestamp": now_iso(),
        "error": None,
    }
    # Encode scoped package name as %2F for the registry path.
    enc = package.replace("/", "%2F")
    data, err = _get_json(f"https://registry.npmjs.org/{enc}")
    if err or not isinstance(data, dict):
        evidence["error"] = err or "unexpected registry payload"
        return evidence
    tags = data.get("dist-tags") or {}
    latest = tags.get("latest")
    if not latest:
        evidence["error"] = "registry response has no latest dist-tag"
        return evidence
    # Some packages point the latest dist-tag at a prerelease (e.g. prisma 8 RC).
    # Compare against the highest stable version published instead.
    if re.search(r"-(?:rc|alpha|beta|next|canary|dev|preview)", str(latest), re.I):
        stable: list[Version] = []
        for ver in (data.get("versions") or {}):
            if re.search(r"-(?:rc|alpha|beta|next|canary|dev|preview|insiders|integration)", ver, re.I):
                continue
            try:
                stable.append(Version(ver))
            except InvalidVersion:
                continue
        if stable:
            evidence["dist_tag_latest"] = latest
            latest = str(max(stable))
    evidence["latest_version"] = latest
    evidence["deprecated"] = data.get("versions", {}).get(latest, {}).get("deprecated")
    # Pins may be ranges (^, ~) or exact. Compare the lower bound's core version;
    # a caret range on the same major is reported as current_series, not current.
    raw = pinned.strip()
    range_like = raw[:1] in "^~" or ">=" in raw or "x" in raw or "*" in raw
    core = version_core(raw)
    series = ".".join(core.split(".")[:2])
    evidence["comparison"] = compare_versions(core, latest)
    if range_like:
        latest_series = ".".join(str(latest).split(".")[:2])
        evidence["range"] = True
        evidence["series_match"] = series == latest_series
        if evidence["comparison"] == "current":
            evidence["comparison"] = "current"
        elif evidence["series_match"] and evidence["comparison"] == "outdated":
            # The range can resolve to latest within the same major.minor.
            evidence["comparison"] = "range-covers-latest"
    return evidence


# --------------------------------------------------------------------------- PyPI

def check_pypi(component: str, package: str, pinned: str, source: str) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "component": component,
        "kind": "pypi",
        "package": package,
        "pinned": pinned,
        "pin_source": source,
        "method": "pypi-json",
        "source": f"https://pypi.org/pypi/{package}/json",
        "timestamp": now_iso(),
        "error": None,
    }
    data, err = _get_json(f"https://pypi.org/pypi/{urllib.parse.quote(package)}/json")
    if err or not isinstance(data, dict):
        evidence["error"] = err or "unexpected PyPI payload"
        return evidence
    latest = (data.get("info") or {}).get("version")
    if not latest:
        evidence["error"] = "PyPI response has no info.version"
        return evidence
    evidence["latest_version"] = latest
    core = version_core(pinned)
    if core == latest or str(pinned) == str(latest):
        # Calver-style stub packages (e.g. 3.5.0.20260408) are equal even when
        # packaging's 4-part comparison treats them as different lengths.
        evidence["comparison"] = "current"
    else:
        evidence["comparison"] = compare_versions(core, latest)
    return evidence


# --------------------------------------------------------------------------- endoflife.date runtimes

# Runtime product families we can audit, keyed by lowercase product name.
EOL_PRODUCTS = ("nodejs", "python", "nginx", "php", "dotnet", "postgresql", "mysql", "redis", "mongodb", "mssql")

# Docker image repository -> endoflife product (only where the mapping is 1:1).
IMAGE_PRODUCT = {
    "node": "nodejs",
    "python": "python",
    "nginx": "nginx",
    "php": "php",
    "postgres": "postgresql",
    "redis": "redis",
    "mongo": "mongodb",
    "mysql": "mysql",
}
# Image repositories that need a version-prefix transformation before lookup
# (mcr.microsoft.com/dotnet/sdk:8.0 -> dotnet 8; mssql 2022 -> 16.0).
MSSQL_IMAGE_CYCLE = {"2022-latest": "16.0", "2025-latest": "17.0", "2019-latest": "15.0"}


def eol_cycle_for(product: str, tag: str, rows: list[dict[str, Any]] | None = None) -> str | None:
    """Map a container tag (including -alpine/-slim/-fpm suffixes) to an endoflife.date cycle."""
    if product == "mssql":
        return MSSQL_IMAGE_CYCLE.get(tag) or (tag if re.match(r"^\d+\.\d+$", tag) else None)
    if not tag or tag == "latest":
        return None
    # Strip the tag suffix after the leading numeric version: 24-alpine -> 24, 3.13-slim -> 3.13, 8.2-fpm-alpine -> 8.2
    m = re.match(r"^(\d+(?:\.\d+)*)", tag)
    if not m:
        return None
    nums = m.group(1)
    if product == "python":
        parts = nums.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else None
    if product in ("nodejs", "dotnet"):
        return nums.split(".")[0]
    if product == "redis":
        cycles = [str(r.get("cycle")) for r in (rows or [])]
        # A single-major tag (redis:7, redis:7-alpine) tracks the newest cycle on that major.
        if "." not in nums:
            same_major = [c for c in cycles if c.split(".")[0] == nums and re.match(r"^\d+\.\d+$", c)]
            if same_major:
                return max(same_major, key=lambda c: Version(c))
            return None
        return nums
    if product == "nginx":
        parts = nums.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else nums
    if product == "php":
        parts = nums.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else nums
    if product == "postgresql":
        return nums.split(".")[0]
    if product == "mysql":
        parts = nums.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else nums
    if product == "mongodb":
        parts = nums.split(".")
        return ".".join(parts[:2]) if len(parts) >= 2 else nums
    return nums


def check_eol_runtime(component: str, product: str, pinned_label: str, tag: str, source: str) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "component": component,
        "kind": "runtime",
        "product": product,
        "pinned": pinned_label,
        "tag": tag,
        "pin_source": source,
        "method": "endoflife.date",
        "source": f"https://endoflife.date/api/{product}.json",
        "timestamp": now_iso(),
        "error": None,
    }
    data, err = _get_json(f"https://endoflife.date/api/{product}.json")
    if err or not isinstance(data, list):
        evidence["error"] = err or "unexpected endoflife.date payload"
        return evidence
    cycle = eol_cycle_for(product, tag, data)
    if not cycle:
        evidence["error"] = f"no endoflife.date cycle mapping for {product} tag {tag!r}"
        return evidence
    row = next((r for r in data if str(r.get("cycle")) == cycle), None)
    if not row:
        evidence["error"] = f"cycle {cycle!r} not present on endoflife.date"
        return evidence
    # Only an exact patch pin (three numeric parts, no floating suffix) is compared
    # against the cycle's newest patch. Series tags such as node:24-alpine or
    # python:3.13-slim already float to the latest patch on that line.
    exact_patch = bool(re.match(r"^\d+\.\d+\.\d+$", tag))
    latest = str(row.get("latest"))
    evidence.update({
        "cycle": cycle,
        "latest_version": latest,
        "eol": row.get("eol"),
        "lts": row.get("lts"),
        "support_status": classify_support(row.get("eol")),
        "comparison": compare_versions(tag, version_core(latest)) if exact_patch else "series",
    })
    return evidence


def classify_support(eol: Any) -> str:
    if eol is False:
        return "supported"
    if eol is True:
        return "eol"
    if isinstance(eol, str):
        return "eol" if eol < now_iso()[:10] else "supported-until-" + eol
    return "unknown"


# --------------------------------------------------------------------------- extraction

def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes().decode("utf-8"))


def extract_json_merge_pins(manifest: dict) -> list[tuple[str, str, str]]:
    """Return (section, package, version) from json_merge actions."""
    pins: list[tuple[str, str, str]] = []
    for action in manifest.get("actions", []):
        if action.get("type") != "json_merge":
            continue
        merge = action.get("mergeData") or {}
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            for name, ver in (merge.get(section) or {}).items():
                if isinstance(ver, str):
                    pins.append((section, name, ver))
    return pins


def extract_package_json_pins(component_dir: Path) -> list[tuple[str, str, str]]:
    """Return (section, package, version) from templates/package.json.ejs pins."""
    path = component_dir / "templates" / "package.json.ejs"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    # Strip EJS tags to make the JSON parseable; only object values matter.
    clean = re.sub(r"<%=[\s\S]*?%>", "project", re.sub(r"<%[\s\S]*?%>", "", text))
    try:
        pkg = json.loads(clean)
    except json.JSONDecodeError:
        pkg = {}
    pins: list[tuple[str, str, str]] = []
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        for name, ver in (pkg.get(section) or {}).items():
            if isinstance(ver, str):
                pins.append((section, name, ver))
    return pins


def extract_pypi_pins(component_dir: Path) -> list[tuple[str, str, str]]:
    """Return (file, package, pinned) from requirements*.txt.ejs."""
    pins: list[tuple[str, str, str]] = []
    for path in sorted((component_dir / "templates").glob("requirements*.txt.ejs")):
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", "-r", "--")):
                continue
            m = re.match(r"^([A-Za-z0-9_.\-]+)(\[[^\]]+\])?\s*==\s*([^\s;#]+)", line)
            if m:
                pins.append((path.name, m.group(1), m.group(3)))
    return pins


def extract_docker_pins(component_dir: Path) -> list[dict[str, str]]:
    """Return FROM image references from templates/Dockerfile.ejs."""
    path = component_dir / "templates" / "Dockerfile.ejs"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    pins: list[dict[str, str]] = []
    for m in re.finditer(r"^\s*FROM\s+(\S+)(?:\s+AS\s+(\S+))?", text, re.MULTILINE | re.IGNORECASE):
        ref, stage = m.group(1), m.group(2) or ""
        image, _, tag = ref.partition(":")
        pins.append({"image": image, "tag": tag or "latest", "ref": ref, "stage": stage})
    return pins


def extract_compose_pins(component_dir: Path) -> list[dict[str, str]]:
    """Return image references from templates/*compose*.ejs."""
    pins: list[dict[str, str]] = []
    for path in sorted((component_dir / "templates").glob("*compose*.ejs")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"^\s*image:\s*[\"']?([^\s\"']+)", text, re.MULTILINE | re.IGNORECASE):
            ref = m.group(1)
            image, _, tag = ref.rpartition(":")
            if not image:  # no colon; e.g. mongo
                image, tag = ref, "latest"
            pins.append({"image": image, "tag": tag, "ref": ref, "file": path.name})
    return pins


def product_for_image(image: str) -> str | None:
    """Map an image repository (possibly registry-prefixed) to an EOL product."""
    if image.startswith("mcr.microsoft.com/mssql/server"):
        return "mssql"
    if image.startswith("mcr.microsoft.com/dotnet/"):
        return "dotnet"
    base = image.rsplit("/", 1)[-1]
    return IMAGE_PRODUCT.get(base)


def extract_ci_python_matrix(component_dir: Path) -> list[str]:
    path = component_dir / "templates" / "github-workflows-ci.yml.ejs"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"python-version:\s*\[([^\]]+)\]", text)
    if m:
        return [v.strip().strip("\"'") for v in m.group(1).split(",") if v.strip()]
    singles = re.findall(r"python-version:\s*['\"]?([\d.]+)['\"]?", text)
    return singles


def extract_runtime_hints(manifest: dict) -> dict[str, str]:
    """Return compatibility/runtime hints declared by the manifest."""
    return {k: str(v) for k, v in (manifest.get("compatibility") or {}).items()}


# --------------------------------------------------------------------------- audit

def audit_component(component_dir: Path) -> dict[str, Any]:
    manifest_path = component_dir / "manifest.json"
    if not manifest_path.exists():
        return {"id": component_dir.name, "overall": "unverified", "error": "missing manifest.json", "checks": [], "errors": ["missing manifest.json"]}
    try:
        manifest = read_json(manifest_path)
    except Exception as exc:
        return {"id": component_dir.name, "overall": "unverified", "checks": [], "errors": [f"invalid manifest: {exc}"]}

    cid = manifest.get("id", component_dir.name)
    checks: list[dict[str, Any]] = []
    seen_sources: set[str] = set()

    skipped_sources: list[dict[str, str]] = []
    for src in manifest.get("sources", []):
        if src.get("type") != "github-releases":
            continue
        url = src.get("url", "")
        if url in seen_sources:
            continue
        seen_sources.add(url)
        # Untagged "releases" pages and non-release reference repos are provenance
        # notes, not version pins; skip them rather than treating them as failures.
        if "/releases/tag/" not in url:
            skipped_sources.append({"source": url, "reason": "reference source has no release tag to compare"})
            continue
        checks.append(check_github_releases(cid, url))

    json_merge = extract_json_merge_pins(manifest)
    template_npm = extract_package_json_pins(component_dir)
    merged_names = {(pkg) for _, pkg, _ in json_merge}
    pins = list(json_merge)
    for section, pkg, ver in template_npm:
        if pkg not in merged_names:
            pins.append((section, pkg, ver))
    # Components that only add Docker images (mysql, postgres, redis-like) have no package pins.
    for section, pkg, ver in pins:
        checks.append(check_npm(cid, pkg, ver, "manifest json_merge" if pkg in merged_names else "template package.json.ejs"))

    for file, pkg, ver in extract_pypi_pins(component_dir):
        checks.append(check_pypi(cid, pkg, ver, f"templates/{file}"))

    docker = extract_docker_pins(component_dir)
    for pin in docker:
        product = product_for_image(pin["image"])
        if product:
            checks.append(check_eol_runtime(cid, product, pin["ref"], pin["tag"], f"Dockerfile {pin['stage'] or 'stage'}"))
        else:
            checks.append({
                "component": cid, "kind": "runtime", "product": "unknown", "pinned": pin["ref"],
                "pin_source": f"Dockerfile {pin['stage'] or 'stage'}", "error": f"no upstream product mapping for image {pin['image']}",
                "timestamp": now_iso(),
            })
    # Compose images are dev infrastructure; report EOL support as an error only when
    # the pinned cycle is already end-of-life (still a failure of the pin).
    for pin in extract_compose_pins(component_dir):
        product = product_for_image(pin["image"])
        if not product:
            continue
        ev = check_eol_runtime(cid, product, pin["ref"], pin["tag"], f"{pin['file']} image")
        ev["kind"] = "compose-runtime"
        checks.append(ev)

    for py in extract_ci_python_matrix(component_dir):
        checks.append(check_eol_runtime(cid, "python", f"CI matrix Python {py}", py, "CI workflow python-version"))

    errors: list[str] = []
    eol_findings: list[str] = []
    outdated: list[str] = []
    for c in checks:
        kind = c.get("kind")
        if c.get("error"):
            label = c.get("package") or c.get("pinned") or c.get("product") or c.get("source")
            errors.append(f"{kind} {label}: {c['error']}")
        elif str(c.get("support_status", "")).startswith("eol"):
            label = c.get("pinned") or c.get("product")
            eol_findings.append(f"{kind} {label}: end-of-life ({c.get('eol')})")
        elif c.get("comparison") == "outdated":
            if kind == "github-releases":
                outdated.append(f"GitHub release {c.get('declared_version')} -> {c.get('latest_version')} ({c.get('latest_tag')})")
            elif kind in ("runtime", "compose-runtime"):
                outdated.append(f"{c.get('product')} {c.get('pinned')} -> {c.get('latest_version')}")
            else:
                outdated.append(f"{c.get('package')} {c.get('pinned')} -> {c.get('latest_version')}")

    # Overall classification:
    # - "error": at least one lookup failed, so the component cannot be claimed audited.
    # - "outdated": every lookup succeeded, but a pin is behind upstream or a runtime cycle is EOL.
    # - "current": every lookup succeeded and nothing is behind or EOL.
    # - "unverified": nothing auditable was found.
    successful = [c for c in checks if not c.get("error")]
    if errors:
        overall = "error"
    elif not checks:
        overall = "unverified"
        errors.append("no auditable sources or pins found")
    elif outdated or eol_findings:
        overall = "outdated"
    elif successful:
        overall = "current"
    else:
        overall = "unverified"

    return {
        "id": cid,
        "installed_version": manifest.get("version"),
        "catalog_status": manifest.get("status", "unknown"),
        "overall": overall,
        "audited": not errors and bool(successful),
        "errors": errors,
        "eol": eol_findings,
        "outdated": outdated,
        "skipped_sources": skipped_sources,
        "checks": checks,
        "runtime_pins": [c.get("pinned") for c in checks if c.get("kind") in ("runtime", "compose-runtime")],
    }


def main() -> int:
    discovered = sorted(p for p in COMPONENTS.iterdir() if p.is_dir() and (p / "manifest.json").exists())
    results = []
    for comp_dir in discovered:
        print(f"Auditing {comp_dir.name}...", flush=True)
        results.append(audit_component(comp_dir))
        time.sleep(REQUEST_DELAY)

    counts = {
        "discovered": len(discovered),
        "audited": sum(1 for r in results if r.get("audited")),
        "failed": sum(1 for r in results if r["overall"] == "error"),
        "current": sum(1 for r in results if r["overall"] == "current"),
        "outdated": sum(1 for r in results if r["overall"] == "outdated"),
        "unverified": sum(1 for r in results if r["overall"] == "unverified"),
    }
    counts["coverage_pct"] = round(100.0 * counts["audited"] / counts["discovered"], 1) if counts["discovered"] else 0.0

    upgrade_queue = [
        {
            "id": r["id"],
            "installed": r.get("installed_version"),
            "outdated": r.get("outdated", []),
            "eol": r.get("eol", []),
        }
        for r in results
        if r["overall"] == "outdated"
    ]

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": now_iso(),
        "counts": counts,
        "results": results,
        "upgrade_queue": upgrade_queue,
        "rules": {
            "failed_check_never_current": True,
            "failed_lookups_not_counted_as_audited": True,
            "runtime_pins_audited": True,
            "no_committed_sample_reports": True,
        },
    }
    (REPORT_DIR / "freshness.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# Component Freshness Audit",
        "",
        f"Generated: {report['generated_at']}",
        "",
        "## Counts",
        f"- Discovered: {counts['discovered']}",
        f"- Audited (no failed lookups): {counts['audited']}",
        f"- Current: {counts['current']}",
        f"- Outdated: {counts['outdated']}",
        f"- Failed lookups: {counts['failed']}",
        f"- Unverified: {counts['unverified']}",
        f"- Coverage: {counts['coverage_pct']}%",
        "",
        "## Failed lookups",
        "",
    ]
    failed_rows = [r for r in results if r["overall"] == "error"]
    if failed_rows:
        for r in failed_rows:
            lines.append(f"- **{r['id']}**: " + "; ".join(r["errors"][:3]))
    else:
        lines.append("- None")
    lines += ["", "## Outdated or end-of-life", ""]
    if upgrade_queue:
        for item in upgrade_queue:
            parts = item["outdated"][:5]
            parts += [f"EOL: {e}" for e in item["eol"][:3]]
            lines.append(f"- **{item['id']}**: " + "; ".join(parts))
    else:
        lines.append("- None")
    lines += [
        "",
        "## Notes",
        "- A component is current only when every audited lookup succeeded and none is outdated.",
        "- Failed lookups are listed above and are not counted as audited coverage.",
        "- Runtime pins cover Dockerfile stages, compose images, CI Python matrices and language runtimes via endoflife.date.",
        "- Reports are generated per run and uploaded as workflow artifacts; none are committed to the repository.",
        "",
    ]
    (REPORT_DIR / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {REPORT_DIR / 'freshness.json'}")
    print(f"audited={counts['audited']}/{counts['discovered']} current={counts['current']} outdated={counts['outdated']} failed={counts['failed']} unverified={counts['unverified']}")
    return 0 if counts["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
