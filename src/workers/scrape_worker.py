import asyncio
from aio_pika import connect_robust, IncomingMessage
from bs4 import BeautifulSoup
from src.db.factory import DatabaseFactory
from src.config import settings

async def process_message(message: IncomingMessage):
    """
    Process a message from RabbitMQ.

    Args:
        message (IncomingMessage): The incoming RabbitMQ message.
    """
    async with message.process():
        url = message.body.decode()
        print(f"Processing URL: {url}")

        # Fetch content from database
        db = get_db()
        scraps = db.get_scrap_by_url(url, 1, 1)
        if scraps:
            content = scraps[0][2]
            # Extract text from HTML
            soup = BeautifulSoup(content, "html.parser")
            text = soup.get_text()

            # Store extracted text back to the database or elsewhere
            print(f"Extracted text: {text[:100]}...")

def get_db():
    """
    Get the appropriate database instance based on configuration.

    Returns:
        IDatabase: An instance of a database.
    """
    db_type = settings.database_type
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
        raise ValueError("Unknown database type")

async def main():
    """
    Main function to run the RabbitMQ worker.
    """
    connection = await connect_robust("amqp://guest:guest@localhost/")
    channel = await connection.channel()
    queue = await channel.declare_queue("scrape_queue", durable=True)

    await queue.consume(process_message, no_ack=False)
    print("Worker started. Waiting for messages...")

    try:
        await asyncio.Future()  # Run forever
    finally:
        await connection.close()

if __name__ == "__main__":
    asyncio.run(main())
