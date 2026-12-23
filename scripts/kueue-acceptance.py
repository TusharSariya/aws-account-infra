#!/usr/bin/env python3
"""Isolated live BestEffortFIFO/CPU/RAM/scratch/cancellation proof; deletes only this run's Pods."""

import argparse
import json
import subprocess
import time
import uuid
from decimal import Decimal, ROUND_DOWN

from kueue_capacity import quantity

IMAGE = "python:3.14-slim@sha256:cad9a2c871761c413caa6fdd6441c783451e740a48aaeba60ae62a8b53525ef6"


HOSTNAME = "kubernetes.io/hostname"
WORKERS = ("talos-worker-02", "talos-worker-01")
SMALL = {"cpu": "100m", "memory": "64Mi", "ephemeral-storage": "16Mi"}
MINIMUM = {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "1Gi"}
RESOURCES = {*SMALL, "pods"}
PROTECTED_TAINT = {
    "key": "homelab.tfdraw.dev/interactive-headroom",
    "value": "true",
    "effect": "NoSchedule",
}


def worker_quota(queue, flavors, worker):
    spec = queue["spec"]
    if spec["queueingStrategy"] != "BestEffortFIFO":
        raise ValueError("BestEffortFIFO must be active")
    if spec.get("cohort") or spec.get("cohortName"):
        raise ValueError(
            "This contention proof requires a ClusterQueue without cohort borrowing"
        )
    groups = [
        group
        for group in spec["resourceGroups"]
        if RESOURCES <= set(group["coveredResources"])
    ]
    if len(groups) != 1:
        raise ValueError("Compute requests and pod count must share one flavor group")
    flavor_specs = {flavor["metadata"]["name"]: flavor["spec"] for flavor in flavors}
    matches = []
    for flavor in groups[0]["flavors"]:
        name = flavor["name"]
        flavor_spec = flavor_specs.get(name, {})
        hostname = flavor_spec.get("nodeLabels", {}).get(HOSTNAME)
        if not hostname:
            raise ValueError("Every compute flavor must constrain its worker hostname")
        if name.endswith("-protected"):
            base = flavor_specs.get(name.removesuffix("-protected"), {})
            if (
                base.get("nodeLabels") != flavor_spec.get("nodeLabels")
                or flavor_spec.get("nodeTaints") != [PROTECTED_TAINT]
                or flavor_spec.get("tolerations")
            ):
                raise ValueError("Unexpected protected flavor variant: " + name)
            continue
        if hostname == worker:
            matches.append(flavor)
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one compute flavor for {worker}")
    flavor = matches[0]
    quotas = {r["name"]: quantity(r["nominalQuota"]) for r in flavor["resources"]}
    if not RESOURCES <= quotas.keys() or quotas["pods"] < 2:
        raise ValueError(f"{worker} must publish compute quota for at least two pods")
    return flavor["name"], quotas


def contention_requests(quotas, scenario):
    tested = SMALL if scenario == "combined" else (scenario,)

    def fraction(part):
        resources = SMALL.copy()
        for resource in tested:
            quantum = Decimal(".001") if resource == "cpu" else Decimal("1")
            value = (quotas[resource] * part).quantize(quantum, rounding=ROUND_DOWN)
            if value < quantity(MINIMUM[resource]):
                raise ValueError("Insufficient measured capacity for contention proof")
            resources[resource] = str(value)
        return resources

    first, second = fraction(Decimal(".5")), fraction(Decimal(".75"))
    for resource, small in SMALL.items():
        blocker, older = quantity(first[resource]), quantity(second[resource])
        if max(blocker + quantity(small), older) > quotas[resource]:
            raise ValueError(
                f"Blocker, follower or older workload cannot fit {resource} quota"
            )
        if resource in tested and blocker + older <= quotas[resource]:
            raise ValueError(
                f"Blocker and older workload do not contend for {resource}"
            )
    return first, second


def admitted(workload, expected_flavor):
    status = workload.get("status", {})
    if not any(
        c["type"] == "Admitted" and c["status"] == "True"
        for c in status.get("conditions", [])
    ):
        return False
    admission = status.get("admission", {})
    assignments = admission.get("podSetAssignments", [])
    flavors = assignments[0].get("flavors", {}) if len(assignments) == 1 else {}
    if (
        admission.get("clusterQueue") != "homelab-compute"
        or not SMALL.keys() <= flavors.keys()
        or set(flavors.values()) != {expected_flavor}
    ):
        raise ValueError("Proof workload admitted outside its worker flavor")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kubeconfig', required=True)
    parser.add_argument(
        '--worker', choices=WORKERS, default=WORKERS[0],
        help='Select the worker for isolated contention (default: %(default)s)',
    )
    parser.add_argument('--scenario', choices=['cpu','memory','ephemeral-storage','combined'], required=True)
    args = parser.parse_args()
    kube = ['kubectl','--kubeconfig',args.kubeconfig,'--request-timeout=30s']
    run_id = uuid.uuid4().hex[:12]
    created = []
    def run(arguments, value=None):
        return subprocess.check_output(kube + arguments, input=None if value is None else json.dumps(value).encode(), timeout=180)
    def workloads():
        return json.loads(run(['get','workloads.kueue.x-k8s.io','-A','-o','json']))['items']
    # This acceptance window must be explicitly quiesced first.
    if any(not any(c['type']=='Finished' and c['status']=='True' for c in w.get('status',{}).get('conditions',[])) for w in workloads()):
        raise ValueError('Quiesce AI, ARC and Argo before the contention acceptance window')
    def create(suffix, resources=SMALL, *, seconds=600):
        name = 'queue-proof-' + run_id + '-' + suffix
        pod = {'apiVersion':'v1','kind':'Pod','metadata':{'name':name,'namespace':'homelab-jobs','labels':{
            'homelab/acceptance-run':run_id,'kueue.x-k8s.io/queue-name':'argo','kueue.x-k8s.io/priority-class':'homelab-compute'}},
            'spec':{'priorityClassName':'homelab-nonpreempting','restartPolicy':'Never','terminationGracePeriodSeconds':1,'automountServiceAccountToken':False,'serviceAccountName':'homelab-job',
                    'nodeSelector': {HOSTNAME: args.worker},
                    'schedulingGates':[{'name':'kueue.x-k8s.io/admission'}],
                    'securityContext':{'runAsNonRoot':True,'runAsUser':8737,'seccompProfile':{'type':'RuntimeDefault'}},
                    'containers':[{'name':'proof','image':IMAGE,'command':['python','-B','-c',f'import time; time.sleep({seconds})'],
                    'securityContext':{'allowPrivilegeEscalation':False,'readOnlyRootFilesystem':True,'capabilities':{'drop':['ALL']}},
                    'resources': {'requests': resources, 'limits': resources}}]}}
        obj = json.loads(run(['create','-f','-','-o','json'],pod));created.append((name,obj['metadata']['uid']))
        return name
    def observed(name):
        uid = dict(created)[name]
        owned = [w for w in workloads() if any(o['uid']==uid for o in w['metadata'].get('ownerReferences',[]))]
        if len(owned)!=1: return None
        return admitted(owned[0], expected_flavor)
    def wait(name, admitted):
        deadline=time.monotonic()+120
        while observed(name) is not admitted:
            if time.monotonic()>deadline: raise ValueError('Admission expectation not observed for '+name)
            time.sleep(2)
    def delete(name):
        run(['delete','pod',name,'-n','homelab-jobs','--wait=true','--timeout=90s'])
    try:
        queue = json.loads(run(['get', 'clusterqueue', 'homelab-compute', '-o', 'json']))
        flavors = json.loads(run(['get', 'resourceflavors', '-o', 'json']))['items']
        expected_flavor, quotas = worker_quota(queue, flavors, args.worker)
        first, second = contention_requests(quotas, args.scenario)
        blocker = create('blocker', first)
        wait(blocker, True)
        older = create('older', second)
        wait(older, False)
        # Kubernetes creationTimestamp has second resolution; avoid an ordering tie.
        time.sleep(2)
        later=create('later');wait(later,True)
        # Prove smaller work bypasses the larger pending workload.
        for _ in range(10):
            if observed(older) is not False or observed(later) is not True or observed(blocker) is not True:
                raise ValueError('BestEffortFIFO did not preserve running work and admit the fitting follower')
            time.sleep(2)
        delete(older)  # Cancel only the waiting workload; the smaller follower already runs.
        wait(later,True)
        delete(later)
        later=create('completion');wait(later,True)
        delete(blocker)
        delete(later)
        completed = create('normal', first, seconds=30)
        wait(completed, True)
        follower = create('after-normal', second)
        wait(follower, False)
        wait(follower, True)
        finished = json.loads(run(['get','pod',completed,'-n','homelab-jobs','-o','json']))
        if finished['spec'].get('nodeName') != args.worker:
            raise ValueError('Completed proof Pod ran outside the selected worker')
        if finished.get('status', {}).get('phase') != 'Succeeded':
            raise ValueError('Reservation released before observed successful termination')
        print(f'PASS: {args.worker} ({expected_flavor}) {args.scenario} exhaustion, '
              'BestEffortFIFO and queued cancellation observed')
    finally:
        # Retain the UIDs to detect leaked Kueue reservations after Pod deletion.
        for name, _ in created:
            run(['delete','pod',name,'-n','homelab-jobs','--ignore-not-found=true','--wait=true','--timeout=90s'])
        uids={uid for _,uid in created}
        deadline=time.monotonic()+120
        while any(any(o['uid'] in uids for o in w['metadata'].get('ownerReferences',[])) for w in workloads()):
            if time.monotonic()>deadline: raise ValueError('Leaked acceptance Workload; retain run ID '+run_id)
            time.sleep(2)
        print('PASS: all acceptance Pods and Workloads removed; run '+run_id)

if __name__ == '__main__': main()
