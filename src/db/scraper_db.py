# src/db/scraper_db.py
from .database import IDatabase

class ScraperDB:
    def __init__(self, database: IDatabase):
        self.database = database

    def store_scrap(self, url, content):
        self.database.store_scrap(url, content)

    def get_all_scraps(self, page: int, per_page: int):
        return self.database.get_all_scraps(page, per_page)

    def get_scrap_by_url(self, url, page: int, per_page: int):
        return self.database.get_scrap_by_url(url, page, per_page)

    def search_scrap_by_url(self, url, page: int, per_page: int):
        return self.database.search_scrap_by_url(url, page, per_page)
