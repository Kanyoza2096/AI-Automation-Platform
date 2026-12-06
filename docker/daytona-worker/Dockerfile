# Dedicated Daytona execution image. Do not use the KDO web/worker image:
# that image starts the application Procfile by default.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/daytona

WORKDIR /home/daytona

RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl build-essential pkg-config libcairo2-dev libpango1.0-dev \
    libgdk-pixbuf-2.0-dev libffi-dev libssl-dev libxml2-dev libxslt1-dev \
    libpq-dev shared-mime-info postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# Install the same project dependencies used by the KDO backend tests.
# No application source code or credentials are copied into this image.
COPY requirements.txt /tmp/kdo-requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install --no-cache-dir -r /tmp/kdo-requirements.txt

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin daytona \
    && chown -R daytona:daytona /home/daytona

USER daytona
WORKDIR /home/daytona

# Keep the sandbox idle until the trusted KDO provider invokes a bounded command.
# This image must never start the KDO web server or worker process itself.
CMD ["sleep", "infinity"]
