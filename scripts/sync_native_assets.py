#!/usr/bin/env python3
"""Build the release manifest and sync/verify clean SMS assets across repos."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any


MANIFEST_CONTRACT = "pocketfinancer.contract-release-manifest/1"
RELEASE_ID = "pocketfinancer.alert-pipeline/2"
CLAIM_LEASE_MS = 120_000
CLAIM_HEARTBEAT_MS = 15_000
AUTOMATIC_RETRY_LIMIT = 3

COMMON_SCHEMAS = (
    "schemas/sms-extractor.schema.json",
    "schemas/sms-extractor-input.schema.json",
    "schemas/sms-analysis.schema.json",
    "schemas/processing-config.schema.json",
    "schemas/processing-result.schema.json",
    "schemas/processing-trace.schema.json",
    "schemas/review-case.schema.json",
    "schemas/user-feedback.schema.json",
)
COMMON_PROFILES = (
    "profiles/currency.json",
    "profiles/account-resolution.json",
    "profiles/extractor-validation.json",
    "profiles/reason-codes.json",
    "profiles/core-en.json",
    "profiles/india.json",
    "profiles/persistence-policy.json",
    "profiles/app-catalog.json",
)
ANDROID_ASSETS = (
    "prompts/sms-extractor.txt",
    "grammars/sms-extractor.gbnf",
    *COMMON_SCHEMAS,
    *COMMON_PROFILES,
)
IOS_ASSETS = (
    "prompts/apple-fm-sms-extractor.txt",
    "schemas/apple-fm-flat.schema.json",
    *COMMON_SCHEMAS,
    *COMMON_PROFILES,
)
MANIFEST_ARTIFACTS = tuple(dict.fromkeys((*ANDROID_ASSETS, *IOS_ASSETS)))
NON_JSON_CONTRACTS = {
    "prompts/sms-extractor.txt": "pocketfinancer.extractor-prompt/2",
    "prompts/apple-fm-sms-extractor.txt": "pocketfinancer.apple-fm-extractor-prompt/2",
    "grammars/sms-extractor.gbnf": "pocketfinancer.extractor-grammar/2",
}


def _lf_bytes(path: Path) -> bytes:
    return path.read_bytes().replace(b"\r\n", b"\n")


def _read_lf_checked(path: Path, *, check: bool, errors: list[str]) -> bytes:
    raw = path.read_bytes()
    if check and b"\r" in raw:
        errors.append(f"{path}: contains CR/CRLF bytes; Unix LF is required")
    return raw.replace(b"\r\n", b"\n")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _artifact_contract(rel_path: str, data: bytes) -> str:
    if rel_path in NON_JSON_CONTRACTS:
        return NON_JSON_CONTRACTS[rel_path]
    payload = json.loads(data.decode("utf-8"))
    if rel_path == "schemas/apple-fm-flat.schema.json":
        return str(payload.get("$id") or "pocketfinancer.apple-fm-flat/1")
    contract = payload.get("contract") or payload.get("$id")
    if not isinstance(contract, str) or not contract:
        raise ValueError(f"missing contract identifier in {rel_path}")
    return contract


def build_release_manifest(
    repo_root: Path,
    *,
    check: bool = False,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    """Build the single release-manifest document from configs/sms_processing."""
    sms_root = repo_root / "configs" / "sms_processing"
    local_errors: list[str] = [] if errors is None else errors
    artifacts = []
    for rel_path in sorted(MANIFEST_ARTIFACTS):
        data = _read_lf_checked(sms_root / rel_path, check=check, errors=local_errors)
        artifacts.append(
            {
                "path": rel_path,
                "contract": _artifact_contract(rel_path, data),
                "sha256": _sha256_bytes(data),
            }
        )
    persistence_policy = json.loads(
        (sms_root / "profiles" / "persistence-policy.json").read_text(encoding="utf-8")
    )
    validation_profile = json.loads(
        (sms_root / "profiles" / "extractor-validation.json").read_text(encoding="utf-8")
    )
    runtime = validation_profile["runtime"]
    return {
        "contract": MANIFEST_CONTRACT,
        "release_id": RELEASE_ID,
        "duplicate_window_ms": persistence_policy["duplicate_window_ms"],
        "routing_policy": {
            "policy_contract": persistence_policy["contract"],
            "processing_config_contract": RELEASE_ID,
            "review_contract": persistence_policy["review_contract"],
            "processing_result_contract": persistence_policy["processing_result_contract"],
            "complete_posted": persistence_policy["complete_posted_destination"],
            "exception": persistence_policy["exception_destination"],
            "duplicate": persistence_policy["duplicate_destination"],
            "valid_none": persistence_policy["valid_none_destination"],
            "prefilter_excluded": persistence_policy["prefilter_excluded_destination"],
            "transaction_write": persistence_policy["transaction_write"],
            "retry": persistence_policy["retry_behavior"],
        },
        "runtime_policy": {
            "generation_mode": runtime["generation_mode"],
            "decoding": runtime["decoding"],
            "answer_token_limit": runtime["answer_token_limit"],
            "raw_output_utf8_byte_limit": runtime["raw_output_utf8_byte_limit"],
            "parser_deadline_ms": runtime["parser_deadline_ms"],
            "claim_lease_ms": CLAIM_LEASE_MS,
            "claim_heartbeat_ms": CLAIM_HEARTBEAT_MS,
            "automatic_retry_limit": AUTOMATIC_RETRY_LIMIT,
        },
        "artifacts": artifacts,
    }


def _manifest_bytes(
    repo_root: Path, *, check: bool = False, errors: list[str] | None = None
) -> bytes:
    manifest = build_release_manifest(repo_root, check=check, errors=errors)
    return (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _sync_tree(
    expected_files: dict[str, bytes],
    dest_dir: Path,
    *,
    check: bool,
    errors: list[str],
) -> None:
    if check:
        if not dest_dir.is_dir():
            errors.append(f"missing asset directory: {dest_dir}")
            return
        actual_paths = {
            path.relative_to(dest_dir).as_posix()
            for path in dest_dir.rglob("*")
            if path.is_file()
        }
        missing = sorted(set(expected_files) - actual_paths)
        extra = sorted(actual_paths - set(expected_files))
        if missing:
            errors.append(f"{dest_dir}: missing files: {', '.join(missing)}")
        if extra:
            errors.append(f"{dest_dir}: stale/extra files: {', '.join(extra)}")
        for rel_path, expected in sorted(expected_files.items()):
            target = dest_dir / rel_path
            if target.is_file():
                actual = target.read_bytes()
                if b"\r" in actual:
                    errors.append(f"{target}: contains CR/CRLF bytes; Unix LF is required")
                elif actual != expected:
                    errors.append(f"{target}: content differs from canonical intelligence asset")
        return

    dest_dir.mkdir(parents=True, exist_ok=True)
    for existing in list(dest_dir.rglob("*")):
        if existing.is_file():
            existing.unlink()
    for existing_dir in sorted(
        (path for path in dest_dir.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        if not any(existing_dir.iterdir()):
            existing_dir.rmdir()
    for rel_path, content in sorted(expected_files.items()):
        target = dest_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as handle:
            handle.write(content)


def _sync_single_file(
    expected: bytes,
    target: Path,
    *,
    check: bool,
    errors: list[str],
) -> None:
    if check:
        if not target.is_file():
            errors.append(f"missing fixture file: {target}")
        else:
            actual = target.read_bytes()
            if b"\r" in actual:
                errors.append(f"{target}: contains CR/CRLF bytes; Unix LF is required")
            elif actual != expected:
                errors.append(f"{target}: fixture differs from canonical prefilter-vectors.json")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as handle:
        handle.write(expected)


def sync(
    repo_root: Path,
    *,
    check: bool = False,
    manifest_only: bool = False,
    target: str = "all",
) -> int:
    """Build/check release-manifest.json and optionally sync/check Android & iOS copies."""
    if target not in {"all", "android", "ios"}:
        raise ValueError(f"unsupported target: {target!r}")
    resolved_root = Path(repo_root).resolve()
    sms_root = resolved_root / "configs" / "sms_processing"
    manifest_path = sms_root / "release-manifest.json"
    errors: list[str] = []
    manifest_raw = _manifest_bytes(resolved_root, check=check, errors=errors)

    if check:
        if not manifest_path.is_file():
            errors.append(f"missing release manifest: {manifest_path}")
        else:
            actual_manifest = manifest_path.read_bytes()
            if b"\r" in actual_manifest:
                errors.append(f"{manifest_path}: contains CR/CRLF bytes; Unix LF is required")
            elif actual_manifest != manifest_raw:
                errors.append(f"{manifest_path}: out of date with configs/sms_processing artifacts")
    else:
        with manifest_path.open("wb") as handle:
            handle.write(manifest_raw)

    if not manifest_only:
        workspace_root = resolved_root.parent
        prefilter_bytes = _read_lf_checked(
            resolved_root / "tests" / "sms_processing" / "golden" / "prefilter-vectors.json",
            check=check,
            errors=errors,
        )
        if target in {"all", "android"}:
            android_files = {"release-manifest.json": manifest_raw}
            for rel_path in ANDROID_ASSETS:
                android_files[rel_path] = _lf_bytes(sms_root / rel_path)
            android_repo = workspace_root / "pocket-financer-android"
            _sync_tree(
                android_files,
                android_repo / "pipeline" / "src" / "main" / "assets" / "sms_processing",
                check=check,
                errors=errors,
            )
            _sync_single_file(
                prefilter_bytes,
                android_repo / "pipeline" / "src" / "test" / "resources" / "prefilter-vectors.json",
                check=check,
                errors=errors,
            )
        if target in {"all", "ios"}:
            ios_files = {"release-manifest.json": manifest_raw}
            for rel_path in IOS_ASSETS:
                ios_files[rel_path] = _lf_bytes(sms_root / rel_path)
            ios_repo = workspace_root / "pocket-financer-ios"
            _sync_tree(
                ios_files,
                ios_repo / "PocketFinancer" / "Resources" / "SmsProcessing",
                check=check,
                errors=errors,
            )
            _sync_single_file(
                prefilter_bytes,
                ios_repo / "PocketFinancerTests" / "Fixtures" / "prefilter-vectors.json",
                check=check,
                errors=errors,
            )

    if errors:
        for message in errors:
            print(f"sync_native_assets error: {message}", file=sys.stderr)
        return 1
    mode = "verified" if check else "synced"
    scope = "manifest" if manifest_only else f"manifest + {target} assets"
    print(f"sync_native_assets: {mode} ({scope}).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build/verify release-manifest.json and sync assets across Android & iOS."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--manifest-only", action="store_true")
    parser.add_argument("--target", choices=("all", "android", "ios"), default="all")
    args = parser.parse_args(argv)
    return sync(
        args.repo_root,
        check=args.check,
        manifest_only=args.manifest_only,
        target=args.target,
    )


if __name__ == "__main__":
    raise SystemExit(main())
