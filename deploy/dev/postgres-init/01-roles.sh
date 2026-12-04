#!/bin/sh
# Creates the three AgentOps roles and the dev and test databases.
# Runs once, as the superuser, when the data volume is empty.
#   agentops_migrator: owns the schema, runs migrations and operator jobs (bypasses RLS).
#   agentops_app: runtime role for tenant data, always subject to RLS.
#   agentops_auth: runtime role for pre-tenant lookups, bypasses RLS but only has grants
#                  on identity tables (granted by the migrations).
set -eu

psql -v ON_ERROR_STOP=1 \
  -v migrator_pw="$AGENTOPS_MIGRATOR_DB_PASSWORD" \
  -v app_pw="$AGENTOPS_APP_DB_PASSWORD" \
  -v auth_pw="$AGENTOPS_AUTH_DB_PASSWORD" \
  -U postgres -d postgres <<'SQL'
CREATE ROLE agentops_migrator LOGIN BYPASSRLS PASSWORD :'migrator_pw';
CREATE ROLE agentops_app LOGIN NOBYPASSRLS PASSWORD :'app_pw';
CREATE ROLE agentops_auth LOGIN BYPASSRLS PASSWORD :'auth_pw';
ALTER ROLE agentops_app SET statement_timeout = '10s';
ALTER ROLE agentops_app SET idle_in_transaction_session_timeout = '30s';
ALTER ROLE agentops_auth SET statement_timeout = '5s';
ALTER ROLE agentops_auth SET idle_in_transaction_session_timeout = '30s';
CREATE DATABASE agentops OWNER agentops_migrator;
CREATE DATABASE agentops_test OWNER agentops_migrator;
REVOKE ALL ON DATABASE agentops, agentops_test FROM PUBLIC;
GRANT CONNECT ON DATABASE agentops, agentops_test TO agentops_app, agentops_auth;
SQL
