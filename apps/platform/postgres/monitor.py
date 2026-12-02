"""Observe terminal failed backup Jobs independently of the backup process."""
from datetime import datetime, timezone
import json
from pathlib import Path
import ssl
import subprocess
import urllib.request


def recent_failure(jobs, now):
    return any(c.get('type') == 'Failed' and c.get('status') == 'True'
               and 0 <= (now - datetime.fromisoformat(c['lastTransitionTime'].replace('Z', '+00:00'))).total_seconds() <= 1800
               for job in jobs for c in job.get('status', {}).get('conditions', []))


def main():
    try:
        sa=Path('/var/run/secrets/kubernetes.io/serviceaccount')
        request=urllib.request.Request('https://kubernetes.default.svc/apis/batch/v1/namespaces/homelab-data/jobs?labelSelector=app%3Dapps-db-backup',
            headers={'Authorization':'Bearer '+(sa/'token').read_text().strip()})
        with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=str(sa/'ca.crt')), timeout=20) as response:
            jobs=json.load(response)['items']
        failed = recent_failure(jobs, datetime.now(timezone.utc))
        expiry=subprocess.run(['openssl','x509','-in','/identity/client.crt','-noout','-checkend','2592000'],capture_output=True,timeout=15)
        if failed:
            print('A recent PostgreSQL backup Job failed')
        if expiry.returncode:
            print('Backup certificate failed its 30-day validity check')
        return int(failed or expiry.returncode != 0)
    except Exception:
        print('Backup monitoring failed')
        return 1


if __name__=='__main__':
    raise SystemExit(main())
