# KDO platform container: root supervisor drops each workload to a dedicated UID/GID.
FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git curl build-essential pkg-config libcairo2-dev libpango1.0-dev libgdk-pixbuf-2.0-dev libffi-dev libssl-dev libxml2-dev libxslt1-dev libpq-dev shared-mime-info postgresql-client && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt --retries 10 --timeout 120
COPY . .
# Root-launched supervisors must never import executable code from the
# botuser-writable application tree. Keep an immutable, root-owned source copy
# for the launchers and isolated verifier; the ordinary app continues to use
# /app after its launcher has dropped privileges.
COPY . /opt/kdo-supervisor
RUN chmod -R a-w /opt/kdo-supervisor
RUN groupadd --gid 1002 kdoapp \
    && useradd --create-home --uid 1000 --gid 1002 botuser \
    && useradd --create-home --uid 1003 --gid 1002 --shell /usr/sbin/nologin kdo-worker \
    && groupadd --gid 1001 kdo-verifier \
    && useradd --create-home --uid 1001 --gid 1001 --shell /usr/sbin/nologin kdo-verifier \
    && chown -R botuser:kdoapp /app
# Honcho is a minimal trusted supervisor. It holds no verifier key in its
# environment; only the verifier launcher reads the dedicated secret file.
USER root
ENV PORT=10000
ENV OTEL_SERVICE_NAME="kanyoza-ai-platform"
ENV OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED=true
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=5 CMD curl -f http://localhost:${PORT}/health/live || exit 1
EXPOSE 10000
CMD ["sh", "-c", "exec env -u PYTHONPATH -u PYTHONHOME honcho start --procfile /opt/kdo-supervisor/Procfile"]
