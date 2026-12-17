"""run_sql - lets Ask the ATS answer any analysis question by writing its own
read-only query over the ask_* views (chatbot/migrations/0001_ask_views.py).

Three layers keep it safe:
1. On Azure SQL the query runs as its own login (askats_reader, settings
   alias ASKATS_SQL_ALIAS) that can only SELECT from the ask_* views - it
   cannot change data or see other tables, whatever the AI writes.
2. check_query() allows one SELECT / WITH statement and refuses write or
   admin keywords and direct table names (defence in depth, and the only
   guard on local SQLite, which also runs with PRAGMA query_only).
3. A time limit (query_timeout) and a cap on rows returned, so a heavy query
   can't slow the live app for everyone.
"""
import datetime
import decimal
import json
import logging
import re

from django.conf import settings
from django.db import connections

logger = logging.getLogger(__name__)

MAX_ROWS = 200
MAX_CELL_CHARS = 300
MAX_RESULT_CHARS = 14000
MAX_QUERY_CHARS = 6000

FORBIDDEN = re.compile(
    r'\b(insert|update|delete|merge|drop|alter|create|truncate|exec|execute|grant|revoke|deny|into|'
    r'openrowset|openquery|opendatasource|bulk|waitfor|shutdown|backup|restore|dbcc|kill|use|declare|'
    r'pragma|attach|detach|vacuum|reindex|xp_\w*|sp_\w*)\b', re.IGNORECASE)
RAW_TABLES = re.compile(r'\b(candidates_\w+|jobs_\w+|interviews_\w+|auth_\w+|django_\w+|sys\.\w+|'
                        r'information_schema\.\w+|sqlite_\w+|notifications_\w+|masterdata_\w+)\b', re.IGNORECASE)


class QueryRejected(Exception):
    pass


def alias():
    """The database alias run_sql uses, or None when it isn't set up."""
    name = getattr(settings, 'ASKATS_SQL_ALIAS', None)
    return name if name and name in settings.DATABASES else None


def is_available():
    return alias() is not None


def dialect():
    vendor = connections[alias()].vendor if alias() else ''
    return 'SQLite' if vendor == 'sqlite' else 'T-SQL (Azure SQL Database / SQL Server)'


def _strip_strings(sql):
    """The query with string literals blanked, so words inside quotes
    (e.g. a LIKE '%update%') don't trip the keyword check."""
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def check_query(sql):
    sql = (sql or '').strip()
    if not sql:
        raise QueryRejected('Empty query.')
    if len(sql) > MAX_QUERY_CHARS:
        raise QueryRejected('Query too long - simplify it.')
    sql = sql.rstrip(';').strip()
    bare = _strip_strings(sql)
    if ';' in bare:
        raise QueryRejected('Only one statement is allowed (no ";").')
    if '--' in bare or '/*' in bare:
        raise QueryRejected('Comments are not allowed in the query.')
    if not re.match(r'^\s*(select|with)\b', bare, re.IGNORECASE):
        raise QueryRejected('Only SELECT queries (optionally starting with WITH) are allowed.')
    word = FORBIDDEN.search(bare)
    if word:
        raise QueryRejected(f'"{word.group(0)}" is not allowed - this is read-only.')
    table = RAW_TABLES.search(bare)
    if table:
        raise QueryRejected(f'Use the ask_* views, not {table.group(0)}.')
    return sql


def _cell(value):
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, bytes):
        return '<binary>'
    if isinstance(value, str) and len(value) > MAX_CELL_CHARS:
        return value[:MAX_CELL_CHARS] + '...'
    return value


def run(sql, user=None):
    """JSON string with columns and rows, or an error the AI can fix."""
    if not is_available():
        return json.dumps({'error': 'run_sql is not set up on this server.'})
    try:
        sql = check_query(sql)
    except QueryRejected as exc:
        return json.dumps({'error': str(exc)})
    conn = connections[alias()]
    logger.info('Ask the ATS run_sql by %s: %s', getattr(user, 'username', '?'), sql[:1000])
    try:
        # The raw DB-API cursor, not Django's: mssql-django rewrites any query
        # containing GROUP BY (turning LIKE '%text%' into '{}text%'), which
        # would silently give wrong numbers. The query has no parameters.
        conn.ensure_connection()
        cursor = conn.connection.cursor()
        try:
            if conn.vendor == 'sqlite':
                cursor.execute('PRAGMA query_only = ON')
            try:
                cursor.execute(sql)
                columns = [c[0] for c in (cursor.description or [])]
                rows = cursor.fetchmany(MAX_ROWS + 1)
            finally:
                if conn.vendor == 'sqlite':
                    cursor.execute('PRAGMA query_only = OFF')
        finally:
            cursor.close()
    except Exception as exc:  # noqa: BLE001 - the AI gets the error to correct its query
        message = str(exc).splitlines()[0][:500] if str(exc) else type(exc).__name__
        if 'timeout' in message.lower() or 'HYT00' in message:
            message = 'The query took too long - aggregate more, or filter by vacancy / dates.'
        return json.dumps({'error': message})
    truncated = len(rows) > MAX_ROWS
    out = {'columns': columns, 'rows': [[_cell(v) for v in r] for r in rows[:MAX_ROWS]],
           'row_count': min(len(rows), MAX_ROWS),
           'note': f'Only the first {MAX_ROWS} rows are shown - aggregate in SQL instead.' if truncated else None}
    text = json.dumps(out, default=str)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + '... [truncated - return fewer columns or aggregate in SQL]'
    return text


SCHEMA_GUIDE = """DATA YOU CAN QUERY with run_sql ({dialect}). Only these views exist for you:
- ask_candidates: one row per application. candidate_id, candidate_code, full_name, email, phone,
  current_location, qualification, institution, last_role, last_company, total_experience_years, skills,
  notice_period, current_salary, expected_salary (free text), status, hold_from_status, hold_kind, source,
  role_applied (free text the candidate typed - NOT the vacancy; filter vacancies by vacancy_title or job_code),
  vacancy_id, job_code, vacancy_title, vacancy_status, is_general_application (1/0), cv_score
  (0-100, NULL = not scored), cv_scored_at, is_duplicate, suggested_vacancy_id, suggested_role_text,
  applied_at (= resume received), updated_at. The same person can have several applications (same email).
- ask_candidate_milestones: one row per candidate_id - USE THIS FOR ANY DELAY / TIME-BETWEEN QUESTION. Has
  vacancy_id, job_code, vacancy_title, vacancy_status (OPEN/CLOSED), vacancy_is_archived, is_general_application,
  current_status, source, and key dates:
  applied_at, cv_screened_at (first decision out of Open), qualified_at, first_call_attempt_at, call_attempts,
  first_call_connected_at, tele_decision_at, telecalling_done_at, round1_at, round2_at, final_decision_at,
  hired_at, last_rejected_at, first_hold_at. Ready-made delays in days (decimal): days_to_cv_screening,
  days_to_qualified, days_to_first_call_attempt, days_to_telecalling_done (= resume received to
  telecalling), days_qualified_to_telecalling_done, days_telecalling_done_to_round1, days_round1_to_round2,
  days_round2_to_final_decision, days_to_hired, days_to_rejected. NULL = it hasn't happened (yet).
- ask_status_changes: every status change. change_id, candidate_id, changed_at, old_status, new_status,
  performed_by (name), changed_by_user_id, remarks, reject_reason, reject_reason_other, hold_kind, is_undone
  (1 = reverted - exclude with is_undone = 0).
- ask_call_logs: candidate_id, logged_at, channel (PHONE = telecalling, INTERVIEW, EMAIL, OTHER), outcome
  (ATTENDED, UNABLE = unable to connect, CALLBACK = call back, NOT_TURNED_UP, SHORTLISTED, NOT_SHORTLISTED,
  or empty), subject, remarks, logged_by_user_id.
- ask_interviews: interview_id, candidate_id, round_type (ROUND1 = Round 1; ROUND2, TECHNICAL, MANAGERIAL,
  FINAL, HR = Round 2), interviewer_user_id, co_interviewer_user_id, scheduled_at, mode, status (SCHEDULED,
  RESCHEDULED, COMPLETED, CANCELLED), result (PASS, FAIL, HOLD, PENDING), score, feedback, created_at.
- ask_vacancies: vacancy_id, job_code, title, location, status (OPEN/CLOSED), is_archived, openings,
  job_type, opening_date, closing_date, created_on, is_general_application.
- ask_notes (candidate_id, author_user_id, text, created_at), ask_education (candidate_id, qualification,
  institution, specialization, year_completed, percentage), ask_experience (candidate_id, company_name,
  designation, start_date, end_date, total_experience), ask_emails (candidate_id, kind REJECTION/INVITE,
  status SENT/FAILED/SKIPPED, performed_by, created_at), ask_users (user_id, username, first_name,
  last_name, is_active) - join *_user_id columns to ask_users for people's names.

MEANINGS
- Status codes: OPEN = Open Applications / CV Screening pending; SHORTLISTED = Qualified (at Tele Screening);
  ROUND1 = Round 1; INTERVIEW = Round 2; FINAL_SELECTION = Final Decision; HIRED; REJECTED; BLACKLISTED;
  SCREENING_HOLD = Hold, where hold_from_status is the stage it was held at (hold_from_status = 'OPEN' is a
  Screening Hold, at CV screening). hold_kind = 'FUTURE' means a Future Prospect: shelved for future openings
  (Move to Future Prospects, or the vacancy was closed) and counted as Rejected; every other hold is active.
- Pipeline: Open -> (Qualified) -> Tele Screening call -> (Shortlisted) Round 1 -> (Cleared) Round 2 ->
  (Cleared) Final Decision -> Hired. Reject / Hold can happen at any stage.
- Telecalling: a phone call log is an ATTEMPT. Outcomes UNABLE (unable to connect) and CALLBACK are only
  attempts. Telecalling is DONE at the first phone call with any other outcome, or the first Tele Screening
  decision (Qualified -> Round 1 / Rejected / Blacklisted / Hold) - already worked out as
  ask_candidate_milestones.telecalling_done_at. A candidate rejected after the call HAS completed telecalling.
- Resume received = applied_at. General Application = applicants not mapped to a real vacancy; leave them out
  (is_general_application = 0) unless the user asks about them.
- Reject reasons: COMMUNICATION, OVERQUALIFIED, UNDERQUALIFIED, CTC_MISMATCH, ATTITUDE, RELOCATION,
  TECHNICAL_GAP, ROLE_FIT, NOTICE_PERIOD, EDUCATION, INTERVIEW_PERFORMANCE, WITHDREW, POSITION_CLOSED, OTHER,
  and system ones DUPLICATE, BLACKLISTED_EARLIER, SCORE_CUTOFF.
- All datetimes are stored in UTC; India time is UTC+5:30. For "since 1 October" compare with the IST date,
  e.g. applied_at >= '2026-09-30T18:30:00'.

HOW TO ANSWER ANALYSIS QUESTIONS
- Use run_sql for any count, average, delay, comparison, trend or cross-check - do the maths in SQL. Prefer
  one query that aggregates (GROUP BY, COUNT, AVG, MIN, MAX) over fetching many rows.
- Delays: use the days_* columns of ask_candidate_milestones - no date maths needed. Give the count of
  candidates included, the average and the median, and say how many were left out because the event hasn't
  happened yet. {delay_hint}
- Match vacancies by job_code or by vacancy_title LIKE '%...%'; if several vacancies match, say which you used.
- "Open vacancies" means vacancy_status = 'OPEN' AND vacancy_is_archived = 0.
- If a query errors, read the error, fix the query and try again. Never invent numbers.
- Follow-up questions keep the earlier filters: an earlier answer may end with "[Queries behind this answer]" -
  start from that query. "The remaining / other N" means the rest of the group you just counted (e.g. applied
  since 1 Oct for that vacancy AND telecalling_done_at IS NULL), not everyone.
- Every question about the data needs a fresh query in this turn - never answer from memory and never list
  what "could be" the reason. "What happened to them?" means: query their current_status (and, where useful,
  whether a call was attempted, call_attempts, last_rejected_at / reject reason) and give the actual counts.
- Check your numbers before answering: a breakdown must add up to the total it breaks down. If the user names
  a number ("the remaining 113") and your breakdown doesn't total it, your filter is wrong - fix the query.
- In the answer, state the filters and definitions you used in one short line (e.g. "Marketing Associate,
  applied since 1 Oct, telecalling = first connected call or Tele Screening decision")."""

DELAY_HINTS = {
    'SQLite': 'days = julianday(later) - julianday(earlier). For a median, order the values and pick the '
              'middle one(s) with LIMIT/OFFSET in a second query.',
    'T-SQL': """Use TOP n, not LIMIT. Other gaps: DATEDIFF(minute, earlier, later) / 1440.0.
  Median in T-SQL needs exactly this shape (PERCENTILE_CONT only works with OVER, inside a subquery):
  SELECT COUNT(*) AS candidates, AVG(days_to_telecalling_done) AS avg_days, MAX(med) AS median_days
  FROM (SELECT days_to_telecalling_done,
               PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY days_to_telecalling_done) OVER () AS med
        FROM ask_candidate_milestones
        WHERE vacancy_title LIKE '%Marketing Associate%' AND is_general_application = 0
          AND applied_at >= '2026-09-30T18:30:00' AND days_to_telecalling_done IS NOT NULL) x
  For a median per group, add PARTITION BY the group inside OVER () and GROUP BY it outside.""",
}


def schema_guide():
    d = dialect()
    return SCHEMA_GUIDE.format(dialect=d, delay_hint=DELAY_HINTS['SQLite' if d == 'SQLite' else 'T-SQL'])


SPEC = {'type': 'function', 'function': {
    'name': 'run_sql',
    'description': 'Run one read-only SELECT over the ask_* views to calculate, compare or cross-check '
                   'anything in the ATS data. Returns columns and up to 200 rows, or an error to fix.',
    'parameters': {'type': 'object', 'required': ['query'], 'properties': {
        'query': {'type': 'string', 'description': 'A single SELECT (or WITH ... SELECT) statement.'},
        'purpose': {'type': 'string', 'description': 'One line: what this query works out.'},
    }}}}
