"""Read-only views Ask the ATS queries with its run_sql tool (chatbot/sql_tool.py).

They expose candidate, status, call, interview and vacancy data in plain
columns (no passwords, no CV/JD files), plus ask_candidate_milestones with
each candidate's key dates already worked out. On Azure SQL the chatbot's
own login (askats_reader) is granted SELECT on these views only - see
chatbot/sql/create_reader.sql. The SQL is valid on both SQL Server and
SQLite (tests and local dev).
"""
from django.db import migrations

VIEWS = {
    'ask_vacancies': """
SELECT j.id AS vacancy_id, j.job_code, j.title, j.location, j.status, j.is_archived, j.openings,
       j.job_type, j.opening_date, j.closing_date, j.created_on,
       CASE WHEN LOWER(j.title) = 'general application' THEN 1 ELSE 0 END AS is_general_application
FROM jobs_job j""",
    'ask_candidates': """
SELECT c.id AS candidate_id, c.candidate_code, c.full_name, c.email, c.phone, c.current_location,
       c.qualification, c.institution, c.last_role, c.last_company, c.total_experience_years, c.skills,
       c.notice_period, c.current_salary, c.expected_salary, c.status, c.hold_from_status, c.hold_kind,
       c.source, c.role_applied, c.job_id AS vacancy_id, j.job_code, j.title AS vacancy_title,
       j.status AS vacancy_status,
       CASE WHEN LOWER(j.title) = 'general application' THEN 1 ELSE 0 END AS is_general_application,
       c.match_score AS cv_score, c.match_scored_at AS cv_scored_at, c.is_duplicate,
       c.suggested_role_id AS suggested_vacancy_id, c.suggested_role_text,
       c.created_at AS applied_at, c.updated_at
FROM candidates_candidate c LEFT JOIN jobs_job j ON j.id = c.job_id""",
    'ask_status_changes': """
SELECT h.id AS change_id, h.candidate_id, h.changed_at, h.old_status, h.new_status, h.performed_by,
       h.changed_by_id AS changed_by_user_id, h.remarks, h.reject_reason, h.reject_reason_other,
       h.hold_kind, h.is_undone
FROM candidates_candidatestatushistory h""",
    'ask_call_logs': """
SELECT l.id AS log_id, l.candidate_id, l.logged_at, l.channel, l.outcome, l.subject,
       l.message AS remarks, l.logged_by_id AS logged_by_user_id
FROM candidates_communicationlog l""",
    'ask_interviews': """
SELECT i.id AS interview_id, i.candidate_id, i.round_type, i.interviewer_id AS interviewer_user_id,
       i.co_interviewer_id AS co_interviewer_user_id, i.scheduled_date AS scheduled_at, i.mode, i.status,
       i.result, i.score, i.feedback, i.created_at, i.cancelled_at
FROM interviews_interview i""",
    'ask_notes': """
SELECT n.id AS note_id, n.candidate_id, n.author_id AS author_user_id, n.text, n.created_at
FROM candidates_note n""",
    'ask_education': """
SELECT e.candidate_id, e.qualification, e.institution, e.specialization, e.year_completed, e.percentage
FROM candidates_candidateeducation e""",
    'ask_experience': """
SELECT x.candidate_id, x.company_name, x.designation, x.start_date, x.end_date, x.total_experience
FROM candidates_candidateexperience x""",
    'ask_emails': """
SELECT m.id AS email_id, m.candidate_id, m.kind, m.status, m.performed_by, m.is_legacy, m.created_at
FROM candidates_emaillog m""",
    'ask_users': """
SELECT u.id AS user_id, u.username, u.first_name, u.last_name, u.is_active
FROM auth_user u""",
    # One row per candidate with the key dates worked out. Telecalling is
    # "done" at the first phone call logged with any outcome other than
    # Unable to connect / Call back (those are attempts), or the first Tele
    # Screening decision (moved on to Round 1, Rejected, Blacklisted or Hold
    # from Qualified), whichever came first.
    'ask_candidate_milestones': """
SELECT c.id AS candidate_id, c.created_at AS applied_at,
       hs.cv_screened_at, hs.qualified_at, ca.first_call_attempt_at, ca.call_attempts,
       ca.first_call_connected_at, td.tele_decision_at,
       CASE WHEN ca.first_call_connected_at IS NULL THEN td.tele_decision_at
            WHEN td.tele_decision_at IS NULL THEN ca.first_call_connected_at
            WHEN ca.first_call_connected_at < td.tele_decision_at THEN ca.first_call_connected_at
            ELSE td.tele_decision_at END AS telecalling_done_at,
       hs.round1_at, hs.round2_at, hs.final_decision_at, hs.hired_at, hs.last_rejected_at, hs.first_hold_at
FROM candidates_candidate c
LEFT JOIN (
    SELECT candidate_id,
           MIN(CASE WHEN old_status = 'OPEN' AND new_status <> 'OPEN' THEN changed_at END) AS cv_screened_at,
           MIN(CASE WHEN new_status = 'SHORTLISTED' THEN changed_at END) AS qualified_at,
           MIN(CASE WHEN new_status = 'ROUND1' THEN changed_at END) AS round1_at,
           MIN(CASE WHEN new_status = 'INTERVIEW' THEN changed_at END) AS round2_at,
           MIN(CASE WHEN new_status = 'FINAL_SELECTION' THEN changed_at END) AS final_decision_at,
           MIN(CASE WHEN new_status = 'HIRED' THEN changed_at END) AS hired_at,
           MAX(CASE WHEN new_status = 'REJECTED' THEN changed_at END) AS last_rejected_at,
           MIN(CASE WHEN new_status = 'SCREENING_HOLD' THEN changed_at END) AS first_hold_at
    FROM candidates_candidatestatushistory WHERE is_undone = 0 GROUP BY candidate_id
) hs ON hs.candidate_id = c.id
LEFT JOIN (
    SELECT candidate_id, MIN(logged_at) AS first_call_attempt_at, COUNT(*) AS call_attempts,
           MIN(CASE WHEN outcome IS NULL OR outcome = '' OR outcome NOT IN ('UNABLE', 'CALLBACK')
                    THEN logged_at END) AS first_call_connected_at
    FROM candidates_communicationlog WHERE channel = 'PHONE' GROUP BY candidate_id
) ca ON ca.candidate_id = c.id
LEFT JOIN (
    SELECT candidate_id, MIN(changed_at) AS tele_decision_at
    FROM candidates_candidatestatushistory
    WHERE is_undone = 0 AND old_status = 'SHORTLISTED'
      AND new_status IN ('ROUND1', 'REJECTED', 'BLACKLISTED', 'SCREENING_HOLD')
    GROUP BY candidate_id
) td ON td.candidate_id = c.id""",
}


def create_views(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for name, sql in VIEWS.items():
            cursor.execute(f'DROP VIEW IF EXISTS {name}')
            cursor.execute(f'CREATE VIEW {name} AS {sql}')


def drop_views(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for name in VIEWS:
            cursor.execute(f'DROP VIEW IF EXISTS {name}')


class Migration(migrations.Migration):
    dependencies = [
        ('candidates', '0031_scoringcriteria_reject_below'),
        ('interviews', '0013_co_interviewer'),
        ('jobs', '0005_job_job_type_job_must_have_requirements'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]
    operations = [migrations.RunPython(create_views, drop_views)]
