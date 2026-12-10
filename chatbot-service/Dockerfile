# RedHat UBI9 Python 3.12 — merged chatbot service (HTTP API + ingest worker).
# Runs as UID 1001, app root is /opt/app-root/src.
# Base image registry — point at an internal mirror on a closed network.
ARG BASE_REGISTRY=registry.access.redhat.com

# ==============================================================================
# Build stage: install system tools, Python dependencies, and copy the app.
# ==============================================================================
FROM ${BASE_REGISTRY}/ubi9/python-312:latest AS builder

USER 0

# OCR and document-conversion system packages.
# - tesseract / tesseract-langpack-* / qpdf / unpaper are absent from plain
#   UBI9+EPEL9 without an entitled RHEL AppStream subscription. OCR_MODE=optional
#   (default) skips a missing package instead of failing the build.
# - libreoffice-headless provides `soffice` for .docx/.doc → PDF conversion.
ARG EPEL_RPM_URL=https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm
ARG OCR_MODE=optional
ARG OCR_PACKAGES="tesseract tesseract-langpack-eng tesseract-langpack-ara ghostscript qpdf pngquant unpaper libreoffice-headless"
RUN if [ -n "$EPEL_RPM_URL" ]; then dnf install -y "$EPEL_RPM_URL"; fi && \
    if [ "$OCR_MODE" = "optional" ]; then \
        for pkg in $OCR_PACKAGES; do \
            dnf install -y "$pkg" || echo "OCR package unavailable, skipping: $pkg"; \
        done; \
    else \
        dnf install -y $OCR_PACKAGES; \
    fi \
    && dnf clean all && rm -rf /var/cache/dnf

USER 1001

WORKDIR /opt/app-root/src

# Dependency manifests first so code edits don't bust the install layer.
COPY --chown=1001:0 requirements.txt ./

ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""
RUN if [ -n "$PIP_INDEX_URL" ]; then \
        pip config set global.index-url "$PIP_INDEX_URL"; \
        if [ -n "$PIP_TRUSTED_HOST" ]; then pip config set global.trusted-host "$PIP_TRUSTED_HOST"; fi; \
    fi && \
    pip install --no-cache-dir -r requirements.txt

COPY --chown=1001:0 . .

RUN chmod -R g=u /opt/app-root

# ==============================================================================
# Runtime stage: one COPY of the finished tree, no toolchain.
# ==============================================================================
FROM ${BASE_REGISTRY}/ubi9/python-312:latest

USER 0

# Same OCR/soffice packages in the runtime image so the subprocess calls work.
ARG EPEL_RPM_URL=https://dl.fedoraproject.org/pub/epel/epel-release-latest-9.noarch.rpm
ARG OCR_MODE=optional
ARG OCR_PACKAGES="tesseract tesseract-langpack-eng tesseract-langpack-ara ghostscript qpdf pngquant unpaper libreoffice-headless"
RUN if [ -n "$EPEL_RPM_URL" ]; then dnf install -y "$EPEL_RPM_URL"; fi && \
    if [ "$OCR_MODE" = "optional" ]; then \
        for pkg in $OCR_PACKAGES; do \
            dnf install -y "$pkg" || echo "OCR package unavailable, skipping: $pkg"; \
        done; \
    else \
        dnf install -y $OCR_PACKAGES; \
    fi \
    && dnf clean all && rm -rf /var/cache/dnf

RUN mkdir -p /data/files && chown -R 1001:0 /data && chmod -R g=u /data

USER 1001

WORKDIR /opt/app-root/src

COPY --from=builder --chown=1001:0 /opt/app-root /opt/app-root

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/opt/app-root/src \
    VIRTUAL_ENV=/opt/app-root

EXPOSE 8000

# Default command: HTTP API server.
# To run the ingest worker instead:
#   docker run ... python -m app.worker.run
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
