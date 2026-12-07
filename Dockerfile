FROM python:3.12-slim

# Install rclone via official install script, keep curl for entrypoint health check
RUN apt-get update && \
    apt-get install -y --no-install-recommends curl unzip && \
    curl https://rclone.org/install.sh | bash && \
    apt-get purge -y unzip && \
    apt-get autoremove -y && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# restic for backup jobs: a pinned release, checked against the hashes in that
# release's SHA256SUMS. TARGETARCH is set by BuildKit (amd64 or arm64).
ARG TARGETARCH
ARG RESTIC_VERSION=0.20.0
RUN set -eu; \
    arch="${TARGETARCH:-amd64}"; \
    case "$arch" in \
        amd64) sum=0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7 ;; \
        arm64) sum=1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef ;; \
        *) echo "No pinned restic for $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/restic.bz2 \
        "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${arch}.bz2"; \
    echo "$sum  /tmp/restic.bz2" | sha256sum -c -; \
    python -c "import bz2, shutil; shutil.copyfileobj(bz2.open('/tmp/restic.bz2'), open('/usr/local/bin/restic', 'wb'))"; \
    chmod 755 /usr/local/bin/restic; \
    rm /tmp/restic.bz2; \
    restic version

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application
COPY . .

# Make entrypoint executable
RUN chmod +x entrypoint.sh

# Create instance directory for SQLite
RUN mkdir -p /app/instance

ENV FLASK_APP=wsgi:app
ENV RCLONE_RC_URL=http://127.0.0.1:5572
# On the data volume: losing restic's cache means downloading every
# repository's metadata again.
ENV RESTIC_CACHE_DIR=/app/instance/restic-cache
# Fixed, because the container's hostname changes when it is recreated.
ENV RESTIC_HOST=rclone-gui

EXPOSE 8080

ENTRYPOINT ["./entrypoint.sh"]
