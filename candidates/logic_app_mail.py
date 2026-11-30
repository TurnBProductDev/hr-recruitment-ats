"""Client for the `Send-Email-Notifier` Azure Logic App.

Every outbound email this app sends (interview invites, rejections,
interviewer notifications) goes through this one small Logic App instead of
SMTP - it reuses the Office 365 connection already authorized for
careers@turnb.com (the same one the CV-intake Logic Apps use), so no SMTP
password is ever needed. Same request/response shape and error-handling
style as candidates/cv_parser.py's LOGIC_APP_CV_PARSER_URL client.
"""
import html
import logging
import re

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

# A web address in already-escaped text: runs to the next whitespace or tag,
# minus trailing punctuation that ends the sentence rather than the URL.
_URL_RE = re.compile(r'https?://[^\s<]+')
_URL_TRAILING = '.,;:!?)\']"'


def _linkify(escaped_text):
    """Turn every web address in HTML-escaped text into a clickable link -
    the body is sent as HTML, where a bare URL is just text."""
    def link(match):
        url = match.group(0)
        trail = ''
        while url and url[-1] in _URL_TRAILING:
            url, trail = url[:-1], url[-1] + trail
        return f'<a href="{url}">{url}</a>{trail}'
    return _URL_RE.sub(link, escaped_text)


def to_html(text):
    """Plain-text template wording -> the HTML actually sent: escaped, web
    addresses linked, line breaks kept. Shared with the Teams meeting invite
    (interviews/calendar_sync.py) so both read the same."""
    return _linkify(html.escape(text)).replace('\n', '<br>')


class EmailSendError(Exception):
    """Raised when an email could not be sent. The message is shown to HR."""


def is_configured():
    return bool(getattr(settings, 'LOGIC_APP_EMAIL_SENDER_URL', ''))


def default_cc_list():
    """The two addresses every outbound email copies, per policy -
    careers@turnb.com (INTERVIEW_INVITE_FROM_EMAIL) and HR
    (INTERVIEW_INVITE_CC_EMAIL). Not user-editable. Shared by
    interviews/invites.py, interviews/slot_emails.py and
    candidates/rejection_emails.py so the policy lives in one place."""
    cc = []
    for addr in (
        getattr(settings, 'INTERVIEW_INVITE_FROM_EMAIL', '') or 'careers@turnb.com',
        getattr(settings, 'INTERVIEW_INVITE_CC_EMAIL', '') or 'Amrita.Sunilkumar@turnb.com',
    ):
        if addr and addr not in cc:
            cc.append(addr)
    return cc


def send_email(*, to_email, subject, body, cc_emails=None, attachments=None):
    """POST one email to the Logic App. `attachments` is an optional list of
    {'Name': str, 'ContentBytes': base64 str, 'ContentType': str}. Raises
    EmailSendError with a message fit for the HR user; never raises anything
    else."""
    if not is_configured():
        raise EmailSendError(
            'Email sending is not configured - set LOGIC_APP_EMAIL_SENDER_URL.')

    payload = {
        'to': to_email,
        'cc': '; '.join(cc_emails) if cc_emails else '',
        'subject': subject,
        # Every admin-editable template (email_templates app) is authored as
        # plain text with bare \n line endings. The Send-Email-Notifier Logic
        # App's "Send an email (V2)" action declares IsHtml: false, but the
        # O365/Graph connector renders the body as HTML regardless of that
        # flag - a bare \n (and even \r\n) gets silently collapsed, running
        # every paragraph and bullet line together (confirmed empirically:
        # 2026-09-16 diagnostic emails - \n and \r\n both collapsed, <br>
        # tags rendered correctly; see the "New Interview to Schedule" bug
        # report). Escape first so any literal &/</>/quotes in a name or note
        # render as themselves rather than being interpreted as markup, then
        # turn newlines into <br> so the template's own line breaks actually
        # show up, and web addresses into links (a bare URL in HTML is just
        # text - the portal/slot-pick links weren't clickable).
        'body': to_html(body),
        # Always a list, even empty: the Logic App passes this straight to
        # Outlook's "Send an email (V2)", which since ~2026-11-20 rejects a
        # missing/null value with "Attachments must be an array" - every email
        # without an attachment (rejections, interview results) failed until
        # this was sent as [].
        'attachments': list(attachments or []),
    }

    try:
        response = requests.post(
            settings.LOGIC_APP_EMAIL_SENDER_URL, json=payload, timeout=(15, 30))
    except requests.Timeout:
        raise EmailSendError('The email service did not respond in time.')
    except requests.RequestException as exc:
        raise EmailSendError(f'Could not reach the email service: {exc}')

    if response.status_code >= 400:
        raise EmailSendError(
            f'Email service returned HTTP {response.status_code}: {response.text[:300]}')
