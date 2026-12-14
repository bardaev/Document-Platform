import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Container from '@mui/material/Container';
import Stack from '@mui/material/Stack';
import Typography from '@mui/material/Typography';
import { Link } from 'react-router';

import { t } from '../shared/i18n';

export function NotFoundPage() {
  return (
    <Box sx={{ minHeight: '100dvh', bgcolor: 'background.default', color: 'text.primary' }}>
      <Container maxWidth="sm" sx={{ py: 8 }}>
        <Stack spacing={3} alignItems="flex-start">
          <Typography variant="h4" component="h1">
            {t('notFound.title')}
          </Typography>
          <Button component={Link} to="/" variant="contained">
            {t('notFound.back')}
          </Button>
        </Stack>
      </Container>
    </Box>
  );
}
