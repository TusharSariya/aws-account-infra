#!/usr/bin/env python3
"""Stage Studio Roles Anywhere credentials offline and guard protected storage plans."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile


ROLE_GROUPS = {
    "active": ("web", "recovery"),
    "catalog": ("writer", "monitor", "restore"),
}
INPUTS = {
    "active": ("GEMINI_ACTIVE_STORAGE", "TF_VAR_gemini_active_storage"),
    "catalog": ("GEMINI_CATALOG_BACKUP", "TF_VAR_gemini_catalog_backup"),
}
NAME_SUFFIX = r"[a-z0-9][a-z0-9-]{0,31}"
CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END CERTIFICATE-----")
ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = """[issuer]
basicConstraints=critical,CA:true,pathlen:0
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
[leaf]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid:always
"""


def run(args, *, env=None, data=None):
    result = subprocess.run(args, env=env, input=data, capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"{args[0]} {args[1]} failed; diagnostic output withheld")
    return result.stdout


class RolloutFailure(Exception):
    """A diagnostic composed only from fixed labels."""


def tofu_failure(result):
    output = (result.stdout + b"\n" + result.stderr).lower()
    checks = (
        (rb"accessdenied|access denied|unauthorizedoperation|not authorized|forbidden|status code: 403",
         "AWS authorization denied"),
        (rb"shared config profile|credential chain|valid credential sources|expiredtoken|invalidclienttokenid|unrecognizedclient",
         "AWS credentials or profile unavailable"),
        (rb"error acquiring the state lock|error locking state|conditionalcheckfailedexception",
         "state lock unavailable"),
        (rb"invalid value for (input )?variable|no value for required variable|resource precondition failed",
         "variable or resource validation failed"),
        (rb"backend initialization required|error configuring (the )?s3 backend|failed to load state",
         "backend or state unavailable"),
        (rb"failed to (load|install) provider|could not load plugin|failed to query available provider packages",
         "provider initialization failed"),
    )
    for pattern, label in checks:
        if re.search(pattern, output):
            return label
    return "unclassified error"


def run_tofu(tofu, phase, arguments, env):
    try:
        result = subprocess.run(tofu + [phase, *arguments], env=env, capture_output=True, check=False)
    except OSError:
        raise RolloutFailure(f"OpenTofu {phase}: executable unavailable") from None
    if result.returncode:
        raise RolloutFailure(f"OpenTofu {phase}: {tofu_failure(result)}")
    return result.stdout


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate configuration field")
        result[key] = value
    return result


def public_config(raw, group):
    configs = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(configs, dict) or set(configs) != set(ROLE_GROUPS[group]):
        raise ValueError("Configuration must include every role in the selected identity group")
    issuers = set()
    for role, config in configs.items():
        if not isinstance(config, dict) or set(config) != {"ca_pem", "allowed_names", "enabled"}:
            raise ValueError("Invalid public configuration fields")
        pem = config["ca_pem"]
        if not isinstance(pem, str) or not CERTIFICATE.fullmatch(pem.strip()):
            raise ValueError("A single public PEM certificate is required per role")
        der = ssl.PEM_cert_to_DER_cert(pem.strip())
        if der in issuers:
            raise ValueError("Each role must use a separate issuer")
        issuers.add(der)
        names = config["allowed_names"]
        if (
            not isinstance(config["enabled"], bool)
            or not isinstance(names, list)
            or not 1 <= len(names) <= 2
            or not all(isinstance(name, str) and re.fullmatch(f"gemini-{group}-{role}-{NAME_SUFFIX}", name) for name in names)
            or len(set(names)) != len(names)
        ):
            raise ValueError("Invalid role, subject, or activation flag")
        config["allowed_names"] = sorted(names)
        # The PEM shape alone does not prove its payload is an X.509 certificate.
        run(["openssl", "x509", "-noout", "-checkend", "0"], data=pem.encode())
    return configs


def pass_file(path):
    path = path.resolve(strict=True)
    mode = path.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("Passphrase files must be private regular files")
    with path.open("rb") as handle:
        if not handle.readline().strip():
            raise ValueError("A passphrase is required on the first line")
    return f"file:{path}"


def issue(args):
    if args.role not in ROLE_GROUPS[args.group]:
        raise ValueError("Role does not belong to the selected identity group")
    if not re.fullmatch(NAME_SUFFIX, args.suffix):
        raise ValueError("Invalid leaf subject suffix")
    issuer_pass = pass_file(args.issuer_pass_file)
    leaf_pass = pass_file(args.leaf_pass_file)
    if issuer_pass == leaf_pass:
        raise ValueError("Use separate passphrase files for issuer and leaf")
    dest = args.directory.resolve()
    if dest.is_relative_to(ROOT):
        raise ValueError("Stage custody files outside the repository")
    dest.mkdir(mode=0o700)
    ca = str(dest / "issuer.pem")
    ca_key = str(dest / "issuer.encrypted.pem")
    leaf = str(dest / "leaf.pem")
    leaf_key = str(dest / "leaf.encrypted.pem")
    name = f"gemini-{args.group}-{args.role}-{args.suffix}"
    os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(dir=dest) as draft:
            ext = Path(draft) / "extensions.cnf"
            ext.write_text(EXTENSIONS)
            csr = str(Path(draft) / "leaf.csr")
            for key, pin in [(ca_key, issuer_pass), (leaf_key, leaf_pass)]:
                run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
                     "-aes-256-cbc", "-pass", pin, "-out", key])
            run(["openssl", "req", "-new", "-x509", "-sha256", "-days", "730",
                 "-key", ca_key, "-passin", issuer_pass, "-subj", f"/CN=gemini-{args.group}-{args.role}-issuer",
                 "-config", str(ext), "-extensions", "issuer", "-out", ca])
            run(["openssl", "req", "-new", "-sha256", "-key", leaf_key, "-passin", leaf_pass,
                 "-subj", f"/CN={name}", "-out", csr])
            run(["openssl", "x509", "-req", "-sha256", "-days", "30", "-in", csr,
                 "-CA", ca, "-CAkey", ca_key, "-passin", issuer_pass,
                 "-set_serial", "0x" + os.urandom(16).hex(), "-extfile", str(ext), "-extensions", "leaf", "-out", leaf])
        run(["openssl", "verify", "-purpose", "sslclient", "-CAfile", ca, leaf])
    except (ValueError, OSError):
        shutil.rmtree(dest)
        raise


def config_from_leaf(group, role, issuer, leaves, enabled):
    names = []
    for leaf in leaves:
        run(["openssl", "verify", "-purpose", "sslclient", "-CAfile", str(issuer), str(leaf)])
        subject = run(["openssl", "x509", "-in", str(leaf), "-noout", "-subject", "-nameopt", "RFC2253"]).decode().strip()
        if not subject.startswith(f"subject=CN=gemini-{group}-{role}-"):
            raise ValueError("Certificate subject does not match the designated role")
        names.append(subject.removeprefix("subject=CN="))
    return {"ca_pem": issuer.read_text(), "allowed_names": names, "enabled": enabled}


def write_public_input(args):
    data = {
        role: config_from_leaf(args.group, role, getattr(args, f"{role}_issuer"), getattr(args, f"{role}_leaf"),
                               getattr(args, f"enable_{role}"))
        for role in ROLE_GROUPS[args.group]
    }
    serialized = json.dumps(data)
    public_config(serialized, args.group)
    output = args.output.resolve()
    if output.is_relative_to(ROOT):
        raise ValueError("Keep protected CI input outside the repository")
    os.umask(0o077)
    with output.open("x") as handle:
        handle.write(serialized + "\n")


# Top-level AWS provider schema names permitted in reports. Never descend into
# tag, policy, certificate, or other provider objects.
IDENTITY_FIELDS = {
    "aws_iam_policy": "arn attachment_count description id name name_prefix path policy policy_id tags tags_all",
    "aws_iam_role": (
        "arn assume_role_policy create_date description force_detach_policies id inline_policy "
        "managed_policy_arns max_session_duration name name_prefix path permissions_boundary tags tags_all unique_id"
    ),
    "aws_iam_role_policy_attachment": "id policy_arn role",
    "aws_rolesanywhere_profile": (
        "accept_role_session_name arn duration_seconds enabled id managed_policy_arns name "
        "require_instance_properties role_arns session_policy tags tags_all"
    ),
    "aws_rolesanywhere_trust_anchor": "arn enabled id name notification_settings source tags tags_all",
}
STORAGE_FIELDS = {
    "aws_s3_bucket": (
        "acceleration_status acl arn bucket bucket_domain_name bucket_namespace bucket_prefix bucket_region "
        "bucket_regional_domain_name cors_rule force_destroy grant hosted_zone_id id lifecycle_rule logging "
        "object_lock_configuration object_lock_enabled policy region replication_configuration request_payer "
        "server_side_encryption_configuration tags tags_all versioning website website_domain website_endpoint"
    ),
    "aws_s3_bucket_lifecycle_configuration": "bucket expected_bucket_owner id region rule transition_default_minimum_object_size",
    "aws_s3_bucket_ownership_controls": "bucket id region rule",
    "aws_s3_bucket_policy": "bucket id policy region",
    "aws_s3_bucket_public_access_block": (
        "block_public_acls block_public_policy bucket id ignore_public_acls region restrict_public_buckets skip_destroy"
    ),
    "aws_s3_bucket_server_side_encryption_configuration": "bucket expected_bucket_owner id region rule",
    "aws_s3_bucket_versioning": "bucket expected_bucket_owner id mfa region versioning_configuration",
}
PROTECTED_FIELDS = IDENTITY_FIELDS | STORAGE_FIELDS
ACTION_LABELS = {
    ("no-op",): "no-op",
    ("create",): "create",
    ("read",): "read",
    ("update",): "update",
    ("delete",): "delete",
    ("create", "delete"): "create/delete",
    ("delete", "create"): "delete/create",
    ("forget",): "forget",
    ("create", "forget"): "create/forget",
}
OUTPUTS = {"gemini_active_storage", "gemini_catalog_backup"}
SAFE_ACTIONS = {("create",), ("update",)}


def protected_address(address):
    match = re.fullmatch(r'(aws_[a-z0-9_]+)\.(gemini_active|gemini_catalog_backup)\[(0|"[a-z]+")\]', address)
    if not match:
        return False
    resource, kind, index = match.groups()
    if resource in STORAGE_FIELDS:
        return kind == "gemini_active" and index == "0"
    group = {"gemini_active": "active", "gemini_catalog_backup": "catalog"}.get(kind)
    return resource in IDENTITY_FIELDS and index.strip('"') in ROLE_GROUPS[group]


def rejected_resource(field, address, actions, change, moved_or_imported):
    label = ACTION_LABELS.get(actions, "unsupported")
    if not protected_address(address):
        kind = "Unrelated resource drift" if field == "resource_drift" else "Unrelated resource action"
        return f"{kind} · `{label}`"

    if field == "resource_drift":
        kind = "Protected resource drift"
    elif moved_or_imported:
        kind = "Protected resource move or import"
    else:
        kind = "Unsupported protected resource action"
    resource = address.split(".", 1)[0]
    before = change["before"] if isinstance(change.get("before"), dict) else {}
    after = change["after"] if isinstance(change.get("after"), dict) else {}
    names = [name for name in PROTECTED_FIELDS[resource].split() if before.get(name) != after.get(name)]
    fields = ", ".join(f"`{name}`" for name in sorted(names))
    note = f" · {fields}" if fields else ""
    return f"{kind} · `{label}` `{address}`{note}"


def reviewed_plan(saved, configs, revision):
    resources = []
    blocked = set()
    for field in ("resource_changes", "resource_drift"):
        for item in saved.get(field, []):
            change = item["change"]
            actions = tuple(change["actions"])
            moved_or_imported = item.get("previous_address") or change.get("importing")
            if actions == ("no-op",) and not moved_or_imported:
                continue
            address = item["address"]
            if (
                field == "resource_drift" or moved_or_imported
                or not protected_address(address) or actions not in SAFE_ACTIONS
            ):
                blocked.add(rejected_resource(field, address, actions, change, moved_or_imported))
            else:
                resources.append((address, change))
    outputs = []
    for name, change in saved.get("output_changes", {}).items():
        actions = tuple(change["actions"])
        if actions == ("no-op",):
            continue
        if name not in OUTPUTS:
            blocked.add(f"Unrelated output action · `{ACTION_LABELS.get(actions, 'unsupported')}`")
        elif actions not in SAFE_ACTIONS:
            blocked.add(f"Unsupported protected output action · `{ACTION_LABELS.get(actions, 'unsupported')}` `{name}`")
        else:
            outputs.append((name, change))
    if blocked:
        print("### Rejected Gemini storage plan", flush=True)
        for item in sorted(blocked):
            print(f"- {item}", flush=True)
        raise RolloutFailure("Recovery plan includes changes outside the reviewed storage rollout or detected drift")
    record = {
        "revision": revision,
        "inputs": configs,
        "resources": sorted(resources),
        "outputs": sorted(outputs),
    }
    digest = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, sorted(resources + outputs)


REFRESH_FIELDS = {
    "aws_iam_policy": {"attachment_count", "tags"},
    "aws_iam_role": {"managed_policy_arns", "tags"},
    "aws_rolesanywhere_profile": {"managed_policy_arns", "tags"},
    "aws_rolesanywhere_trust_anchor": {"tags"},
    "aws_s3_bucket": {"lifecycle_rule", "policy", "tags", "versioning"},
}


def refresh_require(condition, reason):
    if not condition:
        raise RolloutFailure(f"State-only refresh rejected: {reason}")


def refresh_drift(saved):
    refresh_require(
        saved.get("errored") is not True and saved.get("complete") is not False and not saved.get("deferred_changes"),
        "the plan is incomplete",
    )
    for item in saved.get("resource_changes", []):
        change = item["change"]
        refresh_require(
            change["actions"] == ["no-op"] and change.get("before") == change.get("after")
            and not item.get("previous_address") and not change.get("importing") and not change.get("after_unknown"),
            "a resource change, import or move is pending",
        )
    for change in saved.get("output_changes", {}).values():
        refresh_require(
            change["actions"] == ["no-op"] and change.get("before") == change.get("after")
            and not change.get("after_unknown"),
            "an output change is pending",
        )
    return sorted(saved.get("resource_drift", []), key=lambda item: item["address"])


def only_block(value):
    refresh_require(isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict),
                    "an expected singleton bucket block is missing")
    return value[0]


def no_filter(value):
    # The v6.64 provider can represent an empty filter with an empty block or
    # with empty default attributes. Reject any nonempty selector.
    if value in (None, {}, [], ""):
        return True
    if isinstance(value, list):
        return len(value) == 1 and no_filter(value[0])
    if isinstance(value, dict):
        return set(value) <= {"and", "object_size_greater_than", "object_size_less_than", "prefix", "tag"} and all(
            item in (None, {}, [], "") for item in value.values()
        )
    return False


def bucket_refresh(before, after, evidence):
    scope = "gemini_active[0]"
    policy = evidence(f"aws_s3_bucket_policy.{scope}")
    versioning = evidence(f"aws_s3_bucket_versioning.{scope}")
    lifecycle = evidence(f"aws_s3_bucket_lifecycle_configuration.{scope}")
    owners = evidence(f"aws_s3_bucket_ownership_controls.{scope}")
    access = evidence(f"aws_s3_bucket_public_access_block.{scope}")
    encryption = evidence(f"aws_s3_bucket_server_side_encryption_configuration.{scope}")
    refresh_require(
        isinstance(after.get("id"), str) and bool(after["id"])
        and all(resource.get("bucket") == after["id"] for resource in [policy, versioning, lifecycle, owners, access, encryption])
        and only_block(owners["rule"])["object_ownership"] == "BucketOwnerEnforced"
        and all(access.get(field) is True for field in (
            "block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets",
        ))
        and only_block(only_block(encryption["rule"])["apply_server_side_encryption_by_default"])["sse_algorithm"] == "AES256",
        "bucket controls do not match the managed controls",
    )

    old_policy = before.get("policy")
    observed_policy = json.loads(after["policy"], object_pairs_hook=unique_pairs)
    refresh_require(
        observed_policy == json.loads(policy["policy"], object_pairs_hook=unique_pairs)
        and (old_policy in (None, "") or json.loads(old_policy, object_pairs_hook=unique_pairs) == observed_policy),
        "the bucket policy differs from the managed policy",
    )

    old_version = before.get("versioning")
    current_version = only_block(after["versioning"])
    managed_version = only_block(versioning["versioning_configuration"])
    refresh_require(
        current_version.get("enabled") is True and current_version.get("mfa_delete") in (None, False)
        and managed_version["status"] == "Enabled" and managed_version.get("mfa_delete") in (None, "", "Disabled")
        and (old_version in (None, []) or old_version == after["versioning"] or (
            set(only_block(old_version)) <= {"enabled", "mfa_delete"}
            and only_block(old_version).get("enabled") is False
            and only_block(old_version).get("mfa_delete") in (None, False)
        )),
        "bucket versioning differs from the managed configuration",
    )

    observed_rule = only_block(after["lifecycle_rule"])
    managed_rule = only_block(lifecycle["rule"])
    inactive_fields = ("expiration", "noncurrent_version_expiration", "noncurrent_version_transition", "transition")
    refresh_require(
        observed_rule.get("id") == managed_rule.get("id") == "abort-incomplete-uploads"
        and observed_rule.get("enabled") is True and managed_rule.get("status") == "Enabled"
        and observed_rule.get("abort_incomplete_multipart_upload_days") == 7
        and only_block(managed_rule["abort_incomplete_multipart_upload"])["days_after_initiation"] == 7
        and all(rule.get(name) in (None, []) for rule in (observed_rule, managed_rule) for name in inactive_fields)
        and all(rule.get("prefix") in (None, "") for rule in (observed_rule, managed_rule))
        and observed_rule.get("tags") in (None, {})
        and no_filter(managed_rule.get("filter"))
        and set(observed_rule) <= set(inactive_fields) | {"id", "enabled", "abort_incomplete_multipart_upload_days", "prefix", "tags"}
        and set(managed_rule) <= set(inactive_fields) | {"id", "status", "abort_incomplete_multipart_upload", "prefix", "filter"}
        and before.get("lifecycle_rule") in (None, [], after["lifecycle_rule"]),
        "the bucket lifecycle differs from the managed abort-only rule",
    )


def reviewed_refresh(saved, ordinary, configs, revision):
    drift = refresh_drift(saved)
    refresh_require(drift == refresh_drift(ordinary), "the refresh-only and ordinary plans disagree")
    # The refresh-only JSON leaves planned resources empty. Its prior state is
    # the provider-refreshed baseline for the saved plan.
    refreshed_state = saved["prior_state"]["values"]
    planned = {entry["address"]: entry["values"] for entry in refreshed_state["root_module"].get("resources", [])}
    configured = {entry["address"]: entry["values"] for entry in ordinary["planned_values"]["root_module"].get("resources", [])}
    refresh_require(
        refreshed_state.get("outputs", {}) == saved["planned_values"].get("outputs", {})
        == ordinary["planned_values"].get("outputs", {}),
        "the saved plans contain inconsistent outputs",
    )
    verified = {}

    def evidence(address):
        fields = planned.get(address)
        refresh_require(isinstance(fields, dict) and fields == configured.get(address),
                        "protected state evidence is missing or inconsistent")
        verified[address] = fields
        return fields

    report = []
    for item in drift:
        address = item["address"]
        change = item["change"]
        kind, _, instance = address.partition(".")
        refresh_require(
            protected_address(address) and kind in REFRESH_FIELDS
            and change["actions"] == ["update"] and not item.get("previous_address")
            and not change.get("importing") and not change.get("after_unknown")
            and isinstance(change.get("before"), dict) and isinstance(change.get("after"), dict),
            "unexpected resource drift",
        )
        before, after = change["before"], change["after"]
        fields = {key for key in before.keys() | after.keys() if key not in before or key not in after or before[key] != after[key]}
        refresh_require(bool(fields) and fields <= REFRESH_FIELDS[kind], "unexpected drift attributes")
        refresh_require(after == evidence(address), "the refreshed state does not match the drift record")
        refresh_require(before.get("tags") in (None, {}) and after.get("tags") in (None, {}), "tags changed")

        if kind in {"aws_iam_policy", "aws_iam_role"}:
            policy = evidence(f"aws_iam_policy.{instance}")
            role = evidence(f"aws_iam_role.{instance}")
            attachment = evidence(f"aws_iam_role_policy_attachment.{instance}")
            arn = policy.get("arn")
            refresh_require(
                isinstance(arn, str) and arn.startswith("arn:") and bool(role.get("name"))
                and type(policy.get("attachment_count")) is int and policy["attachment_count"] == 1
                and role.get("managed_policy_arns") == [arn] and role.get("permissions_boundary") == arn
                and attachment.get("policy_arn") == arn and attachment.get("role") == role["name"],
                "the managed policy or role attachment does not match",
            )
            if kind == "aws_iam_policy":
                old_count = before.get("attachment_count")
                refresh_require(old_count is None or (type(old_count) is int and old_count in (0, 1)),
                                "the prior attachment count is unexpected")
            else:
                refresh_require(before.get("managed_policy_arns") in (None, [], [arn]), "the prior managed policy differs")
        elif kind == "aws_rolesanywhere_profile":
            refresh_require(
                before.get("managed_policy_arns") in (None, []) and after.get("managed_policy_arns") in (None, []),
                "a Roles Anywhere profile has managed policies",
            )
        elif kind == "aws_s3_bucket":
            bucket_refresh(before, after, evidence)

        report.append((address, sorted(fields)))

    record = {"kind": "refresh-only", "revision": revision, "inputs": configs, "drift": drift, "evidence": verified}
    digest = hashlib.sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest, report


def saved_rollout_plan(tofu, plan, env, configs):
    try:
        saved = json.loads(run_tofu(tofu, "show", ["-json", plan], env))
    except (ValueError, UnicodeError):
        raise RolloutFailure("OpenTofu show: invalid saved-plan JSON") from None
    if not isinstance(saved, dict) or not isinstance(saved.get("variables"), dict):
        raise RolloutFailure("OpenTofu show: invalid saved-plan structure")
    variables = saved["variables"]
    if variables.get("aws_profile", {}).get("value") != "":
        raise RolloutFailure("Saved plan validation: an explicit AWS profile would override the CI identity")
    for group, (_, variable) in INPUTS.items():
        planned = variables.get(variable.removeprefix("TF_VAR_"), {}).get("value")
        expected = configs.get(group)
        if planned is not None and expected is not None:
            # OpenTofu serializes each input set as an array.
            for role in planned.values():
                role["allowed_names"].sort()
        if planned != expected:
            raise ValueError("Recovery plan input differs from protected configuration")
    return saved


def protected_rollout(args):
    if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
        raise ValueError("A full reviewed revision is required")
    if args.mode in {"apply", "refresh-apply"} and not re.fullmatch(r"[0-9a-f]{64}", args.reviewed_digest):
        raise ValueError("Apply requires a reviewed SHA-256 plan digest")
    env = os.environ.copy()
    configs = {}
    for group, (secret, variable) in INPUTS.items():
        raw = env.pop(secret, "")
        env.pop(variable, None)
        if raw:
            try:
                configs[group] = public_config(raw, group)
            except (ValueError, OSError):
                raise RolloutFailure(f"Protected input: invalid {group} configuration") from None
    if "catalog" in configs and "active" not in configs:
        raise RolloutFailure("Protected input: catalog requires active storage configuration")
    issuers = [
        ssl.PEM_cert_to_DER_cert(role["ca_pem"].strip())
        for config in configs.values() for role in config.values()
    ]
    if len(issuers) != len(set(issuers)):
        raise RolloutFailure("Protected input: issuers must be distinct across roles")
    # Ignore ambient ToFu tracing and injected arguments in this protected path.
    for name in tuple(env):
        if name.startswith(("TF_LOG", "TF_CLI_ARGS", "TOFU_LOG")):
            del env[name]
    tofu = ["tofu", f"-chdir={args.directory}"]
    run_tofu(tofu, "init", ["-input=false", "-no-color", "-lockfile=readonly"], env)
    for group, config in configs.items():
        env[INPUTS[group][1]] = json.dumps(config)
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as temp:
        plan = str(Path(temp) / "plan")
        plan_args = ["-input=false", "-no-color", "-lock-timeout=60s", "-var-file", str(args.var_file), "-var", "aws_profile="]
        flags = ["-refresh-only"] if args.mode.startswith("refresh-") else []
        run_tofu(tofu, "plan", [*plan_args, *flags, "-out", plan], env)
        saved = saved_rollout_plan(tofu, plan, env, configs)
        if args.mode.startswith("refresh-"):
            ordinary = str(Path(temp) / "ordinary")
            run_tofu(tofu, "plan", [*plan_args, "-out", ordinary], env)
            comparison = saved_rollout_plan(tofu, ordinary, env, configs)
            digest, drift = reviewed_refresh(saved, comparison, configs, args.revision)
            if args.mode == "refresh-apply" and digest != args.reviewed_digest:
                raise RolloutFailure("State-only refresh digest changed; review a new refresh plan")
            print("### Gemini storage state-only refresh", flush=True)
            for address, fields in drift:
                names = ", ".join(f"`{field}`" for field in fields)
                print(f"- `update state` `{address}` · {names}", flush=True)
            if not drift:
                print("No state changes.", flush=True)
            print(f"\nRefresh review digest: `{digest}`", flush=True)
            if args.mode == "refresh-apply" and drift:
                run_tofu(tofu, "apply", ["-input=false", "-no-color", "-lock-timeout=60s", plan], env)
                print("Recorded the reviewed state-only refresh.", flush=True)
            return

        digest, changes = reviewed_plan(saved, configs, args.revision)
        if args.mode == "apply" and digest != args.reviewed_digest:
            raise ValueError("Recovery plan digest changed; review a new plan")
        print("### Gemini storage plan", flush=True)
        for address, change in changes:
            print(f"- `{change['actions'][0]}` `{address}`", flush=True)
        if not changes:
            print("No storage changes.", flush=True)
        print(f"\nReview digest: `{digest}`", flush=True)
        if args.mode == "apply" and changes:
            run_tofu(tofu, "apply", ["-input=false", "-no-color", "-lock-timeout=60s", plan], env)
            print("Applied the reviewed recovery plan.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    command = commands.add_parser("issue")
    command.set_defaults(action=issue)
    command.add_argument("--group", choices=ROLE_GROUPS, default="active")
    command.add_argument("--role", choices=tuple(role for roles in ROLE_GROUPS.values() for role in roles), required=True)
    command.add_argument("--suffix", required=True)
    command.add_argument("--directory", type=Path, required=True)
    command.add_argument("--issuer-pass-file", type=Path, required=True)
    command.add_argument("--leaf-pass-file", type=Path, required=True)
    for group, name in (("active", "public-input"), ("catalog", "catalog-public-input")):
        command = commands.add_parser(name)
        command.set_defaults(action=write_public_input, group=group)
        for role in ROLE_GROUPS[group]:
            command.add_argument(f"--{role}-issuer", type=Path, required=True)
            command.add_argument(f"--{role}-leaf", type=Path, required=True, action="append")
            command.add_argument(f"--enable-{role}", action="store_true")
        command.add_argument("--output", type=Path, required=True)
    command = commands.add_parser("protected-rollout")
    command.set_defaults(action=protected_rollout)
    command.add_argument("--mode", choices=("plan", "apply", "refresh-plan", "refresh-apply"), required=True)
    command.add_argument("--reviewed-digest", default="")
    command.add_argument("--revision", required=True)
    command.add_argument("--directory", type=Path, required=True)
    command.add_argument("--var-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        args.action(args)
    except RolloutFailure as error:
        print(str(error), file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        # Never forward parsed values, raw JSON, subprocess output or filenames.
        print("Gemini active storage operation failed. Check input shape, custody files, and plan safety.", file=sys.stderr)
        if isinstance(error, ValueError) and str(error) in {
            "Recovery plan input differs from protected configuration",
            "Recovery plan digest changed; review a new plan",
            "Apply requires a reviewed SHA-256 plan digest",
        }:
            print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
