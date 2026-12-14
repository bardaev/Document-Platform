import { CheckCircleRounded, DarkModeRounded, LightModeRounded } from '@mui/icons-material';
import AppBar from '@mui/material/AppBar';
import Box from '@mui/material/Box';
import Card from '@mui/material/Card';
import CardContent from '@mui/material/CardContent';
import Chip from '@mui/material/Chip';
import Container from '@mui/material/Container';
import IconButton from '@mui/material/IconButton';
import Stack from '@mui/material/Stack';
import Toolbar from '@mui/material/Toolbar';
import Typography from '@mui/material/Typography';

import { APP_VERSION, BUILD_MODE } from '../shared/appInfo';
import { t } from '../shared/i18n';
import { useThemeMode } from '../shared/store/themeMode';

export function StartPage() {
  const mode = useThemeMode((state) => state.mode);
  const toggle = useThemeMode((state) => state.toggle);

  return (
    <Box sx={{ minHeight: '100dvh', bgcolor: 'background.default', color: 'text.primary' }}>
      <AppBar position="static">
        <Toolbar>
          <Typography variant="h6" component="h1" sx={{ flexGrow: 1 }}>
            {t('app.title')}
          </Typography>
          <IconButton aria-label={t('theme.toggle')} onClick={toggle} color="inherit">
            {mode === 'light' ? <DarkModeRounded /> : <LightModeRounded />}
          </IconButton>
        </Toolbar>
      </AppBar>
      <Container maxWidth="md" sx={{ py: 4 }}>
        <Stack spacing={3}>
          <Card variant="outlined">
            <CardContent>
              <Stack spacing={2}>
                <Typography variant="h5" component="h2">
                  {t('start.status')}
                </Typography>
                <Chip
                  color="success"
                  icon={<CheckCircleRounded />}
                  label={t('start.statusOk')}
                  sx={{ alignSelf: 'flex-start' }}
                />
                <Typography variant="body2" color="text.secondary">
                  {t('app.stageNotice')}
                </Typography>
                <Stack
                  direction={{ xs: 'column', sm: 'row' }}
                  spacing={{ xs: 1, sm: 4 }}
                  component="dl"
                  sx={{ m: 0 }}
                >
                  <Box>
                    <Typography variant="caption" color="text.secondary" component="dt">
                      {t('start.version')}
                    </Typography>
                    <Typography variant="body2" component="dd" sx={{ m: 0 }}>
                      {APP_VERSION}
                    </Typography>
                  </Box>
                  <Box>
                    <Typography variant="caption" color="text.secondary" component="dt">
                      {t('start.buildMode')}
                    </Typography>
                    <Typography variant="body2" component="dd" sx={{ m: 0 }}>
                      {BUILD_MODE}
                    </Typography>
                  </Box>
                  <Box>
                    <Typography variant="caption" color="text.secondary" component="dt">
                      {t('start.themeMode')}
                    </Typography>
                    <Typography variant="body2" component="dd" sx={{ m: 0 }}>
                      {mode === 'light' ? t('theme.light') : t('theme.dark')}
                    </Typography>
                  </Box>
                </Stack>
              </Stack>
            </CardContent>
          </Card>
        </Stack>
      </Container>
    </Box>
  );
}
