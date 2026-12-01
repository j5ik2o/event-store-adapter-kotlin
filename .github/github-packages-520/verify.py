#!/usr/bin/env python3
"""Fetch and verify the published Kotlin v5.2.0 files from GitHub Packages."""
import argparse
import base64
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

from manifest import (
    EXPECTED_VERSION,
    GROUP_ID,
    GROUP_PATH,
    MAVEN_REGISTRY_URL,
    PUBLISH_ORDER,
    VerificationError,
    load_kotlin_manifest,
    sha256_bytes,
    sha256_file,
)

DEFAULT_HTTP_TIMEOUT_SECONDS = 60
DEFAULT_USER_AGENT = 'event-store-adapter-kotlin-gh-packages-520-verify'
CONSUMER_SETTINGS = "rootProject.name = 'verify-github-packages-520'\n"


class PackagesVerifyError(VerificationError):
    pass


def build_basic_auth(actor, token):
    """Build a Basic auth header value without exposing either secret."""
    if not actor or not token:
        raise PackagesVerifyError('GITHUB_ACTOR and GITHUB_TOKEN are required')
    raw = f'{actor}:{token}'.encode('utf-8')
    return 'Basic ' + base64.b64encode(raw).decode('ascii')


def _same_origin(url_a, url_b):
    a = urllib.parse.urlsplit(url_a)
    b = urllib.parse.urlsplit(url_b)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


class _NoCrossHostAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        next_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if next_req is not None and not _same_origin(req.full_url, next_req.full_url):
            next_req.remove_header('Authorization')
        return next_req


def http_get(url, auth_header, opener=None):
    """GET a URL with the auth header and return (status, body). Never log headers."""
    headers = {'Authorization': auth_header, 'User-Agent': DEFAULT_USER_AGENT}
    request = urllib.request.Request(url, headers=headers, method='GET')
    opener = opener or urllib.request.build_opener(_NoCrossHostAuthRedirect())
    try:
        with opener.open(request, timeout=DEFAULT_HTTP_TIMEOUT_SECONDS) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read()
        finally:
            err.close()
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise PackagesVerifyError(f'HTTP request failed for {url}: {err}') from err


def _local_name(tag):
    return tag.rsplit('}', 1)[-1]


def _child_text(parent, name):
    for child in parent:
        if _local_name(child.tag) == name and child.text and child.text.strip():
            return child.text.strip()
    return ''


def _effective_field(project, name):
    value = _child_text(project, name)
    if value:
        return value
    for child in project:
        if _local_name(child.tag) == 'parent':
            value = _child_text(child, name)
            if value:
                return value
    return ''


def verify_pom_coordinate(data, artifact, version):
    """Require the POM to declare io.github.j5ik2o:<artifact>:<version>."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as err:
        raise PackagesVerifyError(f'invalid POM XML for {artifact}: {err}') from err
    if _local_name(root.tag) != 'project':
        raise PackagesVerifyError(f'POM root is not <project> for {artifact}')
    actual = (
        _effective_field(root, 'groupId'),
        _effective_field(root, 'artifactId'),
        _effective_field(root, 'version'),
    )
    expected = (GROUP_ID, artifact, version)
    if actual != expected:
        raise PackagesVerifyError(f'POM coordinate mismatch for {artifact}: expected {expected}, got {actual}')


def _pom_artifact(rel):
    parts = PurePosixPath(rel).parts
    if len(parts) < 4:
        raise PackagesVerifyError(f'unexpected POM path: {rel}')
    return parts[-3], parts[-2]


def fetch_payload(manifest_path, dest_dir, base_url, auth_header, opener=None):
    """Fetch every manifest file from GitHub Packages and verify hash and POM."""
    expected = load_kotlin_manifest(manifest_path)
    root = Path(dest_dir)
    root.mkdir(parents=True, exist_ok=True)
    base = base_url.rstrip('/')
    for rel in sorted(expected):
        status, body = http_get(f'{base}/{rel}', auth_header, opener)
        if status != 200:
            raise PackagesVerifyError(f'HTTP {status} for {rel} (expected 200)')
        actual = sha256_bytes(body)
        if actual != expected[rel]:
            raise PackagesVerifyError(
                f'SHA-256 mismatch for {rel}: expected {expected[rel]}, got {actual}'
            )
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        if rel.endswith('.pom'):
            artifact, version = _pom_artifact(rel)
            verify_pom_coordinate(body, artifact, version)
    return len(expected)


def _main_jar_rel(artifact):
    return f'{GROUP_PATH}/{artifact}/{EXPECTED_VERSION}/{artifact}-{EXPECTED_VERSION}.jar'


def verify_resolved_jars(resolved_dir, manifest_path):
    """Verify the 6 main JARs resolved by Gradle match the manifest hashes."""
    expected = load_kotlin_manifest(manifest_path)
    root = Path(resolved_dir)
    if not root.is_dir():
        raise PackagesVerifyError(f'resolved directory not found: {root}')
    checked = {}
    for artifact in PUBLISH_ORDER:
        rel = _main_jar_rel(artifact)
        expected_digest = expected.get(rel)
        if expected_digest is None:
            raise PackagesVerifyError(f'manifest missing main JAR entry: {rel}')
        name = f'{artifact}-{EXPECTED_VERSION}.jar'
        candidates = sorted(root.rglob(name))
        if len(candidates) != 1:
            raise PackagesVerifyError(
                f'expected exactly one {name} under {root}, found {len(candidates)}'
            )
        actual = sha256_file(candidates[0])
        if actual != expected_digest:
            raise PackagesVerifyError(
                f'resolved JAR SHA-256 mismatch for {artifact}: '
                f'expected {expected_digest}, got {actual}'
            )
        checked[artifact] = actual
    return checked


def _render_consumer_build(registry_url):
    modules = '\n'.join(
        f"            includeModule('{GROUP_ID}', '{artifact}')" for artifact in PUBLISH_ORDER
    )
    deps = '\n'.join(
        f"    verify520 '{GROUP_ID}:{artifact}:{EXPECTED_VERSION}'" for artifact in PUBLISH_ORDER
    )
    return f"""plugins {{
    id 'base'
}}

repositories {{
    exclusiveContent {{
        forRepository {{
            maven {{
                name = 'githubPackages'
                url = uri('{registry_url}')
                credentials {{
                    username = System.getenv('GITHUB_ACTOR')
                    password = System.getenv('GITHUB_TOKEN')
                }}
            }}
        }}
        filter {{
{modules}
        }}
    }}
    mavenCentral()
}}

configurations {{
    verify520 {{
        canBeConsumed = false
        canBeResolved = true
        transitive = true
    }}
}}

dependencies {{
{deps}
}}

tasks.register('resolveVerify520', Copy) {{
    from configurations.verify520
    into layout.buildDirectory.dir('resolved')
}}
"""


def write_consumer_project(project_dir, registry_url=MAVEN_REGISTRY_URL):
    """Write a minimal Gradle consumer that resolves only the 6 Kotlin coordinates."""
    root = Path(project_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'settings.gradle').write_text(CONSUMER_SETTINGS, encoding='utf-8')
    (root / 'build.gradle').write_text(_render_consumer_build(registry_url), encoding='utf-8')
    return root


def reset_dir(path):
    """Delete and recreate an absolute, non-protected directory."""
    target = Path(path)
    if not target.is_absolute():
        raise PackagesVerifyError(f'refusing to reset a relative path: {target}')
    resolved = target.resolve()
    if resolved == Path(resolved.anchor) or resolved == Path.home().resolve():
        raise PackagesVerifyError(f'refusing to reset protected path: {resolved}')
    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _cmd_fetch(args):
    actor = os.environ.get('GITHUB_ACTOR') or ''
    token = os.environ.get('GITHUB_TOKEN') or ''
    auth = build_basic_auth(actor, token)
    count = fetch_payload(args.manifest, args.dest, args.base_url, auth)
    print(f'fetched and verified {count} files')


def _cmd_write_consumer(args):
    write_consumer_project(args.project_dir, args.registry_url)
    print(f'wrote Gradle consumer project: {args.project_dir}')


def _cmd_check_jars(args):
    checked = verify_resolved_jars(args.resolved_dir, args.manifest)
    print(f'verified {len(checked)} resolved main JARs: {", ".join(checked)}')


def build_parser():
    parser = argparse.ArgumentParser(description='Verify published GitHub Packages v5.2.0 artifacts')
    sub = parser.add_subparsers(dest='command', required=True)

    p_fetch = sub.add_parser('fetch')
    p_fetch.add_argument('--manifest', required=True)
    p_fetch.add_argument('--dest', required=True)
    p_fetch.add_argument('--base-url', default=MAVEN_REGISTRY_URL)
    p_fetch.set_defaults(func=_cmd_fetch)

    p_consumer = sub.add_parser('write-consumer')
    p_consumer.add_argument('--project-dir', required=True)
    p_consumer.add_argument('--registry-url', default=MAVEN_REGISTRY_URL)
    p_consumer.set_defaults(func=_cmd_write_consumer)

    p_jars = sub.add_parser('check-jars')
    p_jars.add_argument('--manifest', required=True)
    p_jars.add_argument('--resolved-dir', required=True)
    p_jars.set_defaults(func=_cmd_check_jars)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except VerificationError as err:
        print(f'ERROR: {err}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
