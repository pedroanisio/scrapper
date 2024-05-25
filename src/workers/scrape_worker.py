import asyncio
import logging
from aio_pika import connect_robust, IncomingMessage
from aio_pika.exceptions import AMQPConnectionError
from bs4 import BeautifulSoup
from src.db.factory import DatabaseFactory
from src.config import settings
from time import sleep

# Set up logging
logging.basicConfig(level=logging.DEBUG)  # Set to DEBUG level
logger = logging.getLogger(__name__)

async def process_message(message: IncomingMessage):
    """
    Process a message from RabbitMQ.

    Args:
        message (IncomingMessage): The incoming RabbitMQ message.
    """
    async with message.process():
        content_id = int(message.body.decode())
        logger.info(f"Processing content ID: {content_id}")

        try:
            # Fetch content from database
            db = get_db()
            content = db.get_html_content(content_id)
            logger.debug(f"Fetched content for content ID {content_id}: {content[:500]}...")  # Log first 500 chars

            if content:
                # Extract text from HTML
                logger.debug("Starting HTML parsing with BeautifulSoup")
                soup = BeautifulSoup(content, "html.parser")
                logger.debug("Removing script and style elements")
                for script in soup(["script", "style"]):
                    script.extract()  # Remove all script and style elements

                text = soup.get_text(separator="\n")
                lines = (line.strip() for line in text.splitlines())
                chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
                text = '\n'.join(chunk for chunk in chunks if chunk)
                logger.debug(f"Extracted text content: {text[:500]}...")  # Log first 500 chars

                # Store extracted text back to the database
                db.store_extracted_text(content_id, text)
                logger.info(f"Extracted text stored for content ID: {content_id}")
            else:
                logger.warning(f"No content found for content ID: {content_id}")
        except Exception as e:
            logger.error(f"Error processing content ID {content_id}: {e}", exc_info=True)

def get_db():
    """
    Get the appropriate database instance based on configuration.

    Returns:
        IDatabase: An instance of a database.

    Raises:
        ValueError: If the database type is unknown.
    """
    db_type = settings.database_type
    logger.debug(f"Database type: {db_type}")

    try:
        if db_type == "sqlite":
            logger.debug("Creating SQLite database instance")
            return DatabaseFactory.create_database(db_type, db_name=settings.sqlite_db)
        elif db_type == "postgres":
            logger.debug("Creating PostgreSQL database instance")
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

async def main():
    """
    Main function to run the RabbitMQ worker.
    """
    connection = None
    retries = 5
    while not connection and retries > 0:
        try:
            logger.debug("Connecting to RabbitMQ")
            connection = await connect_robust("amqp://guest:guest@rabbitmq/")
        except AMQPConnectionError as e:
            retries -= 1
            logger.warning(f"Connection to RabbitMQ failed, retrying... ({retries} retries left)")
            sleep(5)
    
    if not connection:
        logger.error("Could not connect to RabbitMQ, exiting.")
        return
    
    try:
        channel = await connection.channel()
        queue = await channel.declare_queue("scrape_queue", durable=True)
        logger.debug("Connected to RabbitMQ and declared queue")

        await queue.consume(process_message, no_ack=False)
        logger.info("Worker started. Waiting for messages...")

        try:
            await asyncio.Future()  # Run forever
        finally:
            await connection.close()
            logger.debug("RabbitMQ connection closed")
    except Exception as e:
        logger.error(f"Error in main function: {e}", exc_info=True)

if __name__ == "__main__":
    asyncio.run(main())
