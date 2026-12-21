import assert from 'node:assert/strict';
import test from 'node:test';
import { classify } from './packages/backend/src/chatState.ts';

const up = {
  metadata: { generation: 4 },
  spec: { replicas: 1 },
  status: {
    observedGeneration: 4,
    readyReplicas: 1,
    replicas: 1,
    updatedReplicas: 1,
  },
};
const off = {
  metadata: up.metadata,
  spec: { replicas: 0 },
  status: { observedGeneration: 4 },
};
const failed = { ...up, status: { observedGeneration: 4, replicas: 1 } };
for (const [
  expected,
  gateway,
  web,
  proxy,
  sync = 'Synced',
  health = 'Healthy',
] of [
  ['Running', up, up, up],
  ['Sleeping', up, off, off],
  ['Transitioning', up, off, up],
  ['Updating', up, { ...off, status: { observedGeneration: 3 } }, off],
  ['Unhealthy', failed, off, off],
  ['Unhealthy', up, failed, up],
  ['Check Argo CD', up, off, off, 'OutOfSync'],
  ['Unhealthy', up, off, off, 'Synced', 'Degraded'],
]) {
  test(expected, () =>
    assert.equal(classify(gateway, web, proxy, sync, health), expected),
  );
}
