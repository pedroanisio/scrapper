from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    app_name: str = "Web Scraper API"
    database_type: str = "sqlite"
    sqlite_db: str = "scraped_data.db"
    postgres_db: str = "scraped_data"
    postgres_user: str = "user"
    postgres_password: str = "password"
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    class Config:
        env_file = ".env"

settings = Settings()
