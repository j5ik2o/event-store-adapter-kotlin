"""Offline tests for workflow shape, manifest/archive verification, and ordered Maven publish."""
import gzip
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

GITHUB = Path(__file__).resolve().parents[1]
HELPER_DIR = GITHUB / 'github-packages-520'
WORKFLOW_PATH = GITHUB / 'workflows' / 'publish-github-packages-520.yml'
MANIFEST_PATH = HELPER_DIR / 'payload.sha256'

if str(HELPER_DIR) not in sys.path:
    sys.path.insert(0, str(HELPER_DIR))

import manifest  # noqa: E402
import publish  # noqa: E402
import tool  # noqa: E402


def _make_dummy_token():
    return '-'.join(('local', 'test', 'token', 'value'))


def _make_jar_bytes(marker):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        info = zipfile.ZipInfo('META-INF/MANIFEST.MF', (1980, 2, 1, 0, 0, 0))
        zf.writestr(info, f'Manifest-Version: 1.0\nX-Marker: {marker}\n')
    return buf.getvalue()


def _create_synthetic_repo(root):
    entries = {}
    for artifact in manifest.PUBLISH_ORDER:
        folder = root / manifest.GROUP_PATH / artifact / manifest.EXPECTED_VERSION
        folder.mkdir(parents=True, exist_ok=True)
        prefix = f'{artifact}-{manifest.EXPECTED_VERSION}'
        jar_bytes = _make_jar_bytes(f'{artifact}-main')
        mod_obj = {
            'formatVersion': '1.1',
            'variants': [
                {
                    'name': 'apiElements',
                    'files': [
                        {'name': f'{prefix}.jar', 'url': f'{prefix}.jar', 'sha256': manifest.sha256_bytes(jar_bytes)}
                    ],
                }
            ],
        }
        files = {
            f'{prefix}.jar': jar_bytes,
            f'{prefix}-sources.jar': _make_jar_bytes(f'{artifact}-sources'),
            f'{prefix}-javadoc.jar': _make_jar_bytes(f'{artifact}-javadoc'),
            f'{prefix}.pom': f'<project><artifactId>{artifact}</artifactId></project>\n'.encode('utf-8'),
            f'{prefix}.module': json.dumps(mod_obj, sort_keys=True).encode('utf-8'),
        }
        for name, data in files.items():
            (folder / name).write_bytes(data)
            entries[f'{manifest.GROUP_PATH}/{artifact}/{manifest.EXPECTED_VERSION}/{name}'] = manifest.sha256_bytes(data)
        (root / manifest.GROUP_PATH / artifact / 'maven-metadata.xml').write_text('<metadata/>\n', encoding='utf-8')
    manifest_file = root / 'payload.sha256'
    manifest_file.write_text(
        '\n'.join(f'{digest}  {rel}' for rel, digest in sorted(entries.items())) + '\n',
        encoding='utf-8',
    )
    return manifest_file, manifest.sha256_file(manifest_file), entries


class WorkflowShapeTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW_PATH.read_text(encoding='utf-8')

    def test_trigger_is_workflow_dispatch_only_with_safe_default(self):
        on_section = self.text.split('\npermissions:', 1)[0]
        self.assertIn('  workflow_dispatch:\n', on_section)
        for forbidden in ('push:', 'pull_request:', 'release:', 'schedule:'):
            self.assertNotIn(forbidden, on_section)
        self.assertIn('default: preflight-only', on_section)
        self.assertIn('- preflight-only', on_section)
        self.assertIn('- publish', on_section)

    def test_concurrency_and_least_privilege_permissions(self):
        self.assertIn('\npermissions: {}\n', self.text)
        self.assertIn(
            'concurrency:\n  group: publish-github-packages-520-${{ github.repository }}\n  cancel-in-progress: false\n',
            self.text,
        )
        build_job = self.text.split('\n  preflight:\n', 1)[0]
        preflight_job = self.text.split('\n  preflight:\n', 1)[1].split('\n  publish:\n', 1)[0]
        publish_job = self.text.split('\n  publish:\n', 1)[1]
        self.assertIn('    permissions:\n      contents: read\n', build_job)
        self.assertNotIn('packages:', build_job)
        self.assertIn('    needs: build\n', preflight_job)
        self.assertIn('    permissions:\n      contents: read\n      packages: read\n', preflight_job)
        self.assertIn("    if: inputs.mode == 'publish'\n", publish_job)
        self.assertIn('    permissions:\n      contents: read\n      packages: write\n', publish_job)
        self.assertIn(manifest.EXPECTED_COMMIT_SHA, build_job)
        self.assertNotIn('./gradlew', publish_job)

    def test_no_script_injection_or_forbidden_tokens(self):
        blocks = re.findall(r'run: \|\n((?:          [^\n]*\n|\n)+)', self.text)
        self.assertGreaterEqual(len(blocks), 5)
        for block in blocks:
            self.assertNotIn('${{', block)
            if '|' in block:
                first_line = next(line.strip() for line in block.splitlines() if line.strip())
                self.assertEqual(first_line, 'set -o pipefail')
        self.assertNotIn('git push', self.text)
        self.assertIsNone(re.search(r'\b(?:SONATYPE|SIGNING)_[A-Z_]+', self.text))


class ManifestAndArchiveTest(unittest.TestCase):
    def test_committed_payload_manifest_matches_approved_sha256(self):
        entries = manifest.load_kotlin_manifest(MANIFEST_PATH)
        self.assertEqual(len(entries), 30)
        self.assertTrue(all('maven-metadata.xml' not in rel for rel in entries))

    def test_tampered_manifest_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'payload.sha256'
            bad.write_text(MANIFEST_PATH.read_text(encoding='utf-8') + '\n', encoding='utf-8')
            with self.assertRaises(manifest.VerificationError):
                manifest.load_kotlin_manifest(bad)

    def test_package_excludes_metadata_and_rejects_hash_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            mfile, msha, entries = _create_synthetic_repo(repo)
            archive = root / 'dist' / 'payload.tar.gz'
            digest_file = root / 'dist' / 'payload.tar.gz.sha256'
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                digest = manifest.package_payload(repo, mfile, archive, digest_file)
                with tarfile.open(archive, 'r:gz') as tar:
                    self.assertEqual(sorted(tar.getnames()), sorted(entries))
                verified = manifest.verify_and_extract_archive(archive, digest_file, digest, mfile, root / 'extracted')
                self.assertEqual(verified, digest)
                with self.assertRaises(manifest.VerificationError):
                    manifest.verify_and_extract_archive(archive, digest_file, '0' * 64, mfile, root / 'bad1')
                (repo / sorted(entries)[0]).write_bytes(b'corrupted')
                with self.assertRaises(manifest.VerificationError):
                    manifest.package_payload(repo, mfile, root / 'dist' / 'bad.tar.gz', root / 'dist' / 'bad.sha256')

    def test_extract_rejects_metadata_and_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mfile, msha, _ = _create_synthetic_repo(root / 'repo')
            for bad_name in ('../escape.txt', 'io/github/j5ik2o/event-store-adapter-kotlin/maven-metadata.xml'):
                bad_tar = root / 'bad.tar.gz'
                with bad_tar.open('wb') as raw:
                    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as gz:
                        with tarfile.open(fileobj=gz, mode='w') as tar:
                            info = tarfile.TarInfo(name=bad_name)
                            info.size = 1
                            tar.addfile(info, io.BytesIO(b'x'))
                sha = manifest.sha256_file(bad_tar)
                dfile = root / 'bad.tar.gz.sha256'
                dfile.write_text(f'{sha}  {bad_tar.name}\n', encoding='utf-8')
                with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                    with self.assertRaises(manifest.VerificationError):
                        manifest.verify_and_extract_archive(bad_tar, dfile, sha, mfile, root / 'out')


class PublishOrderAndStopTest(unittest.TestCase):
    def test_publish_order_args_and_settings_never_store_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mfile, msha, _ = _create_synthetic_repo(root / 'repo')
            archive = root / 'dist' / 'payload.tar.gz'
            dfile = root / 'dist' / 'payload.tar.gz.sha256'
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                digest = manifest.package_payload(root / 'repo', mfile, archive, dfile)
                calls = []
                fake_token = _make_dummy_token()
                with mock.patch.dict(os.environ, {'GITHUB_ACTOR': 'actor', 'GITHUB_TOKEN': fake_token}):
                    deployed = publish.run_publish(
                        publish.PublishRequest(
                            repository=manifest.EXPECTED_REPOSITORY,
                            ref=manifest.EXPECTED_REF,
                            manifest_path=mfile,
                            archive_path=archive,
                            digest_path=dfile,
                            expected_archive_sha256=digest,
                            work_dir=root / 'work-ok',
                        ),
                        runner=lambda cmd, check=False: (calls.append(cmd), subprocess.CompletedProcess(cmd, 0))[1],
                    )
                self.assertEqual(deployed, list(manifest.PUBLISH_ORDER))
                for artifact, cmd in zip(manifest.PUBLISH_ORDER, calls):
                    self.assertIn(publish.DEPLOY_PLUGIN_GOAL, cmd)
                    self.assertIn(f'-Durl={manifest.MAVEN_REGISTRY_URL}', cmd)
                    self.assertIn('-DgeneratePom=false', cmd)
                    self.assertIn('-DretryFailedDeploymentCount=1', cmd)
                    self.assertIn('-Dtypes=module,jar,jar', cmd)
                    self.assertIn('-Dclassifiers=,sources,javadoc', cmd)
                    self.assertTrue(any(arg.endswith(f'/{artifact}-5.2.0.jar') for arg in cmd))
                    self.assertTrue(any(arg.endswith(f'/{artifact}-5.2.0.pom') for arg in cmd))
                settings_text = (root / 'work-ok' / 'settings.xml').read_text(encoding='utf-8')
                self.assertIn('${env.GITHUB_TOKEN}', settings_text)
                self.assertNotIn(fake_token, settings_text)

    def test_publish_stops_immediately_on_failure_and_rejects_wrong_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mfile, msha, _ = _create_synthetic_repo(root / 'repo')
            archive = root / 'dist' / 'payload.tar.gz'
            dfile = root / 'dist' / 'payload.tar.gz.sha256'
            with mock.patch.object(manifest, 'EXPECTED_MANIFEST_SHA256', msha):
                digest = manifest.package_payload(root / 'repo', mfile, archive, dfile)
                calls = []

                def fail_second(cmd, check=False):
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 1 if len(calls) == 2 else 0)

                with mock.patch.dict(os.environ, {'GITHUB_ACTOR': 'actor', 'GITHUB_TOKEN': _make_dummy_token()}):
                    with self.assertRaisesRegex(publish.PublishError, 'dynamodb'):
                        publish.run_publish(
                            publish.PublishRequest(
                                repository=manifest.EXPECTED_REPOSITORY,
                                ref=manifest.EXPECTED_REF,
                                manifest_path=mfile,
                                archive_path=archive,
                                digest_path=dfile,
                                expected_archive_sha256=digest,
                                work_dir=root / 'work-fail',
                            ),
                            runner=fail_second,
                        )
                    self.assertEqual(len(calls), 2)
                    with self.assertRaises(publish.PublishError):
                        publish.run_publish(
                            publish.PublishRequest(
                                repository=manifest.EXPECTED_REPOSITORY,
                                ref='refs/heads/feature',
                                manifest_path=mfile,
                                archive_path=archive,
                                digest_path=dfile,
                                expected_archive_sha256=digest,
                                work_dir=root / 'work-ref',
                            ),
                            runner=fail_second,
                        )
                    self.assertEqual(len(calls), 2)

    def test_cli_returns_nonzero_on_error(self):
        rc = tool.main(['preflight', '--repository', 'wrong/repo', '--manifest', str(MANIFEST_PATH)])
        self.assertEqual(rc, 1)


if __name__ == '__main__':
    unittest.main()
