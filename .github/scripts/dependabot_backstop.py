#!/usr/bin/env python3
"""Dependabot backstops: 14-day release-age gate and plain-English PR summary.

Standard library only. Reads untrusted PR data as data, never as shell input.

  age-gate  Fail routine bumps whose new versions are under 14 days old; let
            advisory-confirmed security fixes through with a warning; hard-fail
            if a proposed version is affected by a CVE in CISA's KEV catalog.
  summary   Post or update one plain-English comment on the PR.

Inputs come from environment variables set by the workflow:
  BASE_SHA, HEAD_SHA, GITHUB_REPOSITORY, PR_NUMBER, GITHUB_TOKEN (summary only).
"""
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

MIN_AGE_DAYS = 14
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
OSV_URL = "https://api.osv.dev/v1/query"
MARKER = "<!-- dependabot-plain-english-summary -->"
UA = {"User-Agent": "dependabot-backstop/1.0"}

_cache = {}


def http_json(url, data=None, headers=None, method=None):
    key = (url, json.dumps(data, sort_keys=True) if data is not None else None, method)
    if method in (None, "GET") and data is None and key in _cache:
        return _cache[key]
    body = json.dumps(data).encode() if data is not None else None
    hdrs = dict(UA)
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        out = json.loads(resp.read().decode() or "null")
    if method in (None, "GET") and data is None:
        _cache[key] = out
    return out


# ---------------------------------------------------------------- lockfiles

def norm_py(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_package_lock(text):
    out = {}
    data = json.loads(text)
    pkgs = data.get("packages")
    if isinstance(pkgs, dict):
        for key, meta in pkgs.items():
            if not key or "node_modules/" not in key or not isinstance(meta, dict):
                continue
            if meta.get("link") or not meta.get("version"):
                continue
            name = meta.get("name") or key.rsplit("node_modules/", 1)[1]
            out.setdefault(("npm", name), set()).add(meta["version"])
        return out

    def walk(deps):
        for name, meta in (deps or {}).items():
            if isinstance(meta, dict) and meta.get("version"):
                out.setdefault(("npm", name), set()).add(meta["version"])
                walk(meta.get("dependencies"))

    walk(data.get("dependencies"))
    return out


_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-+]+)?$")


def parse_pnpm_lock(text):
    out = {}
    in_pkgs = False
    for line in text.splitlines():
        if line and not line.startswith(" "):
            in_pkgs = line.rstrip() == "packages:"
            continue
        if not in_pkgs:
            continue
        m = re.match(r"^  (['\"]?)(/?[^\s'\"].*?)\1:\s*$", line)
        if not m:
            continue
        key = m.group(2).lstrip("/")
        key = key.split("(", 1)[0]
        name = version = None
        at = key.rfind("@")
        if at > 0:
            name, version = key[:at], key[at + 1:]
        else:  # lockfile v5: name/version
            parts = key.rsplit("/", 1)
            if len(parts) == 2:
                name, version = parts
        if name and version and _SEMVER.match(version):
            out.setdefault(("npm", name), set()).add(version)
    return out


def parse_uv_lock(text):
    out = {}
    data = tomllib.loads(text)
    for pkg in data.get("package", []):
        src = pkg.get("source") or {}
        if not isinstance(src, dict) or "registry" not in src:
            continue
        if pkg.get("name") and pkg.get("version"):
            out.setdefault(("PyPI", norm_py(pkg["name"])), set()).add(pkg["version"])
    return out


_REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)(?:\[[^\]]*\])?\s*===?\s*([^\s;#\\,]+)")


def parse_requirements(text):
    out = {}
    for line in text.splitlines():
        m = _REQ.match(line)
        if m:
            out.setdefault(("PyPI", norm_py(m.group(1))), set()).add(m.group(2))
    return out


def parse_package_json(text):
    """Only used when a package.json changes without a lockfile next to it."""
    out = {}
    data = json.loads(text)
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in (data.get(section) or {}).items():
            if not isinstance(spec, str):
                continue
            v = re.sub(r"^[\^~>=v\s]+", "", spec.strip())
            if _SEMVER.match(v):
                out.setdefault(("npm", name), set()).add(v)
    return out


def parse_pyproject(text):
    out = {}
    data = tomllib.loads(text)
    specs = list((data.get("project") or {}).get("dependencies") or [])
    for group in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
        specs.extend(group)
    for group in (data.get("dependency-groups") or {}).values():
        specs.extend(s for s in group if isinstance(s, str))
    for spec in specs:
        m = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)(?:\[[^\]]*\])?\s*(?:==|>=|~=)\s*([0-9][^\s,;]*)", spec)
        if m:
            out.setdefault(("PyPI", norm_py(m.group(1))), set()).add(m.group(2))
    return out


def parser_for(path):
    base = path.rsplit("/", 1)[-1]
    if base in ("package-lock.json", "npm-shrinkwrap.json"):
        return parse_package_lock
    if base == "pnpm-lock.yaml":
        return parse_pnpm_lock
    if base == "uv.lock":
        return parse_uv_lock
    if re.match(r"^requirements.*\.(txt|lock)$", base):
        return parse_requirements
    if base == "package.json":
        return parse_package_json
    if base == "pyproject.toml":
        return parse_pyproject
    return None


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def file_at(sha, path):
    r = git("show", f"{sha}:{path}")
    return r.stdout if r.returncode == 0 else None


def changed_versions(base, head):
    """Return {(ecosystem, name): {"old": set, "new": set}} for versions added in head."""
    r = git("diff", "--name-only", base, head)
    if r.returncode != 0:
        raise RuntimeError("git diff failed: " + r.stderr.strip())
    files = [f for f in r.stdout.splitlines() if parser_for(f)]
    dirs_with_lock = {f.rsplit("/", 1)[0] if "/" in f else "" for f in files
                      if parser_for(f) not in (parse_package_json, parse_pyproject)}
    changes = {}
    for path in files:
        parse = parser_for(path)
        d = path.rsplit("/", 1)[0] if "/" in path else ""
        if parse in (parse_package_json, parse_pyproject) and d in dirs_with_lock:
            continue  # the lockfile next to it is the better source
        old_t, new_t = file_at(base, path), file_at(head, path)
        try:
            old = parse(old_t) if old_t else {}
            new = parse(new_t) if new_t else {}
        except Exception as exc:  # malformed file: surface, don't guess
            raise RuntimeError(f"could not parse {path}: {exc}")
        for key, versions in new.items():
            added = versions - old.get(key, set())
            if added:
                entry = changes.setdefault(key, {"old": set(), "new": set(), "files": set()})
                entry["old"] |= old.get(key, set())
                entry["new"] |= added
                entry["files"].add(path)
    return changes


# ---------------------------------------------------------------- lookups

def publish_time(eco, name, version):
    if eco == "npm":
        doc = http_json("https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@").replace("/", "%2f"))
        t = (doc.get("time") or {}).get(version)
        return datetime.fromisoformat(t.replace("Z", "+00:00")) if t else None
    doc = http_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json")
    times = [u.get("upload_time_iso_8601") for u in doc.get("urls") or [] if u.get("upload_time_iso_8601")]
    return min(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times) if times else None


def osv_vulns(eco, name, version):
    res = http_json(OSV_URL, data={"package": {"name": name, "ecosystem": eco}, "version": version})
    vulns = list((res or {}).get("vulns") or [])
    token = (res or {}).get("next_page_token")
    while token:
        res = http_json(OSV_URL, data={"package": {"name": name, "ecosystem": eco}, "version": version, "page_token": token})
        vulns += (res or {}).get("vulns") or []
        token = (res or {}).get("next_page_token")
    return {v["id"]: v for v in vulns}


def cves(vuln):
    ids = [vuln.get("id", "")] + list(vuln.get("aliases") or [])
    return {i for i in ids if i.startswith("CVE-")}


def severity(vuln):
    s = ((vuln.get("database_specific") or {}).get("severity") or "").upper()
    return {"MODERATE": "MEDIUM"}.get(s, s) or "UNRATED"


def advisory_link(vuln):
    ids = [vuln.get("id", "")] + list(vuln.get("aliases") or [])
    ghsa = next((i for i in ids if i.startswith("GHSA-")), None)
    if ghsa:
        return f"https://github.com/advisories/{ghsa}"
    return f"https://osv.dev/vulnerability/{vuln.get('id')}"


def load_kev():
    data = http_json(KEV_URL)
    return {v["cveID"] for v in data.get("vulnerabilities", []) if v.get("cveID")}


def analyse(base, head, now=None, kev=None):
    now = now or datetime.now(timezone.utc)
    kev = load_kev() if kev is None else kev
    results = []
    for (eco, name), ch in sorted(changed_versions(base, head).items()):
        old_vulns = {}
        for v in ch["old"]:
            old_vulns.update(osv_vulns(eco, name, v))
        for ver in sorted(ch["new"]):
            new_vulns = osv_vulns(eco, name, ver)
            fixed = {k: v for k, v in old_vulns.items() if k not in new_vulns}
            kev_hits = sorted(c for v in new_vulns.values() for c in cves(v) if c in kev)
            try:
                published = publish_time(eco, name, ver)
            except (urllib.error.URLError, ValueError, KeyError) as exc:
                published = None
                print(f"::notice::could not read publish time for {name} {ver}: {exc}")
            age = (now - published).total_seconds() / 86400 if published else None
            results.append({
                "ecosystem": eco, "name": name, "old": sorted(ch["old"]), "new": ver,
                "files": sorted(ch["files"]), "published": published.isoformat() if published else None,
                "age_days": round(age, 1) if age is not None else None,
                "fixed": [{"id": k, "link": advisory_link(v), "severity": severity(v), "cves": sorted(cves(v)),
                           "summary": (v.get("summary") or "").strip()} for k, v in fixed.items()],
                "still_affected": [{"id": k, "link": advisory_link(v), "severity": severity(v)} for k, v in new_vulns.items()],
                "kev": kev_hits,
            })
    return results


# ---------------------------------------------------------------- age gate

def age_gate(results):
    failures = 0
    if not results:
        print("::notice::No npm or PyPI package versions changed in this PR; nothing to age-check.")
        return 0
    for r in results:
        label = f"{r['name']} {r['new']} ({r['ecosystem']})"
        if r["kev"]:
            print(f"::error::{label} is affected by a CISA Known Exploited Vulnerability: {', '.join(r['kev'])}. Hard block, no bypass.")
            failures += 1
            continue
        security = bool(r["fixed"])
        if r["age_days"] is None:
            if security:
                print(f"::warning::{label}: publish time unknown; allowed because it fixes {', '.join(f['id'] for f in r['fixed'])}.")
            else:
                print(f"::error::{label}: publish time unknown, so the {MIN_AGE_DAYS}-day rule cannot be checked.")
                failures += 1
            continue
        if r["age_days"] < MIN_AGE_DAYS:
            if security:
                print(f"::warning::{label} is {r['age_days']} days old (under {MIN_AGE_DAYS}); allowed because it fixes {', '.join(f['id'] for f in r['fixed'])}.")
            else:
                print(f"::error::{label} is {r['age_days']} days old. Routine bumps must wait {MIN_AGE_DAYS} days after release.")
                failures += 1
        else:
            print(f"{label}: {r['age_days']} days old, OK.")
    return 1 if failures else 0


# ---------------------------------------------------------------- summary

def dependabot_metadata(head):
    """Fallback for ecosystems without registry lookups (docker, github-actions)."""
    msg = git("log", "-1", "--format=%B", head).stdout
    names = re.findall(r"^- dependency-name: (.+)$", msg, re.M)
    return [n.strip().strip("'\"") for n in names]


def risk(results):
    if any(r["kev"] for r in results):
        return "high", "a proposed version is on CISA's known-exploited list"
    sevs = [f["severity"] for r in results for f in r["fixed"]]
    if any(s in ("HIGH", "CRITICAL") for s in sevs):
        return "high", "it fixes a high or critical advisory, so review and merge soon"
    if "MEDIUM" in sevs:
        return "medium", "it fixes a medium-severity advisory"
    if "UNRATED" in sevs:
        return "medium", "it fixes an advisory that has no severity rating yet"
    if sevs:
        return "low", "it fixes a low-severity advisory"
    return "low", "routine version bump with no known security fix"


def summary_text(results, head):
    level, why = risk(results)
    security = any(r["fixed"] for r in results)
    lines = [MARKER, "### What this Dependabot PR does", ""]
    direct = [r for r in results if r["fixed"]] or results
    if direct:
        lines.append("**Package changed:**")
        for r in direct[:15]:
            old = ", ".join(r["old"]) or "not present before"
            age = f", released {r['age_days']} days ago" if r["age_days"] is not None else ""
            lines.append(f"- {r['name']} ({r['ecosystem']}): {old} -> {r['new']}{age}")
        others = len(results) - len(direct[:15])
        if others > 0:
            lines.append(f"- plus {others} other package version(s) that moved with it in the lockfile")
    else:
        names = dependabot_metadata(head)
        lines.append("**Package changed:** " + (", ".join(names) if names else "see the files changed tab"))
    lines += ["", "**Kind of change:** " + ("security fix" if security else "routine version bump"), ""]
    rank = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "UNRATED": 0}
    fixes = {}
    for f in (f for r in results for f in r["fixed"]):
        key = f["link"]  # OSV aliases (PYSEC, GHSA) of one advisory share a link
        if key not in fixes or rank.get(f["severity"], 0) > rank.get(fixes[key]["severity"], 0):
            fixes[key] = f
    if fixes:
        lines.append("**Advisories fixed:**")
        for f in list(fixes.values())[:10]:
            cve = f" ({', '.join(f['cves'])})" if f["cves"] else ""
            lines.append(f"- [{f['id']}]({f['link']}){cve}, severity {f['severity'].lower()}")
    else:
        lines.append("**Advisories fixed:** none found in the OSV database")
    kev = sorted({c for r in results for c in r["kev"]})
    if kev:
        lines += ["", "**Warning:** a proposed version is affected by a CISA known-exploited vulnerability: " + ", ".join(kev)]
    lines += ["", f"**Risk call: {level}** - {why}.", "",
              "_Generated by the Dependabot summary workflow from OSV and registry data. It does not read the PR description._"]
    return "\n".join(lines)


def post_summary(body):
    repo = os.environ["GITHUB_REPOSITORY"]
    pr = os.environ["PR_NUMBER"]
    token = os.environ["GITHUB_TOKEN"]
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    existing = None
    page = 1
    while existing is None:
        comments = http_json(f"{api}/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}", headers=h, method="GET")
        if not comments:
            break
        existing = next((c for c in comments if MARKER in (c.get("body") or "")
                         and (c.get("user") or {}).get("login") == "github-actions[bot]"), None)
        page += 1
    if existing:
        http_json(existing["url"], data={"body": body}, headers=h, method="PATCH")
        print("Updated summary comment", existing["html_url"])
    else:
        c = http_json(f"{api}/repos/{repo}/issues/{pr}/comments", data={"body": body}, headers=h, method="POST")
        print("Posted summary comment", c.get("html_url"))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    base, head = os.environ.get("BASE_SHA"), os.environ.get("HEAD_SHA")
    if mode not in ("age-gate", "summary") or not base or not head:
        print("usage: BASE_SHA=.. HEAD_SHA=.. dependabot_backstop.py age-gate|summary", file=sys.stderr)
        return 2
    try:
        results = analyse(base, head)
    except Exception as exc:
        print(f"::error::Backstop could not finish its checks: {exc}")
        return 1
    if mode == "age-gate":
        return age_gate(results)
    body = summary_text(results, head)
    if os.environ.get("DRY_RUN"):
        print(body)
        return 0
    post_summary(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
