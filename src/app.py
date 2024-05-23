# scraper/app.py
from fastapi import FastAPI
from src.api.routes import router
from src.config import settings

app = FastAPI(title=settings.app_name)

app.include_router(router, prefix="/api")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=5006)
