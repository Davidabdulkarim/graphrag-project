-- Fresh disposable PostgreSQL cluster only. The migrator cannot create roles.
\set ON_ERROR_STOP on
\getenv migrator MIGRATOR_PASSWORD
\getenv publisher PUBLISHER_PASSWORD
\getenv ingestion INGESTION_PASSWORD
\getenv reader READER_PASSWORD
\getenv audit_writer AUDIT_WRITER_PASSWORD
\getenv audit_reader AUDIT_READER_PASSWORD
\getenv delivery DELIVERY_PASSWORD
BEGIN;
REVOKE ALL ON DATABASE graphrag FROM PUBLIC;
REVOKE ALL ON DATABASE postgres FROM PUBLIC;
REVOKE ALL ON DATABASE template1 FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE ROLE graphrag_runtime NOLOGIN;
CREATE ROLE graphrag_migrator LOGIN PASSWORD :'migrator';
CREATE ROLE graphrag_publisher LOGIN PASSWORD :'publisher' IN ROLE graphrag_runtime;
CREATE ROLE graphrag_ingestion LOGIN PASSWORD :'ingestion' IN ROLE graphrag_runtime;
CREATE ROLE graphrag_reader LOGIN PASSWORD :'reader' IN ROLE graphrag_runtime;
CREATE ROLE graphrag_audit_writer LOGIN PASSWORD :'audit_writer' IN ROLE graphrag_runtime;
CREATE ROLE graphrag_audit_reader LOGIN PASSWORD :'audit_reader' IN ROLE graphrag_runtime;
CREATE ROLE graphrag_delivery LOGIN PASSWORD :'delivery' IN ROLE graphrag_runtime;
GRANT CONNECT ON DATABASE graphrag TO graphrag_runtime;
GRANT CONNECT, CREATE ON DATABASE graphrag TO graphrag_migrator;
CREATE SCHEMA control AUTHORIZATION graphrag_migrator;
COMMIT;
