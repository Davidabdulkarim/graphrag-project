\set ON_ERROR_STOP on
\getenv password IDENTITY_PASSWORD
CREATE ROLE keycloak LOGIN PASSWORD :'password';
GRANT USAGE, CREATE ON SCHEMA public TO keycloak;
