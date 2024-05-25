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

def list_all_text_content():
    """
    List all text content stored in the database.
    """
    try:
        db = get_db()
        text_contents = db.get_all_extracted_texts()
        for text_content in text_contents:
            print(f"Content ID: {text_content[0]}, URL: {text_content[1]}, Text Content: {text_content[2][:100]}...")
    except Exception as e:
        logger.error(f"Error listing text content: {e}", exc_info=True)

if __name__ == "__main__":
    list_all_text_content()
