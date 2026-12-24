"""Deliver one reviewed Studio runtime identity through the protected runner."""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from typing import NamedTuple

ACCOUNT = "992382747916"
REGION = "us-east-1"
BUCKET = f"homelab-gemini-active-{ACCOUNT}-{REGION}-an"
ARCHIVE_BUCKET = f"agent-platform-studio-{ACCOUNT}-{REGION}"
NAMESPACE = "homelab-services"


class Target(NamedTuple):
    resource: str
    mount: str
    profile: str
    role: str
    subject: str
    bucket: str = BUCKET
    certificate_file: str = "tls.crt"
    key_file: str = "tls.key"


SUFFIX = r"[a-z0-9][a-z0-9-]{0,31}"
ROLES = {
    "web": Target("gemini-active-objects", "/objects", "default", "homelab/homelab-gemini-active-web",
                  r"gemini-active-web-(?!generation-)" + SUFFIX),
    # Same role as web, separate leaf. IAM allows 32 characters after "web-".
    "generation": Target("gemini-generation-active-objects", "/objects", "default",
                         "homelab/homelab-gemini-active-web", r"gemini-active-web-generation-[a-z0-9][a-z0-9-]{0,20}"),
    "writer": Target("gemini-backup-writer", "/backup-identity", "profile studio-backup",
                     "homelab/homelab-gemini-catalog-writer", "gemini-catalog-writer-" + SUFFIX),
    "monitor": Target("gemini-recovery-monitor", "/recovery-identity", "profile studio-backup",
                      "homelab/homelab-gemini-catalog-monitor", "gemini-catalog-monitor-" + SUFFIX),
    "portable-writer": Target("gemini-portable-backup-writer", "/writer", "profile studio-backup",
                              "homelab/homelab-gemini-portable-writer", "gemini-portable-writer-" + SUFFIX),
    "portable-verifier": Target("gemini-portable-backup-verifier", "/verifier", "profile studio-backup",
                                "homelab/homelab-gemini-portable-verifier", "gemini-portable-verifier-" + SUFFIX),
    # The archive sync identity predates the pathed roles and pins one subject.
    "archive": Target("gemini-portable-archive", "/archive", "default", "homelab-gemini-sync", "gemini-sync",
                      ARCHIVE_BUCKET, "cert.pem", "key.pem"),
}
UUID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
FIELDS = {"bucket", "trust_anchor", "profile", "role", "certificate", "private_key"}


def openssl(args, data):
    result = subprocess.run(["openssl", *args], input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=10, check=True)
    return result.stdout


def secret_manifest(target, bundle):
    selected = ROLES[target]
    if (not isinstance(bundle, dict) or set(bundle) != FIELDS
            or not all(isinstance(value, str) and value for value in bundle.values())):
        raise ValueError("Invalid credential bundle fields")
    ra = f"arn:aws:rolesanywhere:{REGION}:{ACCOUNT}:"
    if (bundle["bucket"] != selected.bucket
            or bundle["role"] != f"arn:aws:iam::{ACCOUNT}:role/{selected.role}"
            or not re.fullmatch(ra + "trust-anchor/" + UUID, bundle["trust_anchor"])
            or not re.fullmatch(ra + "profile/" + UUID, bundle["profile"])):
        raise ValueError("Credential coordinates do not match this runtime target")

    cert = bundle["certificate"].strip().encode() + b"\n"
    key = bundle["private_key"].strip().encode() + b"\n"
    if (not re.fullmatch(rb"-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----\n", cert)
            or not re.fullmatch(rb"-----BEGIN (PRIVATE KEY|EC PRIVATE KEY|RSA PRIVATE KEY)-----\n"
                                rb"[A-Za-z0-9+/=\s]+-----END \1-----\n", key)):
        raise ValueError("Expected one leaf certificate and one unencrypted private key")
    openssl(["x509", "-noout", "-checkend", "86400"], cert)
    subject = openssl(["x509", "-noout", "-subject", "-nameopt", "sep_multiline,sname"], cert)
    subjects = re.findall(rb"^\s*CN\s*=\s*([^\r\n]+)$", subject, re.MULTILINE)
    if len(subjects) != 1 or not re.fullmatch(selected.subject.encode(), subjects[0]):
        raise ValueError("Certificate subject does not match this runtime target")
    if openssl(["x509", "-pubkey", "-noout"], cert) != openssl(["pkey", "-pubout", "-passin", "pass:"], key):
        raise ValueError("Leaf certificate and private key do not match")

    config = (
        f"[{selected.profile}]\nregion = {REGION}\n"
        "credential_process = /usr/local/bin/aws_signing_helper credential-process"
        f" --certificate {selected.mount}/{selected.certificate_file}"
        f" --private-key {selected.mount}/{selected.key_file}"
        f" --trust-anchor-arn {bundle['trust_anchor']} --profile-arn {bundle['profile']}"
        f" --role-arn {bundle['role']} --session-duration 900\n"
    ).encode()
    return {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": selected.resource, "namespace": NAMESPACE},
        "data": {field: base64.b64encode(value).decode() for field, value in {
            "bucket": selected.bucket.encode(), "config": config,
            selected.certificate_file: cert, selected.key_file: key,
        }.items()},
    }


def deliver(manifest, operation, kubeconfig, kubectl):
    if operation not in {"plan", "apply"} or not os.path.isabs(kubeconfig):
        raise ValueError("Expected an explicit protected kubeconfig and supported operation")
    command = [
        kubectl, "--kubeconfig", kubeconfig, "--namespace", NAMESPACE, "--request-timeout=20s",
        "apply", "--server-side", "--field-manager=studio-credential-delivery", "-f", "-",
    ]
    payload = json.dumps(manifest).encode()
    subprocess.run(command + ["--dry-run=server"], input=payload, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
    if operation == "apply":
        subprocess.run(command, input=payload, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=25)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("plan", "apply"))
    parser.add_argument("target", choices=tuple(ROLES))
    parser.add_argument("--kubeconfig", required=True)
    parser.add_argument("--kubectl", required=True)
    args = parser.parse_args()
    try:
        bundle = json.loads(os.environ.pop("STUDIO_CREDENTIAL_BUNDLE", ""))
        deliver(secret_manifest(args.target, bundle), args.operation, args.kubeconfig, args.kubectl)
    except (ValueError, OSError, subprocess.SubprocessError):
        print("Studio credential validation or API request failed. No credential data was logged.", file=sys.stderr)
        return 1
    print(f"Studio credential {args.operation} completed for {ROLES[args.target].resource}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
