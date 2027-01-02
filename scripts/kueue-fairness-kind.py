#!/usr/bin/env python3
"""Use a fresh, disposable Kind cluster to measure native Kueue fairness."""

import argparse
import hashlib
import importlib.util
import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import yaml

from kueue_capacity import quantity

ROOT = Path(__file__).resolve().parents[1]
IMAGE = 'docker.io/library/busybox@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028'
QUEUE = 'kueue.x-k8s.io/queue-name'
PRIORITY = 'kueue.x-k8s.io/priority-class'
TRACK = 'homelab.tfdraw.dev/fairness-case'
DISPATCHER = 'system:serviceaccount:homelab-platform:gemini-dispatcher'
RELEASE = 'system:serviceaccount:argocd:argocd-application-controller'
KIND_NODE = 'kindest/node:v1.35.0@sha256:4613778f3cfcd10e615029370f5786704559103cf27bef934597ba562b269661'


def command(args, stdin=None):
    result = subprocess.run(args, cwd=ROOT, text=True, input=stdin, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def condition(obj, name):
    return next((c for c in (obj.get('status', {}).get('conditions') or [])
                 if c['type'] == name and c['status'] == 'True'), None)


def wait(label, observe, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = observe()
        if result:
            return result
        time.sleep(0.25)
    raise RuntimeError(f'Timed out waiting for {label}')


def render_kueue(chart):
    values = ROOT / 'config/environments/kubernetes/homelab-ci/kueue-values.yaml'
    raw = yaml.safe_load_all(command(['helm', 'template', 'kueue', str(chart), '-n',
                                     'kueue-system', '--include-crds', '-f', str(values)]))
    spec = importlib.util.spec_from_file_location('kueue_postrender', ROOT / 'scripts/kueue-postrender.py')
    formatter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(formatter)
    return list(formatter.render(raw))


def pod_template(name, app, cpu_m, duration):
    requests = {'cpu': f'{cpu_m}m', 'memory': '32Mi', 'ephemeral-storage': '16Mi'}
    return {
        'metadata': {'labels': {TRACK: name, 'app': app}},
        'spec': {'restartPolicy': 'Never', 'priorityClassName': 'homelab-nonpreempting',
                 'automountServiceAccountToken': False,
                 'containers': [{'name': 'fixture', 'image': IMAGE,
                                 'command': ['sh', '-ec', f'sleep {duration}; echo fixture-completed'],
                                 'resources': {'requests': requests, 'limits': requests}}]}
    }


class Scenario:
    def __init__(self, kube, name):
        self.kube = kube
        self.name = name
        self.started = time.monotonic()
        self.evidence = {}

    def ms(self):
        return round((time.monotonic() - self.started) * 1000)

    def create(self, name, role, cpu, duration):
        key = self.name + '-' + name
        app = {'compression': 'gemini-compression', 'sync': 'gemini-sync',
               'interactive': 'open-webui', 'ci': 'fairness-ci'}[role]
        template = pod_template(key, app, cpu, duration)
        ns = 'arc-runners' if role == 'ci' else 'homelab-services'
        spec = template['spec']
        labels = {QUEUE: 'ci' if role == 'ci' else 'homelab-background', PRIORITY: 'homelab-compute'}
        impersonation = []
        if role == 'ci':
            template['metadata']['labels'].update(labels)
            obj = dict(template, apiVersion='v1', kind='Pod')
            obj['metadata'].update(name=key, namespace=ns)
        elif role == 'interactive':
            impersonation = ['--as=' + RELEASE]
            labels = {QUEUE: 'homelab-interactive', PRIORITY: 'homelab-interactive'}
            template['metadata']['labels'].update(labels)
            spec.update(restartPolicy='Always', serviceAccountName=app)
            obj = {'apiVersion': 'apps/v1', 'kind': 'Deployment',
                   'metadata': {'name': app, 'namespace': ns, 'labels': labels},
                   'spec': {'replicas': 1, 'selector': {'matchLabels': {'app': app}}, 'template': template}}
        else:
            impersonation = ['--as=' + DISPATCHER]
            spec.update(serviceAccountName=app, nodeSelector={'homelab.tfdraw.dev/stateless-compute': 'true'})
            obj = {'apiVersion': 'batch/v1', 'kind': 'Job',
                   'metadata': {'name': app + '-' + key, 'namespace': ns,
                                'labels': dict(labels, app=app)},
                   'spec': {'suspend': True, 'parallelism': 1, 'completions': 1, 'backoffLimit': 0,
                            'activeDeadlineSeconds': 90, 'ttlSecondsAfterFinished': 300,
                            'template': template}}
        self.kube('create', '-f', '-', *impersonation, stdin=yaml.safe_dump(obj))
        self.evidence[key] = {'role': role, 'cpu_m': cpu, 'submitted_ms': self.ms(), 'namespace': ns}
        return key

    def snapshot(self):
        workloads = json.loads(self.kube('get', 'workloads.kueue.x-k8s.io', '-A', '-o', 'json'))['items']
        pods = json.loads(self.kube('get', 'pods', '-A', '-o', 'json'))['items']
        pod_cases = {pod['metadata']['uid']: pod['metadata'].get('labels', {}).get(TRACK) for pod in pods}
        reserved_cpu = 0
        for workload in workloads:
            pod_set = workload['spec']['podSets'][0]
            name = pod_set['template'].get('metadata', {}).get('labels', {}).get(TRACK)
            if name is None:
                name = next((pod_cases[owner['uid']] for owner in workload['metadata'].get('ownerReferences', [])
                             if owner['kind'] == 'Pod' and owner['uid'] in pod_cases), None)
            if name not in self.evidence:
                continue
            row = self.evidence[name]
            expected_priority = 1000 if row['role'] == 'interactive' else 0
            require(workload['spec'].get('priority') == expected_priority,
                    f'{name} has wrong Kueue priority')
            expected_class = 'homelab-interactive' if expected_priority else 'homelab-compute'
            require(workload['spec']['priorityClassRef']['name'] == expected_class,
                    f'{name} did not resolve the explicit WorkloadPriorityClass')
            row['priority'] = expected_priority
            row['created'] = workload['metadata']['creationTimestamp']
            require(not condition(workload, 'Evicted'), f'{name} was evicted')
            require('kueue.x-k8s.io/priority-boost' not in workload['metadata'].get('annotations', {}),
                    f'{name} gained a hidden priority boost')
            if condition(workload, 'QuotaReserved') and not condition(workload, 'Finished'):
                assignments = workload['status']['admission']['podSetAssignments']
                reserved_cpu += sum(quantity(entry['resourceUsage']['cpu']) for entry in assignments)
            for status, field in [('QuotaReserved', 'reserved_ms'), ('Admitted', 'admitted_ms'),
                                  ('Finished', 'finished_ms')]:
                if condition(workload, status):
                    row.setdefault(field, self.ms())
        require(reserved_cpu <= 1, 'fixtures exceeded one CPU of nominal quota')
        for pod in pods:
            name = pod['metadata'].get('labels', {}).get(TRACK)
            if name not in self.evidence:
                continue
            row = self.evidence[name]
            phase = pod.get('status', {}).get('phase')
            require(phase != 'Failed', f'{name} failed')
            require(pod['spec'].get('priority') == 0 and pod['spec'].get('preemptionPolicy') == 'Never',
                    f'{name} gained Kubernetes scheduler priority')
            if phase in ('Running', 'Succeeded'):
                uid = row.setdefault('uid', pod['metadata']['uid'])
                require(uid == pod['metadata']['uid'], f'{name} was replaced')
                row.setdefault('running_ms', self.ms())
            if phase == 'Succeeded':
                row.setdefault('succeeded_ms', self.ms())
        return self.evidence

    def observe(self, name, field):
        return wait(f'{name} {field}', lambda: self.snapshot()[name].get(field))

    def wait_for_all(self, names):
        wait('all disposable fixtures to finish',
             lambda: all('finished_ms' in row and 'succeeded_ms' in row
                         for key, row in self.snapshot().items() if key in names))

    def trace(self):
        return {name: {k: v for k, v in row.items() if k != 'uid'}
                for name, row in self.evidence.items()}


def fifo(kube):
    run = Scenario(kube, 'fifo')
    holder = run.create('running-ci', 'ci', 900, 28)
    run.observe(holder, 'running_ms')
    standard = []
    for role in ('compression', 'ci', 'sync'):
        standard.append(run.create(role, role, 900, 3))
        run.observe(standard[-1], 'created')
        time.sleep(1.1)  # Kubernetes creationTimestamp has whole-second precision.
    interactive = run.create('interactive', 'interactive', 900, 30)
    run.observe(interactive, 'created')
    rows = run.snapshot()
    require(all('admitted_ms' not in rows[name] for name in [*standard, interactive]) and
            'succeeded_ms' not in rows[holder], 'fixtures must start behind running CI')
    run.observe(holder, 'succeeded_ms')
    run.observe(interactive, 'running_ms')
    require(all('admitted_ms' not in run.snapshot()[name] for name in standard),
            'the newer interactive request should take the next slot')
    kube('delete', 'deployment', 'open-webui', '-n', 'homelab-services', '--wait=true')
    run.wait_for_all([holder, *standard])
    observed = [run.evidence[name]['admitted_ms'] for name in standard]
    require(observed == sorted(set(observed)), 'equal-priority fixtures lost creation-time ordering')
    require('fixture-completed' in kube('logs', holder, '-n', 'arc-runners'),
            'running CI did not retain its completion output')
    return run.trace()


def mixed(kube, strategy):
    prefix = 'strict' if strategy == 'StrictFIFO' else 'backfill'
    run = Scenario(kube, prefix)
    holder = run.create('running-ci', 'ci', 700, 14)
    run.observe(holder, 'running_ms')
    large = run.create('large', 'compression', 900, 4)
    run.observe(large, 'created')
    time.sleep(1.1)
    small = run.create('small', 'sync', 200, 3)
    run.observe(small, 'created')
    if strategy == 'BestEffortFIFO':
        run.observe(small, 'running_ms')
        require('succeeded_ms' not in run.snapshot()[holder] and 'admitted_ms' not in run.evidence[large],
                'small work failed to fit past the temporarily blocked head')
    run.wait_for_all([holder, large, small])
    rows = run.snapshot()
    require((rows[large]['admitted_ms'] < rows[small]['admitted_ms']) == (strategy == 'StrictFIFO'),
            'unexpected mixed-size ordering')
    return run.trace()


def check_rejections(kube):
    for name, priority, cpu, message in (
            ('impossible-cpu', 'homelab-compute', 1001, 'exceed the entire'),
            ('forged-priority', 'homelab-interactive', 100, 'Standard compute must use')):
        pod = pod_template(name, 'fairness-ci', cpu, 1)
        pod.update(apiVersion='v1', kind='Pod')
        pod['metadata'].update(name=name, namespace='arc-runners')
        pod['metadata']['labels'].update({QUEUE: 'ci', PRIORITY: priority})
        try:
            kube('create', '--dry-run=server', '-f', '-', stdin=yaml.safe_dump(pod))
        except RuntimeError as error:
            require(message in str(error), f'{name} was rejected for an unexpected reason: {error}')
        else:
            raise RuntimeError(f'{name} passed admission')
    return {'impossible_cpu': 'denied', 'forged_interactive_priority': 'denied'}


def run_suite(kube, args, cluster):
    for ns in ('kueue-system', 'homelab-services', 'homelab-jobs', 'homelab-models'):
        kube('create', 'namespace', ns)
    documents = render_kueue(args.kueue_chart)
    for doc in documents:
        if doc['kind'] == 'CustomResourceDefinition':
            kube('apply', '--server-side', '-f', '-', stdin=yaml.safe_dump(doc))
    wait('Workload CRD establishment', lambda: condition(json.loads(
        kube('get', 'crd', 'workloads.kueue.x-k8s.io', '-o', 'json')), 'Established'))
    docs = [d for d in documents if d['kind'] != 'CustomResourceDefinition']
    kube('apply', '--server-side', '-f', '-', stdin=yaml.safe_dump_all(docs))
    kube('rollout', 'status', 'deployment/kueue-controller-manager', '-n', 'kueue-system', '--timeout=120s')
    chart = ['helm', 'template', 'fairness', 'charts/homelab-queue', '--values', '-']
    values = {'dynamic': False, 'power': {'enabled': False}, 'worker': cluster + '-control-plane',
              'cpu': '1', 'memory': '1Gi', 'scratch': '1Gi', 'geminiJobs': {'enabled': True}}
    kube('apply', '--server-side', '-f', '-', stdin=command(chart, yaml.safe_dump(values)))
    kube('label', 'node', cluster + '-control-plane', 'homelab.tfdraw.dev/stateless-compute=true')
    for role, resource, principal in (
            ('fixture-job-producer', 'jobs', DISPATCHER), ('fixture-app-release', 'deployments', RELEASE)):
        kube('create', 'role', role, '-n', 'homelab-services', '--verb=create', '--resource=' + resource)
        kube('create', 'rolebinding', role, '-n', 'homelab-services', '--role=' + role, '--user=' + principal)
    wait('the disposable queue to become active', lambda: condition(json.loads(
        kube('get', 'clusterqueue', 'homelab-compute', '-o', 'json')), 'Active'))
    trace = {'negative_cases': check_rejections(kube),
             'strict_equal': fifo(kube), 'strict_mixed': mixed(kube, 'StrictFIFO')}
    kube('patch', 'clusterqueue', 'homelab-compute', '--type=merge',
         '-p', '{"spec":{"queueingStrategy":"BestEffortFIFO"}}')
    trace['raw_backfill_mixed'] = mixed(kube, 'BestEffortFIFO')

    def drained():
        status = json.loads(kube('get', 'clusterqueue', 'homelab-compute', '-o', 'json'))['status']
        return status['reservingWorkloads'] == status['pendingWorkloads'] == 0

    wait('all quota to release and waiting work to drain', drained)
    trace['final_reserving_workloads'] = 0
    trace['final_pending_workloads'] = 0
    return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kueue-chart', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    args.kueue_chart = args.kueue_chart.resolve()
    artifacts = json.loads((ROOT / 'config/environments/kubernetes/homelab-ci/artifacts.json').read_text())
    expected_chart = next(artifact['sha256'] for artifact in artifacts if artifact['chart'] == 'kueue')
    require(hashlib.sha256(args.kueue_chart.read_bytes()).hexdigest() == expected_chart,
            'Supply the pinned Kueue chart verified by scripts/homelab-ci.py setup')
    cluster = 'fairness-' + uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory(prefix='kueue-fairness-') as directory:
        config = str(Path(directory) / 'kubeconfig')

        def kube(*args, stdin=None):
            return command(['kubectl', '--kubeconfig', config, '--context', 'kind-' + cluster, *args], stdin)

        try:
            command(['kind', 'create', 'cluster', '--name', cluster, '--kubeconfig', config,
                     '--image', KIND_NODE, '--wait', '90s'])
            args.output.write_text(json.dumps(run_suite(kube, args, cluster), indent=2) + '\n')
        finally:
            command(['kind', 'delete', 'cluster', '--name', cluster, '--kubeconfig', config])


if __name__ == '__main__':
    main()
