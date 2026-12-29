FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers

WORKDIR /srv

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && playwright install-deps chromium \
    && playwright install chromium-headless-shell \
    && rm -rf /var/lib/apt/lists/*

COPY app app
COPY scripts scripts

RUN useradd -m agent && chown agent /srv
USER agent

EXPOSE 8000
CMD ["python", "-m", "app.main"]
