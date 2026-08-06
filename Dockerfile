FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOME=/home/app

RUN useradd --create-home --uid 10001 app \
    && install -d -o app -g app /var/lib/scrapper

WORKDIR /app

COPY pyproject.toml README.md ./
COPY --chown=app:app src ./src
RUN pip install --no-cache-dir .

USER app

EXPOSE 5006 5007

CMD ["python", "-m", "uvicorn", "src.app:app", "--host", "0.0.0.0", "--port", "5006"]

FROM runtime AS capture

# Dual-track capture needs both engines: Selenium drives system Chromium,
# Playwright drives its own pinned Chromium build.
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-driver chromium-sandbox \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir ".[playwright]" \
    && python -m playwright install-deps chromium
# Not under /home/app/.cache: the hardened runtime mounts that path as a tmpfs,
# which would discard the browser installed here at build time.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN python -m playwright install chromium \
    && chmod -R a+rX /opt/ms-playwright
USER app

EXPOSE 5010

CMD ["python", "-m", "uvicorn", "src.capture_app:app", "--host", "0.0.0.0", "--port", "5010"]

FROM capture AS capture-test

USER root
RUN pip install --no-cache-dir ".[dev]"
USER app

FROM capture AS interaction

USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends novnc openbox websockify x11vnc xvfb \
    && rm -rf /var/lib/apt/lists/*
COPY docker/interaction-entrypoint.sh /usr/local/bin/interaction-entrypoint
RUN chmod 0555 /usr/local/bin/interaction-entrypoint
ENV DISPLAY=:99
USER app

EXPOSE 5020 6080

ENTRYPOINT ["/usr/local/bin/interaction-entrypoint"]

FROM runtime AS final
