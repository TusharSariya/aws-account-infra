"""Read-only deployment gate: never drain or interrupt AI/CI to make room."""
import json
import os
import socket
from pathlib import Path

import yaml
from kueue_capacity import quantity


SERVICES = {'open-webui', 'gemini-studio', 'gemini-generation'}


def serving_app(pod, get):
    """A healthy grouped Chat or portable Studio Pod is a service, not queued work."""
    meta, spec, status = pod['metadata'], pod.get('spec', {}), pod.get('status', {})
    labels = meta.get('labels', {})
    app = labels.get('app')
    owner = next((o for o in meta.get('ownerReferences', []) if o.get('controller')), {})
    if not (meta.get('namespace') == 'homelab-services' and not meta.get('deletionTimestamp') and
            app in SERVICES and
            labels.get('kueue.x-k8s.io/queue-name') == 'homelab-interactive' and
            labels.get('kueue.x-k8s.io/priority-class') == 'homelab-interactive' and
            spec.get('priorityClassName') == 'homelab-nonpreempting' and
            spec.get('serviceAccountName') == app and
            owner.get('kind') == 'ReplicaSet' and status.get('phase') == 'Running' and
            any(c['type'] == 'Ready' and c['status'] == 'True' for c in status.get('conditions', []))):
        return False
    replicaset = get('get', 'replicaset', owner['name'], '-n', 'homelab-services')['metadata']
    return replicaset.get('uid') == owner.get('uid') and any(
        o.get('controller') and o.get('kind') == 'Deployment' and o.get('name') == app
        for o in replicaset.get('ownerReferences', []))


def verify(kubectl, run):
    def get(*args):
        return json.loads(run([kubectl, '--request-timeout=30s', *args, '-o', 'json']))
    # Only the current admitted ARC runner is part of this deployment. Never
    # exempt another job, AI, a local caller, or a runner from another repository.
    hostname = socket.gethostname()
    repository = os.environ.get('GITHUB_REPOSITORY', '').split('/')
    own_runner = (os.environ.get('GITHUB_ACTIONS') == 'true' and
                  os.environ.get('RUNNER_NAME') == hostname and len(repository) == 2)
    pods = get('get', 'pods', '-A')['items']
    for pod in pods:
        labels = pod['metadata'].get('labels', {})
        metadata = pod['metadata']
        if (own_runner and metadata.get('namespace') == 'arc-runners' and
                metadata.get('name') == hostname and labels.get('app') != 'ai-runtime' and
                labels.get('kueue.x-k8s.io/queue-name') == 'ci' and
                labels.get('app.kubernetes.io/component') == 'runner' and
                labels.get('actions.github.com/organization') == repository[0] and
                labels.get('actions.github.com/repository') == repository[1]):
            continue
        if (pod.get('status', {}).get('phase') not in ('Succeeded', 'Failed') and
                ('kueue.x-k8s.io/queue-name' in labels or labels.get('app') == 'ai-runtime') and
                not serving_app(pod, get)):
            raise ValueError('Wait for active AI/CI work to finish; deployment never interrupts it')
    runtime = get('get', 'deployment', 'ai-runtime', '-n', 'homelab-models')
    if runtime['spec'].get('replicas', 1) != 0:
        raise ValueError('AI must be intentionally off before capacity rollout')
    queue = get('get', 'clusterqueue', 'homelab-compute')
    # The managed queue upgrade happens after this PR's application apply.
    # Accept the exact reviewed rollback state during that transition too; fixed
    # budgets must never become ceilings for the dynamic queue.
    rollback = yaml.safe_load((Path(__file__).resolve().parents[1] /
        'config/environments/kubernetes/homelab-ci/pool-rollback-values.yaml').read_text())
    legacy = {'cpu': rollback['cpu'], 'memory': rollback['memory'], 'ephemeral-storage': rollback['scratch']}
    flavors = [flavor for group in queue['spec']['resourceGroups'] for flavor in group['flavors']]
    if not flavors:
        raise ValueError('Apply the dynamic capacity queue or reviewed rollback queue first')
    for flavor in flavors:
        quotas = {r['name']: str(r['nominalQuota']) for r in flavor['resources']}
        # The dynamic queue is recognised by its four covered resources; its strategy is a reviewed
        # policy choice (StrictFIFO since the playground, so a pending AI runtime is never passed).
        dynamic = queue['spec'].get('queueingStrategy') in ('BestEffortFIFO', 'StrictFIFO') and {'cpu', 'memory', 'ephemeral-storage', 'pods'} <= quotas.keys()
        reviewed_rollback = (queue['spec'].get('queueingStrategy') == rollback['strategy'] and
            quotas.keys() == legacy.keys() and all(quantity(quotas[key]) == quantity(value) for key, value in legacy.items()))
        if not (dynamic or reviewed_rollback):
            raise ValueError('Apply the dynamic capacity queue or reviewed rollback queue first')
    storage = get('get', 'storageclass', 'worker-local-retain')
    if storage['reclaimPolicy'] != 'Retain' or storage.get('allowVolumeExpansion', False):
        raise ValueError('Expected retained non-expandable worker local-path storage')
    # Existing restricted collector already mounts and verifies the worker data disk.
    code = """import json,os
p='/var/mnt/local-path-provisioner'
s=os.statvfs(p)
lines=open('/proc/self/mountinfo').read().splitlines()
ok=any(l.split()[4]==p and ' - xfs /dev/sdb1 ' in l for l in lines)
print(json.dumps({'mounted':ok,'free':s.f_bavail*s.f_frsize}))
"""
    disk = json.loads(run([kubectl, '-n', 'homelab-platform', 'exec', 'deployment/guest-capacity',
                          '--', 'python', '-c', code]))
    # 32 GiB data + 64 GiB scratch + 16 GiB operational headroom.
    if not disk['mounted'] or disk['free'] < 112 * 1024**3:
        raise ValueError('Worker data disk needs at least 112 GiB free and the expected XFS mount')
    return disk
