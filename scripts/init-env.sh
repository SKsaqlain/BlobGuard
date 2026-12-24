#!/bin/sh
# Create .env with random local credentials. Leaves an existing .env alone.
set -eu
cd "$(dirname "$0")/.."
if [ -e .env ]; then
    echo ".env already exists, not changing it"
    exit 0
fi
umask 077
# Hex only, so values are safe inside a database URL.
cat > .env <<VALUES
POSTGRES_PASSWORD=$(openssl rand -hex 16)
S3_ACCESS_KEY=$(openssl rand -hex 10)
S3_SECRET_KEY=$(openssl rand -hex 24)
WEBHOOK_TOKEN=$(openssl rand -hex 24)
VALUES
echo "created .env"
