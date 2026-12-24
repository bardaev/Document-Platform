"""Model registry: imports every module's models so Alembic sees one metadata.

Import this module (not individual models) from migrations/env.py.
"""

from app.audit import models as audit_models
from app.auth import models as auth_models
from app.backup import models as backup_models
from app.core.db import Base
from app.core.settings_model import Setting
from app.events import models as events_models
from app.files import models as files_models
from app.jobs import models as jobs_models
from app.plugins import models as plugins_models
from app.resources import models as resources_models
from app.storage import models as storage_models
from app.users import models as users_models

__all__ = [
    "Base",
    "Setting",
    "auth_models",
    "storage_models",
    "files_models",
    "jobs_models",
    "events_models",
    "audit_models",
    "plugins_models",
    "resources_models",
    "backup_models",
    "users_models",
]

target_metadata = Base.metadata
