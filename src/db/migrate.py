"""Command-line entrypoint for the release-owned PostgreSQL migration phase."""

import psycopg

from src.config import settings
from src.db.schema import COMPONENT_MIGRATIONS, migrate_all, provision_runtime_role


def main() -> None:
    """Connect with the configured owner credentials and migrate every component."""
    connection = psycopg.connect(
        dbname=settings.postgres_db,
        user=settings.postgres_owner_user,
        password=settings.postgres_owner_password.get_secret_value(),
        host=settings.postgres_host,
        port=settings.postgres_port,
        autocommit=True,
    )
    try:
        migrate_all(connection)
        provision_runtime_role(
            connection,
            database_name=settings.postgres_db,
            role=settings.postgres_runtime_user,
            password=settings.postgres_runtime_password.get_secret_value(),
        )
    finally:
        connection.close()
    print("Database schema current: " + ", ".join(COMPONENT_MIGRATIONS))


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    main()
