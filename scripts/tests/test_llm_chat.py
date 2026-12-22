"""Contract tests for the homelab-llm-chat Helm chart, gateway, and credential validation."""
import base64
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import llm_chat_credentials as creds  # noqa: E402


def encode(obj):
    return base64.b64encode(json.dumps(obj).encode()).decode()


def render_chart(portable):
    rendered = subprocess.check_output(
        [
            'helm',
            'template',
            'homelab-llm-chat',
            str(ROOT / 'charts/homelab-llm-chat'),
            '-n',
            'homelab-services',
            '-f',
            str(ROOT / 'config/environments/kubernetes/homelab/llm-chat-values.yaml'),
            '--set', 'portable=' + str(portable).lower(),
        ],
        text=True,
    )
    if portable:
        # Argo CD renders the chart directly after the ownership transfer.
        return [doc for doc in yaml.safe_load_all(rendered) if doc]
    post = subprocess.check_output(
        [
            sys.executable,
            str(ROOT / 'kubernetes/platform/main/placement/helm-post-renderer.py'),
            '--namespace',
            'homelab-services',
        ],
        input=rendered,
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(post) if doc]


def test_credentials_accepts_valid_multi_provider_payload():
    payload = {
        'LITELLM_MASTER_KEY': 'm' * 32,
        'WEBUI_SECRET_KEY': 'w' * 32,
        'DEEPSEEK_API_KEY': 'sk-deepseek-fixture',
        'GEMINI_API_KEY': 'AIza-fixture',
    }
    with patch.dict(creds.os.environ, {creds.NAME: encode(payload)}):
        assert creds.credentials() == payload


@pytest.mark.parametrize(
    'bad_payload',
    [
        {'LITELLM_MASTER_KEY': 'm' * 32, 'WEBUI_SECRET_KEY': 'w' * 32},
        {'LITELLM_MASTER_KEY': 'short', 'WEBUI_SECRET_KEY': 'w' * 32, 'OPENAI_API_KEY': 'sk-x'},
        {'LITELLM_MASTER_KEY': 'm' * 32, 'OPENAI_API_KEY': 'sk-x'},
        {'LITELLM_MASTER_KEY': 'm' * 32, 'WEBUI_SECRET_KEY': 'w' * 32, 'OPENAI_API_KEY': '   '},
        {'LITELLM_MASTER_KEY': 'm' * 32, 'WEBUI_SECRET_KEY': 'w' * 32, 'OPENAI_API_KEY': 'sk-x', 'UNEXPECTED': '1'},
    ],
)
def test_credentials_rejects_invalid_payloads(bad_payload):
    with patch.dict(creds.os.environ, {creds.NAME: encode(bad_payload)}):
        with pytest.raises(ValueError, match='LLM chat internal keys'):
            creds.credentials()


@pytest.mark.parametrize('portable', [False, True])
def test_rendered_chart_enforces_placement_isolation_and_tailscale_ingress(portable):
    docs = render_chart(portable)
    by_kind_name = {(d['kind'], d['metadata']['name']): d for d in docs}

    litellm = by_kind_name[('Deployment', 'litellm')]
    webui = by_kind_name[('Deployment', 'open-webui')]
    selector = {'homelab.tfdraw.dev/stateless-compute': 'true',
                'homelab.tfdraw.dev/llm-chat-owner': 'true'} if portable else {'homelab.tfdraw.dev/worker-role': 'primary'}
    for deployment in (litellm, webui):
        spec = deployment['spec']['template']['spec']
        assert spec['nodeSelector'] == selector
        if portable:
            assert 'affinity' not in spec
            assert not any('persistentVolumeClaim' in v for v in spec['volumes'])
    assert '@sha256:' in litellm['spec']['template']['spec']['containers'][0]['image']
    assert '@sha256:' in webui['spec']['template']['spec']['containers'][0]['image']

    activity = by_kind_name[('ConfigMap', 'open-webui-activity')]['data']['chat_activity.py']
    assert activity == (ROOT / 'charts/homelab-llm-chat/chat_activity.py').read_text()
    pod = webui['spec']['template']
    assert pod['metadata']['annotations']['checksum/activity']
    container = pod['spec']['containers'][0]
    assert container['command'][-1] == 'chat_activity:app'
    assert container['args'][container['args'].index('--workers') + 1] == '1'
    assert any(v.get('configMap', {}).get('name') == 'open-webui-activity' for v in pod['spec']['volumes'])
    assert pod['spec']['automountServiceAccountToken'] is False

    pvc = by_kind_name[('PersistentVolumeClaim', 'open-webui-data')]
    assert pvc['metadata']['annotations']['helm.sh/resource-policy'] == 'keep'
    assert pvc['spec']['storageClassName'] == 'worker-local-retain'

    ingress = by_kind_name[('Ingress', 'llm-chat')]
    assert ingress['spec']['ingressClassName'] == 'tailscale'
    assert ingress['metadata']['annotations']['tailscale.com/proxy-class'] == 'primary-applications'
    assert ingress['spec']['defaultBackend']['service']['name'] == 'llm-chat-gateway'
    assert ingress['spec']['tls'] == [{'hosts': ['chat']}]

    webui_np = by_kind_name[('NetworkPolicy', 'open-webui')]
    external = [rule for rule in webui_np['spec']['egress'] if any('ipBlock' in peer for peer in rule['to'])]
    if portable:
        rule, = external
        assert {port['port'] for port in rule['ports']} == {443, 5432}
        assert '169.254.0.0/16' in rule['to'][0]['ipBlock']['except']
    else:
        assert not external

    litellm_np = by_kind_name[('NetworkPolicy', 'litellm')]
    https_rule = next(
        rule for rule in litellm_np['spec']['egress']
        if any('ipBlock' in peer for peer in rule.get('to', []))
    )
    excepts = set(https_rule['to'][0]['ipBlock']['except'])
    assert {'10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', '100.64.0.0/10'} <= excepts


def test_gateway_registered_for_primary_worker():
    gateways = json.loads((ROOT / 'platform/automatic-power/gateways.json').read_text())
    chat_gw = next(g for g in gateways if g['name'] == 'llm-chat-gateway')
    assert chat_gw['namespace'] == 'homelab-services'
    assert chat_gw['host'] == 'primary'
    assert chat_gw['upstream'] == 'open-webui.homelab-services.svc.cluster.local'
    assert chat_gw['port'] == 8080
