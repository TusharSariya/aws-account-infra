import { EntityCardBlueprint } from '@backstage/plugin-catalog-react/alpha';
import { createApp } from '@backstage/frontend-defaults';
import { createFrontendModule } from '@backstage/frontend-plugin-api';
import { SignInPageBlueprint } from '@backstage/plugin-app-react';
import { githubAuthApiRef } from '@backstage/core-plugin-api';

const signIn = SignInPageBlueprint.make({
  params: {
    loader: async () => {
      const { SignInPage } = await import('@backstage/core-components');
      return props => (
        <SignInPage
          {...props}
          provider={{
            id: 'github-auth-provider',
            title: 'GitHub',
            message: 'Sign in to the private homelab catalog',
            apiRef: githubAuthApiRef,
          }}
        />
      );
    },
  },
});

const chat = EntityCardBlueprint.make({
  name: 'chat-status',
  params: {
    filter: entity =>
      entity.kind.toLowerCase() === 'system' &&
      entity.metadata.name === 'llm-chat',
    loader: async () => import('./ChatCard').then(m => <m.ChatCard />),
  },
});

export default createApp({
  features: [
    createFrontendModule({ pluginId: 'catalog', extensions: [chat] }),
    createFrontendModule({ pluginId: 'app', extensions: [signIn] }),
  ],
});
