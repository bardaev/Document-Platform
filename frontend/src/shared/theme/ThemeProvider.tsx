import CssBaseline from '@mui/material/CssBaseline';
import { ThemeProvider as MuiThemeProvider } from '@mui/material/styles';
import type { ReactNode } from 'react';

import { useThemeMode } from '../store/themeMode';
import { darkTheme } from './dark';
import { lightTheme } from './light';

export function AppThemeProvider({ children }: { children: ReactNode }) {
  const mode = useThemeMode((state) => state.mode);
  return (
    <MuiThemeProvider theme={mode === 'light' ? lightTheme : darkTheme}>
      <CssBaseline />
      {children}
    </MuiThemeProvider>
  );
}
