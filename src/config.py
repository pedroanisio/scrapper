from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    app_name: str = "Web Scraper API"
    database_type: str = "postgres"
    sqlite_db: str = "scraped_data.db"
    postgres_db: str = "scraped_data"
    postgres_user: str = "web_scraper_api"
    postgres_password: str = "aYCbTjrq9SvcLy"
    postgres_host: str = "db"
    postgres_port: int = 5432

    class Config:
        env_file = ".env"

settings = Settings()
