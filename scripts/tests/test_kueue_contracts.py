"""Exercise rendered admission/runner boundaries and queue failure behavior."""
import importlib.util
import json
import tempfile
import io
import os
from contextlib import redirect_stdout
from tempfile import TemporaryDirectory
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from kueue_capacity import requests


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


class Contracts(unittest.TestCase):
    def test_batch_benchmark_applies_interactive_reserve_before_percentage(self):
        feasibility = module('rollout_feasibility', 'scripts/kueue-feasibility.py')
        config = yaml.safe_load((ROOT / 'config/environments/kubernetes/homelab-ci/pool-values.yaml').read_text())
        config['interactiveHeadroom']['byWorker']['primary'] = {
            'cpu': '2', 'memory': '11Gi', 'ephemeral-storage': '9Gi', 'pods': '3',
        }
        pod = {'spec': {
            'nodeSelector': {'kubernetes.io/hostname': 'talos-worker-01'},
            'containers': [{'name': 'test', 'resources': {
                'requests': {'cpu': '21937m', 'memory': '1Gi', 'ephemeral-storage': '1Gi'},
            }}],
        }}
        feasibility.verify_template('runner/test', pod, config)
        amounts = pod['spec']['containers'][0]['resources']['requests']
        amounts['cpu'] = '21938m'
        with self.assertRaisesRegex(ValueError, 'exceeds its reviewed batch placement'):
            feasibility.verify_template('runner/test', pod, config)

        config['largeBatchProfiles'] = {'runner/test': {
            'worker': 'talos-worker-01', 'reason': 'A reviewed large request',
        }}
        amounts['cpu'] = '35950m'
        feasibility.verify_template('runner/test', pod, config)
        amounts['cpu'] = '35951m'
        with self.assertRaisesRegex(ValueError, 'exceeds its reviewed batch placement'):
            feasibility.verify_template('runner/test', pod, config)

    def test_power_gate_uses_the_v1beta2_strategy_and_both_flavors(self):
        docs = self.render('charts/homelab-queue', values='config/environments/kubernetes/homelab-ci/pool-values.yaml')
        queue = next(d for d in docs if d['kind'] == 'ClusterQueue')
        self.assertEqual(queue['apiVersion'], 'kueue.x-k8s.io/v1beta2')
        self.assertNotIn('admissionChecks', queue['spec'])
        self.assertEqual(queue['spec']['admissionChecksStrategy'], {'admissionChecks': [{'name': 'homelab-host-ready'}]})
        flavors = queue['spec']['resourceGroups'][0]['flavors']
        self.assertEqual([f['name'] for f in flavors], [
            'homelab-secondary-protected', 'homelab-worker-protected',
            'homelab-secondary', 'homelab-worker',
        ])
        self.assertTrue(all(
            r['nominalQuota'] == '0' for f in flavors[:2] for r in f['resources']
        ))
        self.assertTrue(any(
            item['metadata']['name'] == 'homelab-interactive-headroom-pods' for item in docs
        ))

    def test_opt_in_protected_flavors_select_the_same_workers_and_start_closed(self):
        result = subprocess.run(
            ['helm', 'template', 'homelab-queue', 'charts/homelab-queue',
             '-f', 'config/environments/kubernetes/homelab-ci/pool-values.yaml',
             '--set', 'interactiveHeadroom.flavorsEnabled=true'],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        docs = [value for value in yaml.safe_load_all(result.stdout) if value]
        flavors = {
            obj['metadata']['name']: obj['spec'] for obj in docs
            if obj['kind'] == 'ResourceFlavor'
        }
        for name in ('homelab-secondary', 'homelab-worker'):
            protected = flavors[name + '-protected']
            self.assertEqual(protected['nodeLabels'], flavors[name]['nodeLabels'])
            self.assertEqual(protected['nodeTaints'], [{
                'key': 'homelab.tfdraw.dev/interactive-headroom',
                'value': 'true',
                'effect': 'NoSchedule',
            }])
        queue = next(obj for obj in docs if obj['kind'] == 'ClusterQueue')
        protected, overflow, *standard = queue['spec']['resourceGroups'][0]['flavors']
        self.assertEqual(protected['name'], 'homelab-secondary-protected')
        self.assertEqual(overflow['name'], 'homelab-worker-protected')
        self.assertEqual([flavor['name'] for flavor in standard], ['homelab-secondary', 'homelab-worker'])
        for flavor in (protected, overflow):
            self.assertTrue(all(resource['nominalQuota'] == '0' for resource in flavor['resources']))
        policies = {
            item['metadata']['name']: item for item in docs
            if item['kind'] == 'ValidatingAdmissionPolicy'
            and item['metadata']['name'].startswith('homelab-interactive-headroom-')
        }
        bindings = {
            item['spec']['policyName'] for item in docs
            if item['kind'] == 'ValidatingAdmissionPolicyBinding'
            and item['spec']['validationActions'] == ['Deny']
        }
        self.assertLessEqual(policies.keys(), bindings)
        covered = {
            resource for item in policies.values()
            for rule in item['spec']['matchConstraints']['resourceRules']
            for resource in rule['resources']
        }
        self.assertLessEqual(
            {'pods', 'deployments', 'replicasets', 'jobs', 'cronjobs',
             'autoscalingrunnersets', 'ephemeralrunnersets', 'ephemeralrunners',
             'autoscalinglisteners'}, covered,
        )

    def test_shared_batch_cohort_is_opt_in_and_starts_closed(self):
        chart = str(ROOT / 'charts/homelab-queue')
        defaults = self.render('charts/homelab-queue')
        self.assertFalse(any(obj['kind'] == 'Cohort' for obj in defaults))
        args = ['helm', 'template', 'test', chart, '--set', 'batchAging.sharedCohort=true']
        guarded = subprocess.run(args, capture_output=True, text=True)
        self.assertNotEqual(guarded.returncode, 0)
        self.assertIn('requires native Job authorization', guarded.stderr)
        rendered = subprocess.check_output([
            *args, '--set', 'batchAging.nativeGemini=true', '--set', 'geminiJobs.enabled=true',
            '--set', 'interactiveHeadroom.flavorsEnabled=true',
        ])
        objects = [obj for obj in yaml.safe_load_all(rendered) if obj]
        cohort = next(obj for obj in objects if obj['kind'] == 'Cohort')
        self.assertEqual(cohort['metadata']['name'], 'homelab-batch-capacity')
        queues = {obj['metadata']['name']: obj['spec'] for obj in objects if obj['kind'] == 'ClusterQueue'}
        self.assertEqual(queues['homelab-compute']['queueingStrategy'], 'StrictFIFO')
        for name, spec in queues.items():
            self.assertEqual(spec['cohortName'], cohort['metadata']['name'])
            if name.startswith('homelab-aging-'):
                self.assertEqual(spec['stopPolicy'], 'Hold')
            for group in spec['resourceGroups']:
                for flavor in group['flavors']:
                    for resource in flavor['resources']:
                        self.assertEqual(resource['nominalQuota'], '0')
                        self.assertEqual(resource['borrowingLimit'], '0')

    def test_deployment_aging_is_opt_in_and_keeps_jobs_out_of_its_lanes(self):
        dormant = self.render('charts/homelab-queue')
        self.assertFalse(any('deployment-aging' in obj['metadata']['name'] for obj in dormant))
        rendered = subprocess.check_output([
            'helm', 'template', 'test', str(ROOT / 'charts/homelab-queue'),
            '--set', 'batchAging.sharedCohort=true', '--set', 'batchAging.nativeGemini=true',
            '--set', 'geminiJobs.enabled=true', '--set', 'interactiveHeadroom.flavorsEnabled=true',
            '--set', 'batchAging.deployments[0].name=ai-runtime',
            '--set', 'batchAging.deployments[0].serviceAccount=default',
        ])
        policies = {
            obj['metadata']['name']: obj['spec'] for obj in yaml.safe_load_all(rendered)
            if obj and obj['kind'] == 'ValidatingAdmissionPolicy'
        }
        jobs = policies['homelab-deployment-aging-jobs']['matchConstraints']['resourceRules']
        self.assertEqual(jobs[0]['resources'], ['jobs'])

    def test_pool_values_select_strict_fifo_and_register_the_operational_gateways(self):
        pool = yaml.safe_load((ROOT/'config/environments/kubernetes/homelab-ci/pool-values.yaml').read_text())
        self.assertEqual(pool['strategy'], 'StrictFIFO')
        gateways = json.loads((ROOT/'platform/automatic-power/gateways.json').read_text())
        chart = yaml.safe_load((ROOT/'charts/homelab-queue/values.yaml').read_text())
        self.assertEqual(sorted(chart['gateways']), sorted(g['name'] for g in gateways if g['namespace'] == 'homelab-models'))
        self.assertEqual(sorted(chart['services']), [])
        policy = next(d for d in self.render('charts/homelab-queue', values='config/environments/kubernetes/homelab-ci/pool-values.yaml')
                      if d['kind'] == 'ValidatingAdmissionPolicy' and d['metadata']['name'] == 'homelab-compute-admission')
        operational = next(v['expression'] for v in policy['spec']['variables'] if v['name'] == 'operational')
        for name in chart['gateways'] + chart['services']:
            self.assertIn('"%s"' % name, operational)
        self.assertIn("object.spec.nodeSelector['kubernetes.io/hostname'] == \"talos-worker-02\"", operational)

    def test_coordinator_may_scale_every_registered_platform_deployment(self):
        sys.path.insert(0, str(ROOT / 'controllers/homelab-capacity/src'))
        try:
            from homelab_capacity.policy import PLATFORM
        finally:
            sys.path.pop(0)
        gateways = json.loads((ROOT/'platform/automatic-power/gateways.json').read_text())
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump({'gatewayCode': 'pass', 'gateways': gateways}, f)
        docs = self.render('charts/homelab-always-on', values=f.name, namespace='homelab-platform')
        allowed = set()
        for d in docs:
            if d['kind'] == 'Role' and d['metadata']['name'] == 'retained-host-platform':
                for rule in d['rules']:
                    allowed.update((d['metadata']['namespace'], n) for n in rule['resourceNames'])
        self.assertEqual(sorted(set(PLATFORM) - allowed), [])
        chat = next(d for d in docs if d['kind'] == 'Role' and d['metadata']['namespace'] == 'homelab-services'
                    and d['metadata']['name'] == 'retained-host-platform')
        self.assertEqual(chat['rules'], [
            {'apiGroups': ['apps'], 'resources': ['deployments'], 'resourceNames': ['open-webui', 'litellm', 'gemini-studio', 'gemini-compression', 'gemini-sync'], 'verbs': ['patch']},
            {'apiGroups': ['coordination.k8s.io'], 'resources': ['leases'], 'resourceNames': ['llm-chat-gateway', 'gemini-gateway'], 'verbs': ['patch']},
        ])
        gateway = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'llm-chat-gateway')
        env = gateway['spec']['template']['spec']['containers'][0]['env']
        self.assertIn({'name': 'ACTIVITY_POLICY', 'value': 'open-webui'}, env)

    def test_coordinator_may_admit_from_every_queue_namespace(self):
        # A reservation it cannot patch also stalls admission of every later Workload.
        queues = self.render('charts/homelab-queue', values='config/environments/kubernetes/homelab-ci/pool-values.yaml')
        namespaces = {d['metadata']['namespace'] for d in queues if d['kind'] == 'LocalQueue'}
        self.assertIn('homelab-services', namespaces)
        docs = self.render('charts/homelab-always-on', values='config/environments/kubernetes/homelab/coordinator-values.yaml',
                           namespace='homelab-platform')
        roles = {d['metadata']['namespace']: d['rules'] for d in docs
                 if d['kind'] == 'Role' and d['metadata']['name'] == 'retained-host-admission'}
        bindings = {d['metadata']['namespace']: (d['roleRef'], d['subjects']) for d in docs
                    if d['kind'] == 'RoleBinding' and d['metadata']['name'] == 'retained-host-admission'}
        self.assertEqual(set(roles), namespaces)
        self.assertEqual(set(bindings), namespaces)
        for namespace in namespaces:
            self.assertEqual(roles[namespace], [{'apiGroups': ['kueue.x-k8s.io'], 'resources': ['workloads/status'],
                                                 'verbs': ['get', 'patch']}])
            self.assertEqual(bindings[namespace], (
                {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': 'retained-host-admission'},
                [{'kind': 'ServiceAccount', 'name': 'retained-host-coordinator', 'namespace': 'homelab-platform'}]))

    def test_playground_gateway_owns_one_durable_hold_lease(self):
        live_gateways = json.loads((ROOT/'platform/automatic-power/gateways.json').read_text())
        self.assertEqual([g['name'] for g in live_gateways], ['llm-chat-gateway', 'gemini-gateway'])
        self.assertFalse(any(g.get('hold') for g in live_gateways))
        gateways = [
            {'name': 'wake-ollama', 'namespace': 'homelab-models', 'host': 'primary', 'upstream': 'ollama.homelab-models.svc.cluster.local', 'port': 11434, 'startAI': True},
            {'name': 'wake-playground', 'namespace': 'homelab-models', 'host': 'primary', 'upstream': 'playground-ui.homelab-models.svc.cluster.local', 'port': 8080,
             'hold': {'lease': 'host-hold-playground', 'hosts': 'primary', 'maxSeconds': 43200, 'startsAI': True}},
        ]
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump({'gatewayCode': 'pass', 'gateways': gateways}, f)
        docs = self.render('charts/homelab-always-on', values=f.name, namespace='homelab-platform')
        lease = next(d for d in docs if d['kind'] == 'Lease' and d['metadata']['name'] == 'host-hold-playground')
        self.assertEqual(lease['metadata']['namespace'], 'homelab-platform')
        self.assertEqual(lease['metadata']['labels'], {'homelab.tfdraw.dev/power-hold': 'false'})
        self.assertEqual(lease['metadata']['annotations'], {'homelab.tfdraw.dev/hosts': 'primary'})
        role = next(d for d in docs if d['kind'] == 'Role' and d['metadata']['name'] == 'wake-playground-hold')
        self.assertEqual(role['rules'], [{'apiGroups': ['coordination.k8s.io'], 'resources': ['leases'],
                                          'resourceNames': ['host-hold-playground'], 'verbs': ['get', 'patch']}])
        self.assertFalse(any(d['kind'] == 'Role' and d['metadata']['name'] == 'wake-ollama-hold' for d in docs))
        deploy = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'wake-playground')
        env = {e['name']: e.get('value') for e in deploy['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual((env['HOLD_LEASE'], env['HOLD_NAMESPACE'], env['HOLD_MAX_SECONDS'], env['HOLD_STARTS_AI']),
                         ('host-hold-playground', 'homelab-platform', '43200', 'true'))
        pod = deploy['spec']['template']['spec']
        self.assertTrue(any(v.get('secret', {}).get('secretName') == 'wake-lifecycle-auth' for v in pod['volumes']))
        policy = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'wake-playground')
        self.assertTrue(any(any(t.get('podSelector', {}).get('matchLabels', {}).get('app') == 'ai-lifecycle' for t in rule.get('to', []))
                            for rule in policy['spec']['egress']))

    def test_gateway_chart_exposes_scalable_defaults_and_overrides(self):
        gateways = [
            {'name': 'default-gw', 'namespace': 'homelab-services', 'host': 'primary',
             'upstream': 'app.homelab-services.svc.cluster.local', 'port': 8080},
            {'name': 'tuned-gw', 'namespace': 'homelab-services', 'host': 'primary',
             'upstream': 'heavy.homelab-services.svc.cluster.local', 'port': 8080,
             'maxConnections': 512, 'listenBacklog': 256, 'slotWaitSeconds': 3.5,
             'idleFlushSeconds': 2.0, 'clientKeepaliveSeconds': 45.0,
             'upstreamPoolMaxIdle': 64, 'upstreamPoolIdleSeconds': 5.0, 'bridgeIdleSeconds': 900,
             'resources': {'requests': {'cpu': '25m', 'memory': '64Mi'}, 'limits': {'cpu': '500m', 'memory': '256Mi'}}},
        ]
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump({'gatewayCode': 'pass', 'gateways': gateways}, f)
        docs = self.render('charts/homelab-always-on', values=f.name, namespace='homelab-platform')

        default_dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'default-gw')
        default_c = default_dep['spec']['template']['spec']['containers'][0]
        default_env = {e['name']: e.get('value') for e in default_c['env']}
        self.assertEqual(default_env['MAX_CONCURRENT_CONNECTIONS'], '256')
        self.assertEqual(default_env['LISTEN_BACKLOG'], '128')
        self.assertEqual(default_env['SLOT_WAIT_SECONDS'], '2.0')
        self.assertEqual(default_env['IDLE_FLUSH_SECONDS'], '1.0')
        self.assertEqual(default_env['CLIENT_KEEPALIVE_SECONDS'], '30.0')
        self.assertEqual(default_env['UPSTREAM_POOL_MAX_IDLE'], '32')
        self.assertEqual(default_env['UPSTREAM_POOL_IDLE_SECONDS'], '4.0')
        self.assertNotIn('BRIDGE_IDLE_SECONDS', default_env)
        self.assertEqual(default_c['resources'], {'requests': {'cpu': '10m', 'memory': '32Mi'},
                                                  'limits': {'cpu': '250m', 'memory': '128Mi'}})

        tuned_dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'tuned-gw')
        tuned_c = tuned_dep['spec']['template']['spec']['containers'][0]
        tuned_env = {e['name']: e.get('value') for e in tuned_c['env']}
        self.assertEqual(tuned_env['MAX_CONCURRENT_CONNECTIONS'], '512')
        self.assertEqual(tuned_env['LISTEN_BACKLOG'], '256')
        self.assertEqual(tuned_env['SLOT_WAIT_SECONDS'], '3.5')
        self.assertEqual(tuned_env['IDLE_FLUSH_SECONDS'], '2')
        self.assertEqual(tuned_env['CLIENT_KEEPALIVE_SECONDS'], '45')
        self.assertEqual(tuned_env['UPSTREAM_POOL_MAX_IDLE'], '64')
        self.assertEqual(tuned_env['UPSTREAM_POOL_IDLE_SECONDS'], '5')
        self.assertEqual(tuned_env['BRIDGE_IDLE_SECONDS'], '900')
        self.assertEqual(tuned_c['resources'], {'requests': {'cpu': '25m', 'memory': '64Mi'},
                                                'limits': {'cpu': '500m', 'memory': '256Mi'}})

    def test_queue_metrics_scrape_requires_opt_in_and_private_monitoring(self):
        values = {'coordinator': {'enabled': True, 'image': 'test/coordinator@sha256:' + 'a' * 64}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'values.yaml'
            path.write_text(yaml.safe_dump(values))
            disabled = self.render('charts/homelab-always-on', values=path, namespace='homelab-platform')
            self.assertFalse(any(d['metadata']['name'] == 'retained-queue-metrics' for d in disabled))
            values['coordinator']['queueMetrics'] = True
            path.write_text(yaml.safe_dump(values))
            enabled = self.render('charts/homelab-always-on', values=path, namespace='homelab-platform')
        service = next(d for d in enabled if d['metadata']['name'] == 'retained-queue-metrics')
        self.assertEqual(service['kind'], 'Service')
        self.assertEqual(service['spec'], {
            'selector': {'app': 'retained-host-coordinator'},
            'ports': [{'name': 'metrics', 'port': 9095, 'targetPort': 'queue-metrics'}],
        })
        policy = next(d for d in enabled if d['kind'] == 'NetworkPolicy'
                      and d['metadata']['name'] == 'retained-host-coordinator')
        self.assertEqual(policy['spec']['ingress'], [{
            'from': [{
                'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'monitoring'}},
                'podSelector': {'matchLabels': {'app': 'prometheus'}},
            }],
            'ports': [{'port': 9095, 'protocol': 'TCP'}],
        }])

    def test_in_cluster_coordinator_pod_placement_isolation_and_digest_pin(self):
        bad_values = {'coordinator': {'enabled': True, 'image': 'ghcr.io/tusharsariya/homelab-coordinator:latest'}}
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump(bad_values, f)
        with self.assertRaises(subprocess.CalledProcessError):
            self.render('charts/homelab-always-on', values=f.name, namespace='homelab-platform')

        good_values = {
            'coordinator': {
                'enabled': True,
                'image': 'ghcr.io/tusharsariya/homelab-coordinator@sha256:' + 'a' * 64,
                'modes': {'primary': 'automatic', 'secondary': 'automatic'},
                'mains': {
                    'primary': {'enabled': True, 'mode': 'automatic', 'provider': 'tinytuya', 'address': '10.0.0.71',
                                'outlets': [{'device_id': 'eb-1', 'component_id': 'main'}]},
                    'secondary': {'enabled': True, 'mode': 'automatic', 'provider': 'tinytuya', 'address': '10.0.0.72',
                                  'outlets': [{'device_id': 'eb-2', 'component_id': 'main'}]},
                },
            }
        }
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
            yaml.safe_dump(good_values, f)
        docs = self.render('charts/homelab-always-on', values=f.name, namespace='homelab-platform')
        pvcs = [d for d in docs if d['kind'] == 'PersistentVolumeClaim']
        self.assertEqual([d['metadata']['name'] for d in pvcs], ['pihole-laptop', 'power-coordinator-state'])
        dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'retained-host-coordinator')
        self.assertEqual(dep['spec']['strategy'], {'type': 'Recreate'})
        pod = dep['spec']['template']['spec']
        self.assertEqual(pod['nodeSelector'], {'node-role.kubernetes.io/control-plane': ''})
        self.assertEqual(pod['serviceAccountName'], 'retained-host-coordinator')
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertTrue(pod['securityContext']['runAsNonRoot'])
        self.assertEqual(pod['securityContext']['runAsUser'], 65534)
        container = pod['containers'][0]
        self.assertTrue(container['securityContext']['readOnlyRootFilesystem'])
        self.assertFalse(container['securityContext']['allowPrivilegeEscalation'])
        netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'retained-host-coordinator')
        self.assertEqual(netpol['spec']['ingress'], [])
        plug_rule = next(r for r in netpol['spec']['egress'] if any(p.get('port') == 6668 for p in r.get('ports', [])))
        self.assertEqual([t['ipBlock']['cidr'] for t in plug_rule['to']], ['10.0.0.71/32', '10.0.0.72/32'])

    def render(self, chart, name='test', values=None, namespace='default'):
        args = ['helm','template',name,str(ROOT/chart),'--namespace',namespace,'--kube-version','1.36.3']
        if values: args += ['-f',str(ROOT/values)]
        return [d for d in yaml.safe_load_all(subprocess.check_output(args)) if d]

    def test_standalone_queue_has_no_cohort_only_fields(self):
        docs = self.render('charts/homelab-queue')
        queue = next(d for d in docs if d['kind'] == 'ClusterQueue')['spec']
        self.assertNotIn('cohort', queue)
        for quota in queue['resourceGroups'][0]['flavors'][0]['resources']:
            self.assertNotIn('borrowingLimit', quota)
            self.assertNotIn('lendingLimit', quota)
        priority = next(d for d in docs if d['kind'] == 'WorkloadPriorityClass')
        self.assertEqual(priority['value'], 0)
        self.assertNotIn('globalDefault', priority)

    def test_app_queue_priority_and_backfill_rollout_gate(self):
        values = 'config/environments/kubernetes/homelab-ci/pool-values.yaml'
        rollback = 'config/environments/kubernetes/homelab-ci/pool-rollback-values.yaml'
        for path in (values, rollback):
            with self.subTest(path=path):
                docs = self.render('charts/homelab-queue', values=path)
                priorities = {d['metadata']['name']: d['value'] for d in docs if d['kind'] == 'WorkloadPriorityClass'}
                self.assertEqual(priorities, {'homelab-interactive': 1000, 'homelab-compute': 0})
                pod_priority = next(d for d in docs if d['kind'] == 'PriorityClass')
                self.assertEqual((pod_priority['metadata']['name'], pod_priority['value'],
                                  pod_priority['globalDefault'], pod_priority['preemptionPolicy']),
                                 ('homelab-nonpreempting', 0, False, 'Never'))
                queue = next(d for d in docs if d['kind'] == 'ClusterQueue')['spec']
                self.assertEqual(queue['queueingStrategy'], 'StrictFIFO')
                self.assertEqual(queue['preemption'], {'withinClusterQueue': 'Never', 'reclaimWithinCohort': 'Never'})
                local_queues = {(d['metadata']['namespace'], d['metadata']['name'], d['spec']['clusterQueue'])
                                for d in docs if d['kind'] == 'LocalQueue'}
                self.assertEqual(local_queues, {
                    ('homelab-services', 'homelab-interactive', 'homelab-compute'),
                    ('homelab-services', 'homelab-background', 'homelab-compute'),
                    ('arc-runners', 'ci', 'homelab-compute'),
                    ('homelab-models', 'ai', 'homelab-compute'),
                    ('homelab-jobs', 'argo', 'homelab-compute'),
                })
                app_accounts = {d['metadata']['name'] for d in docs
                                if d['kind'] == 'ServiceAccount' and d['metadata']['namespace'] == 'homelab-services'
                                and d['automountServiceAccountToken'] is False}
                self.assertEqual(app_accounts, {'open-webui', 'litellm', 'gemini-generation',
                                                'gemini-compression', 'gemini-sync'})
                namespaces = set(queue['namespaceSelector']['matchExpressions'][0]['values'])
                self.assertEqual(namespaces, {ns for ns, _, _ in local_queues})
        args = ['helm', 'template', 'test', str(ROOT/'charts/homelab-queue'), '--set', 'strategy=BestEffortFIFO']
        guarded = subprocess.run(args, capture_output=True, text=True)
        self.assertNotEqual(guarded.returncode, 0)
        self.assertIn('#463/#464', guarded.stderr)
        rendered = subprocess.check_output([*args, '--set', 'backfillSafeguardsReady=true'])
        docs = [d for d in yaml.safe_load_all(rendered) if d]
        self.assertEqual(next(d for d in docs if d['kind'] == 'ClusterQueue')['spec']['queueingStrategy'], 'BestEffortFIFO')

    def test_runner_entire_pod_resources_and_no_host_mounts(self):
        documents = self.render('live/kubernetes/homelab-management/.terraform/gha-runner-scale-set-0.14.2.tgz',
            name='homelab-talos',namespace='arc-runners',values='config/environments/kubernetes/homelab-ci/arc-runner-values.yaml')
        scale = next(d for d in documents if d['kind'] == 'AutoscalingRunnerSet')['spec']
        self.assertEqual(scale['minRunners'], 0)
        self.assertNotIn('maxRunners', scale)
        self.assertEqual(scale['githubConfigSecret'],'github-app')
        pod = scale['template']
        self.assertEqual(requests(pod,'cpu'),4)
        self.assertEqual(requests(pod,'memory'),16*1024**3)
        self.assertEqual(pod['metadata']['labels']['kueue.x-k8s.io/queue-name'],'ci')
        self.assertEqual(pod['metadata']['labels']['kueue.x-k8s.io/priority-class'], 'homelab-compute')
        self.assertEqual(pod['spec']['priorityClassName'], 'homelab-nonpreempting')
        for c in pod['spec']['containers']+pod['spec']['initContainers']:
            self.assertEqual(c['resources']['requests'],c['resources']['limits'])
            self.assertIn('@sha256:',c['image'])
        docker = next(c for c in pod['spec']['initContainers'] if c['name']=='dind')
        self.assertIn('mount -t binfmt_misc', docker['args'][0])
        self.assertIn('exec dockerd-entrypoint.sh dockerd', docker['args'][0])
        self.assertTrue(all('hostPath' not in v for v in pod['spec']['volumes']))
        self.assertEqual(pod['spec']['volumes'],[dict(name='scratch',emptyDir=dict(sizeLimit='30Gi'))])
        self.assertFalse(pod['spec']['automountServiceAccountToken'])
        for key in ['hostPID','hostIPC','hostNetwork']:
            self.assertFalse(pod['spec'].get(key,False))

    def test_every_catalog_entry_matches_actual_helm_pod(self):
        from runner_catalog import rendered_values, validate_rendered, validate_workflows
        values = rendered_values()
        validate_rendered(values)
        validate_workflows()
        rendered = {}
        for name, value in values.items():
            with TemporaryDirectory() as directory:
                path = Path(directory) / 'values.yaml'
                path.write_text(yaml.safe_dump(value))
                docs = self.render('live/kubernetes/homelab-management/.terraform/gha-runner-scale-set-0.14.2.tgz',
                                   name=name, namespace='arc-runners', values=path)
                rendered[name] = next(d for d in docs if d['kind'] == 'AutoscalingRunnerSet')['spec']
        validate_rendered(rendered)

    def test_workload_webhooks_are_filtered_and_stop_updates_bypass(self):
        raw = self.render('live/kubernetes/homelab-management/.terraform/kueue-0.19.4.tgz',name='kueue',
                          namespace='kueue-system',values='config/environments/kubernetes/homelab-ci/kueue-values.yaml')
        config = next(d for d in raw if d['kind']=='ConfigMap' and d['metadata']['name']=='kueue-manager-config')
        manager = yaml.safe_load(config['data']['controller_manager_config.yaml'])
        self.assertEqual(manager['integrations']['frameworks'],['pod','deployment','batch/job'])
        self.assertFalse(manager['manageJobsWithoutQueueName'])
        namespaces = manager['managedJobsNamespaceSelector']['matchExpressions'][0]['values']
        self.assertIn('homelab-services', namespaces)
        self.assertEqual(manager['resources']['excludeResourcePrefixes'], [])
        render = module('postrender','scripts/kueue-postrender.py').render
        hooks = [h for d in render(raw) if d['kind'].endswith('WebhookConfiguration') for h in d['webhooks']]
        for name in ['mpod.kb.io','vpod.kb.io','mdeployment.kb.io','vdeployment.kb.io']:
            hook = next(h for h in hooks if h['name']==name)
            self.assertEqual(hook['failurePolicy'],'Fail')
            self.assertEqual(hook['namespaceSelector']['matchExpressions'][0]['values'], namespaces)
            self.assertEqual(hook['objectSelector']['matchExpressions'][0]['operator'],'Exists')
            if 'deployment' in name:
                self.assertIn('object.spec.replicas != 0',hook['matchConditions'][-1]['expression'])
                self.assertIn('oldObject.spec.template',hook['matchConditions'][-1]['expression'])

        for name in ('mjob.kb.io', 'vjob.kb.io'):
            hook = next(h for h in hooks if h['name'] == name)
            self.assertEqual(hook['failurePolicy'], 'Fail')
            self.assertEqual(hook['namespaceSelector']['matchExpressions'][0]['values'], ['homelab-services'])
            self.assertEqual(hook['objectSelector']['matchExpressions'],
                             [{'key': 'kueue.x-k8s.io/queue-name', 'operator': 'Exists'}])

    def test_only_execution_workflows_are_queued(self):
        docs = self.render('charts/homelab-jobs')
        for workflow in [d for d in docs if d['kind']=='WorkflowTemplate']:
            spec = workflow['spec']
            patch = json.loads(spec['podSpecPatch'])
            if workflow['metadata']['name'].startswith('ai-'):
                self.assertNotIn('kueue.x-k8s.io/queue-name',spec['podMetadata']['labels'])
                self.assertNotIn('schedulingGates',patch)
            else:
                self.assertEqual(spec['podMetadata']['labels']['kueue.x-k8s.io/queue-name'],'argo')
                self.assertNotIn('activeDeadlineSeconds',spec)
                self.assertIn('signal.alarm(300)',spec['templates'][0]['container']['args'][0])
                self.assertTrue(patch['schedulingGates'])
        cron = next(d for d in docs if d['kind']=='CronWorkflow')['spec']
        self.assertEqual((cron['timezone'],cron['concurrencyPolicy']),('UTC','Forbid'))

    def test_bootstrap_stays_hosted_and_routine_gates_allow_cancellation(self):
        for name in ['homelab-ci-admission','homelab-worker-maintenance']:
            workflow=yaml.load((ROOT/'.github/workflows'/f'{name}.yml').read_text(),Loader=yaml.BaseLoader)
            for job_id, job in workflow['jobs'].items():
                if 'runs-on' not in job:
                    continue
                if name == 'homelab-ci-admission' and job_id == 'contracts':
                    routing = job['runs-on']
                    self.assertTrue(routing.startswith("${{ github.event_name == 'pull_request' && ("))
                    pr, dispatch = routing.split(" || (vars.CI_OPERATOR == 'mac' && ")
                    self.assertIn("vars.CI_EXECUTOR", pr)
                    self.assertIn("'arc-acceptance') && 'homelab-talos-checks'", pr)
                    self.assertNotIn('CI_EXECUTOR', dispatch)
                    self.assertNotIn('homelab-talos', dispatch)
                    self.assertIn('homelab-operator', dispatch)
                    self.assertIn('ubuntu-latest', dispatch)
                else:
                    self.assertNotIn('CI_EXECUTOR',job['runs-on'])
        for name,key in [('tofu-plan','plan-gate'),('tofu-apply','apply-gate'),('sdk-publish-stable','publish-gate')]:
            workflow=yaml.load((ROOT/'.github/workflows'/f'{name}.yml').read_text(),Loader=yaml.BaseLoader)
            self.assertIn('!cancelled()' if name == 'sdk-publish-stable' else 'always()', workflow['jobs'][key]['if'])
        for p in (ROOT/'.github/workflows').glob('*.yml'):
            jobs=yaml.load(p.read_text(),Loader=yaml.BaseLoader)['jobs']
            # Fails a fork instead of skipping, because a skipped check passes.
            units_gate=jobs['units-gate'] if p.stem == 'units' else None
            for job in jobs.values():
                if 'CI_EXECUTOR' in str(job.get('runs-on','')):
                    if p.stem == 'gitleaks' or job is units_gate:
                        self.assertIn("head.repo.full_name != github.repository && 'ubuntu-latest'", job['runs-on'])
                    else:
                        self.assertIn('head.repo.full_name == github.repository',job['if'])
                    self.assertIn('fromJSON',job['runs-on'])

    def test_deployment_locks_are_held_by_mutating_jobs_only(self):
        lock = {'group': 'tofu-apply', 'cancel-in-progress': 'false'}
        apply = yaml.load((ROOT/'.github/workflows/tofu-apply.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertNotIn('concurrency', apply)
        locked = {name for name, job in apply['jobs'].items() if 'concurrency' in job}
        self.assertEqual(locked, {'apply', 'worker-maintenance', 'acceptance'})
        for name in locked:
            self.assertEqual(apply['jobs'][name]['concurrency'], lock, name)
        sdk = yaml.load((ROOT/'.github/workflows/sdk-publish-stable.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertNotIn('concurrency', sdk)
        self.assertEqual(sdk['jobs']['publish-stable']['concurrency'],
                         {'group': 'sdk-publish-stable-${{ matrix.target }}', 'cancel-in-progress': 'false'})

    def test_status_needs_no_registry_or_helm_access(self):
        helper = module('homelab_ci_status', 'scripts/homelab-ci.py')
        with TemporaryDirectory() as directory:
            kubeconfig = Path(directory) / 'kubeconfig'
            kubeconfig.write_text('private test identity')
            kubeconfig.chmod(0o600)
            with patch.object(sys, 'argv', ['homelab-ci.py', 'status', '--private', directory]), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch.object(helper, 'run', side_effect=[b'{"items":[]}', b'{"items":[]}', b'{"spec":{"queueingStrategy":"BestEffortFIFO","resourceGroups":[]}}']), \
                    patch.object(helper, 'artifacts') as fetch, redirect_stdout(io.StringIO()):
                helper.main()
            fetch.assert_not_called()

    def test_ci_plan_cannot_destroy_or_switch_namespaces(self):
        guard=module('homelab_ci','scripts/homelab-ci.py').guard
        plan={'resource_changes':[{'address':'helm_release.kueue','change':{'actions':['create'],
             'after':{'namespace':'kueue-system','version':'0.19.4'}}}]}
        self.assertEqual(guard(plan),['helm_release.kueue'])
        plan['resource_changes'][0]['change']['actions']=['delete']
        with self.assertRaises(ValueError):guard(plan)
        plan['resource_changes'][0]['change']['actions']=['create']
        plan['resource_changes'][0]['change']['after']['namespace']='kube-system'
        with self.assertRaises(ValueError):guard(plan)
