export type Deployment = {
  metadata: { generation: number };
  spec: { replicas: number };
  status: {
    observedGeneration?: number;
    replicas?: number;
    readyReplicas?: number;
    updatedReplicas?: number;
  };
};

export function current(d: Deployment) {
  return (
    d.metadata.generation > 0 &&
    d.status.observedGeneration === d.metadata.generation
  );
}

export function ready(d: Deployment) {
  return (
    current(d) &&
    d.spec.replicas === 1 &&
    d.status.replicas === 1 &&
    d.status.readyReplicas === 1 &&
    d.status.updatedReplicas === 1
  );
}

export function classify(
  gateway: Deployment,
  web: Deployment,
  proxy: Deployment,
  sync: string,
  health: string,
) {
  const pair = [web, proxy];
  if (![gateway, ...pair].every(current)) return 'Updating';
  if (!ready(gateway) || health === 'Degraded' || health === 'Missing')
    return 'Unhealthy';
  if (sync !== 'Synced' || health !== 'Healthy') return 'Check Argo CD';
  if (
    pair.every(
      d =>
        d.spec.replicas === 0 && !d.status.replicas && !d.status.readyReplicas,
    )
  )
    return 'Sleeping';
  if (pair.every(ready)) return 'Running';
  if (pair.some(d => d.spec.replicas === 0)) return 'Transitioning';
  return 'Unhealthy';
}
