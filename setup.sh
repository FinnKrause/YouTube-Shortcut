#!/bin/sh
# Creates .env with a random token. Never overwrites an existing one.
set -eu
cd "$(dirname "$0")"
if [ -e .env ]; then
    echo ".env already exists, nothing changed."
    exit 0
fi
umask 077
token=$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 48)
sed "s/^API_TOKEN=.*/API_TOKEN=$token/" .env.example > .env
echo "Created .env with a new token."
