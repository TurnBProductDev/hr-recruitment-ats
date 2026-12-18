"""Background processing for Bulk Upload CV.

Each uploaded file becomes a BulkUploadItem, and a worker thread walks the batch
one CV at a time: send it to the `cv-parse-single` Logic App, then create the
Candidate from what comes back. Failures are recorded on the item (no candidate
row is created) so the results screen can show "4 added, 1 failed" and offer a
retry.

A thread is enough here - the app runs as a single container and the batch is at
most a couple of dozen CVs. Progress lives in the database, not in memory, so a
restart mid-batch is visible on the results screen instead of silently lost.
"""
import json
import logging
import os
import re
import threading
from datetime import timedelta

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import connection
from django.db.models import F
from django.utils import timezone

from . import cv_extraction, cv_parser, duplicate_rule, services
from .cv_extraction import CVExtractionError
from .models import BulkUploadBatch, BulkUploadItem

logger = logging.getLogger(__name__)

STATUS = BulkUploadItem.Status


def name_from_filename(filename):
    """Fallback candidate name when the CV itself has no readable name."""
    stem = os.path.basename(filename).rsplit('.', 1)[0]
    stem = re.sub(r'[_\-\.]+', ' ', stem)
    stem = re.sub(r'\b(cv|resume)\b', '', stem, flags=re.IGNORECASE).strip()
    return stem.title() or 'Unnamed Candidate'


def start_batch(batch):
    """Kick off (or resume) processing for a batch in the background."""
    thread = threading.Thread(target=_run_batch, args=(batch.pk,),
                              name=f'bulk-cv-{batch.pk}', daemon=True)
    thread.start()
    return thread


def _run_batch(batch_id):
    try:
        batch = BulkUploadBatch.objects.select_related('job').get(pk=batch_id)
    except BulkUploadBatch.DoesNotExist:
        return
    try:
        while True:
            item = batch.items.filter(status=STATUS.PENDING).order_by('pk').first()
            if item is None:
                break
            # process_item may find the row already claimed by another worker
            # (two Retry clicks); it returns None and we move on to the next.
            process_item(item, batch)
    finally:
        # Worker threads get their own DB connection; don't leak it.
        connection.close()


def _file_to_sharepoint(item, batch, content):
    """Best-effort: file the CV to SharePoint via the (now filing-only)
    cv-parse-single Logic App and return its share link, or None. CV reading
    itself (candidates/cv_extraction.py) no longer depends on this - a
    SharePoint hiccup is a warning on the results screen, not a failed item,
    same as before."""
    if not cv_parser.is_configured():
        return None
    try:
        data = cv_parser.parse_cv(
            # Unique but still readable in the SharePoint "Resume Received" folder.
            filename=f'{item.pk}_{item.filename}', content=content,
            role_hint=batch.job.title if batch.job else None, source_hint=batch.source,
        )
    except cv_parser.CVParseError as exc:
        logger.warning('Could not file CV to SharePoint for item %s: %s', item.pk, exc)
        return None
    return (data.get('CV_Link') or '').strip() or None


def process_item(item, batch=None):
    """Read one CV and create its Candidate. Never raises - the outcome is
    always written back onto the item.

    Returns None if another worker already claimed this item, so a second Retry
    click can't parse the same CV twice and create two candidates.
    """
    batch = batch or item.batch
    claimed = BulkUploadItem.objects.filter(pk=item.pk, status=STATUS.PENDING).update(
        status=STATUS.PARSING, attempts=F('attempts') + 1, updated_at=timezone.now())
    if not claimed:
        return None
    item.refresh_from_db()

    try:
        with item.cv_file.open('rb') as fh:
            content = fh.read()

        fields = cv_extraction.extract_profile(
            content,
            role_hint=batch.job.title if batch.job else None,
            source_hint=batch.source,
            filename=item.filename,
        )
        document_type = fields.get('document_type', 'cv')
        if document_type != 'cv':
            # A cover letter, brochure, certificate... dropped into the upload by
            # mistake - not an applicant, so no candidate row to inflate counts.
            raise CVExtractionError(
                f'Not a CV - this looks like a {cv_extraction.DOCUMENT_TYPE_LABELS[document_type].lower()}, '
                f'so no candidate was created.')
        if not fields.get('full_name'):
            fields['full_name'] = name_from_filename(item.filename)

        warnings = []
        if not fields.get('email'):
            warnings.append('No usable email address found in the CV - please add one.')
        if not fields.get('cv_summary'):
            warnings.append('No AI summary was produced.')

        fields['resume_url'] = _file_to_sharepoint(item, batch, content)
        if getattr(settings, 'CV_PARSER_UPLOAD_TO_SHAREPOINT', True) and not fields['resume_url']:
            warnings.append('CV was not filed to SharePoint - no CV link.')

        candidate = services.create_from_parsed_cv(
            fields, job=batch.job, source=batch.source,
            user=batch.created_by, performed_by=batch.performed_by,
            remarks='Created via Bulk Upload CV (read directly by Azure OpenAI)',
        )
        # Keep a copy of the file on the candidate itself, as before -
        # resume_url points at the SharePoint copy when filing succeeded.
        # Save that one column only: a page view elsewhere may already have run
        # the repeat rule on this candidate while the file was uploading, and
        # a full save would write Open back over its auto-reject.
        candidate.resume_blob_url.save(item.filename, ContentFile(content), save=False)
        candidate.save(update_fields=['resume_blob_url', 'updated_at'])
        # 6-month same-vacancy repeat rule.
        duplicate_rule.run_pending()
        candidate.refresh_from_db()

        item.candidate = candidate
        # default=str: dob is a date - without it json.dumps raised *after*
        # the candidate was created, marking a good CV as failed.
        item.parsed_json = json.dumps(
            {k: v for k, v in fields.items() if k != 'experience'}, default=str)[:8000]
        item.warning = ' · '.join(warnings)[:255] or None
        item.error_message = None
        item.status = STATUS.SUCCESS
    except CVExtractionError as exc:
        item.status = STATUS.ERROR
        item.error_message = str(exc)
    except Exception as exc:  # noqa: BLE001 - one bad CV must not stop the batch
        logger.exception('Bulk upload item %s failed', item.pk)
        item.status = STATUS.ERROR
        item.error_message = f'Unexpected error: {exc}'

    item.save()
    return item


def reap_stalled(batch):
    """Mark items left mid-parse by a restarted/crashed worker as failed, so the
    results screen stops waiting for them and offers a retry."""
    cutoff = timezone.now() - timedelta(
        seconds=2 * int(getattr(settings, 'CV_PARSER_TIMEOUT', 180)) + 60)
    return batch.items.filter(status=STATUS.PARSING, updated_at__lt=cutoff).update(
        status=STATUS.ERROR,
        error_message='Parsing was interrupted (the server restarted). Use Retry.',
        updated_at=timezone.now(),
    )


def summarise(batch):
    """Counts + per-item detail for the results screen and its poll endpoint."""
    reap_stalled(batch)
    items = list(batch.items.select_related('candidate').all())
    counts = {
        'total': len(items),
        'success': sum(1 for i in items if i.status == STATUS.SUCCESS),
        'error': sum(1 for i in items if i.status == STATUS.ERROR),
        'waiting': sum(1 for i in items if i.status in (STATUS.PENDING, STATUS.PARSING)),
    }
    counts['done'] = counts['success'] + counts['error']
    counts['finished'] = counts['waiting'] == 0
    return items, counts
