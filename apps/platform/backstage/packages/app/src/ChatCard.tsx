import { useEffect, useState } from 'react';
import { InfoCard } from '@backstage/core-components';
import {
  discoveryApiRef,
  fetchApiRef,
  useApi,
} from '@backstage/core-plugin-api';
import { Link, Typography } from '@material-ui/core';

type Snapshot = {
  state: string;
  sync?: string;
  health?: string;
  monitoring?: string;
};

export function ChatCard() {
  const api = useApi(fetchApiRef);
  const discovery = useApi(discoveryApiRef);
  const [data, setData] = useState<Snapshot>({ state: 'Checking' });
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    async function check() {
      try {
        const base = await discovery.getBaseUrl('kubernetes');
        const response = await api.fetch(base + '/chat-status', { signal });
        if (!response.ok) throw new Error();
        const result = await response.json();
        if (!signal.aborted) setData(result);
      } catch {
        if (!signal.aborted) setData({ state: 'Unknown' });
      }
    }
    check();
    const interval = setInterval(check, 60000);
    return () => {
      controller.abort();
      clearInterval(interval);
    };
  }, [api, discovery]);
  return (
    <InfoCard title="AI Chat">
      <Typography variant="h5" component="p" gutterBottom>
        {data.state}
      </Typography>
      {data.sync && (
        <Typography>
          Argo CD · {data.sync} · {data.health}
        </Typography>
      )}
      {data.monitoring && (
        <Typography>Grafana deployment · {data.monitoring}</Typography>
      )}
      <Typography variant="body2" color="textSecondary" paragraph>
        {data.state === 'Unknown' ? 'Cluster status unavailable. ' : ''}
        Checking the control plane leaves sleeping workers off.
      </Typography>
      <Link href="https://argocd.tail2f646b.ts.net/applications/argocd/homelab-llm-chat">
        Argo CD
      </Link>
      {' · '}
      <Link href="https://github.com/TusharSariya/aws-account-infra/actions">
        GitHub Actions
      </Link>
    </InfoCard>
  );
}
