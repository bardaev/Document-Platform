# Document Platform API image (stages 1–3).
# Base pinned by digest; dependencies installed from the exact transitive lock.
# Migrations ship with the image; they run ONLY via the explicit CLI command.
# Stage 3: structural PDF checks require qpdf (FILE_SECURITY.md §4); previews
# use MuPDF + libvips (STORAGE.md §4). These are the project's pinned toolset
# (same tools as the worker image); stage-3 service operations run in the API
# process until the Job Manager/worker arrives (stage 6). Apt pins follow the
# worker policy: exact versions, fail-closed on drift, manifest documented.
FROM python:3.12-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        qpdf=11.3.0-1+deb12u1 \
        mupdf-tools=1.21.1+ds2-1+deb12u1 \
        libvips-tools=8.14.1-3+deb12u3 \
    && rm -rf /var/lib/apt/lists/*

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
