"""CV score cut-off: an Open Applications candidate scored below their role's
cut-off (ScoringCriteria.reject_below, default 40, 0 = off) is rejected
automatically - no email, reason "CV Score Below Cut-off", done by
"Score Check".

Applied when a candidate is scored (candidates.scoring.score_one), when HR
saves a new cut-off on the Scoring Criteria page, and once at go-live by
the apply_score_cutoff command.

Never touches anyone past Open Applications, anyone unscored, General
Application, or a candidate HR moved back to Open after an earlier cut-off
rejection (any earlier Rejected row done by "Score Check", undone or not -
an Undo is HR overriding it too).
"""
from .models import DEFAULT_REJECT_BELOW, Candidate, CandidateStatusHistory, ScoringCriteria
from .reject_reasons import SCORE_CUTOFF

PERFORMED_BY = 'Score Check'
STATUS = Candidate.Status


def _is_general(job):
    from .views import GENERAL_APPLICATION  # local: views imports scoring, which imports this
    return (job.title or '').strip().lower() == GENERAL_APPLICATION.lower()


def cutoff_for(job):
    """The role's cut-off; the default when it has no criteria row yet (one
    is not created just to read it)."""
    value = ScoringCriteria.objects.filter(job=job).values_list('reject_below', flat=True).first()
    return DEFAULT_REJECT_BELOW if value is None else value


def _overridden_ids():
    """Candidates HR has already brought back from a cut-off rejection."""
    return (CandidateStatusHistory.objects
            .filter(new_status=STATUS.REJECTED, performed_by=PERFORMED_BY)
            .values('candidate_id'))


def qualifies(candidate, cutoff):
    return bool(
        cutoff
        and candidate.status == STATUS.OPEN
        and candidate.match_score is not None
        and candidate.match_score < cutoff
        and candidate.job_id
        and not _is_general(candidate.job)
        and not candidate.history.filter(new_status=STATUS.REJECTED, performed_by=PERFORMED_BY).exists())


def _reject(candidate, cutoff):
    from .services import change_status  # local: services imports models, keep this importable
    change_status(
        candidate, STATUS.REJECTED, performed_by=PERFORMED_BY, reject_reason=SCORE_CUTOFF,
        remarks=f'Auto-rejected: CV Score {candidate.match_score} is below the {cutoff} cut-off for this role.')


def apply_cutoff(candidate):
    """Reject this candidate if they fall under their role's cut-off.
    Returns True if they were rejected."""
    if not candidate.job_id:
        return False
    cutoff = cutoff_for(candidate.job)
    if not qualifies(candidate, cutoff):
        return False
    _reject(candidate, cutoff)
    return True


def below_cutoff(job, cutoff):
    """Open Applications on `job` that a cut-off of `cutoff` would reject."""
    if not cutoff or _is_general(job):
        return Candidate.objects.none()
    return (Candidate.objects
            .filter(job=job, status=STATUS.OPEN, match_score__isnull=False, match_score__lt=cutoff)
            .exclude(pk__in=_overridden_ids())
            .order_by('match_score', 'pk'))


def apply_cutoff_for_job(job, cutoff=None):
    """Reject every Open Applications candidate on `job` below `cutoff`
    (the role's saved cut-off when omitted). Returns how many."""
    if cutoff is None:
        cutoff = cutoff_for(job)
    rejected = 0
    for candidate in below_cutoff(job, cutoff):
        _reject(candidate, cutoff)
        rejected += 1
    return rejected
