-- Reverse of 070_halftime_loop_runs.sql. Never applied by the migration runner.
-- Pure telemetry table; dropping it loses only cost history, no user or billing data.
DROP TABLE IF EXISTS halftime_loop_runs;
DELETE FROM schema_migrations WHERE filename = '070_halftime_loop_runs.sql';
