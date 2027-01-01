"""Planning is read-only, and every apply runs behind the guards."""
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

spec = importlib.util.spec_from_file_location('ci_management', Path(__file__).parents[1] / 'homelab-ci.py')
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


def pod(owner, phase='Running'):
    return {'metadata': {'namespace': 'arc-runners', 'ownerReferences': [{'kind': owner}]},
            'status': {'phase': phase}}


def observed_nodes():
    allocatable = {'cpu': '64', 'memory': '256Gi', 'ephemeral-storage': '2Ti', 'pods': '110'}
    return [{'metadata': {'name': name}, 'status': {
        'allocatable': allocatable.copy(),
        'conditions': [{'type': 'Ready', 'status': 'True'}]}}
        for name in ('talos-cp-01', 'talos-worker-01', 'talos-worker-02')]


def test_management_plan_accepts_running_jobs_and_listeners():
    nodes = observed_nodes()
    def run(command, *args):
        if 'nodes' in command:
            return json.dumps({'items': nodes})
        if 'pods' in command:
            return json.dumps({'items': [pod('AutoscalingListener'), pod('EphemeralRunner')]})
        return b''
    with patch.object(ci, 'run', side_effect=run):
        assert ci.management_preflight(['kubectl'])['talos-worker-01']['ready']


@pytest.mark.parametrize('scratch', [None, '1Gi'])
def test_management_plan_rejects_unknown_or_reduced_worker_storage(scratch):
    nodes = observed_nodes()
    allocatable = nodes[1]['status']['allocatable']
    if scratch is None:
        del allocatable['ephemeral-storage']
    else:
        allocatable['ephemeral-storage'] = scratch

    def run(command, *args):
        return json.dumps({'items': nodes}) if 'nodes' in command else b''

    with patch.object(ci, 'run', side_effect=run), pytest.raises(
        ValueError, match='talos-worker-01 reviewed ephemeral-storage profile'
    ):
        ci.management_preflight(['kubectl'])


def test_existing_arc_identity_is_verified_without_mutation():
    import base64
    data = {key: base64.b64encode(value.encode()).decode() for key, value in {
        'github_app_id': '123', 'github_app_installation_id': '456',
        'github_app_private_key': 'test-only-private-key',
    }.items()}
    secret = {'type': 'Opaque', 'data': data}
    with patch.object(ci, 'run', return_value=json.dumps(secret).encode()) as command:
        ci.enroll(['kubectl'], None)
    command.assert_called_once_with(['kubectl', 'get', 'secret', 'github-app', '-n', 'arc-runners', '-o', 'json'])
    for invalid in [None, {}, {'type': 'Opaque', 'data': {}},
                    {'type': 'Opaque', 'data': dict(data, github_app_private_key='@@@')},
                    {'type': 'Opaque', 'data': dict(data, github_app_private_key='')},
                    {'type': 'Opaque', 'data': dict(data, unexpected='eA==')}]:
        with patch.object(ci, 'run', return_value=json.dumps(invalid).encode()), pytest.raises(ValueError, match='bootstrap'):
            ci.enroll(['kubectl'], None)


def test_management_guard_allows_deleting_retired_pihole_and_lifecycle_only():
    plan = {'complete': True, 'errored': False, 'resource_changes': [
        {'address': 'helm_release.pihole', 'change': {'actions': ['delete'], 'after': None}},
        {'address': 'helm_release.lifecycle', 'change': {'actions': ['delete'], 'after': None}},
        {'address': 'helm_release.always_on', 'change': {'actions': ['update'], 'after': {'namespace': 'homelab-platform'}}},
    ]}
    assert ci.guard(plan) == ['helm_release.pihole', 'helm_release.lifecycle', 'helm_release.always_on']
    for bad_addr in ('helm_release.argo', 'helm_release.tailscale_operator'):
        bad = {'complete': True, 'errored': False, 'resource_changes': [
            {'address': bad_addr, 'change': {'actions': ['delete'], 'after': None}},
        ]}
        with pytest.raises(ValueError, match='Unexpected CI infrastructure change'):
            ci.guard(bad)


@pytest.mark.parametrize('operation', ['plan', 'apply'])
def test_guards_run_before_an_apply_and_a_plan_changes_nothing(operation, tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    (tmp_path / 'kubeconfig').touch(mode=0o600)
    # main() sets these; restore them afterwards.
    for name in ('HOMELAB_CI_LOG_DIR', 'TF_VAR_kubeconfig_path'):
        monkeypatch.setenv(name, '')
        monkeypatch.delenv(name)
    calls = []
    monkeypatch.setattr('sys.argv', ['homelab-ci.py', operation, '--scope', 'cache', '--private', str(tmp_path)])
    monkeypatch.setattr(ci, 'TF', ci.TF)
    monkeypatch.setattr(ci, 'artifacts', lambda: None)
    monkeypatch.setattr(ci, 'preflight', lambda kube: calls.append('disk') or {})
    monkeypatch.setattr(ci, 'guard', lambda plan: calls.append('guard') or [])
    monkeypatch.setattr(ci, 'run', lambda command: calls.append(command[2]) or b'{}')
    monkeypatch.setattr('runner_catalog.catalog', lambda: None)
    monkeypatch.setattr('runner_catalog.validate_workflows', lambda: None)
    monkeypatch.setattr('main_cluster_guard.require_primary_ready', lambda kube: calls.append('database'))
    umask = __import__('os').umask(0o077)
    try:
        ci.main()
    finally:
        __import__('os').umask(umask)
    expected = ['disk', 'plan', 'show', 'guard']
    assert calls == expected + (['database', 'apply'] if operation == 'apply' else [])
