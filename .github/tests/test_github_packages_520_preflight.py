"""Offline HTTP stub tests for v5.2.0 source verification and GitHub Packages preflight."""
import http.server
import json
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

GITHUB = Path(__file__).resolve().parents[1]
REPO_ROOT = GITHUB.parent
HELPER_DIR = GITHUB / 'github-packages-520'
MANIFEST_PATH = HELPER_DIR / 'payload.sha256'

if str(HELPER_DIR) not in sys.path:
    sys.path.insert(0, str(HELPER_DIR))

import manifest  # noqa: E402
import preflight  # noqa: E402


def _make_dummy_token():
    return '-'.join(('local', 'test', 'token', 'value'))


def _json_response(status, obj, headers=None):
    hdrs = {'Content-Type': 'application/json'}
    if headers:
        hdrs.update(headers)
    return status, hdrs, json.dumps(obj).encode('utf-8')


def _package_meta(pkg, repo=manifest.EXPECTED_REPOSITORY):
    return {
        'name': pkg,
        'package_type': 'maven',
        'owner': {'login': manifest.EXPECTED_OWNER},
        'repository': {'full_name': repo},
    }


class _StubServer:
    def __init__(self, routes):
        self.routes = routes
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                handler = outer.routes.get(self.path)
                if handler is None:
                    self._reply(404, {}, b'{"message":"Not Found"}')
                    return
                status, headers, body = handler(self) if callable(handler) else handler
                self._reply(status, headers, body)

            def _reply(self, status, headers, body):
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base_url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class SourceAndPreflightTest(unittest.TestCase):
    def setUp(self):
        self.old_no_proxy = os.environ.get('no_proxy')
        os.environ['no_proxy'] = '127.0.0.1,localhost'
        self.token = _make_dummy_token()

    def tearDown(self):
        if self.old_no_proxy is None:
            os.environ.pop('no_proxy', None)
        else:
            os.environ['no_proxy'] = self.old_no_proxy

    def test_verify_source_succeeds_and_rejects_mismatches(self):
        ref_path = f'/repos/{manifest.EXPECTED_REPOSITORY}/git/ref/tags/{manifest.EXPECTED_TAG}'
        tag_path = f'/repos/{manifest.EXPECTED_REPOSITORY}/git/tags/{manifest.EXPECTED_TAG_SHA}'
        tag_ref = f'refs/tags/{manifest.EXPECTED_TAG}'
        commit_ref = f'refs/tags/{manifest.EXPECTED_TAG}^{{commit}}'
        routes = {
            ref_path: _json_response(200, {'object': {'type': 'tag', 'sha': manifest.EXPECTED_TAG_SHA}}),
            tag_path: _json_response(200, {'object': {'type': 'commit', 'sha': manifest.EXPECTED_COMMIT_SHA}}),
        }
        revs = {
            tag_ref: manifest.EXPECTED_TAG_SHA,
            commit_ref: manifest.EXPECTED_COMMIT_SHA,
        }

        def fake_git_rev_parse(repo_dir, rev):
            self.assertEqual(repo_dir, REPO_ROOT)
            if rev not in revs:
                raise preflight.PreflightError(f'unexpected rev: {rev}')
            return revs[rev]

        with _StubServer(routes) as stub, mock.patch.object(preflight, '_git_rev_parse', side_effect=fake_git_rev_parse):
            preflight.verify_source(manifest.EXPECTED_REPOSITORY, REPO_ROOT, MANIFEST_PATH, self.token, stub.base_url)
            with self.assertRaises(preflight.PreflightError):
                preflight.verify_source('other/repo', REPO_ROOT, MANIFEST_PATH, self.token, stub.base_url)

            revs[tag_ref] = '0' * 40
            with self.assertRaisesRegex(preflight.PreflightError, 'local tag SHA mismatch'):
                preflight.verify_source(manifest.EXPECTED_REPOSITORY, REPO_ROOT, MANIFEST_PATH, self.token, stub.base_url)
            revs[tag_ref] = manifest.EXPECTED_TAG_SHA

            revs[commit_ref] = '0' * 40
            with self.assertRaisesRegex(preflight.PreflightError, 'local tag commit mismatch'):
                preflight.verify_source(manifest.EXPECTED_REPOSITORY, REPO_ROOT, MANIFEST_PATH, self.token, stub.base_url)
            revs[commit_ref] = manifest.EXPECTED_COMMIT_SHA

            routes[ref_path] = _json_response(200, {'object': {'type': 'commit', 'sha': manifest.EXPECTED_COMMIT_SHA}})
            with self.assertRaises(preflight.PreflightError):
                preflight.verify_source(manifest.EXPECTED_REPOSITORY, REPO_ROOT, MANIFEST_PATH, self.token, stub.base_url)

    def test_preflight_all_absent_and_paginated_other_versions_pass(self):
        routes = {'/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(200, [])}
        with _StubServer(routes) as stub:
            states = preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)
            self.assertEqual(set(states.values()), {'confirmed-absent'})
            self.assertEqual(len(states), 6)

        core_pkg = 'io.github.j5ik2o.event-store-adapter-kotlin-core'
        with _StubServer({}) as stub:
            stub.routes.update({
                '/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(200, [{'name': core_pkg}]),
                f'/users/j5ik2o/packages/maven/{core_pkg}': _json_response(200, _package_meta(core_pkg)),
                f'/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100': _json_response(
                    200,
                    [{'name': '5.1.0'}],
                    {'Link': f'<{stub.base_url}/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100&page=2>; rel="next"'},
                ),
                f'/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100&page=2': _json_response(
                    200, [{'name': '5.1.1'}]
                ),
            })
            states = preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)
            self.assertEqual(states['event-store-adapter-kotlin-core'], 'confirmed-absent')

    def test_preflight_stops_on_partial_and_full_conflict(self):
        core_pkg = 'io.github.j5ik2o.event-store-adapter-kotlin-core'
        with _StubServer({}) as stub:
            stub.routes['/users/j5ik2o/packages?package_type=maven&per_page=100'] = _json_response(200, [{'name': core_pkg}])
            stub.routes[f'/users/j5ik2o/packages/maven/{core_pkg}'] = _json_response(200, _package_meta(core_pkg))
            stub.routes[f'/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100'] = _json_response(
                200,
                [{'name': '5.1.0'}],
                {'Link': f'<{stub.base_url}/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100&page=2>; rel="next"'},
            )
            stub.routes[f'/users/j5ik2o/packages/maven/{core_pkg}/versions?per_page=100&page=2'] = _json_response(
                200, [{'name': '5.2.0'}]
            )
            with self.assertRaisesRegex(preflight.PreflightError, 'stop-partial'):
                preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)

        all_routes = {
            '/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(
                200, [{'name': f'{manifest.GROUP_ID}.{a}'} for a in manifest.PUBLISH_ORDER]
            )
        }
        for artifact in manifest.PUBLISH_ORDER:
            pkg = f'{manifest.GROUP_ID}.{artifact}'
            all_routes[f'/users/j5ik2o/packages/maven/{pkg}'] = _json_response(200, _package_meta(pkg))
            all_routes[f'/users/j5ik2o/packages/maven/{pkg}/versions?per_page=100'] = _json_response(200, [{'name': '5.2.0'}])
        with _StubServer(all_routes) as stub:
            with self.assertRaisesRegex(preflight.PreflightError, 'stop-conflict'):
                preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)

    def test_preflight_stops_on_auth_repo_mismatch_inconsistency_and_bad_responses(self):
        for code in (401, 403, 500, 422):
            with _StubServer({'/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(code, {})}) as stub:
                with self.assertRaises(preflight.PreflightError):
                    preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)

        core_pkg = 'io.github.j5ik2o.event-store-adapter-kotlin-core'
        bad_cases = [
            {
                '/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(200, [{'name': core_pkg}]),
                f'/users/j5ik2o/packages/maven/{core_pkg}': _json_response(200, _package_meta(core_pkg, 'j5ik2o/other')),
            },
            {
                '/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(200, [{'name': core_pkg}]),
            },
            {
                '/users/j5ik2o/packages?package_type=maven&per_page=100': _json_response(
                    200, [], {'Link': '<http://evil.invalid/next>; rel="next"'}
                ),
            },
            {
                '/users/j5ik2o/packages?package_type=maven&per_page=100': (200, {'Content-Type': 'application/json'}, b'not-json'),
            },
        ]
        for routes in bad_cases:
            with _StubServer(routes) as stub:
                with self.assertRaises(preflight.PreflightError):
                    preflight.run_preflight(manifest.EXPECTED_REPOSITORY, MANIFEST_PATH, self.token, stub.base_url)


if __name__ == '__main__':
    unittest.main()
