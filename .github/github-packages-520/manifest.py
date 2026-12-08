"""Manifest verification and deterministic payload archiving for Kotlin v5.2.0."""

import gzip
import hashlib
import io
import json
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

EXPECTED_OWNER = "j5ik2o"
EXPECTED_REPOSITORY = "j5ik2o/event-store-adapter-kotlin"
EXPECTED_REF = "refs/heads/main"
EXPECTED_VERSION = "5.2.0"
EXPECTED_TAG = "v5.2.0"
EXPECTED_TAG_SHA = "392ae1c35dbaab46f85d89c0ce1cbbc46e254a66"
EXPECTED_COMMIT_SHA = "7a499955bbd8d2a020efca9d280e5ed31efb2b7d"
EXPECTED_MANIFEST_SHA256 = (
    "e90e8f5fa1b00d39882bc4da92034e8b3358815dd9017ab8175e3ebc9f5a74f1"
)
GROUP_ID = "io.github.j5ik2o"
GROUP_PATH = "io/github/j5ik2o"
MAVEN_REGISTRY_URL = "https://maven.pkg.github.com/j5ik2o/event-store-adapter-kotlin"

PUBLISH_ORDER = (
    "event-store-adapter-kotlin-core",
    "event-store-adapter-kotlin-dynamodb",
    "event-store-adapter-kotlin-spanner",
    "event-store-adapter-kotlin-bigtable",
    "event-store-adapter-kotlin-sqlite",
    "event-store-adapter-kotlin",
)
FILE_SUFFIXES = (".jar", "-sources.jar", "-javadoc.jar", ".pom", ".module")


class VerificationError(Exception):
    pass


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_kotlin_paths():
    paths = []
    for artifact in PUBLISH_ORDER:
        prefix = (
            f"{GROUP_PATH}/{artifact}/{EXPECTED_VERSION}/{artifact}-{EXPECTED_VERSION}"
        )
        for suffix in FILE_SUFFIXES:
            paths.append(prefix + suffix)
    return sorted(paths)


def load_kotlin_manifest(manifest_path):
    """Verify payload.sha256 integrity and return {relative_path: sha256} for the 6 Kotlin coordinates."""
    path = Path(manifest_path)
    if not path.is_file():
        raise VerificationError(f"manifest not found: {path}")
    actual_manifest_digest = sha256_file(path)
    if actual_manifest_digest != EXPECTED_MANIFEST_SHA256:
        raise VerificationError(
            f"manifest SHA-256 mismatch: expected {EXPECTED_MANIFEST_SHA256}, got {actual_manifest_digest}"
        )
    entries = {}
    for line_no, raw in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if not raw.strip():
            continue
        parts = raw.split("  ", 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise VerificationError(f"malformed manifest line {line_no}: {raw!r}")
        digest, rel_path = parts
        if rel_path in entries:
            raise VerificationError(f"duplicate manifest entry: {rel_path}")
        entries[rel_path] = digest
    wanted = expected_kotlin_paths()
    missing = [rel for rel in wanted if rel not in entries]
    if missing:
        raise VerificationError(f"manifest missing Kotlin entries: {missing}")
    return {rel: entries[rel] for rel in wanted}


def _check_module_references(module_path):
    data = json.loads(module_path.read_bytes().decode("utf-8"))
    folder = module_path.parent
    for variant in data.get("variants", ()):
        for item in variant.get("files", ()):
            ref = folder / item["url"]
            if not ref.is_file():
                raise VerificationError(f".module references missing file: {ref}")
            actual = sha256_file(ref)
            if actual != item["sha256"]:
                raise VerificationError(f".module SHA-256 mismatch for {ref.name}")


def verify_repo_payload(repo_dir, expected_map, allow_extra=False):
    """Verify all 30 Kotlin payload files under repo_dir match expected_map."""
    root = Path(repo_dir)
    if not root.is_dir():
        raise VerificationError(f"repository directory not found: {root}")
    for rel, expected_digest in sorted(expected_map.items()):
        target = root / rel
        if not target.is_file() or target.is_symlink():
            raise VerificationError(f"missing payload file: {rel}")
        actual = sha256_file(target)
        if actual != expected_digest:
            raise VerificationError(
                f"SHA-256 mismatch for {rel}: expected {expected_digest}, got {actual}"
            )
        if rel.endswith(".jar"):
            with zipfile.ZipFile(target) as archive:
                bad = archive.testzip()
                if bad is not None:
                    raise VerificationError(f"corrupt jar entry {bad} in {rel}")
        elif rel.endswith(".module"):
            _check_module_references(target)
    if not allow_extra:
        actual_files = sorted(
            p.relative_to(root).as_posix()
            for p in root.rglob("*")
            if p.is_file() or p.is_symlink()
        )
        expected_files = sorted(expected_map)
        if actual_files != expected_files:
            extra = sorted(set(actual_files) - set(expected_files))
            raise VerificationError(f"unexpected files in extracted payload: {extra}")


def package_payload(repo_dir, manifest_path, archive_path, digest_path):
    """Verify built files and package only the 30 Kotlin payload files (excluding maven-metadata.xml)."""
    expected_map = load_kotlin_manifest(manifest_path)
    verify_repo_payload(repo_dir, expected_map, allow_extra=True)
    archive = Path(archive_path)
    archive.parent.mkdir(parents=True, exist_ok=True)
    root = Path(repo_dir)
    with archive.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
                for rel in sorted(expected_map):
                    if "maven-metadata.xml" in PurePosixPath(rel).name:
                        raise VerificationError(
                            f"refusing to package metadata file: {rel}"
                        )
                    data = (root / rel).read_bytes()
                    info = tarfile.TarInfo(name=rel)
                    info.size = len(data)
                    info.mode = 0o644
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    tar.addfile(info, io.BytesIO(data))
    archive_digest = sha256_file(archive)
    digest_file = Path(digest_path)
    digest_file.parent.mkdir(parents=True, exist_ok=True)
    digest_file.write_text(f"{archive_digest}  {archive.name}\n", encoding="utf-8")
    return archive_digest


def _parse_digest_file(digest_path, expected_name):
    lines = [
        line
        for line in Path(digest_path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if len(lines) != 1:
        raise VerificationError(f"expected 1 line in digest file, found {len(lines)}")
    parts = lines[0].split("  ", 1)
    if len(parts) != 2 or len(parts[0]) != 64:
        raise VerificationError(f"malformed digest file line: {lines[0]!r}")
    if parts[1] != expected_name:
        raise VerificationError(
            f"digest filename mismatch: expected {expected_name}, got {parts[1]}"
        )
    return parts[0]


def verify_and_extract_archive(
    archive_path, digest_path, expected_archive_sha256, manifest_path, extract_dir
):
    """Re-verify archive digest, safely extract only the 30 approved files, and re-verify all hashes."""
    expected_map = load_kotlin_manifest(manifest_path)
    archive = Path(archive_path)
    if not archive.is_file():
        raise VerificationError(f"archive not found: {archive}")
    recorded_digest = _parse_digest_file(digest_path, archive.name)
    actual_digest = sha256_file(archive)
    if actual_digest != recorded_digest:
        raise VerificationError(
            f"archive digest mismatch against digest file: expected {recorded_digest}, got {actual_digest}"
        )
    if not expected_archive_sha256 or len(expected_archive_sha256) != 64:
        raise VerificationError(
            "expected_archive_sha256 must be a 64-character hex digest"
        )
    if actual_digest != expected_archive_sha256:
        raise VerificationError(
            f"archive digest mismatch against build output: expected {expected_archive_sha256}, got {actual_digest}"
        )
    dest = Path(extract_dir)
    dest.mkdir(parents=True, exist_ok=True)
    seen = set()
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in tar.getmembers():
            posix = PurePosixPath(member.name)
            if not member.isreg() or posix.is_absolute() or ".." in posix.parts:
                raise VerificationError(f"unsafe tar entry: {member.name}")
            if "maven-metadata.xml" in posix.name:
                raise VerificationError(
                    f"forbidden metadata entry in archive: {member.name}"
                )
            if member.name not in expected_map or member.name in seen:
                raise VerificationError(
                    f"unexpected or duplicate tar entry: {member.name}"
                )
            seen.add(member.name)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise VerificationError(f"unreadable tar entry: {member.name}")
            out_path = dest / member.name
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(extracted.read())
    verify_repo_payload(dest, expected_map, allow_extra=False)
    return actual_digest
