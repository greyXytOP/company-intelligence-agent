"""Engine and session handling."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.database.models import Base


def sqlalchemy_url(url: str) -> str:
    """Accept the postgres:// form that hosting providers hand out and select the psycopg driver."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


class Database:
    def __init__(self, url: str):
        url = sqlalchemy_url(url)
        options: dict = {"pool_pre_ping": True}
        if url.startswith("postgresql"):
            # Prepared statements are off because Supabase connection poolers do not support them reliably.
            options |= {
                "pool_size": 3,
                "max_overflow": 2,
                "pool_recycle": 300,
                "connect_args": {"prepare_threshold": None, "connect_timeout": 15},
            }
        else:
            options["connect_args"] = {"check_same_thread": False}
        self.engine: Engine = create_engine(url, **options)
        self._sessions = sessionmaker(self.engine, expire_on_commit=False)

    def create_tables(self) -> None:
        Base.metadata.create_all(self.engine)
        if self.engine.dialect.name == "postgresql":
            # Supabase exposes the public schema over HTTP. Row level security with no policies
            # closes that door; this application connects as the table owner and is unaffected.
            with self.engine.begin() as conn:
                for table in Base.metadata.sorted_tables:
                    conn.execute(text(f'ALTER TABLE "{table.name}" ENABLE ROW LEVEL SECURITY'))

    def ping(self) -> None:
        with self.engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    @contextmanager
    def session(self) -> Iterator[Session]:
        """One transaction: commit on success, roll back on any error."""
        with self._sessions.begin() as session:
            yield session
