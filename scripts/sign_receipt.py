#!/usr/bin/env python3
"""Cryptographic Ed25519 signing and verification for ErrataDB verification receipts.

Uses system OpenSSL (`openssl genpkey`, `openssl pkey`, `openssl pkeyutl -rawin`) with
zero third-party cryptographic Python dependencies.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRUSTED_SIGNERS = ROOT / "keys" / "trusted_signers.json"


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def build_signing_payload(
    report: dict[str, Any],
    *,
    report_sha256: str | None = None,
    runner_identity: str | None = None,
    git_commit_sha: str | None = None,
) -> dict[str, Any]:
    integrity = report.get("integrity") if isinstance(report.get("integrity"), dict) else {}
    r_sha = report_sha256 or str(integrity.get("report_sha256") or "")
    r_id = (
        runner_identity
        if runner_identity is not None
        else str(integrity.get("runner_identity") or report.get("runner_identity") or "")
    )
    g_sha = (
        git_commit_sha
        if git_commit_sha is not None
        else str(integrity.get("git_commit_sha") or "")
    )
    return {
        "entry_id": str(report.get("entry_id") or ""),
        "badge": str(report.get("badge") or ""),
        "execution_mode": str(report.get("execution_mode") or ""),
        "input_digests": report.get("input_digests") or {},
        "report_sha256": r_sha,
        "sandbox_image_digest": str(report.get("container_image_digest") or ""),
        "runner_identity": r_id,
        "git_commit_sha": g_sha,
    }


def load_trusted_signers(path: Path = DEFAULT_TRUSTED_SIGNERS) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    signers = doc.get("signers") if isinstance(doc, dict) else {}
    return signers if isinstance(signers, dict) else {}


def generate_keypair(private_key_out: Path, public_key_out: Path) -> None:
    private_key_out.parent.mkdir(parents=True, exist_ok=True)
    public_key_out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(private_key_out)],
        check=True,
        capture_output=True,
        text=True,
    )
    os.chmod(private_key_out, 0o600)
    subprocess.run(
        ["openssl", "pkey", "-in", str(private_key_out), "-pubout", "-out", str(public_key_out)],
        check=True,
        capture_output=True,
        text=True,
    )


def sign_bytes_ed25519(payload_bytes: bytes, private_key_pem: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="erratadb-sign-") as td:
        tdir = Path(td)
        priv_path = tdir / "priv.pem"
        in_path = tdir / "payload.bin"
        sig_path = tdir / "sig.bin"
        priv_path.write_bytes(private_key_pem)
        os.chmod(priv_path, 0o600)
        in_path.write_bytes(payload_bytes)
        proc = subprocess.run(
            [
                "openssl", "pkeyutl", "-sign", "-rawin",
                "-inkey", str(priv_path),
                "-in", str(in_path),
                "-out", str(sig_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"OpenSSL Ed25519 signing failed: {proc.stderr.strip()}")
        return sig_path.read_bytes()


def verify_bytes_ed25519(payload_bytes: bytes, signature_bytes: bytes, public_key_pem: bytes) -> bool:
    with tempfile.TemporaryDirectory(prefix="erratadb-verify-") as td:
        tdir = Path(td)
        pub_path = tdir / "pub.pem"
        in_path = tdir / "payload.bin"
        sig_path = tdir / "sig.bin"
        pub_path.write_bytes(public_key_pem)
        in_path.write_bytes(payload_bytes)
        sig_path.write_bytes(signature_bytes)
        proc = subprocess.run(
            [
                "openssl", "pkeyutl", "-verify", "-rawin",
                "-pubin", "-inkey", str(pub_path),
                "-in", str(in_path),
                "-sigfile", str(sig_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0


def sign_verification_report(
    report: dict[str, Any],
    *,
    private_key_pem: bytes,
    public_key_id: str,
    runner_identity: str = "",
    git_commit_sha: str = "",
) -> dict[str, Any]:
    existing_integ = report.get("integrity") if isinstance(report.get("integrity"), dict) else {}
    eff_runner = runner_identity or str(existing_integ.get("runner_identity") or report.get("runner_identity") or "")
    eff_commit = git_commit_sha or str(existing_integ.get("git_commit_sha") or "")

    body = {k: v for k, v in report.items() if k != "integrity"}
    report_sha = hashlib.sha256(canonical_json_bytes(body)).hexdigest()
    payload = build_signing_payload(
        body,
        report_sha256=report_sha,
        runner_identity=eff_runner,
        git_commit_sha=eff_commit,
    )
    payload_bytes = canonical_json_bytes(payload)
    payload_sha = hashlib.sha256(payload_bytes).hexdigest()
    sig_bytes = sign_bytes_ed25519(payload_bytes, private_key_pem)

    integrity: dict[str, Any] = {
        "report_sha256": report_sha,
        "signature_status": "signed_ed25519",
        "signature_b64": base64.b64encode(sig_bytes).decode("ascii"),
        "public_key_id": public_key_id,
        "signed_payload_sha256": payload_sha,
    }
    if eff_runner:
        integrity["runner_identity"] = eff_runner
    if eff_commit:
        integrity["git_commit_sha"] = eff_commit

    signed = dict(body)
    signed["integrity"] = integrity
    return signed


def verify_verification_report(
    report: dict[str, Any],
    *,
    trusted_signers_path: Path = DEFAULT_TRUSTED_SIGNERS,
    trusted_signers: dict[str, dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    integrity = report.get("integrity")
    if not isinstance(integrity, dict):
        return False, "Missing integrity object"
    if integrity.get("signature_status") != "signed_ed25519":
        return False, f"Receipt is not Ed25519-signed (signature_status={integrity.get('signature_status')!r})"

    key_id = str(integrity.get("public_key_id") or "").strip()
    sig_b64 = str(integrity.get("signature_b64") or "").strip()
    declared_payload_sha = str(integrity.get("signed_payload_sha256") or "").strip()
    if not key_id or not sig_b64 or not declared_payload_sha:
        return False, "signed_ed25519 receipt missing required signature_b64, public_key_id, or signed_payload_sha256"

    body = {k: v for k, v in report.items() if k != "integrity"}
    expected_report_sha = hashlib.sha256(canonical_json_bytes(body)).hexdigest()
    if integrity.get("report_sha256") != expected_report_sha:
        return False, "report_sha256 mismatch against report body"

    signers = trusted_signers if trusted_signers is not None else load_trusted_signers(trusted_signers_path)
    signer = signers.get(key_id)
    if not isinstance(signer, dict):
        return False, f"Unknown public_key_id '{key_id}' not found in trusted_signers.json"
    if signer.get("status") not in ("active", None):
        return False, f"Signer '{key_id}' is not active (status={signer.get('status')!r})"
    pub_pem_str = str(signer.get("public_key_pem") or "").strip()
    if not pub_pem_str:
        return False, f"Signer '{key_id}' missing public_key_pem"

    payload = build_signing_payload(report)
    payload_bytes = canonical_json_bytes(payload)
    actual_payload_sha = hashlib.sha256(payload_bytes).hexdigest()
    if declared_payload_sha != actual_payload_sha:
        return False, "signed_payload_sha256 mismatch against canonical signing payload"

    try:
        sig_bytes = base64.b64decode(sig_b64, validate=True)
    except Exception as exc:
        return False, f"Invalid base64 signature_b64: {exc}"

    if not verify_bytes_ed25519(payload_bytes, sig_bytes, pub_pem_str.encode("utf-8")):
        return False, f"Ed25519 signature verification failed for key '{key_id}'"

    return True, f"Verified Ed25519 signature by '{key_id}'"


def main() -> int:
    parser = argparse.ArgumentParser(description="Ed25519 signing and verification for ErrataDB receipts.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_kg = sub.add_parser("keygen", help="Generate an Ed25519 PEM keypair via system openssl.")
    p_kg.add_argument("--private-out", required=True, type=Path)
    p_kg.add_argument("--public-out", required=True, type=Path)

    p_sign = sub.add_parser("sign", help="Sign a verification.json file in place (or to --output).")
    p_sign.add_argument("report", type=Path)
    p_sign.add_argument("--key", type=Path, help="Path to Ed25519 private key PEM (or set ERRATADB_SIGNING_PRIVATE_KEY).")
    p_sign.add_argument("--key-id", default=os.environ.get("ERRATADB_SIGNING_KEY_ID", "erratadb-ci-ed25519-2026"))
    p_sign.add_argument("--runner-identity", default=os.environ.get("GITHUB_WORKFLOW_REF", ""))
    p_sign.add_argument("--git-commit-sha", default=os.environ.get("GITHUB_SHA", ""))
    p_sign.add_argument("--output", type=Path, help="Optional output file (defaults to overwriting report in place).")

    p_ver = sub.add_parser("verify", help="Verify an Ed25519-signed verification.json against trusted_signers.json.")
    p_ver.add_argument("report", type=Path)
    p_ver.add_argument("--trusted-signers", type=Path, default=DEFAULT_TRUSTED_SIGNERS)

    args = parser.parse_args()

    if args.cmd == "keygen":
        generate_keypair(args.private_out, args.public_out)
        print(f"Generated Ed25519 keypair: private={args.private_out}, public={args.public_out}")
        return 0

    if args.cmd == "sign":
        if args.key:
            priv_pem = args.key.read_bytes()
        elif os.environ.get("ERRATADB_SIGNING_PRIVATE_KEY"):
            priv_pem = os.environ["ERRATADB_SIGNING_PRIVATE_KEY"].encode("utf-8")
        else:
            print("ERROR: Supply --key or set ERRATADB_SIGNING_PRIVATE_KEY.", file=sys.stderr)
            return 2
        report = json.loads(args.report.read_text(encoding="utf-8"))
        signed = sign_verification_report(
            report,
            private_key_pem=priv_pem,
            public_key_id=args.key_id,
            runner_identity=args.runner_identity,
            git_commit_sha=args.git_commit_sha,
        )
        out_path = args.output or args.report
        out_path.write_text(json.dumps(signed, indent=2) + "\n", encoding="utf-8")
        print(f"Signed {out_path} with key_id={args.key_id} (payload_sha256={signed['integrity']['signed_payload_sha256'][:16]}...)")
        return 0

    if args.cmd == "verify":
        report = json.loads(args.report.read_text(encoding="utf-8"))
        ok, msg = verify_verification_report(report, trusted_signers_path=args.trusted_signers)
        if ok:
            print(f"OK: {msg}")
            return 0
        print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
