-- Ask the ATS read-only login (run once in the hr_recruitment database, as the
-- server admin). A contained database user: no server login, no Azure
-- resource, no cost. It can SELECT from the ask_* views only - nothing else,
-- and it can never change data. Replace <PASSWORD> (kept in App Service
-- settings as ASKATS_DB_PASSWORD, ASKATS_DB_USER = askats_reader).
-- Run again after adding a new ask_* view (the GRANT part).
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = 'askats_reader')
    CREATE USER askats_reader WITH PASSWORD = '<PASSWORD>';
GRANT SELECT ON dbo.ask_vacancies TO askats_reader;
GRANT SELECT ON dbo.ask_candidates TO askats_reader;
GRANT SELECT ON dbo.ask_candidate_milestones TO askats_reader;
GRANT SELECT ON dbo.ask_status_changes TO askats_reader;
GRANT SELECT ON dbo.ask_call_logs TO askats_reader;
GRANT SELECT ON dbo.ask_interviews TO askats_reader;
GRANT SELECT ON dbo.ask_notes TO askats_reader;
GRANT SELECT ON dbo.ask_education TO askats_reader;
GRANT SELECT ON dbo.ask_experience TO askats_reader;
GRANT SELECT ON dbo.ask_emails TO askats_reader;
GRANT SELECT ON dbo.ask_users TO askats_reader;
