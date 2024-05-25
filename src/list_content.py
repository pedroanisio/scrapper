import logging
from src.db.factory import DatabaseFactory
from src.config import settings

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def get_db():
    """
    Get the appropriate database instance based on configuration.

    Returns:
        IDatabase: An instance of a database.

    Raises:
        ValueError: If the database type is unknown.
    """
    db_type = settings.database_type
    try:
        if db_type == "sqlite":
            return DatabaseFactory.create_database(db_type, db_name=settings.sqlite_db)
        elif db_type == "postgres":
            return DatabaseFactory.create_database(
                db_type,
                db_name=settings.postgres_db,
                user=settings.postgres_user,
                password=settings.postgres_password,
                host=settings.postgres_host,
                port=settings.postgres_port
            )
        else:
            raise ValueError(f"Unknown database type: {db_type}")
    except Exception as e:
        logger.error(f"Error creating database instance: {e}", exc_info=True)
        raise

def list_all_content():
    """
    List all content stored in the database.
    """
    db = get_db()
    try:
        contents = db.list_all_content()
        if contents:
            for content in contents:
                print(f"ID: {content[0]}, URL: {content[1]}, Content: {content[2]}")
        else:
            logger.info("No content found in the database.")
    except Exception as e:
        logger.error(f"Error listing all content: {e}", exc_info=True)

if __name__ == "__main__":
    list_all_content()
