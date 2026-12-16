-- Reverse of 071_live_session_state.sql. Never applied by the migration runner.
-- Holds only the resumable live-possession snapshot; dropping it means a live session in
-- progress resumes from its logged plays instead of the saved snapshot. No billing or
-- user data is lost.
DROP TABLE IF EXISTS live_session_state;
DELETE FROM schema_migrations WHERE filename = '071_live_session_state.sql';
