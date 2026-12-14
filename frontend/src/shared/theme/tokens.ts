/**
 * Single source of MD3 design tokens (FRONTEND.md §1, D-008).
 * Color roles are generated from a source color via material-color-utilities;
 * components must use theme roles only — hardcoded colors are forbidden.
 */
import {
  argbFromHex,
  Hct,
  hexFromArgb,
  SchemeTonalSpot,
  type DynamicScheme,
} from '@material/material-color-utilities';

const SOURCE_COLOR = '#6750A4';

const COLOR_ROLES = [
  'primary',
  'onPrimary',
  'primaryContainer',
  'onPrimaryContainer',
  'secondary',
  'onSecondary',
  'secondaryContainer',
  'onSecondaryContainer',
  'tertiary',
  'onTertiary',
  'tertiaryContainer',
  'onTertiaryContainer',
  'error',
  'onError',
  'errorContainer',
  'onErrorContainer',
  'background',
  'onBackground',
  'surface',
  'onSurface',
  'surfaceVariant',
  'onSurfaceVariant',
  'outline',
  'outlineVariant',
  'inverseSurface',
  'inverseOnSurface',
  'surfaceBright',
  'surfaceDim',
  'surfaceContainer',
  'surfaceContainerHigh',
  'surfaceContainerHighest',
  'surfaceContainerLow',
  'surfaceContainerLowest',
] as const;

export type ColorRole = (typeof COLOR_ROLES)[number];
export type Md3ColorRoles = Record<ColorRole, string>;

function schemeToRoles(scheme: DynamicScheme): Md3ColorRoles {
  const roles = {} as Md3ColorRoles;
  for (const role of COLOR_ROLES) {
    roles[role] = hexFromArgb(scheme[role]);
  }
  return roles;
}

const sourceHct = Hct.fromInt(argbFromHex(SOURCE_COLOR));

export const lightRoles: Md3ColorRoles = schemeToRoles(new SchemeTonalSpot(sourceHct, false, 0.0));
export const darkRoles: Md3ColorRoles = schemeToRoles(new SchemeTonalSpot(sourceHct, true, 0.0));

/** Semantic extensions absent from MD3 (D-008): success/warning. */
export const semanticTokens = {
  light: {
    success: { main: '#1B6E33', on: '#FFFFFF', container: '#A8F5B0', onContainer: '#00210B' },
    warning: { main: '#7A5900', on: '#FFFFFF', container: '#FFDF9E', onContainer: '#261A00' },
  },
  dark: {
    success: { main: '#8CD993', on: '#00391A', container: '#0F5223', onContainer: '#A8F5B0' },
    warning: { main: '#F5BE48', on: '#402D00', container: '#5C4300', onContainer: '#FFDF9E' },
  },
} as const;

/** MD3 type scale (Roboto, self-hosted). */
export const typographyTokens = {
  fontFamily: '"Roboto", "Helvetica", "Arial", sans-serif',
  displayLarge: { fontSize: '3.5625rem', lineHeight: '4rem', fontWeight: 400 },
  displayMedium: { fontSize: '2.8125rem', lineHeight: '3.25rem', fontWeight: 400 },
  displaySmall: { fontSize: '2.25rem', lineHeight: '2.75rem', fontWeight: 400 },
  headlineLarge: { fontSize: '2rem', lineHeight: '2.5rem', fontWeight: 400 },
  headlineMedium: { fontSize: '1.75rem', lineHeight: '2.25rem', fontWeight: 400 },
  headlineSmall: { fontSize: '1.5rem', lineHeight: '2rem', fontWeight: 400 },
  titleLarge: { fontSize: '1.375rem', lineHeight: '1.75rem', fontWeight: 400 },
  titleMedium: { fontSize: '1rem', lineHeight: '1.5rem', fontWeight: 500, letterSpacing: '0.009375em' },
  titleSmall: { fontSize: '0.875rem', lineHeight: '1.25rem', fontWeight: 500, letterSpacing: '0.00714em' },
  bodyLarge: { fontSize: '1rem', lineHeight: '1.5rem', fontWeight: 400, letterSpacing: '0.03125em' },
  bodyMedium: { fontSize: '0.875rem', lineHeight: '1.25rem', fontWeight: 400, letterSpacing: '0.01786em' },
  bodySmall: { fontSize: '0.75rem', lineHeight: '1rem', fontWeight: 400, letterSpacing: '0.03333em' },
  labelLarge: { fontSize: '0.875rem', lineHeight: '1.25rem', fontWeight: 500, letterSpacing: '0.00714em' },
  labelMedium: { fontSize: '0.75rem', lineHeight: '1rem', fontWeight: 500, letterSpacing: '0.04167em' },
  labelSmall: { fontSize: '0.6875rem', lineHeight: '1rem', fontWeight: 500, letterSpacing: '0.04545em' },
} as const;

/** 4dp spacing grid. */
export const SPACING_UNIT_DP = 4;

/** MD3 shape scale (medium component corner). */
export const shapeTokens = {
  extraSmall: 4,
  small: 8,
  medium: 12,
  large: 16,
  extraLarge: 28,
} as const;

/** MD3 tonal elevation: surface containers instead of heavy shadows. */
export function elevationSurface(roles: Md3ColorRoles, level: 0 | 1 | 2 | 3 | 4 | 5): string {
  switch (level) {
    case 0:
      return roles.surface;
    case 1:
      return roles.surfaceContainerLow;
    case 2:
      return roles.surfaceContainer;
    case 3:
      return roles.surfaceContainerHigh;
    case 4:
    case 5:
      return roles.surfaceContainerHighest;
  }
}

/** MD3 state layer opacities. */
export const stateLayerTokens = {
  hover: 0.08,
  focus: 0.12,
  pressed: 0.12,
  dragged: 0.16,
} as const;

/** MD3 motion tokens. */
export const motionTokens = {
  duration: { short: 150, medium: 250, long: 400 },
  easing: {
    standard: 'cubic-bezier(0.2, 0, 0, 1)',
    emphasized: 'cubic-bezier(0.05, 0.7, 0.1, 1)',
  },
} as const;
