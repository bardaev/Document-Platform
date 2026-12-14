import { create } from 'zustand';
import { persist } from 'zustand/middleware';

export type ThemeMode = 'light' | 'dark';

interface ThemeModeState {
  mode: ThemeMode;
  toggle: () => void;
}

export const useThemeMode = create<ThemeModeState>()(
  persist(
    (set) => ({
      mode: 'light',
      toggle: () => set((state) => ({ mode: state.mode === 'light' ? 'dark' : 'light' })),
    }),
    { name: 'dp-theme-mode' },
  ),
);
