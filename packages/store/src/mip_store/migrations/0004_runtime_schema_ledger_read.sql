-- Ordinary runtime must be able to prove that the numbered schema is current.
-- DDL and migration-ledger writes remain exclusive to the migration principal.

REVOKE ALL ON TABLE public.schema_migrations FROM PUBLIC;
GRANT SELECT ON TABLE public.schema_migrations TO operator;
