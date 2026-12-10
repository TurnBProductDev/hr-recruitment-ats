"""Sorts a candidate's education into one short level for the General
Applications page (column, slicer and Excel export): "Btech", "Btech+MBA",
"Degree+PGDM", "Masters" and so on.

Rule-based and free - no AI call. Reads the extracted education fields
(Candidate.qualification + CandidateEducation rows). Many CVs only list the
last degree (just "MBA"), so when a postgraduate degree is found but no
bachelor's, the stored CV text and AI CV summary are searched for the bachelor's degree; if none
is found there either the level is the postgraduate degree alone ("MBA").
When no education was extracted at all, the CV text is searched for
everything.

Worked out on the fly every time, never stored: a rule change applies to
everyone at once and nothing needs backfilling.
"""
import logging
import re
import threading

from django.core.cache import cache
from django.db import connection

logger = logging.getLogger(__name__)

BTECH = 'Btech'
BTECH_MBA = 'Btech+MBA'
BTECH_PGDM = 'Btech+PGDM'
BTECH_MTECH = 'Btech+MTech'
DEGREE = 'Degree'
DEGREE_MBA = 'Degree+MBA'
DEGREE_PGDM = 'Degree+PGDM'
MBA = 'MBA'
PGDM = 'PGDM'
MTECH = 'MTech'
MASTERS = 'Masters'
PHD = 'PhD'
DIPLOMA = 'Diploma'
SCHOOL = '12th / School'
OTHER = 'Other'
NOT_CAPTURED = 'Not captured'

# Display order for the slicer.
LEVELS = (BTECH, BTECH_MBA, BTECH_PGDM, BTECH_MTECH, DEGREE, DEGREE_MBA, DEGREE_PGDM,
          MBA, PGDM, MTECH, MASTERS, PHD, DIPLOMA, SCHOOL, OTHER, NOT_CAPTURED)

I = re.IGNORECASE

# Patterns for the extracted education fields: short, focused text, so they
# can be lenient ("BE", "BA" on their own are degrees there).
FIELD = {
    'phd': re.compile(r'\bph\.?\s?d\b|\bdoctor(ate| of philosophy)\b', I),
    'mba': re.compile(r'\bm\.?\s?b\.?\s?a\b|master\w* (of|in) business administration', I),
    'pgdm': re.compile(r'\bpgdm\b|\bpgdba\b|\bpgpm\b|\bpgp\s*\(?\s*m\b|'
                       r'post[\s-]?graduate diploma in (business )?management|'
                       r'post[\s-]?graduate programme? in (business )?management', I),
    'mtech': re.compile(r'\bm\.?\s?tech\b|\bm\.\s?e\b\.?|\bme\b(?=\s*(in\b|[(\-:]))|'
                        r'master\w* (of|in) (engineering|technology)', I),
    'masters': re.compile(r'\bm\.?\s?sc\b|\bm\.?\s?c\.?\s?a\b|\bm\.?\s?com\b|\bm\.\s?a\b\.?|\bma\b(?=\s*(in\b|[(\-:]))|'
                          r'\bm\.?\s?s\.?\s?w\b|\bm\.?\s?phil\b|\bm\.?\s?s\b(?=\s*(in\b|[(\-:]))|'
                          r'\bmaster\w*\b|\bpost[\s-]?graduat(e|ion)\b|\bpg\b(?!\s*(diploma|certific))', I),
    'btech': re.compile(r'\bb\.?\s?-?\s?tech\b|\bb\.\s?e\b\.?|\bbe\b(?=\s*(in\b|[(\-:]|$))|'
                        r'bachelor\w*\s+(of|in)\s+(engineering|technology)', I),
    'degree': re.compile(r'\bb\.?\s?sc\b|\bb\.?\s?com\b|\bb\.?\s?b\.?\s?a\b|\bb\.?\s?c\.?\s?a\b|'
                         r'\bb\.\s?a\b\.?|\bba\b(?=\s*(in\b|[(\-:]|$))|\bb\.?\s?voc\b|\bbms\b|\bllb\b|'
                         r'\bbachelor\w*\b|\b(under)?graduat(e|ion)\b', I),
    'diploma': re.compile(r'(?<!graduate )(?<!pg )\bdiploma\b|\bpolytechnic\b', I),
    'school': re.compile(r'\b(sslc|ssc|hsc|higher secondary|senior secondary|secondary school|plus two|'
                         r'12th|10th|class\s*(x|xii|10|12)|xii|aissce|cbse|icse)\b|^\s*school\s*$', I),
}

# Patterns for the full CV text: long free text, where "be", "ba", "ma", "me"
# are ordinary words, so these are case-sensitive and only dotted or
# capitalised forms count.
CV = {
    'phd': re.compile(r'\bPh\.?\s?D\b'),
    'mba': re.compile(r'\bMBA\b|\bM\.B\.A\b|[Mm]aster\w* (of|in) [Bb]usiness [Aa]dministration'),
    'pgdm': re.compile(r'\bPGDM\b|\bPGDBA\b|[Pp]ost[\s-]?[Gg]raduate [Dd]iploma in ([Bb]usiness )?[Mm]anagement'),
    'mtech': re.compile(r'\b[Mm]\.?\s?[Tt]ech\b|\bM\.E\.|[Mm]aster\w* (of|in) ([Ee]ngineering|[Tt]echnology)'),
    'masters': re.compile(r'\b[Mm]\.?\s?[Ss]c\b|\bMCA\b|\bM\.C\.A\b|\b[Mm]\.?\s?[Cc]om\b|\bM\.A\.|\bMSW\b|'
                          r'[Mm]aster\w* (of|in) (Science|Arts|Commerce|Computer|Social)'),
    'btech': re.compile(r'\b[Bb]\.?\s?-?\s?[Tt][Ee][Cc][Hh]\b|\bB\.E\b\.?|\bBE\b(?=\s*(in\b|[(\-:,]))|'
                        r'[Bb]achelor\w*\s+(of|in)\s+([Ee]ngineering|[Tt]echnology)'),
    'degree': re.compile(r'\b[Bb]\.?\s?[Ss]c\b|\b[Bb]\.?\s?[Cc]om\b|\bBBA\b|\bB\.B\.A\b|\bBCA\b|\bB\.C\.A\b|'
                         r'\bB\.A\.|\bB\.?\s?Voc\b|[Bb]achelor\w*\s+(of|in)\b'),
}

UG = ('btech', 'degree')
PG = ('phd', 'mba', 'pgdm', 'mtech', 'masters')


def _flags(texts, patterns, keys):
    found = set()
    for text in texts:
        if not text:
            continue
        for key in keys:
            if key not in found and patterns[key].search(text):
                found.add(key)
    return found


def _level(found):
    btech = 'btech' in found
    degree = 'degree' in found
    if 'phd' in found:
        return PHD
    if 'mba' in found:
        return BTECH_MBA if btech else DEGREE_MBA if degree else MBA
    if 'pgdm' in found:
        return BTECH_PGDM if btech else DEGREE_PGDM if degree else PGDM
    if 'mtech' in found:
        return BTECH_MTECH if btech else MASTERS if degree else MTECH
    if 'masters' in found:
        return MASTERS
    if btech:
        return BTECH
    if degree:
        return DEGREE
    if 'diploma' in found:
        return DIPLOMA
    if 'school' in found:
        return SCHOOL
    return None


def classify(qualification='', education=(), cv_text=''):
    """`education` is the qualification strings of the CandidateEducation rows."""
    texts = [qualification or ''] + [e or '' for e in education]
    captured = any(t.strip() for t in texts)
    found = _flags(texts, FIELD, FIELD.keys())
    if found & set(PG) and not found & set(UG) and cv_text:
        found |= _flags([cv_text], CV, UG)
    level = _level(found)
    if level:
        return level
    if not captured:
        if cv_text:
            level = _level(_flags([cv_text], CV, CV.keys()))
            if level:
                return level
        return NOT_CAPTURED
    return OTHER


def for_candidate(candidate):
    """One candidate, using the prefetched `education` rows when there are
    any. The AI CV summary is searched along with the CV text: the CV text is
    only read from the file when a candidate is scored (candidates/cv_text.py)
    or by queue_cv_reads() below."""
    extra = '\n'.join(t for t in (candidate.cv_text, candidate.cv_summary) if t)
    return classify(candidate.qualification,
                    [e.qualification for e in candidate.education.all()],
                    extra)


# Levels that reading the CV text could still sharpen: a postgraduate degree
# with no bachelor's found, or no education at all.
NEEDS_CV_TEXT = {MBA, PGDM, MTECH, NOT_CAPTURED, OTHER}
CV_READ_RETRY_SECONDS = 24 * 3600  # an unreadable CV isn't retried on every page load
CV_READ_BATCH = 30
CHUNK = 500  # ids per IN (...) - SQL Server allows at most 2100 parameters
# A level sharpened from the CV text / summary is cached per candidate, so the
# large text isn't fetched on every page load. Cleared when the CV text is
# read by _read_cv_texts; otherwise a replaced CV shows within this time.
CV_LEVEL_CACHE_SECONDS = 6 * 3600


def _cv_level_key(pk):
    return f'edu_cv_level:{pk}'


def levels_for(queryset):
    """{candidate pk: education level} for every candidate in `queryset`, in a
    few queries whatever its size: the short education fields for everyone,
    and the (large) CV text / AI summary only for the candidates whose level
    they could still sharpen. Candidates among those whose CV text was never
    read get it read in the background (queue_cv_reads)."""
    from .models import Candidate, CandidateEducation
    base = queryset.order_by()
    qualification = dict(base.values_list('id', 'qualification'))
    education = {}
    for cid, q in (CandidateEducation.objects.filter(candidate__in=base.values('id'))
                   .values_list('candidate_id', 'qualification')):
        education.setdefault(cid, []).append(q)
    levels = {cid: classify(q, education.get(cid, ())) for cid, q in qualification.items()}

    sharpen = [cid for cid, level in levels.items() if level in NEEDS_CV_TEXT]
    cached = cache.get_many([_cv_level_key(cid) for cid in sharpen])
    fetch = []
    for cid in sharpen:
        hit = cached.get(_cv_level_key(cid))
        if hit is None:
            fetch.append(cid)
        else:
            levels[cid] = hit
    unread, to_cache = [], {}
    for i in range(0, len(fetch), CHUNK):
        for cid, text, summary in (Candidate.objects.filter(pk__in=fetch[i:i + CHUNK])
                                   .values_list('id', 'cv_text', 'cv_summary')):
            extra = '\n'.join(t for t in (text, summary) if t)
            if extra:
                levels[cid] = classify(qualification[cid], education.get(cid, ()), extra)
            to_cache[_cv_level_key(cid)] = levels[cid]
            if not text and levels[cid] in NEEDS_CV_TEXT:
                unread.append(cid)
    if to_cache:
        cache.set_many(to_cache, CV_LEVEL_CACHE_SECONDS)
    queue_cv_reads(unread)
    return levels


def queue_cv_reads(pks):
    """Read the CV text, in the background, for these candidates (whose level
    could still sharpen and whose CV text was never read) - the next page
    load then shows the sharper level. Each candidate is tried at most once
    a day, and at most CV_READ_BATCH per call."""
    picked = []
    for pk in pks:
        if cache.add(f'edu_cv_read:{pk}', 1, CV_READ_RETRY_SECONDS):
            picked.append(pk)
            if len(picked) >= CV_READ_BATCH:
                break
    if picked:
        threading.Thread(target=_read_cv_texts, args=(picked,), name='edu-cv-text', daemon=True).start()
    return picked


def _read_cv_texts(pks):
    from . import cv_text  # local: keeps this module light to import
    from .models import Candidate
    try:
        for candidate in Candidate.objects.filter(pk__in=pks):
            try:
                cv_text.get_cv_text(candidate)
                cache.delete(_cv_level_key(candidate.pk))
            except Exception:  # noqa: BLE001 - one bad CV must not stop the rest
                logger.exception('Reading CV text for candidate %s failed', candidate.pk)
    finally:
        connection.close()
