# src/main.py
from services.browser import Browser
from services.navigation import Navigator
from services.content_extractor import ContentExtractor
from db.scraper_db import ScraperDB
from db.factory import DatabaseFactory

class WebScraper:
    def __init__(self, url, headless=True):
        self.url = url
        self.browser = Browser(headless)
        self.driver = self.browser.get_driver()
        self.navigator = Navigator(self.driver, self.url)
        self.content_extractor = ContentExtractor(self.driver)
        self.db = DatabaseFactory.create_database("sqlite")

    def run(self):
        """
        Run the web scraper to navigate to the URL, extract content, and store it in the database.
        """
        try:
            if self.navigator.navigate():
                content = self.content_extractor.get_content()
                if content:
                    self.db.store_scrap(self.url, content)
                    return content
            return None
        finally:
            self.browser.close_browser()

if __name__ == '__main__':
    url = "https://www.estadao.com.br/economia/quadro-fiscal-brasileiro-parece-cada-vez-mais-preocupante-diz-eduardo-giannetti/"
    url = 'https://www.uol.com.br'
    url = 'https://www.estadao.com.br'
    url = "https://www.estadao.com.br/economia/quadro-fiscal-brasileiro-parece-cada-vez-mais-preocupante-diz-eduardo-giannetti/"
    #url = "https://platform.openai.com/docs/guides/text-generation"
    #url = "https://www.washingtonpost.com/"
    url = "https://www.digitalocean.com/community/tutorials/how-to-use-sshfs-to-mount-remote-file-systems-over-ssh"
    url = "https://www.estadao.com.br/economia/negocios/privatizacao-da-sabesp-entra-em-fase-definitiva-e-tera-rodada-com-investidores-em-junho/"
    url = "https://pve.proxmox.com/pve-docs/pve-admin-guide.html"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial01/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial02/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial03/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial04/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial05/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial06/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial07/"
    url = "https://docs.djangoproject.com/en/5.0/intro/tutorial08/"
    url = "https://docs.djangoproject.com/en/5.0/intro/reusable-apps/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/models/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/queries/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/aggregation/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/search/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/managers/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/sql/"
    url = "https://docs.djangoproject.com/en/5.0/topics/db/transactions/"    
    scraper = WebScraper(url)
    content = scraper.run()
    if content:
        print("Content scraped and stored successfully.")
    else:
        print("Failed to scrape content.")
