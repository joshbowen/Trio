#!/usr/bin/env python3
"""Write a plain-English "What to Test" note for a Trio TestFlight build.

Runs inside GitHub Actions (see .github/workflows/testflight_notes.yml).

1. Downloads the build-artifacts of a Build Trio run and reads the commit,
   branch, dev version and build number that were actually compiled (from the
   IPA's BuildDetails.plist and Info.plist).
2. Finds the previous successful build's artifact and reads its commit, so the
   note lists what changed since the build before.
3. Lists merged pull requests (by title) and direct commits between the two
   commits, skipping CI version bumps and merge noise, and flags Omnipod,
   Dexcom and settings changes.
4. Unless DRY_RUN=true, sets the build's What to Test text through the
   App Store Connect API using the repo's existing FASTLANE_* secrets.

Environment:
  GH_TOKEN            token for the GitHub API (github.token is enough)
  REPO                owner/repo of the fork (github.repository)
  UPSTREAM_REPO       default nightscout/Trio (pull request titles live there)
  RUN_ID              Build Trio run whose artifact to describe (optional)
  BUILD_NUMBER        describe this TestFlight build number instead (optional)
  PREV_SHA            override the previous build's commit (optional)
  DRY_RUN             "true" to only print the note
  FASTLANE_KEY_ID, FASTLANE_ISSUER_ID, FASTLANE_KEY   App Store Connect API key
  TEAMID              used only to fill the bundle identifier, if needed
"""
import base64
import io
import json
import os
import plistlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

GH = "https://api.github.com"
ASC = "https://api.appstoreconnect.apple.com"
REPO = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY", "")
UPSTREAM = os.environ.get("UPSTREAM_REPO", "nightscout/Trio")
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
MAX_LEN = 3900  # TestFlight limit is 4000 characters


def log(msg):
    print(msg, flush=True)


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Artifact downloads redirect to blob storage, which rejects GitHub's auth header."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_NoAuthRedirect)


def gh_get(path, raw=False):
    url = path if path.startswith("http") else GH + path
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "trio-testflight-notes",
    }
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(url, headers=headers)
    with _OPENER.open(req, timeout=180) as r:
        data = r.read()
    return data if raw else json.loads(data)


def gh_paged(path):
    out = []
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        chunk = gh_get(f"{path}{sep}per_page=100&page={page}")
        out.extend(chunk)
        if len(chunk) < 100:
            return out
        page += 1


def artifact_info(artifact):
    """Return dict(sha, branch, dev_version, build) from a build-artifacts zip."""
    data = gh_get(f"/repos/{REPO}/actions/artifacts/{artifact['id']}/zip", raw=True)
    outer = zipfile.ZipFile(io.BytesIO(data))
    ipa_name = next(n for n in outer.namelist() if n.endswith(".ipa"))
    ipa = zipfile.ZipFile(io.BytesIO(outer.read(ipa_name)))
    info = plistlib.loads(ipa.read("Payload/Trio.app/Info.plist"))
    details = plistlib.loads(ipa.read("Payload/Trio.app/BuildDetails.plist"))
    return {
        "sha": details.get("com-trio-commit-sha", ""),
        "branch": details.get("com-trio-branch", ""),
        "dev_version": info.get("AppDevVersion") or info.get("CFBundleShortVersionString", ""),
        "build": str(info.get("CFBundleVersion", "")),
        "artifact_created": artifact.get("created_at", ""),
        "run_id": artifact.get("workflow_run", {}).get("id"),
    }


def list_build_artifacts():
    arts = []
    page = 1
    while True:
        res = gh_get(f"/repos/{REPO}/actions/artifacts?per_page=100&page={page}")
        chunk = res.get("artifacts", [])
        arts.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    arts = [a for a in arts if a["name"] == "build-artifacts" and not a.get("expired")]
    arts.sort(key=lambda a: a["created_at"], reverse=True)
    return arts


def pick_artifacts():
    arts = list_build_artifacts()
    if not arts:
        sys.exit("No build-artifacts found in this repository.")
    run_id = os.environ.get("RUN_ID", "").strip()
    build_number = os.environ.get("BUILD_NUMBER", "").strip()
    infos = {}

    def info(a):
        if a["id"] not in infos:
            infos[a["id"]] = artifact_info(a)
        return infos[a["id"]]

    target = None
    if run_id:
        target = next((a for a in arts if str(a.get("workflow_run", {}).get("id")) == run_id), None)
        if target is None:
            log(f"Run {run_id} has no build artifact (build skipped or failed); nothing to do.")
            sys.exit(0)
    elif build_number:
        for a in arts:
            if info(a)["build"] == build_number:
                target = a
                break
        if target is None:
            sys.exit(f"No build artifact found for TestFlight build {build_number}.")
    else:
        target = arts[0]

    cur = info(target)
    prev = None
    for a in arts:
        if a["created_at"] < target["created_at"]:
            cand = info(a)
            if cand["build"] != cur["build"]:
                prev = cand
                break
    return cur, prev


def full_sha(short):
    return gh_get(f"/repos/{REPO}/commits/{short}")["sha"]


def compare_commits(base, head):
    commits = []
    page = 1
    while True:
        res = gh_get(f"/repos/{REPO}/compare/{base}...{head}?per_page=100&page={page}")
        chunk = res.get("commits", [])
        commits.extend(chunk)
        if len(chunk) < 100:
            return commits
        page += 1


NOISE = [
    re.compile(r"^CI: Bump APP_DEV_VERSION", re.I),
    re.compile(r"^Merge branch ", re.I),
    re.compile(r"^Merge remote-tracking branch", re.I),
    re.compile(r"^Merge pull request #\d+ from [^/]+/(dev|main)$", re.I),
]
PR_MERGE = re.compile(r"^Merge pull request #(\d+)")
# PR descriptions that say the change only affects automated tests.
TEST_ONLY_HINT = re.compile(
    r"(the app does not pass|test(s)? (container|isolation)|"
    r"only (affects|changes) (the )?(unit )?tests|does not affect the app|no change to the app)",
    re.I,
)
PR_SQUASH = re.compile(r"\(#(\d+)\)\s*$")
FORK_ONLY = (
    ".github/workflows/daily_dev_build.yml",
    ".github/workflows/testflight_notes.yml",
    ".github/scripts/testflight_notes.py",
)


def pr_info(number):
    for repo in (UPSTREAM, REPO):
        try:
            pr = gh_get(f"/repos/{repo}/pulls/{number}")
        except urllib.error.HTTPError:
            continue
        try:
            files = [f["filename"] for f in gh_paged(f"/repos/{repo}/pulls/{number}/files")]
        except urllib.error.HTTPError:
            files = []
        try:
            commits = [c["sha"] for c in gh_paged(f"/repos/{repo}/pulls/{number}/commits")]
        except urllib.error.HTTPError:
            commits = []
        return {
            "number": number,
            "title": (pr.get("title") or "").strip(),
            "body": pr.get("body") or "",
            "files": files,
            "commits": commits,
        }
    return None


def clean_title(title):
    t = re.sub(r"\s*\(#\d+\)\s*$", "", title).strip()
    t = re.sub(r"^(feat|fix|test|chore|refactor|ci|docs|perf|build|style)(\([^)]*\))?!?:\s*", "", t, flags=re.I)
    return t[:1].upper() + t[1:] if t else title


def is_test_or_ci_only(files):
    if not files:
        return False
    for f in files:
        if f.startswith(("TrioTests/", ".github/", "fastlane/", "scripts/", "docs/")):
            continue
        if "Tests/" in f or f.endswith("Tests.swift") or f.lower().endswith(".md"):
            continue
        return False
    return True


def summarize(base_sha, head_sha):
    commits = compare_commits(base_sha, head_sha)
    order = {c["sha"]: i for i, c in enumerate(commits)}
    items = []  # (order, text, context, files)
    covered = set()
    prs_seen = set()

    for c in commits:
        msg = c["commit"]["message"].split("\n")[0]
        m = PR_MERGE.match(msg)
        if m and len(c.get("parents", [])) > 1:
            n = int(m.group(1))
            if n in prs_seen:
                continue
            prs_seen.add(n)
            pr = pr_info(n)
            if pr is None:
                items.append((order[c["sha"]], clean_title(msg), msg, []))
                continue
            covered.update(pr["commits"])
            items.append((order[c["sha"]], f"{clean_title(pr['title'])} (PR #{n})",
                          pr["title"] + "\n" + pr["body"], pr["files"]))

    for c in commits:
        if c["sha"] in covered or len(c.get("parents", [])) > 1:
            continue
        msg = c["commit"]["message"].split("\n")[0].strip()
        if any(p.search(msg) for p in NOISE):
            continue
        m = PR_SQUASH.search(msg)
        if m and int(m.group(1)) in prs_seen:
            continue
        try:
            cf = [f["filename"] for f in gh_get(f"/repos/{REPO}/commits/{c['sha']}").get("files", [])]
        except urllib.error.HTTPError:
            cf = []
        if cf and all(f in FORK_ONLY for f in cf):
            continue
        label = clean_title(msg)
        if m:
            label += f" (PR #{m.group(1)})"
        items.append((order[c["sha"]], label, c["commit"]["message"], cf))

    items.sort(key=lambda x: x[0])
    lines = []
    flags = []
    for _, text, context, fl in items:
        note = text
        if is_test_or_ci_only(fl) or TEST_ONLY_HINT.search(context):
            note += " [test fix only, no change in the app]"
        lines.append("\u2022 " + note)
        hay = (context + "\n" + "\n".join(fl)).lower()
        hits = []
        if "omnipod" in hay:
            hits.append("Omnipod")
        if "dexcom" in hay or re.search(r"\bg[67]\b", hay):
            hits.append("Dexcom")
        if "setting" in hay:
            hits.append("settings")
        if hits:
            flags.append(f"\u2022 {text}: mentions {', '.join(hits)}")
    return lines, flags


def build_note(cur, prev):
    head = f"{cur['branch'] or 'dev'} {cur['dev_version']} ({cur['sha']})"
    prev_override = os.environ.get("PREV_SHA", "").strip()
    prev_sha = prev_override or (prev["sha"] if prev else "")
    prev_ver = "" if prev_override else (prev["dev_version"] if prev else "")
    if not prev_sha:
        return head + ".\n(No earlier build found to compare against.)"
    base_full = full_sha(prev_sha)
    head_full = full_sha(cur["sha"])
    if base_full == head_full:
        return f"{head}.\nRefresh build: same code as the previous build" + (f" ({prev_ver})." if prev_ver else ".")
    lines, flags = summarize(base_full, head_full)
    if not prev_ver:
        try:
            cfg = base64.b64decode(gh_get(f"/repos/{REPO}/contents/Config.xcconfig?ref={base_full}")["content"]).decode()
            m = re.search(r"^APP_DEV_VERSION\s*=\s*(\S+)", cfg, re.M)
            prev_ver = m.group(1) if m else ""
        except Exception:
            prev_ver = ""
    since = f"Changes since {prev_ver}" if prev_ver else f"Changes since {prev_sha}"
    if not lines:
        body = f"{since}: no app changes (only version bumps or build setup)."
    else:
        body = f"{since}:\n" + "\n".join(lines)
    text = f"{head}. {body}"
    if flags:
        text += "\n\nWorth a look for your setup:\n" + "\n".join(flags)
    if len(text) > MAX_LEN:
        text = text[: MAX_LEN - 20].rstrip() + "\n\u2026 (truncated)"
    return text


# ---------- App Store Connect ----------

def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def asc_token():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key_id = os.environ["FASTLANE_KEY_ID"].strip()
    issuer = os.environ["FASTLANE_ISSUER_ID"].strip()
    pem = os.environ["FASTLANE_KEY"].strip()
    if "BEGIN" not in pem:
        pem = base64.b64decode(pem).decode()
    pem = pem.replace("\\n", "\n")
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    now = int(time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {"iss": issuer, "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"}
    signing_input = b64url(json.dumps(header).encode()) + "." + b64url(json.dumps(payload).encode())
    der = key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return signing_input + "." + b64url(sig)


def asc(method, path, token, body=None):
    url = path if path.startswith("http") else ASC + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        sys.exit(f"App Store Connect {method} {path} failed: {e.code} {e.read().decode()[:500]}")
    return json.loads(raw) if raw else {}


def bundle_id():
    try:
        content = base64.b64decode(gh_get(f"/repos/{REPO}/contents/Config.xcconfig?ref=dev")["content"]).decode()
        for line in content.splitlines():
            if line.strip().startswith("BUNDLE_IDENTIFIER"):
                val = line.split("=", 1)[1].strip()
                team = os.environ.get("TEAMID", "").strip()
                return val.replace("$(DEVELOPMENT_TEAM)", team)
    except Exception as e:
        log(f"Could not read bundle id: {e}")
    return None


def set_whats_new(build_number, text):
    token = asc_token()
    bid = bundle_id()
    log(f"Bundle id: {bid}")
    apps = asc("GET", "/v1/apps?limit=50", token).get("data", [])
    app = None
    if bid and "$" not in bid:
        app = next((a for a in apps if a["attributes"].get("bundleId") == bid), None)
    if app is None:
        trio = [a for a in apps if "trio" in (a["attributes"].get("bundleId") or "").lower()
                or "trio" in (a["attributes"].get("name") or "").lower()]
        if len(trio) == 1:
            app = trio[0]
    if app is None:
        sys.exit("Could not identify the App Store Connect app for this build.")
    log(f"App: {app['attributes'].get('name')} ({app['attributes'].get('bundleId')})")
    builds = asc("GET", "/v1/builds?" + urllib.parse.urlencode({
        "filter[app]": app["id"], "filter[version]": build_number, "limit": 10}), token)
    if not builds.get("data"):
        sys.exit(f"Build {build_number} not found in App Store Connect.")
    build = builds["data"][0]
    locs = asc("GET", f"/v1/builds/{build['id']}/betaBuildLocalizations", token).get("data", [])
    if locs:
        for loc in locs:
            asc("PATCH", f"/v1/betaBuildLocalizations/{loc['id']}", token, {
                "data": {"type": "betaBuildLocalizations", "id": loc["id"], "attributes": {"whatsNew": text}}})
            log(f"Updated What to Test ({loc['attributes'].get('locale')}) for build {build_number}.")
    else:
        asc("POST", "/v1/betaBuildLocalizations", token, {
            "data": {"type": "betaBuildLocalizations", "attributes": {"locale": "en-US", "whatsNew": text},
                     "relationships": {"build": {"data": {"type": "builds", "id": build["id"]}}}}})
        log(f"Created What to Test (en-US) for build {build_number}.")
    for loc in asc("GET", f"/v1/builds/{build['id']}/betaBuildLocalizations", token).get("data", []):
        log(f"Read-back ({loc['attributes'].get('locale')}):\n{loc['attributes'].get('whatsNew')}")


def main():
    cur, prev = pick_artifacts()
    log(f"Current build: {cur}")
    log(f"Previous build: {prev}")
    note = build_note(cur, prev)
    log("---- What to Test ----")
    log(note)
    log("----------------------")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"### What to Test for build {cur['build']}\n\n```\n{note}\n```\n")
    if DRY_RUN:
        log("DRY_RUN=true: App Store Connect not changed.")
        return
    set_whats_new(cur["build"], note)


if __name__ == "__main__":
    main()
