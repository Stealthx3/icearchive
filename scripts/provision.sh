#!/usr/bin/env bash
# provision.sh — set up lab-icearchive-main (Debian 13) for PostgreSQL tests and container builds.
# Runs inside the guest: scripts/lab.sh run 'bash scripts/provision.sh'
# Creates a scratch database for tests only; its password is a throwaway local to the guest.
set -euo pipefail

sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  postgresql python3 python3-venv git ca-certificates docker.io docker-compose >/dev/null

# uv in its own virtual environment (from PyPI).
if [ ! -x "$HOME/.local/uv/bin/uv" ]; then
  python3 -m venv "$HOME/.local/uv"
  "$HOME/.local/uv/bin/pip" install -q "uv>=0.9,<1"
fi

# Scratch database for tests/test_store_pg.py (it drops and recreates the public schema).
sudo -u postgres psql -v ON_ERROR_STOP=1 -q <<'SQL'
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'icearchive') THEN
    CREATE ROLE icearchive LOGIN PASSWORD 'lab-scratch-only';
  END IF;
END $$;
SQL
sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='icearchive_test'" | grep -q 1 \
  || sudo -u postgres createdb -O icearchive icearchive_test

sudo usermod -aG docker "$USER" || true
echo "provisioned: $(psql --version), $("$HOME/.local/uv/bin/uv" --version)"
echo "test DSN: postgresql://icearchive:lab-scratch-only@localhost:5432/icearchive_test"
