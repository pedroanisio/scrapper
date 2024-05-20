# scraper_db/database.py
from abc import ABC, abstractmethod

class IDatabase(ABC):
    @abstractmethod
    def create_table(self):
        pass

    @abstractmethod
    def store_scrap(self, url, content):
        pass

    @abstractmethod
    def get_all_scraps(self, page: int, per_page: int):
        pass

    @abstractmethod
    def get_scrap_by_url(self, url, page: int, per_page: int):
        pass
