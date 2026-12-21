"""Validate all policy templates, using a representative anchor ARN before creation."""

import json
from pathlib import Path
import string
import subprocess

account = "992382747916"
for template, kind in [
    ("objects", None),
    ("trust", "AWS::IAM::AssumeRolePolicyDocument"),
    ("transport", "AWS::S3::Bucket"),
]:
    policy = string.Template(Path(template + ".json.tftpl").read_text()).substitute(
        bucket=f"arn:aws:s3:::homelab-llm-chat-{account}-us-east-1-an",
        anchor=f"arn:aws:rolesanywhere:us-east-1:{account}:trust-anchor/11111111-1111-1111-1111-111111111111",
        account=account,
    )
    args = ["aws", "accessanalyzer", "validate-policy", "--output", "json",
            "--policy-document", policy, "--policy-type",
            "RESOURCE_POLICY" if kind else "IDENTITY_POLICY"]
    if kind:
        args += ["--validate-policy-resource-type", kind]
    findings = json.loads(subprocess.check_output(args))["findings"]
    if findings:
        raise SystemExit(f"{template}: {findings}")
    print(template, "passed Access Analyzer")
