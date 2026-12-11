import os

from backend_common.db_password_warn import warn_if_database_url_uses_default_password
from backend_common.jwt_secret_warn import warn_if_jwt_secret_weak
from backend_common.logging import configure_logging
from backend_common.redis_url_warn import warn_if_redis_url_unauthenticated
from backend_common.ws_secret_warn import warn_if_ws_internal_secret_empty
from infrastructure.config import get_settings

configure_logging("gateway")
_settings = get_settings()
warn_if_ws_internal_secret_empty(_settings.ws_internal_secret, service="gateway")
warn_if_jwt_secret_weak(getattr(_settings, "jwt_secret", None) or "", service="gateway")

warn_if_redis_url_unauthenticated(os.environ.get("REDIS_URL", ""), service="gateway")
warn_if_database_url_uses_default_password(_settings.database_url, service="gateway-db")

from presentation.api import app
