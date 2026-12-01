"""Offline tests for fetching, verifying, and resolving published v5.2.0 artifacts."""
import http.server
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

GITHUB = Path(__file__).resolve().parents[1]
HELPER_DIR = GITHUB / 'github-packages-520'
WORKFLOW_PATH = GITHUB / 'workflows' / 'verify-github-packages-520.yml'
MANIFEST_PATH = HELPER_DIR / 'payload.sha256'

if str(HELPER_DIR) not in sys.path:
    sys.path.insert(0, str(HELPER_DIR))

import manifest  # noqa: E402
import verify  # noqa: E402


def _make_token():
    return '-'.join(('local', 'test', 'token', 'value'))


def _jar_bytes(marker):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('META-INF/MANIFEST.MF', f'Manifest-Version: 1.0\nX-Marker: {marker}\n')
    return buf.getvalue()


def _pom_bytes(artifact, group=manifest.GROUP_ID, version=manifest.EXPECTED_VERSION):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<project xmlns="http://maven.apache.org/POM/4.0.0">\n'
        '  <modelVersion>4.0.0</modelVersion>\n'
        f'  <groupId>{group}</groupId>\n'
        f'  <artifactId>{artifact}</artifactId>\n'
        f'  <version>{version}</version>\n'
        '</project>\n'
    ).encode('utf-8')


def _rel(artifact, suffix):
    prefix = f'{manifest.GROUP_PATH}/{artifact}/{manifest.EXPECTED_VERSION}/{artifact}-{manifest.EXPECTED_VERSION}'
    return prefix + suffix


def _make_payload():
    files = {}
    for artifact in manifest.PUBLISH_ORDER:
        main = _jar_bytes(f'{artifact}-main')
        files[_rel(artifact, '.jar')] = main
        files[_rel(artifact, '-sources.jar')] = _jar_bytes(f'{artifact}-sources')
        files[_rel(artifact, '-javadoc.jar')] = _jar_bytes(f'{artifact}-javadoc')
        files[_rel(artifact, '.pom')] = _pom_bytes(artifact)
        module = {
            'formatVersion': '1.1',
            'variants': [
                {
                    'name': 'apiElements',
                    'files': [{'name': f'{artifact}-5.2.0.jar', 'url': f'{artifact}-5.2.0.jar',
                               'sha256': manifest.sha256_bytes(main)}],
                }
            ],
        }
        files[_rel(artifact, '.module')] = json.dumps(module, sort_keys=True).encode('utf-8')
    return files


def _write_manifest(root, files):
    path = Path(root) / 'payload.sha256'
    lines = [f'{manifest.sha256_bytes(files[rel])}  {rel}' for rel in sorted(files)]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path, manifest.sha256_file(path)


def _routes(files):
    return {f'/{rel}': (200, data) for rel, data in files.items()}


class _StubServer:
    def __init__(self, routes):
        self.routes = routes
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                status, body = outer.routes.get(self.path, (404, b'{"message":"Not Found"}'))
                self.send_response(status)
                self.send_header('Content-Type', 'application/octet-stream')
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base_url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class FetchPayloadTest(unittest.TestCase):
    def setUp(self):
        self.old_no_proxy = os.environ.get('no_proxy')
        os.environ['no_proxy'] = '127.0.0.1,localhost'
        self.auth = verify.build_basic_auth('actor', _make_token())

    def tearDown(self):
        if self.old_no_proxy is None:
            os.environ.pop('no_proxy', None)
        else:
            os.environ['no_proxy'] = self.old_no_proxy

    def _fetch(self, root, files, mfile, msha, routes=None):
        with _StubServer(routes or _routes(files)) as stub:
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                return verify.fetch_payload(mfile, root / 'dest', stub.base_url, self.auth)

    def test_fetch_all_30_files_and_verify_poms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = _make_payload()
            mfile, msha = _write_manifest(root, files)
            count = self._fetch(root, files, mfile, msha)
            self.assertEqual(count, 30)
            written = [p for p in (root / 'dest').rglob('*') if p.is_file()]
            self.assertEqual(len(written), 30)
            fetched = (root / 'dest' / _rel('event-store-adapter-kotlin-core', '.pom')).read_bytes()
            self.assertIn(b'<artifactId>event-store-adapter-kotlin-core</artifactId>', fetched)

    def test_fetch_fails_on_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = _make_payload()
            mfile, msha = _write_manifest(root, files)
            bad_rel = _rel('event-store-adapter-kotlin-core', '.jar')
            routes = _routes(files)
            routes[f'/{bad_rel}'] = (200, b'corrupted')
            with self.assertRaisesRegex(verify.PackagesVerifyError, 'SHA-256 mismatch'):
                self._fetch(root, files, mfile, msha, routes)

    def test_fetch_fails_on_http_errors(self):
        for code in (401, 403, 404):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                files = _make_payload()
                mfile, msha = _write_manifest(root, files)
                bad_rel = _rel('event-store-adapter-kotlin-dynamodb', '.pom')
                routes = _routes(files)
                routes[f'/{bad_rel}'] = (code, b'')
                with self.assertRaisesRegex(verify.PackagesVerifyError, f'HTTP {code}'):
                    self._fetch(root, files, mfile, msha, routes)

    def test_fetch_fails_on_pom_coordinate_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = _make_payload()
            pom_rel = _rel('event-store-adapter-kotlin-spanner', '.pom')
            files[pom_rel] = _pom_bytes('event-store-adapter-kotlin-other')
            mfile, msha = _write_manifest(root, files)
            with self.assertRaisesRegex(verify.PackagesVerifyError, 'POM coordinate mismatch'):
                self._fetch(root, files, mfile, msha)

    def test_basic_auth_rejects_missing_credentials(self):
        for actor, token in (('', _make_token()), ('actor', '')):
            with self.assertRaises(verify.PackagesVerifyError):
                verify.build_basic_auth(actor, token)


class ResolvedJarsTest(unittest.TestCase):
    def _populate(self, resolved, files):
        paths = {}
        for artifact in manifest.PUBLISH_ORDER:
            folder = resolved / 'modules-2' / artifact
            folder.mkdir(parents=True, exist_ok=True)
            name = f'{artifact}-{manifest.EXPECTED_VERSION}.jar'
            path = folder / name
            path.write_bytes(files[_rel(artifact, '.jar')])
            (folder / f'{artifact}-{manifest.EXPECTED_VERSION}-sources.jar').write_bytes(b'x')
            paths[artifact] = path
        return paths

    def test_six_of_six_match_and_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = _make_payload()
            mfile, msha = _write_manifest(root, files)
            resolved = root / 'resolved'
            paths = self._populate(resolved, files)
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                checked = verify.verify_resolved_jars(resolved, mfile)
                self.assertEqual(set(checked), set(manifest.PUBLISH_ORDER))
                paths['event-store-adapter-kotlin-sqlite'].write_bytes(b'bad')
                with self.assertRaisesRegex(verify.PackagesVerifyError, 'SHA-256 mismatch'):
                    verify.verify_resolved_jars(resolved, mfile)

    def test_missing_resolved_directory_and_duplicate_jar_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = _make_payload()
            mfile, msha = _write_manifest(root, files)
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                with self.assertRaisesRegex(verify.PackagesVerifyError, 'resolved directory not found'):
                    verify.verify_resolved_jars(root / 'missing', mfile)
                resolved = root / 'resolved'
                self._populate(resolved, files)
                duplicate = resolved / 'extra'
                duplicate.mkdir()
                (duplicate / 'event-store-adapter-kotlin-core-5.2.0.jar').write_bytes(b'x')
                with self.assertRaisesRegex(verify.PackagesVerifyError, 'exactly one'):
                    verify.verify_resolved_jars(resolved, mfile)


class ConsumerProjectTest(unittest.TestCase):
    def test_consumer_excludes_other_repositories_and_lists_six_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = verify.write_consumer_project(Path(tmp) / 'consumer', 'https://example.test/packages')
            build = (root / 'build.gradle').read_text(encoding='utf-8')
            settings = (root / 'settings.gradle').read_text(encoding='utf-8')
            self.assertIn('exclusiveContent', build)
            self.assertIn('https://example.test/packages', build)
            self.assertIn('mavenCentral()', build)
            self.assertIn("System.getenv('GITHUB_ACTOR')", build)
            self.assertIn("System.getenv('GITHUB_TOKEN')", build)
            self.assertNotIn(_make_token(), build)
            self.assertIn("id 'java'", build)
            self.assertIn('configurations.runtimeClasspath', build)
            for artifact in manifest.PUBLISH_ORDER:
                self.assertIn(f"includeModule('{manifest.GROUP_ID}', '{artifact}')", build)
                self.assertIn(f'{manifest.GROUP_ID}:{artifact}:{manifest.EXPECTED_VERSION}', build)
            self.assertEqual(build.count("implementation '"), 6)
            self.assertEqual(build.count("includeModule('"), 6)
            self.assertIn('rootProject.name', settings)

    def test_reset_dir_rejects_relative_root_and_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ('relative/path', '/', str(Path.home())):
                with self.assertRaises(verify.PackagesVerifyError):
                    verify.reset_dir(bad)
            target = Path(tmp) / 'a' / 'b'
            target.mkdir(parents=True)
            (target / 'junk').write_text('x', encoding='utf-8')
            resolved = verify.reset_dir(str(target))
            self.assertTrue(resolved.is_dir())
            self.assertFalse((resolved / 'junk').exists())


class WorkflowShapeTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW_PATH.read_text(encoding='utf-8')

    def test_trigger_is_workflow_dispatch_only(self):
        on_section = self.text.split('\npermissions:', 1)[0]
        self.assertIn('  workflow_dispatch:\n', on_section)
        for forbidden in ('push:', 'pull_request:', 'pull_request_target:', 'release:', 'schedule:'):
            self.assertNotIn(forbidden, on_section)

    def test_least_privilege_permissions(self):
        self.assertIn('\npermissions: {}\n', self.text)
        job = self.text.split('\n  verify:\n', 1)[1]
        self.assertIn('    permissions:\n      contents: read\n      packages: read\n', job)
        self.assertNotIn('packages: write', self.text)
        self.assertNotIn('contents: write', self.text)
        self.assertNotIn('id-token:', self.text)

    def test_uses_repository_action_versions_and_both_steps(self):
        for expected in (
            'actions/checkout@v7',
            'actions/setup-python@v7',
            'python-version: "3.15"',
            'actions/setup-java@v6',
            'java-version: 11',
            'java-version: 25',
            'gradle/actions/setup-gradle@v6',
            'verify.py" fetch',
            'write-consumer',
            'check-jars',
            'GRADLE_USER_HOME="$GRADLE_HOME"',
        ):
            self.assertIn(expected, self.text)

    def test_run_blocks_use_strict_shell_and_no_expressions(self):
        blocks = re.findall(r'run: \|\n((?:          [^\n]*\n|\n)+)', self.text)
        self.assertGreaterEqual(len(blocks), 2)
        for block in blocks:
            self.assertNotIn('${{', block)
            first_line = next(line.strip() for line in block.splitlines() if line.strip())
            self.assertEqual(first_line, 'set -euo pipefail')
        self.assertNotIn('git push', self.text)
        self.assertNotIn('echo', self.text)


class CliTest(unittest.TestCase):
    def test_cli_returns_nonzero_on_bad_input(self):
        self.assertEqual(
            verify.main(['check-jars', '--manifest', str(MANIFEST_PATH), '--resolved-dir', '/nonexistent']),
            1,
        )
        with mock.patch.dict(os.environ, {'GITHUB_ACTOR': '', 'GITHUB_TOKEN': ''}):
            self.assertEqual(
                verify.main(['fetch', '--manifest', str(MANIFEST_PATH), '--dest', '/tmp/never-used']),
                1,
            )


if __name__ == '__main__':
    unittest.main()
