// Test-only provider and Kubernetes API on an internal Docker network.
// No production client, cluster credentials, or external network are available.
import { createServer } from 'node:https';
import { once } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';
import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';

const portal = 'http://portal:7007';
const origin = 'https://portal.invalid';
const owner = readFileSync('/catalog/shared/catalog-info.yaml', 'utf8').match(
  /github\.com\/user-id:\s*"([^"]+)"/,
)[1];

let member = false;
let state = 'Sleeping';
let reads = [];
let profileReads = 0;
const services = '/apis/apps/v1/namespaces/homelab-services/deployments/';
const application =
  '/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/homelab-llm-chat';
const grafana = '/apis/apps/v1/namespaces/monitoring/deployments/grafana';
const web = services + 'open-webui';
const proxy = services + 'litellm';
const gateway = services + 'llm-chat-gateway';
const expected = [application, grafana, web, proxy, gateway].sort();

const server = createServer(
  {
    cert: process.env.FIXTURE_CERT,
    key: process.env.FIXTURE_KEY,
  },
  (req, res) => {
    const path = new URL(req.url, 'https://fixture.invalid').pathname;
    res.setHeader('Content-Type', 'application/json');
    const reply = (value) => res.end(JSON.stringify(value));
    if (req.headers.host === 'github.invalid') {
      if (path === '/login/oauth/access_token' && req.method === 'POST') {
        return reply({
          access_token: 'fixture',
          token_type: 'bearer',
          scope: 'read:user',
        });
      }
      if (path === '/api/v3/user' && req.method === 'GET') {
        profileReads++;
        // Hold the login constant so the identifier must decide the result.
        return reply({
          id: 1,
          login: 'fixture',
          name: 'Fixture',
          node_id: member ? owner : 'unknown',
        });
      }
    }
    reads.push(path);
    if (
      req.headers.host !== 'kubernetes.default.svc' ||
      req.method !== 'GET' ||
      req.headers.authorization !== 'Bearer fixture' ||
      !expected.includes(path)
    ) {
      res.statusCode = 403;
      return reply({});
    }
    if (path === application) {
      return reply({
        status: { sync: { status: 'Synced' }, health: { status: 'Healthy' } },
      });
    }
    const replicas =
      state === 'Sleeping' && [web, proxy].includes(path) ? 0 : 1;
    return reply({
      metadata: { generation: 2 },
      spec: { replicas },
      status: {
        observedGeneration: 2,
        replicas,
        readyReplicas: state === 'Unhealthy' && path === web ? 0 : replicas,
        updatedReplicas: replicas,
      },
    });
  },
);

async function signIn() {
  const start = await fetch(
    portal +
      '/api/auth/github/start?env=production&origin=' +
      encodeURIComponent(origin),
    { redirect: 'manual', signal: AbortSignal.timeout(10000) },
  );
  assert.equal(start.status, 302);
  const location = new URL(start.headers.get('location'));
  assert.equal(location.origin, 'https://github.invalid');
  const callback = '/api/auth/github/handler/frame';
  assert.equal(location.searchParams.get('redirect_uri'), origin + callback);
  const params = new URLSearchParams({
    code: 'fixture',
    state: location.searchParams.get('state'),
  });
  // Backstage first expires a legacy domain cookie with the same name.
  const nonce = start.headers
    .getSetCookie()
    .find((c) => /^github-nonce=[^;]+;/.test(c));
  assert.ok(nonce?.includes('HttpOnly') && nonce.includes('Secure'));
  const cookie = nonce.split(';')[0];
  const frame = await fetch(portal + callback + '?' + params, {
    headers: { cookie },
    redirect: 'manual',
    signal: AbortSignal.timeout(15000),
  });
  assert.equal(frame.status, 200);
  const text = await frame.text();
  const match = text.match(
    /var authResponse = decodeURIComponent\('([^']+)'\)/,
  );
  assert.ok(match, 'Expected OAuth response');
  return JSON.parse(decodeURIComponent(match[1]));
}

async function check() {
  assert.equal(
    (await fetch(portal + '/api/kubernetes/chat-status')).status,
    401,
  );
  const denied = await signIn();

  assert.equal(profileReads, 1);
  assert.ok(
    denied.error && !denied.response,
    'Unknown GitHub identity was accepted',
  );
  member = true;
  const allowed = await signIn();
  assert.equal(profileReads, 2);
  const identity = allowed.response?.backstageIdentity;
  assert.ok(identity?.token, 'Catalog GitHub identity was denied');
  assert.equal(identity.identity?.userEntityRef, 'user:default/tusharsariya');
  const headers = { Authorization: 'Bearer ' + identity.token };
  async function api(path) {
    const res = await fetch(portal + '/api/' + path, {
      headers,
      signal: AbortSignal.timeout(15000),
    });
    assert.equal(res.status, 200, path + ' failed with ' + res.status);
    return res.json();
  }
  const system = await api('catalog/entities/by-name/system/default/llm-chat');
  assert.equal(system.metadata.title, 'AI Chat');
  const parts = system.relations
    .filter((r) => r.type === 'hasPart')
    .map((r) => r.targetRef);
  for (const part of [
    'component:default/open-webui',
    'component:default/litellm',
    'component:default/llm-chat-gateway',
    'resource:default/llm-chat-s3',
    'resource:default/llm-chat-postgres',
    'resource:default/pgvector',
    'resource:default/roles-anywhere',
  ]) {
    assert.ok(parts.includes(part), 'Missing deployed relation ' + part);
  }
  const search = await api('search/query?term=Chat');
  assert.ok(
    search.results.some((r) => r.document.title === 'AI Chat'),
    'Missing search result',
  );
  assert.equal(reads.length, 0);
  for (state of ['Sleeping', 'Running', 'Unhealthy']) {
    reads = [];
    const observed = await api('kubernetes/chat-status');
    assert.deepEqual(observed, {
      state,
      sync: 'Synced',
      health: 'Healthy',
      monitoring: 'Ready',
    });
    assert.deepEqual(reads.sort(), expected);
  }
  // Repeated authenticated navigation from two devices while the catalog
  // and PostgreSQL search stay warm. All upstream services are fixtures.
  const start = performance.now();
  state = 'Sleeping';
  async function browse() {
    const [entity, result, card, inventory] = await Promise.all([
      api('catalog/entities/by-name/system/default/llm-chat'),
      api('search/query?term=Chat'),
      api('kubernetes/chat-status'),
      api('catalog/entities?filter=kind=system'),
    ]);
    assert.equal(entity.metadata.title, 'AI Chat');
    assert.ok(result.results.some((r) => r.document.title === 'AI Chat'));
    assert.equal(card.state, 'Sleeping');
    assert.ok(inventory.some((item) => item.metadata.name === 'llm-chat'));
  }
  for (let round = 0; round < 40; round++) {
    await delay(3000);
    reads = [];
    await Promise.all([browse(), browse()]);
    assert.deepEqual(reads.sort(), [...expected, ...expected].sort());
  }
  console.log(
    'Verified 320 authenticated requests over',
    Math.round((performance.now() - start) / 1000),
    'seconds',
  );
  console.log(
    'Verified OAuth allowlist, authenticated search, provider graph and control-plane-only reads',
  );
}

server.listen(443);
await once(server, 'listening');
try {
  await check();
} finally {
  server.close();
  server.closeAllConnections();
}
