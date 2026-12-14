import { createBrowserRouter, RouterProvider } from 'react-router';

import { AppThemeProvider } from '../shared/theme/ThemeProvider';
import { routes } from './routes';

const router = createBrowserRouter(routes);

export function App() {
  return (
    <AppThemeProvider>
      <RouterProvider router={router} />
    </AppThemeProvider>
  );
}
