FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOME=/home/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-driver \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app

WORKDIR /app

COPY pyproject.toml README.md ./
COPY --chown=app:app src ./src
RUN pip install --no-cache-dir .

USER app

EXPOSE 5006 5007

CMD ["python", "-m", "uvicorn", "src.app:app", "--host", "0.0.0.0", "--port", "5006"]
