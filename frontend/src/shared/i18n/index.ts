import { ru } from './ru';

export type StringKey = keyof typeof ru;

/** v1 locale is Russian (D-032); additional locales are additive. */
export function t(key: StringKey): string {
  return ru[key];
}
