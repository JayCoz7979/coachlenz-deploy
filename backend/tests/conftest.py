"""
Shared pytest fixtures + import-time environment for the CoachLenz backend suite.

`backend.config.Settings()` runs at import and REQUIRES DATABASE_URL and SECRET_KEY
(no defaults). conftest.py is imported by pytest before any test module, so setting
these here guarantees every `import backend.*` in a test resolves cleanly in CI
without real secrets. These are throwaway placeholders — never real credentials.
"""
import os
import uuid

from sqlalchemy import CHAR
from sqlalchemy.types import TypeDecorator
import sqlalchemy.dialects.postgresql as _pg

# Postgres UUID columns do not round-trip on SQLite once a mapper has been
# configured. Patch the type here, before any test module imports a model, so
# test order cannot lock the mapper to the Postgres type. The integration
# harness refresh of Organization depends on this.
_PG_UUID = _pg.UUID


class SQLiteSafeUUID(TypeDecorator):
    """CHAR(36) text on SQLite. Native UUID on Postgres."""

    impl = CHAR(36)
    cache_ok = True

    def __init__(self, as_uuid=True, *args, **kwargs):
        super().__init__()
        self.as_uuid = as_uuid

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(_PG_UUID(as_uuid=self.as_uuid))
        return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, uuid.UUID):
            value = uuid.UUID(str(value))
        if dialect.name == "postgresql":
            return value
        return str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if not self.as_uuid:
            return str(value)
        if isinstance(value, uuid.UUID):
            return value
        return uuid.UUID(str(value))


_pg.UUID = SQLiteSafeUUID

# Must be set BEFORE any `import backend.config` triggered by a test module.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/coachlenz_test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-not-used-in-prod")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-anthropic-key")
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test_placeholder")
os.environ.setdefault("STRIPE_SECRET_KEY", "sk_test_placeholder")
os.environ.setdefault("ENVIRONMENT", "test")

# test_api_integration.py is a helper SCRIPT (exposes run(), has no test_* funcs)
# that hard-imports aiosqlite at module load. pytest imports every test file during
# COLLECTION to read markers, so collecting it directly would import aiosqlite even
# in the unit job (which doesn't install it) and crash collection before the
# integration marker can deselect anything. It is driven instead via the
# integration-marked bridge in test_legacy_suite.py, so exclude it from direct
# collection in every job. The bridge still imports it lazily where aiosqlite exists.
collect_ignore = ["test_api_integration.py"]

