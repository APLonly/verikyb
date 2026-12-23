\set ON_ERROR_STOP on
-- The extension is installed by the bootstrap role. The API owns only its schema objects.
CREATE EXTENSION IF NOT EXISTS vector;
\set app_password `cat /keys/database/value`
CREATE ROLE verikyb LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
\unset app_password
GRANT CONNECT ON DATABASE verikyb TO verikyb;
GRANT USAGE, CREATE ON SCHEMA public TO verikyb;
