"""Test bootstrap.

``src.config.database`` builds its engine at import time, so the environment is
pointed at a throwaway SQLite file *before* any project module is imported.
Every test gets a clean schema; the app lifespan creates tables and seeds the
demo ledger again.
"""

import os
import tempfile

_TEST_DB = os.path.join(tempfile.mkdtemp(prefix='marble-tests-'), 'test.db')
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _TEST_DB)
os.environ.setdefault('REDIS_URL', 'redis://127.0.0.1:1/0')
os.environ['SEED_DEMO'] = 'true'

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def clean_database():
    from src.config.database import Base, engine
    import src.models  # noqa: F401 - register tables
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
