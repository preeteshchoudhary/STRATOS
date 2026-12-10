#!/bin/sh
set -eu
STRATOS_BOOTSTRAP_PASSWORD=$(cat /run/app/password) psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -X -v ON_ERROR_STOP=1 <<'SQL'
\getenv app_password STRATOS_BOOTSTRAP_PASSWORD
CREATE ROLE stratos_app LOGIN PASSWORD :'app_password';
SQL
