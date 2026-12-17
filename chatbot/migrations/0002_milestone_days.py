"""ask_candidate_milestones gets the vacancy and ready-made delay columns (in
days), so delay questions need no date maths in the AI's query - the AI kept
getting T-SQL date / median syntax wrong. Day maths differs by database, so
the view SQL is built per vendor. On SQL Server it's CREATE OR ALTER VIEW,
which keeps askats_reader's existing SELECT grant."""
import importlib

from django.db import migrations

BASE = importlib.import_module('chatbot.migrations.0001_ask_views').VIEWS['ask_candidate_milestones']

# (column, from, to) - "from"/"to" are columns of the 0001 milestones query.
DELAYS = [
    ('days_to_cv_screening', 'applied_at', 'cv_screened_at'),
    ('days_to_qualified', 'applied_at', 'qualified_at'),
    ('days_to_first_call_attempt', 'applied_at', 'first_call_attempt_at'),
    ('days_to_telecalling_done', 'applied_at', 'telecalling_done_at'),
    ('days_qualified_to_telecalling_done', 'qualified_at', 'telecalling_done_at'),
    ('days_telecalling_done_to_round1', 'telecalling_done_at', 'round1_at'),
    ('days_round1_to_round2', 'round1_at', 'round2_at'),
    ('days_round2_to_final_decision', 'round2_at', 'final_decision_at'),
    ('days_to_hired', 'applied_at', 'hired_at'),
    ('days_to_rejected', 'applied_at', 'last_rejected_at'),
]


def view_sql(vendor):
    if vendor == 'sqlite':
        diff = 'ROUND(julianday(b.{to}) - julianday(b.{frm}), 2)'
    else:
        diff = 'CAST(DATEDIFF(minute, b.{frm}, b.{to}) / 1440.0 AS DECIMAL(10, 2))'
    days = ',\n       '.join(diff.format(frm=frm, to=to) + f' AS {name}' for name, frm, to in DELAYS)
    return f"""
SELECT b.*, c.job_id AS vacancy_id, j.job_code, j.title AS vacancy_title, j.status AS vacancy_status,
       j.is_archived AS vacancy_is_archived,
       CASE WHEN LOWER(j.title) = 'general application' THEN 1 ELSE 0 END AS is_general_application,
       c.status AS current_status, c.source,
       {days}
FROM ({BASE}) b
JOIN candidates_candidate c ON c.id = b.candidate_id
LEFT JOIN jobs_job j ON j.id = c.job_id"""


def forwards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    with schema_editor.connection.cursor() as cursor:
        if vendor == 'sqlite':
            cursor.execute('DROP VIEW IF EXISTS ask_candidate_milestones')
            cursor.execute(f'CREATE VIEW ask_candidate_milestones AS {view_sql(vendor)}')
        else:
            cursor.execute(f'CREATE OR ALTER VIEW ask_candidate_milestones AS {view_sql(vendor)}')


def backwards(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    with schema_editor.connection.cursor() as cursor:
        if vendor == 'sqlite':
            cursor.execute('DROP VIEW IF EXISTS ask_candidate_milestones')
            cursor.execute(f'CREATE VIEW ask_candidate_milestones AS {BASE}')
        else:
            cursor.execute(f'CREATE OR ALTER VIEW ask_candidate_milestones AS {BASE}')


class Migration(migrations.Migration):
    dependencies = [('chatbot', '0001_ask_views')]
    operations = [migrations.RunPython(forwards, backwards)]
