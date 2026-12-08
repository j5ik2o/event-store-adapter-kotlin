"""Ordered, single-attempt Maven deploy-file publisher for verified Kotlin v5.2.0 artifacts."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from manifest import (
    EXPECTED_REF,
    EXPECTED_REPOSITORY,
    EXPECTED_VERSION,
    GROUP_PATH,
    MAVEN_REGISTRY_URL,
    PUBLISH_ORDER,
    VerificationError,
    verify_and_extract_archive,
)

DEPLOY_PLUGIN_GOAL = "org.apache.maven.plugins:maven-deploy-plugin:3.1.4:deploy-file"
REPOSITORY_ID = "github"

SETTINGS_XML = """<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">
  <servers>
    <server>
      <id>github</id>
      <username>${env.GITHUB_ACTOR}</username>
      <password>${env.GITHUB_TOKEN}</password>
    </server>
  </servers>
</settings>
"""


class PublishError(VerificationError):
    pass


@dataclass(frozen=True)
class PublishRequest:
    """Verified inputs and deploy destination for one GitHub Packages publish run."""

    repository: str
    ref: str
    manifest_path: str | Path
    archive_path: str | Path
    digest_path: str | Path
    expected_archive_sha256: str
    work_dir: str | Path
    registry_url: str = MAVEN_REGISTRY_URL


def build_deploy_command(
    repo_dir,
    artifact,
    settings_path,
    global_settings_path,
    local_m2_dir,
    registry_url=MAVEN_REGISTRY_URL,
):
    """Build exact mvn deploy:deploy-file arguments for one Kotlin 5.2.0 coordinate."""
    prefix = (
        Path(repo_dir)
        / GROUP_PATH
        / artifact
        / EXPECTED_VERSION
        / f"{artifact}-{EXPECTED_VERSION}"
    )
    jar_file = f"{prefix}.jar"
    pom_file = f"{prefix}.pom"
    module_file = f"{prefix}.module"
    sources_file = f"{prefix}-sources.jar"
    javadoc_file = f"{prefix}-javadoc.jar"
    for required in (jar_file, pom_file, module_file, sources_file, javadoc_file):
        if not Path(required).is_file():
            raise PublishError(
                f"missing required artifact file before deploy: {required}"
            )
    return [
        "mvn",
        "-B",
        "-s",
        str(settings_path),
        "-gs",
        str(global_settings_path),
        f"-Dmaven.repo.local={local_m2_dir}",
        DEPLOY_PLUGIN_GOAL,
        f"-Durl={registry_url}",
        f"-DrepositoryId={REPOSITORY_ID}",
        f"-Dfile={jar_file}",
        f"-DpomFile={pom_file}",
        f"-Dfiles={module_file},{sources_file},{javadoc_file}",
        "-Dtypes=module,jar,jar",
        "-Dclassifiers=,sources,javadoc",
        "-DgeneratePom=false",
        "-DretryFailedDeploymentCount=1",
    ]


def write_maven_settings(work_dir):
    """Write settings.xml (referencing env vars only) and empty global settings."""
    root = Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    settings_path = root / "settings.xml"
    global_settings_path = root / "empty-settings.xml"
    settings_path.write_text(SETTINGS_XML, encoding="utf-8")
    os.chmod(settings_path, 0o600)
    global_settings_path.write_text("<settings/>\n", encoding="utf-8")
    os.chmod(global_settings_path, 0o600)
    return settings_path, global_settings_path


def run_publish(request, runner=subprocess.run):
    """Re-verify archive and deploy all 6 Kotlin coordinates once in dependency order, stopping on first failure."""
    if request.repository != EXPECTED_REPOSITORY:
        raise PublishError(
            f"repository mismatch: expected {EXPECTED_REPOSITORY}, got {request.repository}"
        )
    if request.ref != EXPECTED_REF:
        raise PublishError(
            f"publish is only allowed from {EXPECTED_REF}, got {request.ref}"
        )
    if not os.environ.get("GITHUB_ACTOR") or not os.environ.get("GITHUB_TOKEN"):
        raise PublishError("GITHUB_ACTOR and GITHUB_TOKEN must be set in environment")

    root = Path(request.work_dir)
    extract_dir = root / "payload"
    local_m2_dir = root / "m2"
    verify_and_extract_archive(
        request.archive_path,
        request.digest_path,
        request.expected_archive_sha256,
        request.manifest_path,
        extract_dir,
    )
    settings_path, global_settings_path = write_maven_settings(root)

    deployed = []
    for artifact in PUBLISH_ORDER:
        cmd = build_deploy_command(
            extract_dir,
            artifact,
            settings_path,
            global_settings_path,
            local_m2_dir,
            registry_url=request.registry_url,
        )
        result = runner(cmd, check=False)
        if result.returncode != 0:
            raise PublishError(
                f"deploy failed for {artifact} (exit {result.returncode}); stopping immediately without retry or deletion; already deployed={deployed}"
            )
        deployed.append(artifact)
    return deployed
