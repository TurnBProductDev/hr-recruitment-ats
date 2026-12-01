"""Records and reads EmailLog - whether a candidate's rejection email or
interview invitation was sent, failed, or skipped - for the candidate page's
"Rejection email" bar (with Send / Resend / Retry) and its "invitation
failed" warning.
"""
from .models import Candidate, EmailLog

S = Candidate.Status
KIND = EmailLog.Kind
STATE = EmailLog.Status

# The rejection email thanks the candidate for interviewing, so it's only
# offered for rejections at these stages - same as the reject popup.
INTERVIEW_STAGES = (S.ROUND1, S.INTERVIEW, S.FINAL_SELECTION)


def rejection_stage(candidate, history=None):
    """The stage the candidate's current rejection was made at, or None. A
    rejection from a hold counts as the stage the hold was taken at (Roshini
    K: Round 1 -> Hold -> Rejected)."""
    rows = list(history if history is not None else
                candidate.history.filter(is_undone=False).order_by('changed_at', 'id'))
    rows = [r for r in rows if not r.is_undone]
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if row.new_status != S.REJECTED:
            continue
        if row.old_status != S.SCREENING_HOLD:
            return row.old_status or None
        for prev in reversed(rows[:i]):
            if prev.new_status == S.SCREENING_HOLD:
                return prev.old_status or None
        return None
    return None


def rejection_email_applies(candidate, history=None):
    return candidate.status == S.REJECTED and rejection_stage(candidate, history) in INTERVIEW_STAGES


def record(candidate, kind, status, *, to_email='', cc_emails=(), error='', user=None, performed_by='',
           interview=None):
    return EmailLog.objects.create(
        candidate=candidate, kind=kind, status=status, interview=interview,
        to_email=(to_email or '')[:254], cc='; '.join(cc_emails or [])[:1000], error=str(error or '')[:500],
        sent_by=user if getattr(user, 'is_authenticated', False) else None, performed_by=(performed_by or '')[:255])


def rejection_state(candidate, history=None):
    """For the candidate page: None if no rejection email applies, else
    {'log': latest EmailLog or None, 'sent': bool, 'button': label}."""
    if not rejection_email_applies(candidate, history):
        return None
    log = candidate.email_logs.filter(kind=KIND.REJECTION).first()
    sent = bool(log and log.status == STATE.SENT)
    if log is None or log.status == STATE.SKIPPED:
        button = 'Send Rejection Email'
    elif log.status == STATE.FAILED:
        button = 'Retry Rejection Email'
    else:
        button = 'Resend Rejection Email'
    return {'log': log, 'sent': sent, 'button': button}


def failed_invites(candidate):
    """Interviews still ahead / awaiting result whose latest invitation
    attempt failed - each still needs an invite sent."""
    from interviews.models import Interview  # local: interviews.models imports candidates.models
    out = []
    for interview in candidate.interviews.filter(status__in=Interview.OPEN_STATUSES):
        log = interview.email_logs.filter(kind=KIND.INVITE).first()
        if log is not None and log.status == STATE.FAILED:
            out.append({'interview': interview, 'log': log})
    return out
