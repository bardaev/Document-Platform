# Document Platform API image (stages 1–2).
# Base pinned by digest; dependencies installed from the exact transitive lock.
# Migrations ship with the image; they run ONLY via the explicit CLI command.
FROM python:3.12-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./

RUN groupadd --gid 10001 document-platform \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin document-platform

USER 10001:10001

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
