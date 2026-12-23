"""Fail-closed deployment and rendered service contracts; no credentials required."""
import base64
import importlib.util
import hashlib
from copy import deepcopy
from contextlib import closing, nullcontext
import json
import re
import sqlite3
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('apps', ROOT / 'scripts/homelab-apps.py')
apps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apps)


class GuardTests(unittest.TestCase):
    def test_schema_preflight_recovers_transient_read_and_rejects_invalid_data(self):
        valid = json.dumps({'swagger': '2.0', 'definitions': {'test': {}}, 'paths': {'/api': {}}}).encode()
        with patch.object(apps, 'run', side_effect=[apps.AppError('timeout'), valid]) as run, \
             patch.object(apps.time, 'sleep'):
            apps.schema_readiness('kubectl')
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0], ['kubectl', '--request-timeout=20s', 'get', '--raw=/openapi/v2'])
        with patch.object(apps, 'run', return_value=b'{}') as run, patch.object(apps.time, 'sleep'):
            with self.assertRaisesRegex(apps.AppError, 'three bounded reads'):
                apps.schema_readiness('kubectl')
        self.assertEqual(run.call_count, 3)

    def setUp(self):
        self.addresses = apps.ADDRESSES.copy()
        if yaml.safe_load((apps.CONFIG / 'gemini-values.yaml').read_bytes())['enabled']:
            self.addresses.add('helm_release.gemini[0]')
        from argocd_release import transferred, UNITS
        self.addresses.difference_update(UNITS[u] for u in transferred())

    def plan(self, action):
        return {'resource_changes': [{'address': a, 'change': {'actions': action}} for a in self.addresses]}

    def test_guard_tracks_releases_owned_by_the_application_root(self):
        addresses = set()
        for path in apps.TF.glob('*.tf'):
            addresses.update('helm_release.' + name for name in
                             re.findall(r'resource "helm_release" "([^"]+)"', path.read_text()))
        if 'helm_release.gemini' in addresses:
            addresses.remove('helm_release.gemini')
            if yaml.safe_load((apps.CONFIG / 'gemini-values.yaml').read_text())['enabled']:
                addresses.add('helm_release.gemini[0]')
        self.assertEqual(addresses, self.addresses)
        plan = {'resource_changes': [{'address': address, 'change': {'actions': ['no-op']}}
                                     for address in addresses]}
        self.assertEqual(len(apps.guard_plan(plan)), len(addresses))

    def test_safe_plan_and_forbidden_resource_actions(self):
        for actions in [['create'], ['update'], ['no-op']]:
            self.assertEqual(len(apps.guard_plan(self.plan(actions))), len(self.addresses))
        for actions in [['delete'], ['delete', 'create'], ['forget']]:
            with self.assertRaises(apps.AppError):
                apps.guard_plan(self.plan(actions))
        invalid = self.plan(['create'])
        invalid['resource_changes'][0]['address'] = 'talos_machine_bootstrap.cluster'
        with self.assertRaises(apps.AppError):
            apps.guard_plan(invalid)
        with self.assertRaises(apps.AppError):
            apps.guard_plan({'resource_changes': []})

    def test_failed_release_recovery_requires_exact_reviewed_drift(self):
        drift = {'address': 'helm_release.capacity', 'change': {'actions': ['update'],
                 'before': {'status': 'deployed', 'metadata': {'revision': 1}, 'values': 'unchanged'},
                 'after': {'status': 'failed', 'metadata': {'revision': 2}, 'values': 'unchanged'}}}
        reviews = [{'address': drift['address'], 'fingerprint': hashlib.sha256(
                    json.dumps(drift, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}]
        self.assertTrue(apps.reviewed_capacity_drift(drift, reviews))
        self.assertFalse(apps.reviewed_capacity_drift(drift, []))
        for field, value in [('status', 'pending-upgrade'), ('values', 'unreviewed change'),
                             ('metadata', {'revision': 3})]:
            changed = deepcopy(drift)
            changed['change']['after'][field] = value
            self.assertFalse(apps.reviewed_capacity_drift(changed, reviews))
        for address in ('helm_release.ollama', 'helm_release.ai'):
            changed = {**drift, 'address': address}
            self.assertFalse(apps.reviewed_capacity_drift(changed, reviews))
        # Any application release accepts its own exact review; an unknown address never does.
        postgres = {**drift, 'address': 'helm_release.postgres'}
        own = [{'address': 'helm_release.postgres', 'fingerprint': hashlib.sha256(
                json.dumps(postgres, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}]
        self.assertTrue(apps.reviewed_capacity_drift(postgres, own))
        self.assertFalse(apps.reviewed_capacity_drift(postgres, reviews))
        self.assertFalse(apps.reviewed_capacity_drift({**drift, 'address': 'helm_release.unknown'}, [
            {'address': 'helm_release.unknown', 'fingerprint': own[0]['fingerprint']}]))
        for actions in (['delete'], ['delete', 'create']):
            changed = deepcopy(drift)
            changed['change']['actions'] = actions
            self.assertFalse(apps.reviewed_capacity_drift(changed, reviews))

    def test_failed_revision_metadata_recovery_remains_exact(self):
        drift = {'address': 'helm_release.capacity', 'change': {'actions': ['update'],
                 'before': {'status': 'failed', 'metadata': {'revision': 2}, 'values': 'unchanged'},
                 'after': {'status': 'failed', 'metadata': {'revision': 3}, 'values': 'unchanged'}}}
        def review(value):
            return [{'address': value['address'], 'fingerprint': hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}]
        self.assertTrue(apps.reviewed_capacity_drift(drift, review(drift)))
        self.assertFalse(apps.reviewed_capacity_drift(drift, []))
        changed = deepcopy(drift)
        changed['change']['after']['metadata']['revision'] = 4
        self.assertFalse(apps.reviewed_capacity_drift(changed, review(drift)))
        changed['change']['after']['values'] = 'configuration drift'
        self.assertFalse(apps.reviewed_capacity_drift(changed, review(changed)))
        changed = deepcopy(drift)
        changed['change']['before']['status'] = 'pending-upgrade'
        self.assertFalse(apps.reviewed_capacity_drift(changed, review(changed)))

    def test_deployed_capacity_metadata_repair_requires_exact_review(self):
        drift = {'address': 'helm_release.capacity', 'change': {'actions': ['update'],
                 'before': {'status': 'deployed', 'metadata': {'revision': 8}, 'values': 'unchanged'},
                 'after': {'status': 'deployed', 'metadata': {'revision': 9}, 'values': 'unchanged'}}}
        def reviews(value):
            return json.dumps({'reviews': [{'address': value['address'], 'fingerprint': hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}]})
        plan = self.plan(['no-op'])
        plan['resource_drift'] = [drift]
        with patch.object(Path, 'read_text', return_value=reviews(drift)):
            self.assertEqual(len(apps.guard_plan(plan)), len(self.addresses))
            changed = deepcopy(plan)
            changed['resource_drift'][0]['change']['after']['metadata']['revision'] = 10
            with self.assertRaises(apps.AppError):
                apps.guard_plan(changed)
        with patch.object(Path, 'read_text', return_value='{"reviews": []}'):
            with self.assertRaises(apps.AppError):
                apps.guard_plan(plan)
        # Even explicitly fingerprinted changes may not expand this metadata-only exception.
        for field, value in [('values', 'configuration drift'), ('status', 'pending-upgrade')]:
            changed = deepcopy(plan)
            changed['resource_drift'][0]['change']['after'][field] = value
            with patch.object(Path, 'read_text', return_value=reviews(changed['resource_drift'][0])):
                with self.assertRaises(apps.AppError):
                    apps.guard_plan(changed)

    def test_missing_credentials_prevent_any_cluster_mutation(self):
        with patch.dict(apps.os.environ, {'GITHUB_ACTIONS': 'true', **dict.fromkeys(apps.SECRET_NAMES, '')}), patch.object(apps, 'run') as run:
            with self.assertRaises(apps.AppError):
                apps.bootstrap('kubectl')
            run.assert_not_called()

    def test_capacity_and_proxy_class_required_for_tofu_change_or_pending_sync(self):
        cases = [(['no-op'], [], False), (['update'], [], False),
                 (['no-op'], ['sync'], False), (['no-op'], ['sync'], True)]
        for actions, pending, interrupted in cases:
            with self.subTest(actions=actions, pending=pending, interrupted=interrupted), tempfile.TemporaryDirectory() as directory:
                private = Path(directory)
                (private / 'apps.tfplan').write_bytes(b'verified-plan')
                (private / 'apps-plan.sha256').write_text(hashlib.sha256(b'verified-plan').hexdigest())
                data = json.dumps(self.plan(actions)).encode()
                marker = private / 'release-in-progress'

                def finish_release(*_args):
                    self.assertEqual(marker.exists(), bool(pending))
                    if interrupted:
                        raise ValueError('Synthetic fenced release interruption')

                outcome = self.assertRaisesRegex(ValueError, 'fenced release interruption') if interrupted else nullcontext()
                with patch.dict(apps.os.environ, {'GITHUB_ACTIONS': 'true'}), \
                     patch.object(apps, 'run', return_value=data) as run, \
                     patch.object(apps, 'guard_images'), patch.object(apps, 'credentials'), \
                     patch.object(apps, 'check_secrets'), \
                     patch.object(apps, 'reconcile_credential_object'), \
                     patch('main_cluster_guard.require_primary_ready'), \
                     patch('argocd_release.prepare', return_value=pending) as prepare, \
                     patch('argocd_release.finish', side_effect=finish_release) as finish, \
                     patch('postgres_preflight.verify') as verify, outcome:
                    apps.execute('apply', private)
                prepare.assert_called_once()
                finish.assert_called_once()
                self.assertEqual(finish.call_args.args[0], pending)
                self.assertEqual(marker.exists(), interrupted)
                rollout = actions != ['no-op'] or bool(pending)
                self.assertEqual(verify.call_count, int(rollout))
                writes = [call for call in run.call_args_list if '-f' in call.args[0]]
                self.assertEqual(len(writes), int(rollout))

    def test_changed_saved_plan_cannot_apply(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(apps.os.environ, {'GITHUB_ACTIONS': 'true'}), patch.object(apps, 'run') as run, patch.object(apps, 'guard_images'), patch.object(apps, 'credentials'):
            p = Path(d)
            (p / 'apps.tfplan').write_bytes(b'changed')
            (p / 'apps-plan.sha256').write_text('previous')
            with self.assertRaises(apps.AppError):
                apps.execute('apply', p)
            run.assert_not_called()

    def test_interrupted_apply_reports_allowlisted_phase_and_retains_marker(self):
        for failure in ('tofu-apply', 'state-validation'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                private = Path(directory)
                (private / 'apps.tfplan').write_bytes(b'verified-plan')
                (private / 'apps-plan.sha256').write_text(hashlib.sha256(b'verified-plan').hexdigest())
                data = json.dumps(self.plan(['no-op'])).encode()

                def run(command):
                    if ((failure == 'tofu-apply' and command[0] == 'tofu' and 'apply' in command)
                            or (failure == 'state-validation' and 'state' in command)):
                        raise TimeoutError('private diagnostic fixture')
                    return data

                with patch.dict(apps.os.environ, {'GITHUB_ACTIONS': 'true'}), \
                     patch.object(apps, 'run', side_effect=run), \
                     patch.object(apps, 'guard_images'), patch.object(apps, 'credentials'), \
                     patch.object(apps, 'check_secrets'), patch('main_cluster_guard.require_primary_ready'), \
                     patch('argocd_release.prepare', return_value=['sync']), patch('argocd_release.finish') as finish, \
                     patch('postgres_preflight.verify'), patch('gemini_legacy_release.sys.stderr') as stderr:
                    with self.assertRaises(TimeoutError):
                        apps.execute('apply', private)
                finish.assert_not_called()
                self.assertTrue((private / 'release-in-progress').exists())
                logs = ''.join(call.args[0] for call in stderr.write.call_args_list)
                self.assertIn(f'Application release phase {failure} failed', logs)
                self.assertNotIn('private diagnostic fixture', logs)

    def test_raw_and_encoded_credentials_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / 'kubeconfig').write_text('users: []\n')
            with patch.dict(apps.os.environ, {'GHCR_READ_TOKEN': 'fixture-password-only'}):
                for value in ['fixture-password-only', base64.b64encode(b'fixture-password-only').decode()]:
                    with self.assertRaises(apps.AppError):
                        apps.check_secrets(json.dumps({'value': value}).encode(), p)

    def test_private_https_bypasses_os_dns_without_disabling_tls(self):
        with patch.object(apps, 'run', side_effect=[json.dumps({'Peer': {'peer': {'DNSName': 'pve.tail2f646b.ts.net.', 'TailscaleIPs': ['100.101.182.9']}}}).encode(), b'401']) as run:
            apps.tailnet_https('pve.tail2f646b.ts.net', '/api2/json/version', ['-w', '%{http_code}'])
        self.assertEqual(run.call_args_list[0].args[0], ['tailscale', 'status', '--json'])
        curl = run.call_args_list[1].args[0]
        self.assertIn('--resolve', curl)
        self.assertIn('pve.tail2f646b.ts.net:443:100.101.182.9', curl)
        self.assertNotIn('--insecure', curl)
        self.assertIn('https://pve.tail2f646b.ts.net/api2/json/version', curl)

    def test_private_resolution_rejects_public_or_multiple_addresses(self):
        for addresses in [['1.1.1.1'], ['100.101.182.9', '100.101.182.10']]:
            status = {'Peer': {'peer': {'DNSName': 'pve.tail2f646b.ts.net.', 'TailscaleIPs': addresses}}}
            with patch.object(apps, 'run', return_value=json.dumps(status).encode()), self.assertRaises(apps.AppError):
                apps.tailnet_ip('pve.tail2f646b.ts.net')

    def test_private_resolution_waits_for_new_peer_and_matches_exact_dns_name(self):
        unrelated = {'Peer': {'other': {'DNSName': 'other.tail2f646b.ts.net.', 'TailscaleIPs': ['100.100.100.1']}}}
        ready = {'Peer': {'new': {'DNSName': 'argo.tail2f646b.ts.net.', 'TailscaleIPs': ['100.81.38.51', 'fd7a:115c:a1e0::1']}}}
        with patch.object(apps, 'run', side_effect=[json.dumps(unrelated).encode(), json.dumps(ready).encode()]), \
             patch('time.sleep') as sleep:
            self.assertEqual(apps.tailnet_ip('argo.tail2f646b.ts.net'), '100.81.38.51')
            sleep.assert_called_once()
        with patch.object(apps, 'run', return_value=b'{"Peer": {}}'), patch('time.sleep'), self.assertRaises(apps.AppError):
            apps.tailnet_ip('argo.tail2f646b.ts.net')

    def test_retired_releases_allow_delete_only(self):
        plan = self.plan(['no-op'])
        plan['resource_changes'].extend(
            {'address': address, 'change': {'actions': ['delete']}}
            for address in sorted(apps.RETIRED_ADDRESSES)
        )
        summary = apps.guard_plan(plan)
        self.assertEqual(len(summary), len(self.addresses) + len(apps.RETIRED_ADDRESSES))
        for bad_action in (['create'], ['update'], ['delete', 'create']):
            bad = self.plan(['no-op'])
            bad['resource_changes'].append({'address': 'helm_release.ollama', 'change': {'actions': bad_action}})
            with self.assertRaises(apps.AppError):
                apps.guard_plan(bad)

    def test_clusterip_endpoint_checks_use_proxy_readiness_and_tailnet_map(self):
        with patch.object(apps, 'run', return_value=b'') as run:
            apps.endpoints('kubectl')
        run.assert_called_once_with(['kubectl', '-n', 'tailscale', 'rollout', 'status', 'deployment/operator', '--timeout=600s'])

    def test_command_timeout_allows_helm_to_finish_and_release_state_lock(self):
        with patch.object(apps.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b''
            apps.run(['tofu', 'apply'])
            self.assertGreater(run.call_args.kwargs['timeout'], 900 + 60)

    def test_child_environment_excludes_credentials(self):
        with patch.dict(apps.os.environ, dict.fromkeys(apps.SECRET_NAMES, 'fixture')), patch.object(apps.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b''
            apps.run(['command'])
            for name in apps.SECRET_NAMES:
                self.assertNotIn(name, run.call_args.kwargs['env'])

    def test_image_guard_rejects_mutable_tags_before_planning(self):
        with tempfile.TemporaryDirectory() as d, patch.object(apps, 'CONFIG', Path(d)), patch.object(apps, 'run') as run:
            config = Path(d)
            (config / 'postgres-values.yaml').write_text('postgresImage: test\nbackup: {enabled: false}')
            (config / 'postgres-operator-values.yaml').write_text('image: {tag: test}')
            (config / 'llm-chat-values.yaml').write_text('litellm: {image: test}\nopenWebui: {image: test}')
            with self.assertRaises(apps.AppError):
                apps.execute('plan', config)
            run.assert_not_called()

    def test_provider_failure_category_does_not_expose_plan_values(self):
        import contextlib
        import io
        diagnostics = io.StringIO()
        with patch.object(apps.subprocess, 'run') as run, contextlib.redirect_stderr(diagnostics):
            run.return_value = subprocess.CompletedProcess(
                ['tofu'], 1, b'',
                b'Error: Provider produced inconsistent final plan: PRIVATE-FIXTURE-CONTENT')
            with self.assertRaises(apps.AppError):
                apps.run(['tofu', 'apply'])
        self.assertIn('provider-inconsistent-final-plan', diagnostics.getvalue())
        self.assertNotIn('PRIVATE-FIXTURE-CONTENT', diagnostics.getvalue())

    def test_failure_diagnostics_emit_only_fixed_categories(self):
        import contextlib
        import io
        diagnostics = io.StringIO()
        with patch.object(apps.subprocess, 'run') as run, contextlib.redirect_stderr(diagnostics):
            run.return_value.returncode = 1
            run.return_value.stderr = b'openapi timeout PRIVATE-FIXTURE-CONTENT'
            with self.assertRaises(apps.AppError):
                apps.run(['tofu', 'apply'])
        self.assertIn('schema-discovery,timeout', diagnostics.getvalue())
        self.assertNotIn('PRIVATE-FIXTURE-CONTENT', diagnostics.getvalue())

    def test_credential_update_preserves_metadata_and_cas_without_schema_discovery(self):
        current = {'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque', 'data': {'client_id': 'old'},
                   'metadata': {'name': 'operator-oauth', 'namespace': 'tailscale',
                                'resourceVersion': '17', 'labels': {'preserve': 'true'}}}
        desired = {**current, 'metadata': {'name': 'operator-oauth', 'namespace': 'tailscale'},
                   'data': {'client_id': 'new'}}
        with patch.object(apps, 'run', side_effect=[json.dumps(current).encode(), b'']) as run:
            apps.reconcile_credential_object('kubectl', desired)
        command, payload = run.call_args.args
        self.assertIn('replace', command)
        self.assertIn('/api/v1/namespaces/tailscale/secrets/operator-oauth?fieldValidation=Strict&fieldManager=homelab-app-credentials', command)
        result = json.loads(payload)
        self.assertEqual(result['metadata']['resourceVersion'], '17')
        self.assertEqual(result['metadata']['labels'], {'preserve': 'true'})
        self.assertNotIn('kubectl.kubernetes.io/last-applied-configuration', result['metadata'].get('annotations', {}))
        self.assertEqual(result['data'], {'client_id': 'new'})
        with patch.object(apps, 'run') as run, self.assertRaises(apps.AppError):
            apps.reconcile_credential_object('kubectl', {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': 'unrelated', 'namespace': 'default'}})
        run.assert_not_called()

    def test_new_credentials_are_external_and_registry_secret_has_correct_type(self):
        values = dict.fromkeys(apps.SECRET_NAMES, 'a-fixture-only-value-that-is-long-enough')
        values['POSTGRES_BACKUP_CREDENTIALS_B64'] = base64.b64encode(json.dumps({'password': 'p'*43, 'client.crt': 'BEGIN CERTIFICATE fixture', 'client.key': 'PRIVATE KEY fixture'}).encode()).decode()
        values['LLM_CHAT_SECRETS_B64'] = base64.b64encode(json.dumps({'LITELLM_MASTER_KEY': 'm'*32, 'WEBUI_SECRET_KEY': 'w'*32, 'DEEPSEEK_API_KEY': 'sk-fixture'}).encode()).decode()
        with patch.dict(apps.os.environ, {**values, 'GITHUB_ACTIONS': 'true'}), patch.object(apps, 'run', return_value=b'') as run:
            apps.bootstrap('kubectl')
        manifests = [json.loads(call.args[1]) for call in run.call_args_list if len(call.args) == 2]
        registry = next(m for m in manifests if m['metadata']['name'] == 'ghcr-read')
        self.assertEqual(registry['type'], 'kubernetes.io/dockerconfigjson')
        config = json.loads(base64.b64decode(registry['data']['.dockerconfigjson']))
        self.assertEqual(base64.b64decode(config['auths']['ghcr.io']['auth']).decode(), values['GHCR_READ_USER'] + ':' + values['GHCR_READ_TOKEN'])
        llm_chat_secret = next(m for m in manifests if m['metadata']['name'] == 'llm-chat-secrets')
        self.assertEqual(llm_chat_secret['metadata']['namespace'], 'homelab-services')
        self.assertEqual(base64.b64decode(llm_chat_secret['data']['DEEPSEEK_API_KEY']).decode(), 'sk-fixture')
        self.assertFalse(any('stringData' in m for m in manifests))
        for missing in ['GHCR_READ_TOKEN', 'TS_OPERATOR_CLIENT_SECRET', 'POSTGRES_BACKUP_CREDENTIALS_B64', 'LLM_CHAT_SECRETS_B64']:
            with patch.dict(apps.os.environ, {**values, 'GITHUB_ACTIONS': 'true', missing: ''}), patch.object(apps, 'run') as run:
                with self.assertRaises(apps.AppError):
                    apps.bootstrap('kubectl')
                run.assert_not_called()



class ChartTests(unittest.TestCase):
    def render(self, name, version, namespace, values):
        data = subprocess.check_output(['helm', 'template', name,
            str(apps.TF / '.terraform' / f'{name}-{version}.tgz'), '-n', namespace,
            '-f', str(apps.CONFIG / values)], text=True)
        return [x for x in yaml.safe_load_all(data) if x]

    def test_triangle_allowlist_migrates_existing_database_idempotently(self):
        docs = self.render('pihole', '2.38.0', 'homelab-services', 'pihole-values.yaml')
        deployment = next(x for x in docs if x['kind'] == 'Deployment')
        pod = deployment['spec']['template']['spec']
        init = next(x for x in pod['initContainers'] if x['name'] == 'allow-triangle-risk-check')
        self.assertEqual(init['image'], pod['containers'][0]['image'])
        self.assertIn({'name': 'config', 'mountPath': '/etc/pihole'}, init['volumeMounts'])
        fresh = next(x for x in docs if x['kind'] == 'ConfigMap'
                     and x['metadata']['name'] == 'pihole-whitelist')
        self.assertEqual(fresh['data']['whitelist.txt'].strip(), 'h.online-metrix.net')
        script = init['command'][-1]
        subprocess.run(['sh', '-n'], input=script, text=True, check=True)
        sql = script.split("<<'SQL'\n", 1)[1].rsplit('\nSQL', 1)[0]
        sql = '\n'.join(line for line in sql.splitlines() if not line.startswith('.'))
        with closing(sqlite3.connect(':memory:')) as db:
            # Pi-hole domainlist keys and default-group insertion contract.
            db.executescript('''
                CREATE TABLE domainlist (id INTEGER PRIMARY KEY, type INTEGER,
                    domain TEXT, enabled INTEGER, comment TEXT, UNIQUE(domain, type));
                CREATE TABLE domainlist_by_group (domainlist_id INTEGER, group_id INTEGER,
                    PRIMARY KEY(domainlist_id, group_id));
                CREATE TRIGGER default_group AFTER INSERT ON domainlist BEGIN
                    INSERT INTO domainlist_by_group VALUES (NEW.id, 0);
                END;
                INSERT INTO domainlist VALUES (1, 1, 'ads.example', 1, 'keep');
            ''')
            db.executescript(sql)
            db.execute("UPDATE domainlist SET enabled = 0, comment = 'operator note' WHERE id = 2")
            db.execute('DELETE FROM domainlist_by_group WHERE domainlist_id = 2')
            db.commit()
            db.executescript(sql)
            self.assertEqual(db.execute('SELECT type, domain, enabled, comment FROM domainlist ORDER BY id').fetchall(),
                             [(1, 'ads.example', 1, 'keep'),
                              (0, 'h.online-metrix.net', 1, 'operator note')])
            self.assertEqual(db.execute('SELECT * FROM domainlist_by_group ORDER BY domainlist_id').fetchall(),
                             [(1, 0), (2, 0)])

    def test_pihole_ports_storage_auth_and_update_contract(self):
        docs = self.render('pihole', '2.38.0', 'homelab-services', 'pihole-values.yaml')
        by_kind = {}
        for doc in docs:
            by_kind.setdefault(doc['kind'], []).append(doc)
        self.assertNotIn('Secret', by_kind)
        deployment = by_kind['Deployment'][0]['spec']
        self.assertEqual(deployment['replicas'], 1)
        self.assertEqual(deployment['strategy']['type'], 'Recreate')
        pod = deployment['template']['spec']
        self.assertEqual(pod['dnsPolicy'], 'None')
        self.assertEqual(pod['dnsConfig']['nameservers'], ['1.1.1.1', '1.0.0.1'])
        self.assertFalse(pod['hostNetwork'])
        container = pod['containers'][0]
        self.assertIn('@sha256:', container['image'])
        env = {x['name']: x for x in container['env']}
        self.assertEqual(env['FTLCONF_webserver_api_password']['valueFrom']['secretKeyRef']['name'], 'pihole-admin')
        self.assertEqual(env['FTLCONF_database_maxDBdays']['value'], '7')
        services = by_kind['Service']
        self.assertTrue(all(x['spec']['type'] == 'ClusterIP' for x in services))
        dns = next(x for x in services if x['metadata']['name'] == 'pihole-dns')
        self.assertEqual({(x['port'], x['protocol']) for x in dns['spec']['ports']}, {(53, 'TCP'), (53, 'UDP')})
        self.assertEqual(dns['metadata']['annotations']['tailscale.com/expose'], 'true')
        self.assertFalse(any(p['port'] == 67 for s in services for p in s['spec']['ports']))
        self.assertNotIn('PersistentVolumeClaim', by_kind)
        claims = [v['persistentVolumeClaim']['claimName'] for v in pod['volumes']
                  if 'persistentVolumeClaim' in v]
        self.assertEqual(claims, ['pihole-laptop'])
        self.assertEqual(pod['nodeSelector'], {'node-role.kubernetes.io/control-plane': ''})
        retained = list(yaml.safe_load_all(subprocess.check_output(
            ['helm', 'template', 'homelab-always-on', str(ROOT / 'charts/homelab-always-on')], text=True)))
        pvc = next(d for d in retained if d and d['kind'] == 'PersistentVolumeClaim')
        self.assertEqual(pvc['spec']['storageClassName'], 'laptop-local-retain')
        self.assertEqual(pvc['spec']['volumeName'], 'laptop-pihole')
        self.assertEqual(pvc['metadata']['annotations']['helm.sh/resource-policy'], 'keep')
        ingress = by_kind['Ingress'][0]
        self.assertEqual(ingress['spec']['ingressClassName'], 'tailscale')
        for rule in ingress['spec']['rules']:
            self.assertIn(rule.get('host', ''), ['', ingress['spec']['tls'][0]['hosts'][0]])
        self.assertNotIn('tailscale.com/funnel', ingress['metadata'].get('annotations', {}))

    def test_operator_uses_external_secret_and_pinned_images(self):
        docs = self.render('tailscale-operator', '1.102.3', 'tailscale', 'operator-values.yaml')
        self.assertFalse(any(d['kind'] == 'Secret' for d in docs))
        dep = next(d for d in docs if d['kind'] == 'Deployment')
        pod = dep['spec']['template']['spec']
        self.assertTrue(any(v.get('secret', {}).get('secretName') == 'operator-oauth' for v in pod['volumes']))
        self.assertIn('@sha256:', pod['containers'][0]['image'])

if __name__ == '__main__':
    unittest.main()
