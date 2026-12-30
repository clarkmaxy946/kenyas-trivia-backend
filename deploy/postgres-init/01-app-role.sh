#!/bin/sh
# Runs once, when the database volume is first created (docker-entrypoint-initdb.d).
# The app gets its own role that owns only its database: no superuser, no CREATE DATABASE,
# no CREATE ROLE. The postgres superuser is for this script and for maintenance only.
# The names and the password reach psql as variables (-v), never pasted into the SQL text:
# psql quotes them itself (:"name" as an identifier, :'name' as a string), so a quote or a
# backslash in the password cannot break the statement (v5 analysis, issue 13). The heredocs
# are quoted ('EOSQL'), so the shell leaves the SQL alone.
set -eu

psql -v ON_ERROR_STOP=1 --username postgres --dbname postgres \
    -v app_user="$DB_USER" -v app_password="$DB_PASSWORD" -v app_db="$DB_NAME" <<'EOSQL'
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE DATABASE :"app_db" OWNER :"app_user";
EOSQL

# pg_stat_statements ranks queries by total time (roadmap phase 5). Creating it needs the superuser.
psql -v ON_ERROR_STOP=1 --username postgres --dbname "$DB_NAME" -v app_user="$DB_USER" <<'EOSQL'
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
GRANT pg_read_all_stats TO :"app_user";
EOSQL
