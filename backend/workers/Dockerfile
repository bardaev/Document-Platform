# Document Platform Worker base image (stage 1).
#
# Stage 1 scope: reproducible tooling base for future conversion families.
# No Celery app / sandbox runner yet (stage 6+); default command is a real
# tooling self-check that prints the installed versions as JSON.
#
# Pinning policy (see README.md):
# - base image pinned by digest;
# - directly installed apt packages pinned to exact trixie versions;
# - ocrmypdf pinned via pip in a dedicated venv;
# - restic/veraPDF pinned by release URL + sha256;
# - transitive apt dependencies are recorded in the baked manifest
#   (/opt/worker-tools/manifest.json) and verified by infra tests.
FROM debian:trixie-slim@sha256:ab3b3c8c5159eebfca4376430132d53c4d425f869c765ecbe47177a030da575d

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates=20250419+deb13u1 \
        curl=8.14.1-2+deb13u7 \
        bzip2=1.0.8-6 \
        unzip=6.0-29+deb13u1 \
        libreoffice-writer=4:26.8.3.1-0+deb13u1 \
        libreoffice-calc=4:26.8.3.1-0+deb13u1 \
        libreoffice-impress=4:26.8.3.1-0+deb13u1 \
        pandoc=3.1.11.1+ds-2 \
        qpdf=12.2.0-1 \
        poppler-utils=25.03.0-5+deb13u4 \
        mupdf-tools=1.25.1+ds1-6+deb13u1 \
        tesseract-ocr=5.5.0-1+b1 \
        tesseract-ocr-rus=1:4.1.0-2 \
        tesseract-ocr-eng=1:4.1.0-2 \
        libvips-tools=8.16.1-1+deb13u2 \
        imagemagick=8:7.1.1.43+dfsg1-1+deb13u15 \
        ghostscript=10.05.1~dfsg-1+deb13u3 \
        openjdk-21-jre-headless=21.0.13.1+2-1~deb13u1 \
        fonts-liberation=1:2.1.5-3 \
        fonts-dejavu-core=2.37-8 \
        python3=3.13.5-1 \
        python3-venv=3.13.5-1 \
        python3-pip=25.1.1+dfsg-1 \
    && rm -rf /var/lib/apt/lists/*

# OCRmyPDF — exact pip pin in a dedicated venv (Ghostscript comes from apt above).
RUN python3 -m venv /opt/ocrmypdf \
    && /opt/ocrmypdf/bin/pip install --no-cache-dir ocrmypdf==17.15.1 \
    && ln -s /opt/ocrmypdf/bin/ocrmypdf /usr/local/bin/ocrmypdf

# restic 0.20.0 — official release binary, sha256 verified (D-041 offsite tooling).
RUN curl -fsSL -o /tmp/restic.bz2 \
        https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_amd64.bz2 \
    && echo "0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7  /tmp/restic.bz2" | sha256sum -c - \
    && bunzip2 /tmp/restic.bz2 \
    && install -m 0755 /tmp/restic /usr/local/bin/restic

# veraPDF 1.30.4 — official installer, sha256 verified, unattended IzPack install.
RUN curl -fsSL -o /tmp/verapdf.zip \
        https://software.verapdf.org/releases/1.30/verapdf-greenfield-1.30.4-installer.zip \
    && echo "04415ef3f149526a3048b9889723e81320ddf013bd891bcc7f0f297f3eadcc23  /tmp/verapdf.zip" | sha256sum -c - \
    && unzip -q /tmp/verapdf.zip -d /tmp/verapdf \
    && printf 'INSTALL_PATH=/opt/verapdf\n' > /tmp/verapdf-options.txt \
    && java -jar /tmp/verapdf/verapdf-greenfield-1.30.4/verapdf-izpack-installer-1.30.4.jar \
        -options /tmp/verapdf-options.txt \
    && ln -s /opt/verapdf/verapdf /usr/local/bin/verapdf \
    && rm -rf /tmp/verapdf /tmp/verapdf.zip /tmp/verapdf-options.txt

RUN groupadd --gid 10001 document-platform \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin document-platform \
    && mkdir -p /srv/document-platform/work /srv/document-platform/metadata /srv/document-platform/logs \
        /opt/worker-tools \
    && chown -R 10001:10001 /srv/document-platform

COPY tools_check.py /usr/local/bin/worker-tools-check
RUN chmod 0755 /usr/local/bin/worker-tools-check \
    && /usr/local/bin/worker-tools-check > /opt/worker-tools/manifest.json

ENV HOME=/home/document-platform

USER 10001:10001
WORKDIR /srv/document-platform

# Real self-check (not a worker stub): prints tool versions JSON, exits non-zero
# if any required tool is missing. Celery entrypoint arrives at stage 6.
CMD ["/usr/local/bin/worker-tools-check"]
