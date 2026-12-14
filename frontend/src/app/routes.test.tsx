import { render, screen } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { describe, expect, it } from 'vitest';

import { t } from '../shared/i18n';
import { AppThemeProvider } from '../shared/theme/ThemeProvider';
import { routes } from './routes';

function renderAt(path: string) {
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  return render(
    <AppThemeProvider>
      <RouterProvider router={router} />
    </AppThemeProvider>,
  );
}

describe('routing', () => {
  it('renders start page at /', () => {
    renderAt('/');
    expect(screen.getByRole('heading', { level: 1, name: t('app.title') })).toBeInTheDocument();
  });

  it('renders not-found page for unknown paths', () => {
    renderAt('/no-such-page');
    expect(screen.getByRole('heading', { level: 1, name: t('notFound.title') })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: t('notFound.back') })).toHaveAttribute('href', '/');
  });
});
