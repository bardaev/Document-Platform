import { createTheme, type Theme } from '@mui/material/styles';

import {
  darkRoles,
  motionTokens,
  semanticTokens,
  shapeTokens,
  SPACING_UNIT_DP,
  stateLayerTokens,
  typographyTokens,
} from './tokens';

export const darkTheme: Theme = createTheme({
  palette: {
    mode: 'dark',
    primary: { main: darkRoles.primary, contrastText: darkRoles.onPrimary },
    secondary: { main: darkRoles.secondary, contrastText: darkRoles.onSecondary },
    error: { main: darkRoles.error, contrastText: darkRoles.onError },
    success: {
      main: semanticTokens.dark.success.main,
      contrastText: semanticTokens.dark.success.on,
    },
    warning: {
      main: semanticTokens.dark.warning.main,
      contrastText: semanticTokens.dark.warning.on,
    },
    background: { default: darkRoles.surface, paper: darkRoles.surfaceContainerLow },
    text: { primary: darkRoles.onSurface, secondary: darkRoles.onSurfaceVariant },
    divider: darkRoles.outlineVariant,
    action: {
      hoverOpacity: stateLayerTokens.hover,
      focusOpacity: stateLayerTokens.focus,
      selectedOpacity: stateLayerTokens.pressed,
    },
  },
  typography: {
    fontFamily: typographyTokens.fontFamily,
    h1: typographyTokens.displaySmall,
    h2: typographyTokens.headlineLarge,
    h3: typographyTokens.headlineMedium,
    h4: typographyTokens.headlineSmall,
    h5: typographyTokens.titleLarge,
    h6: typographyTokens.titleMedium,
    body1: typographyTokens.bodyLarge,
    body2: typographyTokens.bodyMedium,
    button: typographyTokens.labelLarge,
    caption: typographyTokens.bodySmall,
    overline: typographyTokens.labelSmall,
  },
  spacing: SPACING_UNIT_DP,
  shape: { borderRadius: shapeTokens.medium },
  transitions: {
    duration: {
      shortest: motionTokens.duration.short,
      shorter: motionTokens.duration.short,
      short: motionTokens.duration.medium,
      standard: motionTokens.duration.medium,
      complex: motionTokens.duration.long,
    },
    easing: {
      easeInOut: motionTokens.easing.standard,
      easeOut: motionTokens.easing.emphasized,
    },
  },
  components: {
    MuiCssBaseline: {
      styleOverrides: {
        body: { backgroundColor: darkRoles.surface, color: darkRoles.onSurface },
      },
    },
    MuiAppBar: { defaultProps: { elevation: 0, color: 'transparent' } },
    MuiPaper: { defaultProps: { elevation: 0 } },
  },
});
