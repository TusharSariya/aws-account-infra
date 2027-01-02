import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import postgres_preflight


class DeploymentPreflightTests(unittest.TestCase):
    def pod(self, name):
        return {'metadata': {'name': name, 'namespace': 'arc-runners', 'labels': {
            'kueue.x-k8s.io/queue-name': 'ci',
            'app.kubernetes.io/component': 'runner',
            'actions.github.com/organization': 'TusharSariya',
            'actions.github.com/repository': 'aws-account-infra'}}, 'status': {'phase': 'Running'}}

    def chat_pod(self):
        return {'metadata': {'name': 'open-webui-abc-x', 'namespace': 'homelab-services', 'labels': {
            'app': 'open-webui', 'kueue.x-k8s.io/queue-name': 'homelab-interactive',
            'kueue.x-k8s.io/priority-class': 'homelab-interactive'},
            'ownerReferences': [{'kind': 'ReplicaSet', 'name': 'open-webui-abc', 'uid': 'rs', 'controller': True}]},
            'spec': {'serviceAccountName': 'open-webui', 'priorityClassName': 'homelab-nonpreempting'},
            'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}]}}

    def chat_replicaset(self):
        return {'metadata': {'name': 'open-webui-abc', 'uid': 'rs', 'ownerReferences': [
            {'kind': 'Deployment', 'name': 'open-webui', 'controller': True}]}}

    def run_preflight(self, pods, strategy='BestEffortFIFO', quotas=None, extra_quotas=None, replicaset=None):
        def run(command):
            if 'replicaset' in command: value = replicaset or self.chat_replicaset()
            elif 'pods' in command: value = {'items': pods}
            elif 'deployment' in command: value = {'spec': {'replicas': 0}}
            elif 'clusterqueue' in command:
                values = quotas or {'cpu': '31.25', 'memory': '90Gi', 'ephemeral-storage': '260Gi', 'pods': '90'}
                value = {'spec': {'queueingStrategy': strategy, 'resourceGroups': [{'flavors': [{'resources': [
                    {'name': name, 'nominalQuota': amount} for name, amount in values.items()]}]}]}}
                if extra_quotas is not None:
                    value['spec']['resourceGroups'][0]['flavors'].append({'resources': [
                        {'name': name, 'nominalQuota': amount} for name, amount in extra_quotas.items()]})
            elif 'storageclass' in command: value = {'reclaimPolicy': 'Retain', 'allowVolumeExpansion': False}
            else: value = {'mounted': True, 'free': 200 * 1024**3}
            return json.dumps(value).encode()
        return postgres_preflight.verify('kubectl', run)

    def test_healthy_grouped_chat_does_not_block_unrelated_releases(self):
        self.run_preflight([self.chat_pod()])
        with self.assertRaisesRegex(ValueError, 'Wait for active'):
            self.run_preflight([self.chat_pod(), self.pod('other-runner')])

    def test_portable_studio_does_not_block_unrelated_releases(self):
        for app in ('gemini-studio', 'gemini-generation'):
            pod, replicaset = self.chat_pod(), self.chat_replicaset()
            pod['metadata']['labels']['app'] = pod['spec']['serviceAccountName'] = app
            with self.subTest(app), self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([pod], replicaset=replicaset)
            replicaset['metadata']['ownerReferences'][0]['name'] = app
            with self.subTest(app):
                self.run_preflight([pod], replicaset=replicaset)
        job = self.chat_pod()
        job['metadata']['labels']['app'] = job['spec']['serviceAccountName'] = 'gemini-compression'
        with self.assertRaisesRegex(ValueError, 'Wait for active'):
            self.run_preflight([job])

    def test_only_the_genuine_ready_chat_pod_is_exempt(self):
        owner = lambda pod: pod['metadata']['ownerReferences'][0]
        labels = lambda pod: pod['metadata']['labels']
        faults = {
            'namespace': lambda pod: pod['metadata'].update(namespace='homelab-jobs'),
            'app': lambda pod: labels(pod).update(app='gemini-studio'),
            'queue': lambda pod: labels(pod).update({'kueue.x-k8s.io/queue-name': 'ci'}),
            'priority label': lambda pod: labels(pod).pop('kueue.x-k8s.io/priority-class'),
            'priority class': lambda pod: pod['spec'].update(priorityClassName='other'),
            'account': lambda pod: pod['spec'].update(serviceAccountName='default'),
            'unowned': lambda pod: pod['metadata'].pop('ownerReferences'),
            'owner kind': lambda pod: owner(pod).update(kind='Job'),
            'not controller': lambda pod: owner(pod).update(controller=False),
            'replaced replicaset': lambda pod: owner(pod).update(uid='old'),
            'pending': lambda pod: pod['status'].update(phase='Pending'),
            'unready': lambda pod: pod['status'].update(conditions=[{'type': 'Ready', 'status': 'False'}]),
            'terminating': lambda pod: pod['metadata'].update(deletionTimestamp='now'),
        }
        for name, fault in faults.items():
            pod = self.chat_pod()
            fault(pod)
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([pod])

    def test_chat_replicaset_must_belong_to_the_chat_deployment(self):
        for change in ({'name': 'other'}, {'kind': 'StatefulSet'}, {'controller': False}):
            replicaset = self.chat_replicaset()
            replicaset['metadata']['ownerReferences'][0].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([self.chat_pod()], replicaset=replicaset)

    def test_dynamic_queue_policy_required_before_deployment(self):
        self.run_preflight([])
        self.run_preflight([], quotas={'cpu': '38', 'memory': '109Gi', 'ephemeral-storage': '280Gi', 'pods': '105'})
        self.run_preflight([], strategy='StrictFIFO')  # Reviewed policy since the playground spec.
        with self.assertRaisesRegex(ValueError, 'dynamic capacity'):
            self.run_preflight([], strategy='WeightedFIFO')

    def test_reviewed_rollback_queue_supports_transition_without_raising_limits(self):
        quotas = {'cpu': '31250m', 'memory': '84Gi', 'ephemeral-storage': '240Gi'}
        self.run_preflight([], strategy='StrictFIFO', quotas=quotas, extra_quotas=quotas)
        with self.assertRaises(ValueError):
            self.run_preflight([], strategy='StrictFIFO', quotas=quotas, extra_quotas={**quotas, 'memory': '90Gi'})
        for resource, value in [('cpu', '32'), ('memory', '90Gi'), ('ephemeral-storage', '250Gi')]:
            with self.subTest(resource=resource), self.assertRaises(ValueError):
                self.run_preflight([], strategy='StrictFIFO', quotas={**quotas, resource: value})
        with self.assertRaisesRegex(ValueError, 'Wait for active'):
            self.run_preflight([self.pod('other-runner')], strategy='StrictFIFO', quotas=quotas)

    def test_only_this_repositorys_own_runner_is_exempt(self):
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'TusharSariya/aws-account-infra', 'RUNNER_NAME': 'deploy-runner'}, clear=True), patch('socket.gethostname', return_value='deploy-runner'):
            self.run_preflight([self.pod('deploy-runner')])
            with self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([self.pod('deploy-runner'), self.pod('other-runner')])
            spoofed = self.pod('deploy-runner')
            spoofed['metadata']['labels']['actions.github.com/repository'] = 'different-repository'
            with self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([spoofed])

    def test_local_and_mismatched_runner_identity_cannot_exempt_work(self):
        for environment in ({}, {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'TusharSariya/aws-account-infra', 'RUNNER_NAME': 'different-runner'}):
            with patch.dict(os.environ, environment, clear=True), patch('socket.gethostname', return_value='deploy-runner'), self.assertRaisesRegex(ValueError, 'Wait for active'):
                self.run_preflight([self.pod('deploy-runner')])

    def test_ai_is_never_exempt(self):
        pod = self.pod('deploy-runner')
        pod['metadata']['labels']['app'] = 'ai-runtime'
        with patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'TusharSariya/aws-account-infra', 'RUNNER_NAME': 'deploy-runner'}, clear=True), patch('socket.gethostname', return_value='deploy-runner'), self.assertRaisesRegex(ValueError, 'Wait for active'):
            self.run_preflight([pod])
