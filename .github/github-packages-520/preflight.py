"""GitHub REST API verification for pinned v5.2.0 tag and GitHub Packages preflight."""

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from manifest import (
    EXPECTED_COMMIT_SHA,
    EXPECTED_OWNER,
    EXPECTED_REPOSITORY,
    EXPECTED_TAG,
    EXPECTED_TAG_SHA,
    EXPECTED_VERSION,
    GROUP_ID,
    PUBLISH_ORDER,
    VerificationError,
    load_kotlin_manifest,
)

DEFAULT_API_BASE = "https://api.github.com"
NEXT_LINK_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
MAX_PAGES = 100
HTTP_TIMEOUT_SECONDS = 30


class PreflightError(VerificationError):
    pass


def _same_origin(url_a, url_b):
    a = urllib.parse.urlsplit(url_a)
    b = urllib.parse.urlsplit(url_b)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


class _NoCrossHostAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and not _same_origin(req.full_url, next_req.full_url):
            next_req.remove_header("Authorization")
        return next_req


def _api_get(url, token):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "event-store-adapter-kotlin-gh-packages-520",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    request = urllib.request.Request(url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoCrossHostAuthRedirect())
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as err:
        try:
            body = err.read()
            headers = dict(err.headers.items())
            code = err.code
        finally:
            err.close()
        return code, headers, body
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise PreflightError(f"HTTP request failed for {url}: {err}") from err


def _parse_json(body, context):
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise PreflightError(f"invalid JSON from {context}: {err}") from err


def _next_link(headers, api_base):
    for key, value in headers.items():
        if key.lower() != "link":
            continue
        match = NEXT_LINK_RE.search(value)
        if match:
            target = match.group(1)
            if not _same_origin(target, api_base):
                raise PreflightError(f"refusing cross-origin pagination link: {target}")
            return target
    return None


def _paginate_list(initial_url, token, api_base, context):
    items = []
    seen_urls = set()
    url = initial_url
    for _ in range(MAX_PAGES):
        if url in seen_urls:
            raise PreflightError(f"pagination loop detected for {context}: {url}")
        seen_urls.add(url)
        status, headers, body = _api_get(url, token)
        if status != 200:
            raise PreflightError(f"{context} returned HTTP {status} (expected 200)")
        payload = _parse_json(body, context)
        if not isinstance(payload, list):
            raise PreflightError(
                f"{context} expected JSON array, got {type(payload).__name__}"
            )
        items.extend(payload)
        url = _next_link(headers, api_base)
        if url is None:
            return items
    raise PreflightError(f"pagination exceeded {MAX_PAGES} pages for {context}")


def _git_rev_parse(repo_dir, rev):
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", rev],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PreflightError(f"git rev-parse failed for {rev}: {result.stderr.strip()}")
    return result.stdout.strip()


def verify_source(
    repository, repo_dir, manifest_path, token, api_base=DEFAULT_API_BASE
):
    """Verify repository, manifest digest, and REST + local git resolution of annotated tag v5.2.0."""
    if repository != EXPECTED_REPOSITORY:
        raise PreflightError(
            f"repository mismatch: expected {EXPECTED_REPOSITORY}, got {repository}"
        )
    if not token:
        raise PreflightError("GitHub token is required for source verification")
    load_kotlin_manifest(manifest_path)

    base = api_base.rstrip("/")
    ref_url = f"{base}/repos/{EXPECTED_REPOSITORY}/git/ref/tags/{EXPECTED_TAG}"
    status, _, body = _api_get(ref_url, token)
    if status != 200:
        raise PreflightError(f"REST tag ref lookup failed with HTTP {status}")
    ref_obj = _parse_json(body, ref_url).get("object")
    if (
        not isinstance(ref_obj, dict)
        or ref_obj.get("type") != "tag"
        or ref_obj.get("sha") != EXPECTED_TAG_SHA
    ):
        raise PreflightError(
            f"unexpected tag ref object for {EXPECTED_TAG}: {ref_obj!r}"
        )

    tag_url = f"{base}/repos/{EXPECTED_REPOSITORY}/git/tags/{EXPECTED_TAG_SHA}"
    status, _, body = _api_get(tag_url, token)
    if status != 200:
        raise PreflightError(f"REST annotated tag lookup failed with HTTP {status}")
    tag_obj = _parse_json(body, tag_url).get("object")
    if (
        not isinstance(tag_obj, dict)
        or tag_obj.get("type") != "commit"
        or tag_obj.get("sha") != EXPECTED_COMMIT_SHA
    ):
        raise PreflightError(
            f"unexpected tag target commit for {EXPECTED_TAG}: {tag_obj!r}"
        )

    local_tag = _git_rev_parse(repo_dir, f"refs/tags/{EXPECTED_TAG}")
    if local_tag != EXPECTED_TAG_SHA:
        raise PreflightError(
            f"local tag SHA mismatch: expected {EXPECTED_TAG_SHA}, got {local_tag}"
        )
    local_commit = _git_rev_parse(repo_dir, f"refs/tags/{EXPECTED_TAG}^{{commit}}")
    if local_commit != EXPECTED_COMMIT_SHA:
        raise PreflightError(
            f"local tag commit mismatch: expected {EXPECTED_COMMIT_SHA}, got {local_commit}"
        )


def _check_single_package(artifact, listed_names, token, api_base):
    pkg = f"{GROUP_ID}.{artifact}"
    encoded = urllib.parse.quote(pkg, safe="")
    pkg_url = f"{api_base}/users/{EXPECTED_OWNER}/packages/maven/{encoded}"
    versions_url = f"{pkg_url}/versions?per_page=100"
    status, _, body = _api_get(pkg_url, token)
    if status == 404:
        if pkg in listed_names:
            raise PreflightError(
                f"inconsistent state: {pkg} appeared in package list but GET returned 404"
            )
        v_status, _, _ = _api_get(versions_url, token)
        if v_status != 404:
            raise PreflightError(
                f"inconsistent state: {pkg} GET returned 404 but versions returned HTTP {v_status}"
            )
        return "confirmed-absent"
    if status != 200:
        raise PreflightError(f"package lookup for {pkg} returned HTTP {status}")

    meta = _parse_json(body, pkg_url)
    if not isinstance(meta, dict):
        raise PreflightError(f"package metadata for {pkg} is not an object")
    owner_login = (meta.get("owner") or {}).get("login", "")
    repo_full = (meta.get("repository") or {}).get("full_name", "")
    if meta.get("name") != pkg or meta.get("package_type") != "maven":
        raise PreflightError(
            f"unexpected package identity for {pkg}: {meta.get('name')!r}/{meta.get('package_type')!r}"
        )
    if owner_login.lower() != EXPECTED_OWNER.lower():
        raise PreflightError(f"unexpected package owner for {pkg}: {owner_login!r}")
    if repo_full.lower() != EXPECTED_REPOSITORY.lower():
        raise PreflightError(
            f"package {pkg} belongs to unexpected repository: {repo_full!r}"
        )

    versions = _paginate_list(versions_url, token, api_base, f"versions({pkg})")
    names = set()
    for entry in versions:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise PreflightError(f"malformed version entry for {pkg}: {entry!r}")
        names.add(entry["name"])
    return "present" if EXPECTED_VERSION in names else "confirmed-absent"


def run_preflight(repository, manifest_path, token, api_base=DEFAULT_API_BASE):
    """Verify via GitHub Packages REST API that version 5.2.0 is absent for all 6 Kotlin coordinates."""
    if repository != EXPECTED_REPOSITORY:
        raise PreflightError(
            f"repository mismatch: expected {EXPECTED_REPOSITORY}, got {repository}"
        )
    if not token:
        raise PreflightError("GITHUB_TOKEN is required for preflight")
    load_kotlin_manifest(manifest_path)

    base = api_base.rstrip("/")
    list_url = f"{base}/users/{EXPECTED_OWNER}/packages?package_type=maven&per_page=100"
    listed = _paginate_list(list_url, token, base, "list-user-maven-packages")
    listed_names = set()
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise PreflightError(
                f"malformed package entry in user packages list: {item!r}"
            )
        listed_names.add(item["name"])

    states = {}
    for artifact in PUBLISH_ORDER:
        states[artifact] = _check_single_package(artifact, listed_names, token, base)

    present = [artifact for artifact, state in states.items() if state == "present"]
    if present:
        if len(present) == len(PUBLISH_ORDER):
            raise PreflightError(
                f"stop-conflict: version {EXPECTED_VERSION} already exists for all 6 coordinates: {present}"
            )
        absent = [artifact for artifact, state in states.items() if state != "present"]
        raise PreflightError(
            f"stop-partial: version {EXPECTED_VERSION} partially exists; present={present}, absent={absent}"
        )
    return states
