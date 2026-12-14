import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { beforeEach, describe, expect, it } from 'vitest';

import { t } from '../shared/i18n';
import { useThemeMode } from '../shared/store/themeMode';
import { AppThemeProvider } from '../shared/theme/ThemeProvider';
import { StartPage } from './StartPage';

function renderStartPage() {
  return render(
    <AppThemeProvider>
      <MemoryRouter>
        <StartPage />
      </MemoryRouter>
    </AppThemeProvider>,
  );
}

describe('StartPage', () => {
  beforeEach(() => {
    useThemeMode.setState({ mode: 'light' });
    localStorage.clear();
  });

  it('renders app title and honest stage-1 status', () => {
    renderStartPage();
    expect(screen.getByRole('heading', { level: 1, name: t('app.title') })).toBeInTheDocument();
    expect(screen.getByText(t('start.statusOk'))).toBeInTheDocument();
    expect(screen.getByText(t('app.stageNotice'))).toBeInTheDocument();
  });

  it('theme toggle switches the mode', async () => {
    const user = userEvent.setup();
    renderStartPage();
    expect(useThemeMode.getState().mode).toBe('light');
    await user.click(screen.getByRole('button', { name: t('theme.toggle') }));
    expect(useThemeMode.getState().mode).toBe('dark');
    expect(screen.getByText(t('theme.dark'))).toBeInTheDocument();
  });
});
