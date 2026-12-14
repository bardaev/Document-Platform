import { createTheme, type Theme } from '@mui/material/styles';

import {
  lightRoles,
  motionTokens,
  semanticTokens,
  shapeTokens,
  SPACING_UNIT_DP,
  stateLayerTokens,
  typographyTokens,
} from './tokens';

export const lightTheme: Theme = createTheme({
  palette: {
    mode: 'light',
    primary: { main: lightRoles.primary, contrastText: lightRoles.onPrimary },
    secondary: { main: lightRoles.secondary, contrastText: lightRoles.onSecondary },
    error: { main: lightRoles.error, contrastText: lightRoles.onError },
    success: {
      main: semanticTokens.light.success.main,
      contrastText: semanticTokens.light.success.on,
    },
    warning: {
      main: semanticTokens.light.warning.main,
      contrastText: semanticTokens.light.warning.on,
    },
    background: { default: lightRoles.surface, paper: lightRoles.surfaceContainerLow },
    text: { primary: lightRoles.onSurface, secondary: lightRoles.onSurfaceVariant },
    divider: lightRoles.outlineVariant,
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
        body: { backgroundColor: lightRoles.surface, color: lightRoles.onSurface },
      },
    },
    MuiAppBar: { defaultProps: { elevation: 0, color: 'transparent' } },
    MuiPaper: { defaultProps: { elevation: 0 } },
  },
});
