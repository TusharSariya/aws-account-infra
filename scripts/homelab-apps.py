#!/usr/bin/env python3
"""Focused private-input, saved-plan and endpoint checks for application CI."""
import argparse
import base64
import hashlib
import ipaddress
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import time
import sys
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from cache_download import fetch

sys.path.insert(0, str(ROOT / 'apps/platform/storage'))
from workload_state import is_terminated
TF = ROOT / 'live/kubernetes/homelab'
CONFIG = ROOT / 'config/environments/kubernetes/homelab'
SECRET_NAMES = ('TS_OPERATOR_CLIENT_ID', 'TS_OPERATOR_CLIENT_SECRET', 'GHCR_READ_USER', 'GHCR_READ_TOKEN', 'POSTGRES_BACKUP_CREDENTIALS_B64', 'LLM_CHAT_SECRETS_B64', 'TALOS_SECRETS_B64')
class AppError(ValueError):
    """Only deliberately authored, secret-free diagnostics."""


# Always-on releases are owned and guarded by homelab-management after migration.
ADDRESSES = {'helm_release.postgres_operator', 'helm_release.postgres',
             'helm_release.capacity', 'helm_release.llm_chat'}
RETIRED_ADDRESSES = {'helm_release.ollama', 'helm_release.odysseus',
                     'helm_release.ai', 'helm_release.playground',
                     'helm_release.playground_desktop'}


def run(command, data=None, *, timeout=2400):
    env = {k: v for k, v in os.environ.items() if k not in SECRET_NAMES and k not in ('GH_TOKEN', 'GITHUB_TOKEN')}
    # Allow the operator (600s), dependent releases (900s), and cleanup/state writes.
    # Killing tofu at the Helm deadline leaves pending releases and a stale lock.
    try:
        result = subprocess.run(list(map(str, command)), input=data, capture_output=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AppError("Private command timed out; diagnostics suppressed") from None
    if result.returncode:
        diagnostic = (result.stderr or b'').decode(errors='replace').lower()
        markers = {'openapi': 'schema-discovery', 'timeout': 'timeout', 'deadline exceeded': 'deadline',
                   'invalid ownership': 'ownership', 'already exists': 'already-exists',
                   'another operation': 'pending-operation', 'forbidden': 'forbidden',
                   'validation': 'validation', 'invalid': 'invalid', 'cannot re-use': 'release-name-in-use',
                   'provider produced inconsistent final plan': 'provider-inconsistent-final-plan',
                   'provider produced invalid plan': 'provider-invalid-plan',
                   'inconsistent result after apply': 'provider-inconsistent-result',
                   'error while running post render': 'post-render',
                   'error running post-renderer': 'post-render',
                   'failed to create patch': 'patch', 'cannot patch': 'patch',
                   'failed to render': 'render', 'failed to download': 'download',
                   'connection refused': 'connection-refused', 'no such host': 'dns',
                   'context canceled': 'canceled', 'error acquiring the state lock': 'state-lock'}
        categories = sorted({value for key, value in markers.items() if key in diagnostic})
        if categories:
            print('Application diagnostic categories: ' + ','.join(categories), file=sys.stderr)
        raise AppError('Private command failed: ' + Path(str(command[0])).name + '; diagnostics suppressed')
    return result.stdout


def setup():
    (TF / '.terraform').mkdir(parents=True, exist_ok=True)
    for name, artifact in json.loads((CONFIG / 'artifacts.json').read_text()).items():
        if os.environ.get('HOMELAB_DEPENDENCY_CACHE') == '1':
            fetch(artifact['url'], artifact['sha256'], TF / '.terraform' / name, use_cache=True)
            continue
        data = urllib.request.urlopen(artifact['url'], timeout=60).read()
        if hashlib.sha256(data).hexdigest() != artifact['sha256']:
            raise AppError('Chart checksum mismatch')
        (TF / '.terraform' / name).write_bytes(data)


def schema_readiness(kubectl):
    """Bounded read-only preflight before planning, with validation kept enabled."""
    for attempt in range(3):
        try:
            schema = json.loads(run([kubectl, '--request-timeout=20s', 'get', '--raw=/openapi/v2']))
            if schema.get('swagger') != '2.0' or not schema.get('definitions') or not schema.get('paths'):
                raise AppError('Kubernetes schema response is incomplete')
            print('PASS: authenticated Kubernetes schema discovery is readable')
            return
        except (AppError, json.JSONDecodeError):
            if attempt == 2:
                raise AppError('Kubernetes schema discovery unavailable after three bounded reads') from None
            time.sleep(2)


def credentials():
    values = {name: os.environ.get(name, '') for name in SECRET_NAMES[:-1]}
    if any(not value for value in values.values()):
        raise AppError('Set all application credentials in prod before apply')
    from postgres_credentials import credentials as postgres_credentials
    postgres_credentials()
    from llm_chat_credentials import credentials as llm_chat_credentials
    llm_chat_credentials()
    return values


def tailnet_ip(hostname, *, deadline=None):
    if hostname not in ('pve.tail2f646b.ts.net', 'argo.tail2f646b.ts.net'):
        raise AppError('Unexpected private HTTPS hostname')
    for attempt in range(12):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise AppError('Private peer discovery deadline exceeded')
        options = {} if remaining is None else {'timeout': min(5, remaining)}
        status = json.loads(run(['tailscale', 'status', '--json'], **options))
        peers = list((status.get('Peer') or {}).values()) + [status.get('Self') or {}]
        matches = [peer for peer in peers if peer.get('DNSName', '').rstrip('.').lower() == hostname]
        addresses = [ipaddress.ip_address(value) for peer in matches for value in peer.get('TailscaleIPs', [])]
        ipv4 = [address for address in addresses if address.version == 4]
        if ipv4:
            if len(ipv4) != 1 or ipv4[0] not in ipaddress.IPv4Network('100.64.0.0/10'):
                raise AppError('Expected exactly one private Tailscale IPv4 address for ' + hostname)
            return str(ipv4[0])
        if attempt < 11:
            time.sleep(5 if deadline is None else max(0, min(5, deadline - time.monotonic())))
    raise AppError('Tailscale peer not visible after waiting: ' + hostname)


def tailnet_https(hostname, path, options, data=None, *, address=None, timeout=None):
    address = address or tailnet_ip(hostname)
    # Explicit address, original hostname/SNI and certificate verification intact.
    return run(['curl', '--silent', '--show-error', '--max-time', '30',
                '--resolve', hostname + ':443:' + address, *options, 'https://' + hostname + path], data, **({} if timeout is None else {'timeout': timeout}))


def reconcile_credential_object(kubectl, manifest, preserve=()):
    """Strict core API writes preserve metadata and use the observed version.

    Avoid OpenAPI discovery without disabling validation. No last-applied
    annotation is written, and credential content travels only through stdin.
    Secret keys named in ``preserve`` are enrolled out of band (the start-only
    gateway credential) and survive a replace when the manifest omits them.
    """
    metadata = manifest['metadata']
    kind, name, namespace = manifest['kind'], metadata['name'], metadata.get('namespace')
    allowed = {('Namespace', 'homelab-data', None),
               ('Secret', 'apps-db-backup-db', 'homelab-data'),
               ('Secret', 'apps-db-backup-identity', 'homelab-data'),
               ('Secret', 'ghcr-read', 'homelab-data'),
               ('Secret', 'llm-chat-secrets', 'homelab-services'),
               ('Secret', 'operator-oauth', 'tailscale'),
               ('Namespace', 'tailscale', None)}
    if manifest.get('apiVersion') != 'v1' or (kind, name, namespace) not in allowed:
        raise AppError('Unexpected credential object')
    path = '/api/v1/' + ('namespaces/' + namespace + '/secrets' if kind == 'Secret' else 'namespaces')
    existing = run([kubectl, '--request-timeout=30s', 'get', kind, name, '--ignore-not-found', '-o', 'json',
                    *(['-n', namespace] if namespace else [])])
    operation = 'create'
    if existing.strip():
        current = json.loads(existing)
        if not current['metadata'].get('resourceVersion'):
            raise AppError('Missing resource version for credential update')
        if kind == 'Secret':
            kept = {key: value for key, value in (current.get('data') or {}).items() if key in preserve and key not in manifest['data']}
            current['data'], current['type'] = {**manifest['data'], **kept}, manifest['type']
            current['metadata'].setdefault('labels', {}).update(metadata.get('labels', {}))
        else:
            current['metadata'].setdefault('labels', {}).update(metadata.get('labels', {}))
        current.pop('status', None)
        manifest = current
        operation = 'replace'
        path += '/' + name
    run([kubectl, '--request-timeout=30s', operation, '--raw',
         path + '?fieldValidation=Strict&fieldManager=homelab-app-credentials', '-f', '-'], json.dumps(manifest).encode())


def bootstrap(kubectl):
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise AppError('Credential reconciliation only runs in approved CI apply')
    values = credentials()
    from postgres_credentials import reconcile
    reconcile(kubectl, reconcile_credential_object)
    from llm_chat_credentials import reconcile as reconcile_llm_chat
    reconcile_llm_chat(kubectl, reconcile_credential_object)
    import yaml
    for manifest in yaml.safe_load_all((CONFIG / 'namespaces.yaml').read_text()):
        reconcile_credential_object(kubectl, manifest)
    for namespace, name, data in [
        ('tailscale', 'operator-oauth', {'client_id': values['TS_OPERATOR_CLIENT_ID'], 'client_secret': values['TS_OPERATOR_CLIENT_SECRET']}),
        ('homelab-data', 'ghcr-read', {'.dockerconfigjson': json.dumps({'auths': {'ghcr.io': {'auth': base64.b64encode((values['GHCR_READ_USER'] + ':' + values['GHCR_READ_TOKEN']).encode()).decode()}}})})]:
        manifest = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name, 'namespace': namespace},
                    'type': 'kubernetes.io/dockerconfigjson' if name == 'ghcr-read' else 'Opaque', 'data': {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
        reconcile_credential_object(kubectl, manifest)


def reviewed_capacity_drift(drift, reviews):
    change = drift.get('change', {})
    before, after = change.get('before') or {}, change.get('after') or {}
    changed = {key for key in set(before) | set(after) if before.get(key) != after.get(key)}
    fingerprint = hashlib.sha256(json.dumps(drift, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    failed_revision = (before.get('status') in {'deployed', 'failed'}
                       and after.get('status') == 'failed' and changed <= {'metadata', 'status'})
    repaired_metadata = (before.get('status') == after.get('status') == 'deployed'
                         and changed == {'metadata'})
    return (drift.get('address') in ADDRESSES and change.get('actions') == ['update']
            and (failed_revision or repaired_metadata)
            and any(review.get('address') == drift['address'] and review.get('fingerprint') == fingerprint
                    for review in reviews))


def guard_plan(plan):
    reviews = json.loads((CONFIG / 'reviewed-drift.json').read_text())['reviews']
    unreviewed = [drift for drift in plan.get('resource_drift', []) if not reviewed_capacity_drift(drift, reviews)]
    if unreviewed:
        for drift in unreviewed:
            if drift.get('address') not in ADDRESSES:
                continue
            change = drift.get('change', {})
            before, after = change.get('before') or {}, change.get('after') or {}
            statuses = {'deployed', 'failed', 'pending-install', 'pending-upgrade', 'superseded', 'uninstalled'}
            print(json.dumps({'application_drift_review': {
                'address': drift['address'],
                'fingerprint': hashlib.sha256(json.dumps(drift, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
                'changed_fields': sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key)),
                'before_status': before.get('status') if before.get('status') in statuses else 'other',
                'after_status': after.get('status') if after.get('status') in statuses else 'other'}}))
        raise AppError('Review application drift before deployment')
    import yaml
    from argocd_release import transferred, UNITS
    managed = transferred(TF)
    expected = ADDRESSES.copy()
    studio = CONFIG / 'gemini-values.yaml'
    if studio.exists() and yaml.safe_load(studio.read_bytes())['enabled']:
        expected.add('helm_release.gemini[0]')
    expected.difference_update(UNITS[unit] for unit in managed)
    summary = []
    forgotten = []
    for resource in plan.get('resource_changes', []):
        actions = resource['change']['actions']
        if actions == ['forget'] and managed and resource['address'] == UNITS[managed[-1]]:
            forgotten.append(resource['address'])
            summary.append({'resource': resource['address'], 'actions': actions})
            continue
        if resource['address'] in RETIRED_ADDRESSES and actions == ['delete']:
            summary.append({'resource': resource['address'], 'actions': actions})
            continue
        if resource['address'] not in expected or actions not in (['no-op'], ['create'], ['update']):
            raise AppError('Unexpected application resource or destructive action')
        summary.append({'resource': resource['address'], 'actions': actions})
    if forgotten and (len(forgotten) != 1 or any(item['actions'] not in (['forget'], ['no-op']) for item in summary)):
        raise AppError('Transfer exactly one release without other changes')
    if {item['resource'] for item in summary if item['actions'] not in (['delete'], ['forget'])} != expected:
        raise AppError('Plan must retain all application releases')
    return summary


def check_secrets(data, private):
    forbidden = [os.environ.get(name, '') for name in (*SECRET_NAMES[:-1], 'GH_TOKEN', 'GITHUB_TOKEN') if name != 'GHCR_READ_USER']
    if os.environ.get('POSTGRES_BACKUP_CREDENTIALS_B64'):
        from postgres_credentials import credentials as postgres_credentials
        forbidden.extend(postgres_credentials().values())
    if os.environ.get('LLM_CHAT_SECRETS_B64'):
        from llm_chat_credentials import credentials as llm_chat_credentials
        forbidden.extend(llm_chat_credentials().values())
    # Every credential in kubeconfig must stay out of provider state/plan.
    import yaml
    kube = yaml.safe_load((private / 'kubeconfig').read_text())
    for user in kube.get('users', []):
        forbidden.extend(str(v) for v in user.get('user', {}).values())
    forbidden.append((private / 'kubeconfig').read_text())
    text = data.decode()
    for value in forbidden:
        if value and (value in text or base64.b64encode(value.encode()).decode() in text):
            raise AppError('Credential appeared in private plan/state; refusing publication')


def guard_images(remote=None):
    import yaml
    postgres = yaml.safe_load((CONFIG / 'postgres-values.yaml').read_text())
    operator = yaml.safe_load((CONFIG / 'postgres-operator-values.yaml').read_text())
    llm_chat = yaml.safe_load((CONFIG / 'llm-chat-values.yaml').read_text())
    images = [postgres['postgresImage'], 'ghcr.io/cloudnative-pg/cloudnative-pg:' + operator['image']['tag'],
              llm_chat['litellm']['image'], llm_chat['openWebui']['image']]
    if postgres['backup']['enabled']:
        images.append(postgres['backupImage'])
    if any(not re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}', image) for image in images):
        raise AppError('Every application image must use a reviewed immutable SHA-256 digest')


def execute(operation, private):
    release_credentials = {name: os.environ.pop(name, '') for name in
                           ('ARGOCD_AUTH_TOKEN', 'HOMELAB_RELEASE_TOKEN', 'ARGOCD_BACKUP_RECEIPT')}
    command = ['tofu', '-chdir=' + str(TF)]
    plan = private / 'apps.tfplan'
    guard_images()
    if operation == 'plan':
        run(command + ['plan', '-input=false', '-lock-timeout=60s', '-out=' + str(plan)])
        data = run(command + ['show', '-json', plan])
        check_secrets(data, private)
        summary = guard_plan(json.loads(data))
        (private / 'apps-plan.sha256').write_text(hashlib.sha256(plan.read_bytes()).hexdigest())
        print(json.dumps({'application_plan': summary}, indent=2))
    elif operation == 'apply':
        credentials()
        if os.environ.get('GITHUB_ACTIONS') != 'true':
            raise AppError('Application apply only runs through GitHub CI')
        if hashlib.sha256(plan.read_bytes()).hexdigest() != (private / 'apps-plan.sha256').read_text():
            raise AppError('Saved application plan changed after validation')
        from main_cluster_guard import require_primary_ready
        require_primary_ready(Path.home() / '.cache/aws-account-infra/talos/kubectl-v1.36.3')
        data = run(command + ['show', '-json', plan])
        check_secrets(data, private)
        summary = guard_plan(json.loads(data))
        from argocd_release import prepare, finish, release_phase
        pending = prepare(private, summary, release_credentials)
        # Idle capacity is a rollout prerequisite, not a prerequisite for a
        # verified no-op apply while the same PR's test runners are active.
        if pending or any(item['actions'] != ['no-op'] for item in summary):
            from postgres_preflight import verify
            try:
                verify(str(Path.home() / '.cache/aws-account-infra/talos/kubectl-v1.36.3'), run)
            except ValueError as error:
                raise AppError('Application rollout preflight blocked; wait for idle capacity and verify storage/quotas') from error
            run([str(Path.home() / '.cache/aws-account-infra/talos/kubectl-v1.36.3'), 'apply', '-f', str(ROOT / 'kubernetes/platform/main/placement/proxy-class.yaml')])
        # Retain the durable hold on interrupted handoffs and failed syncs.
        if pending:
            (private / 'release-in-progress').touch(exist_ok=False)
        try:
            with release_phase("tofu-apply", enabled=bool(pending)):
                run(command + ['apply', '-input=false', '-lock-timeout=60s', plan])
        except AppError:
            try:
                status = run([str(Path.home() / '.cache/aws-account-infra/talos/kubectl-v1.36.3'),
                    '--request-timeout=30s', '-n', 'kube-system', 'get', 'secret',
                    '-l', 'owner=helm,name=homelab-capacity',
                    '-o', 'jsonpath={.items[*].metadata.labels.status}']).decode()
                observed = [value for value in status.split() if value in
                            ('deployed', 'failed', 'pending-install', 'pending-upgrade', 'pending-rollback')]
                print('Capacity release states: ' + ','.join(observed or ['unknown' if status.strip() else 'absent']), file=sys.stderr)
            except Exception:
                print('Capacity release state unavailable', file=sys.stderr)
            raise
        with release_phase("state-validation", enabled=bool(pending)):
            check_secrets(run(command + ['state', 'pull']), private)
        with release_phase("application-release", enabled=bool(pending)):
            finish(pending, release_credentials['ARGOCD_AUTH_TOKEN'])
        if pending:
            (private / 'release-in-progress').unlink()
        print('PASS: exact saved plan applied; application state excludes supplied credentials')


def endpoints(kubectl):
    run([kubectl, '-n', 'tailscale', 'rollout', 'status', 'deployment/operator', '--timeout=600s'])
    print(json.dumps({'status': 'Tailscale operator rollout verified'}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['setup', 'credentials', 'resolve', 'schema', 'bootstrap', 'plan', 'apply', 'endpoints'])
    parser.add_argument('--private', type=Path)
    parser.add_argument('--hostname')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.operation == 'credentials':
            credentials()
            print('PASS: application credential inputs present')
        elif args.operation == 'resolve':
            print(tailnet_ip(args.hostname))
        elif args.operation == 'setup':
            setup()
        else:
            private = args.private.resolve()
            if private.stat().st_mode & 0o077 or private.stat().st_uid != os.getuid():
                raise AppError('Private workspace must be owned by this user with mode 0700')
            os.environ['KUBECONFIG'] = str(private / 'kubeconfig')
            os.environ['TF_VAR_kubeconfig_path'] = str(private / 'kubeconfig')
            kubectl = Path.home() / '.cache/aws-account-infra/talos/kubectl-v1.36.3'
            if args.operation == 'schema':
                schema_readiness(kubectl)
            elif args.operation == 'bootstrap':
                bootstrap(kubectl)
            elif args.operation == 'endpoints':
                endpoints(kubectl)
            else:
                execute(args.operation, private)
    except Exception as error:
        print(str(error) if isinstance(error, AppError) else 'Application operation failed; private diagnostics suppressed', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
