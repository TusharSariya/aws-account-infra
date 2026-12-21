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

export default createApp({
  features: [createFrontendModule({ pluginId: 'app', extensions: [signIn] })],
});
