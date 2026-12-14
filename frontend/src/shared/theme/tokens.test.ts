import { describe, expect, it } from 'vitest';

import { contrastRatio } from './contrast';
import { darkRoles, elevationSurface, lightRoles, semanticTokens } from './tokens';

const HEX_RE = /^#[0-9A-F]{6}$/i;

describe('MD3 color tokens', () => {
  it('all roles are valid hex colors in both schemes', () => {
    for (const roles of [lightRoles, darkRoles]) {
      for (const value of Object.values(roles)) {
        expect(value).toMatch(HEX_RE);
      }
    }
  });

  it('onSurface vs surface meets WCAG AA (>= 4.5) in both schemes', () => {
    expect(contrastRatio(lightRoles.onSurface, lightRoles.surface)).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(darkRoles.onSurface, darkRoles.surface)).toBeGreaterThanOrEqual(4.5);
  });

  it('onPrimary vs primary meets WCAG AA in both schemes', () => {
    expect(contrastRatio(lightRoles.onPrimary, lightRoles.primary)).toBeGreaterThanOrEqual(4.5);
    expect(contrastRatio(darkRoles.onPrimary, darkRoles.primary)).toBeGreaterThanOrEqual(4.5);
  });

  it('semantic success/warning extensions meet AA against their on-colors', () => {
    for (const scheme of [semanticTokens.light, semanticTokens.dark]) {
      expect(contrastRatio(scheme.success.on, scheme.success.main)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(scheme.warning.on, scheme.warning.main)).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('tonal elevation maps levels to surface containers', () => {
    expect(elevationSurface(lightRoles, 0)).toBe(lightRoles.surface);
    expect(elevationSurface(lightRoles, 1)).toBe(lightRoles.surfaceContainerLow);
    expect(elevationSurface(lightRoles, 2)).toBe(lightRoles.surfaceContainer);
    expect(elevationSurface(lightRoles, 3)).toBe(lightRoles.surfaceContainerHigh);
    expect(elevationSurface(lightRoles, 5)).toBe(lightRoles.surfaceContainerHighest);
  });
});
