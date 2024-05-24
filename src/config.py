from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    """
    Settings for the Web Scraper API configuration.

    Attributes:
        app_name (str): Name of the application.
        database_type (str): Type of the database (e.g., 'postgres').
        sqlite_db (str): SQLite database file name.
        postgres_db (str): Postgres database name.
        postgres_user (str): Postgres database user.
        postgres_password (str): Postgres database password.
        postgres_host (str): Postgres database host.
        postgres_port (int): Postgres database port.
    """
    app_name: str = "Web Scraper API"
    database_type: str = "postgres"
    sqlite_db: str = "database.db"
    postgres_db: str = "database"
    postgres_user: str = "user"
    postgres_password: str = "password"
    postgres_host: str = "db"
    postgres_port: int = 5432

    class Config:
        env_file = ".env"

settings = Settings()
