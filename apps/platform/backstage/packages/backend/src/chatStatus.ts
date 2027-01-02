import {
  coreServices,
  createBackendModule,
} from '@backstage/backend-plugin-api';
import { readFileSync } from 'node:fs';
import { get } from 'node:https';
import { classify, ready, type Deployment } from './chatState';

const mount = '/var/run/secrets/kubernetes.io/serviceaccount';
const deployments = '/apis/apps/v1/namespaces/homelab-services/deployments/';
const application =
  '/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/homelab-llm-chat';
const grafana = '/apis/apps/v1/namespaces/monitoring/deployments/grafana';

function read<T>(path: string): Promise<T> {
  return new Promise((resolve, reject) => {
    const request = get(
      {
        hostname: 'kubernetes.default.svc',
        path,
        ca: readFileSync(mount + '/ca.crt'),
        signal: AbortSignal.timeout(4000),
        headers: {
          Authorization:
            'Bearer ' + readFileSync(mount + '/token', 'utf8').trim(),
        },
      },
      response => {
        response.on('error', reject);
        if (response.statusCode !== 200) {
          response.resume();
          reject(new Error('Status unavailable'));
          return;
        }
        let data = '';
        response.setEncoding('utf8');
        response.on('data', chunk => {
          data += chunk;
          if (data.length > 1024 * 1024)
            request.destroy(new Error('Oversized response'));
        });
        response.on('end', () => {
          try {
            resolve(JSON.parse(data));
          } catch (error) {
            reject(error);
          }
        });
      },
    );
    request.on('error', reject);
  });
}

export const chatStatus = createBackendModule({
  pluginId: 'kubernetes',
  moduleId: 'chat-status',
  register(reg) {
    reg.registerInit({
      deps: { router: coreServices.httpRouter, auth: coreServices.httpAuth },
      async init({ router, auth }) {
        router.use(async (req, res, next) => {
          if (req.method !== 'GET' || req.path !== '/chat-status')
            return next();
          try {
            await auth.credentials(req, { allow: ['user'] });
          } catch (error) {
            return next(error);
          }
          res.set('Cache-Control', 'private, no-store');
          try {
            const [gateway, web, proxy, app, monitoring] = await Promise.all([
              read<Deployment>(deployments + 'llm-chat-gateway'),
              read<Deployment>(deployments + 'open-webui'),
              read<Deployment>(deployments + 'litellm'),
              read<{
                status: {
                  sync: { status: string };
                  health: { status: string };
                };
              }>(application),
              read<Deployment>(grafana)
                .then(d => (ready(d) ? 'Ready' : 'Unavailable'))
                .catch(() => 'Unknown'),
            ]);
            const sync = app.status.sync.status;
            const health = app.status.health.status;
            res.json({
              state: classify(gateway, web, proxy, sync, health),
              sync,
              health,
              monitoring,
            });
          } catch {
            res.status(503).json({ state: 'Unknown' });
          }
        });
      },
    });
  },
});
