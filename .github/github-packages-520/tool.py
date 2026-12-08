#!/usr/bin/env python3
"""CLI entrypoint for the GitHub Packages v5.2.0 workflow."""

import argparse
import os
import sys
from pathlib import Path

from manifest import MAVEN_REGISTRY_URL, VerificationError, package_payload
from preflight import DEFAULT_API_BASE, run_preflight, verify_source
from publish import PublishRequest, run_publish


def _cmd_verify_source(args):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    verify_source(
        args.repository, args.repo_dir, args.manifest, token, api_base=args.api_base
    )
    print("source verification passed")


def _cmd_package(args):
    digest = package_payload(
        args.repo_dir, args.manifest, args.archive, args.digest_file
    )
    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as handle:
            handle.write(f"archive_sha256={digest}\n")
    print(f"packaged verified payload archive: {digest}")


def _cmd_preflight(args):
    token = os.environ.get("GITHUB_TOKEN") or ""
    states = run_preflight(
        args.repository, args.manifest, token, api_base=args.api_base
    )
    for artifact, state in states.items():
        print(f"{artifact}: {state}")
    print("preflight passed: all 6 coordinates absent for 5.2.0")


def _cmd_publish(args):
    request = PublishRequest(
        repository=args.repository,
        ref=args.ref,
        manifest_path=args.manifest,
        archive_path=args.archive,
        digest_path=args.digest_file,
        expected_archive_sha256=args.expected_archive_sha256,
        work_dir=args.work_dir,
        registry_url=args.registry_url,
    )
    deployed = run_publish(request)
    print(f"published {len(deployed)} coordinates: {', '.join(deployed)}")


def build_parser():
    parser = argparse.ArgumentParser(
        description="GitHub Packages 5.2.0 workflow helper"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser("verify-source")
    p_verify.add_argument("--repository", required=True)
    p_verify.add_argument("--repo-dir", required=True)
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--api-base", default=DEFAULT_API_BASE)
    p_verify.set_defaults(func=_cmd_verify_source)

    p_pkg = sub.add_parser("package")
    p_pkg.add_argument("--repo-dir", required=True)
    p_pkg.add_argument("--manifest", required=True)
    p_pkg.add_argument("--archive", required=True)
    p_pkg.add_argument("--digest-file", required=True)
    p_pkg.add_argument("--github-output", default="")
    p_pkg.set_defaults(func=_cmd_package)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repository", required=True)
    p_pre.add_argument("--manifest", required=True)
    p_pre.add_argument("--api-base", default=DEFAULT_API_BASE)
    p_pre.set_defaults(func=_cmd_preflight)

    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--repository", required=True)
    p_pub.add_argument("--ref", required=True)
    p_pub.add_argument("--manifest", required=True)
    p_pub.add_argument("--archive", required=True)
    p_pub.add_argument("--digest-file", required=True)
    p_pub.add_argument("--expected-archive-sha256", required=True)
    p_pub.add_argument("--work-dir", required=True)
    p_pub.add_argument("--registry-url", default=MAVEN_REGISTRY_URL)
    p_pub.set_defaults(func=_cmd_publish)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except VerificationError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
