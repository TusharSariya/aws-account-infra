"""Dedicated LLM chat API keys delivered through the existing protected writer."""
import base64
import json
import os
import re

NAME = 'LLM_CHAT_SECRETS_B64'
REQUIRED_INTERNAL_KEYS = ('LITELLM_MASTER_KEY', 'WEBUI_SECRET_KEY')
ALLOWED_PROVIDER_KEYS = (
    'OPENAI_API_KEY',
    'DEEPSEEK_API_KEY',
    'GEMINI_API_KEY',
    'ANTHROPIC_API_KEY',
)
ALLOWED_KEYS = set(REQUIRED_INTERNAL_KEYS) | set(ALLOWED_PROVIDER_KEYS)


def credentials():
    try:
        values = json.loads(base64.b64decode(os.environ[NAME], validate=True))
        if not isinstance(values, dict) or not values:
            raise ValueError()
        if not set(values) <= ALLOWED_KEYS:
            raise ValueError()
        if any(not isinstance(v, str) or not v.strip() for v in values.values()):
            raise ValueError()
        for key in REQUIRED_INTERNAL_KEYS:
            if key not in values or not re.fullmatch(r'[A-Za-z0-9_-]{24,128}', values[key]):
                raise ValueError()
        if not any(key in values for key in ALLOWED_PROVIDER_KEYS):
            raise ValueError()
        return values
    except (KeyError, ValueError, TypeError):
        raise ValueError(
            'LLM chat internal keys and at least one provider API key required'
        ) from None


def reconcile(kubectl, writer):
    values = credentials()
    writer(
        kubectl,
        dict(
            apiVersion='v1',
            kind='Secret',
            metadata=dict(name='llm-chat-secrets', namespace='homelab-services'),
            type='Opaque',
            data={
                k: base64.b64encode(v.encode()).decode()
                for k, v in values.items()
            },
        ),
    )
