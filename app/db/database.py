from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import ROOT, get_settings

settings = get_settings()
connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
# Room for a crowded wedding on one process: FastAPI runs up to 40 requests at once in worker
# threads, each may hold a connection, so the pool must exceed that or pages time out under load
# (measured with 150 guests uploading). PostgreSQL allows 100. pre_ping drops connections the
# database closed meanwhile.
pool_args = (
    {}
    if ":memory:" in settings.database_url
    else {"pool_size": 20, "max_overflow": 30, "pool_pre_ping": True}
)
engine = create_engine(settings.database_url, connect_args=connect_args, **pool_args)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


EVENT_COLUMN_MIGRATIONS: dict[str, str] = {
    "presentation": "JSON NOT NULL DEFAULT '{}'",
    "visual_layers": "JSON NOT NULL DEFAULT '[]'",
    "visual_assets": "JSON NOT NULL DEFAULT '[]'",
    "ribbon_color": "VARCHAR(7) NOT NULL DEFAULT '#718CA2'",
    "palette": "JSON NOT NULL DEFAULT '{}'",
    "address": "TEXT NOT NULL DEFAULT ''",
    "transport_notes": "TEXT NOT NULL DEFAULT ''",
    "contact_info": "TEXT NOT NULL DEFAULT ''",
    "schedule": "TEXT NOT NULL DEFAULT ''",
    "envelope_color": "VARCHAR(20) NOT NULL DEFAULT '#e9dcc4'",
    "seal_color": "VARCHAR(20) NOT NULL DEFAULT '#873f43'",
    "paper_color": "VARCHAR(20) NOT NULL DEFAULT '#fffdf7'",
    "envelope_texture": "VARCHAR(20) NOT NULL DEFAULT 'linen'",
    "envelope_pattern": "VARCHAR(20) NOT NULL DEFAULT 'plain'",
    "seal_motif": "VARCHAR(20) NOT NULL DEFAULT 'botanical'",
    "opening_style": "VARCHAR(32) NOT NULL DEFAULT 'classic'",
    "event_date": "DATETIME",
    "venue": "VARCHAR(255) DEFAULT ''",
    "city": "VARCHAR(255) DEFAULT ''",
    "tagline": "VARCHAR(512) DEFAULT ''",
    "story_title": "VARCHAR(512) DEFAULT ''",
    "story_text": "TEXT DEFAULT ''",
    "guest_note": "TEXT DEFAULT ''",
    "cover_storage_key": "TEXT",
    "music_storage_key": "TEXT",
    "music_filename": "VARCHAR(512)",
    "music_mime_type": "VARCHAR(128)",
}


def migrate_db() -> None:
    inspector = inspect(engine)
    with engine.begin() as connection:
        if inspector.has_table("admin_users"):
            admin_columns = {column["name"] for column in inspector.get_columns("admin_users")}
            if "display_name" not in admin_columns:
                connection.execute(text("ALTER TABLE admin_users ADD COLUMN display_name VARCHAR(255)"))

        if inspector.has_table("guests"):
            columns = {column["name"] for column in inspector.get_columns("guests")}
            for name in ("dietary_requirements", "notes"):
                if name not in columns:
                    connection.execute(text(f"ALTER TABLE guests ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"))

        if not inspector.has_table("events"):
            return
        existing = {column["name"] for column in inspector.get_columns("events")}
        for name, ddl in EVENT_COLUMN_MIGRATIONS.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE events ADD COLUMN {name} {ddl}"))

        if inspector.has_table("guestbook_messages"):
            message_columns = {column["name"] for column in inspector.get_columns("guestbook_messages")}
            if "status" not in message_columns:
                connection.execute(
                    text(
                        "ALTER TABLE guestbook_messages ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'approved'"
                    )
                )

        if inspector.has_table("events"):
            event_columns = {column["name"] for column in inspector.get_columns("events")}
            if "admin_id" not in event_columns and inspector.has_table("admin_users"):
                connection.execute(text("ALTER TABLE events ADD COLUMN admin_id VARCHAR(36)"))
                connection.execute(
                    text(
                        """
                        UPDATE events
                        SET admin_id = (
                            SELECT id FROM admin_users ORDER BY created_at ASC LIMIT 1
                        )
                        WHERE admin_id IS NULL
                        """
                    )
                )


def run_alembic_migrations() -> None:
    from alembic import command
    from alembic.config import Config

    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "alembic"))
    with engine.begin() as connection:
        alembic_cfg.attributes["connection"] = connection
        command.upgrade(alembic_cfg, "head")


def init_db() -> None:
    from app.db import models  # noqa: F401

    # Migrations don't create the base tables, so create_all still builds an empty database.
    # An existing production database changes only through Alembic, so a model change
    # without a migration fails loudly instead of drifting silently.
    is_empty = not inspect(engine).get_table_names()
    if is_empty or get_settings().environment != "production":
        Base.metadata.create_all(bind=engine)
    run_alembic_migrations()
