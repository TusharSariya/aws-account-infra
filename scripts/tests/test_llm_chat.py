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
from main_cluster_guard import SERVICE_HOST, service_node  # noqa: E402


def encode(obj):
    return base64.b64encode(json.dumps(obj).encode()).decode()


def render_chart(portable, grouped=False, headroom=False):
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
            '--set', 'groupedAdmission=' + str(grouped).lower(),
            '--set', 'interactiveHeadroom=' + str(headroom).lower(),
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
                'homelab.tfdraw.dev/llm-chat-owner': 'true'} if portable else {'homelab.tfdraw.dev/worker-role': SERVICE_HOST, 'kubernetes.io/hostname': service_node()[0]}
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


def test_grouped_chat_render_has_one_gated_pod_and_separate_credentials():
    docs = {(d["kind"], d["metadata"]["name"]): d for d in render_chart(True, grouped=True)}
    web = docs["Deployment", "open-webui"]
    legacy = docs["Deployment", "litellm"]
    assert web["spec"]["replicas"] == legacy["spec"]["replicas"] == 0
    assert web["spec"]["strategy"]["type"] == "Recreate"
    template = web["spec"]["template"]
    labels = {
        "kueue.x-k8s.io/queue-name": "homelab-interactive",
        "kueue.x-k8s.io/priority-class": "homelab-interactive",
    }
    assert web["metadata"]["labels"] == labels
    assert template["metadata"]["labels"] == {
        "app": "open-webui", "kueue.x-k8s.io/managed": "true", **labels
    }
    assert template["metadata"]["annotations"]["kueue.x-k8s.io/pod-suspending-parent"] == "deployment"
    spec = template["spec"]
    assert spec["nodeSelector"]["homelab.tfdraw.dev/llm-chat-owner"] == "true"
    assert spec["serviceAccountName"] == "open-webui"
    assert spec["priorityClassName"] == "homelab-nonpreempting"
    assert spec["schedulingGates"] == [{"name": "kueue.x-k8s.io/admission"}]
    assert spec["automountServiceAccountToken"] is False
    assert [c["name"] for c in spec["containers"]] == ["open-webui", "litellm"]
    webui, proxy = spec["containers"]
    assert [c["resources"]["requests"] for c in spec["containers"]] == [
        {"cpu": "100m", "memory": "1152Mi", "ephemeral-storage": "512Mi"},
        {"cpu": "100m", "memory": "256Mi", "ephemeral-storage": "256Mi"},
    ]
    assert all(c["readinessProbe"] for c in spec["containers"])
    for init in spec["initContainers"]:
        requests = init["resources"]["requests"]
        assert set(requests) == {"cpu", "memory", "ephemeral-storage"}
        assert all(int(value.removesuffix("Mi").removesuffix("m")) > 0 for value in requests.values())
    assert "http://127.0.0.1:4000/v1" in [e.get("value") for e in webui["env"]]
    assert "OPENAI_API_KEY" not in [
        e.get("valueFrom", {}).get("secretKeyRef", {}).get("key") for e in webui["env"]
    ]
    webui_mounts, proxy_mounts = (
        {v["name"] for v in c["volumeMounts"]} for c in spec["containers"]
    )
    assert webui_mounts.isdisjoint(proxy_mounts)
    assert proxy["securityContext"]["runAsUser"] == 65532
    assert "shareProcessNamespace" not in spec
    for name in ("open-webui", "litellm"):
        service = docs["Service", name]["spec"]
        assert service["selector"] == {"app": "open-webui"}
        assert not service.get("publishNotReadyAddresses")


def test_grouped_chat_refuses_worker_local_storage():
    with pytest.raises(subprocess.CalledProcessError):
        render_chart(False, grouped=True)


def test_protected_headroom_is_opt_in_on_grouped_chat_only():
    marker = {
        "key": "homelab.tfdraw.dev/interactive-headroom",
        "operator": "Equal",
        "value": "true",
        "effect": "NoSchedule",
    }
    for enabled in (False, True):
        pods = {
            d["metadata"]["name"]: d["spec"]["template"]["spec"]
            for d in render_chart(True, grouped=True, headroom=enabled)
            if d["kind"] == "Deployment"
        }
        assert pods["open-webui"].get("tolerations", []) == ([marker] if enabled else [])
        assert not pods["litellm"].get("tolerations")
    with pytest.raises(subprocess.CalledProcessError):
        render_chart(True, headroom=True)
