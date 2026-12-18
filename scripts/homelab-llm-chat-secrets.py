#!/usr/bin/env python3
"""Prompt for LLM provider API keys, save a 0600 local backup, and upload LLM_CHAT_SECRETS_B64 to GitHub prod."""
import base64
import getpass
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import llm_chat_credentials as creds  # noqa: E402

BACKUP_PATH = Path.home() / '.config/aws-account-infra/llm-chat/secrets.json'


def load_existing():
    if not BACKUP_PATH.exists():
        return {}
    return json.loads(BACKUP_PATH.read_text())


def main():
    os.umask(0o077)
    existing = load_existing()
    values = {}

    for key in creds.REQUIRED_INTERNAL_KEYS:
        values[key] = existing.get(key) or secrets.token_urlsafe(32)

    print('Enter API keys for each provider you want to enable (press Enter to keep existing or skip):')
    for key in creds.ALLOWED_PROVIDER_KEYS:
        status = 'set' if key in existing else 'unset'
        entered = getpass.getpass(f'  {key} [{status}]: ').strip()
        if entered:
            values[key] = entered
        elif key in existing:
            values[key] = existing[key]

    if not any(key in values for key in creds.ALLOWED_PROVIDER_KEYS):
        print('ERROR: At least one provider API key must be set.', file=sys.stderr)
        raise SystemExit(1)

    BACKUP_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    BACKUP_PATH.write_text(json.dumps(values, indent=2, sort_keys=True) + '\n')
    BACKUP_PATH.chmod(0o600)

    payload = base64.b64encode(
        json.dumps(values, sort_keys=True, separators=(',', ':')).encode()
    ).decode()

    env_check = {creds.NAME: payload}
    old_val = os.environ.get(creds.NAME)
    try:
        os.environ[creds.NAME] = payload
        creds.credentials()
    finally:
        if old_val is None:
            os.environ.pop(creds.NAME, None)
        else:
            os.environ[creds.NAME] = old_val

    subprocess.run(
        ['gh', 'secret', 'set', creds.NAME, '--env', 'prod'],
        input=payload,
        text=True,
        check=True,
    )
    enabled = [k for k in creds.ALLOWED_PROVIDER_KEYS if k in values]
    print(f'Uploaded {creds.NAME} to GitHub prod environment (providers: {", ".join(enabled)}).')
    print(f'Private recovery backup saved with mode 0600 at {BACKUP_PATH}.')


if __name__ == '__main__':
    main()
