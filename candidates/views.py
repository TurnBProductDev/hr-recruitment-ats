import base64
import json
import logging
import mimetypes
from urllib.parse import urlparse

import openpyxl
import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Case, CharField, Count, Exists, F, Max, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Concat, NullIf, Trim
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import content_disposition_header
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import DetailView, ListView, UpdateView

from interviews import calendar_sync
from interviews.models import Interview, InterviewReschedule, InterviewRequest
from jobs.models import Job

from . import (
    bulk, cv_extraction, cv_parser, cv_preview, cv_storage, duplicate_rule, education_level, email_log,
    match_scoring, reject_reasons, rejection_emails, score_cutoff, screening_questions, scoring, services,
)
from .forms import (
    BulkUploadForm,
    CandidateApplicationForm,
    CandidateNoteForm,
    CommunicationLogForm,
    EducationFormSet,
    ExperienceFormSet,
)
from .models import (
    CANONICAL_SOURCES,
    Attachment,
    CAREERS,
    BulkUploadBatch,
    BulkUploadItem,
    Candidate,
    CandidateStatusHistory,
    HOLD_STAGES,
    CommunicationLog,
    EmailLog,
    FUTURE_PROSPECT,
    Note,
    ScoringCriteria,
    hold_label,
)
from .permissions import (
    ALL_GROUPS, ANY_STAFF, HIRING_MANAGER, HR_ADMIN, RECRUITER, GroupRequiredMixin, is_interviewer_only,
)


logger = logging.getLogger(__name__)


def _is_ajax(request):
    return request.headers.get('X-Requested-With') == 'XMLHttpRequest'


# Every stage decision (advance, Hold, Reject, Blacklist, Move to Future,
# resume from Hold - one candidate or a ticked batch) must carry remarks, so
# the history always says why. Enforced in each view below, not just the page.
REMARKS_REQUIRED = 'Remarks are required for every stage decision.'


def _performed_by(request):
    """Free-text 'Done by' from the action form, defaulting to the logged-in user."""
    return (request.POST.get('performed_by', '').strip()
            or request.user.get_full_name() or request.user.get_username())

STATUS = Candidate.Status

# The Hiring block's 5 progressive stage cards on the candidate profile page.
# Each stage lists the decisions available while a candidate sits there - the
# url names are the existing per-stage CandidateStatusActionView endpoints
# (candidates/urls.py), reused as-is rather than adding a new action view.
STAGE_ORDER = [STATUS.OPEN, STATUS.SHORTLISTED, STATUS.ROUND1, STATUS.INTERVIEW, STATUS.FINAL_SELECTION]
TERMINAL_STATUSES = (STATUS.HIRED, STATUS.REJECTED, STATUS.BLACKLISTED)
# Targets that mean "the candidate passed this round" - used to settle a
# completed-but-undecided interview's result when the stage decision lands
# (see CandidateStatusActionView._settle_round_interview).
ADVANCE_STATUSES = (STATUS.INTERVIEW, STATUS.FINAL_SELECTION, STATUS.HIRED)

# Which Interview.RoundType values belong to "Round 1" vs "Round 2" of the
# Hiring block - mirrors dashboard/daily_view.py's NON_R1_ROUNDS split.
ROUND1_TYPES = (Interview.RoundType.ROUND1,)
ROUND2_TYPES = (Interview.RoundType.ROUND2, Interview.RoundType.TECHNICAL,
                Interview.RoundType.MANAGERIAL, Interview.RoundType.FINAL, Interview.RoundType.HR)
# Which round's interview should be settled (Pass/Fail) when the candidate is
# currently at that stage and a decision (Cleared/Reject/Blacklist) is made.
ROUND_INTERVIEW_TYPES = {STATUS.ROUND1: ROUND1_TYPES, STATUS.INTERVIEW: ROUND2_TYPES}

HIRING_STAGES = [
    {'key': 'open', 'status': STATUS.OPEN, 'label': 'CV Screening', 'short_label': 'CV Screening',
     'comm_channel': None, 'interview_rounds': (), 'actions': [
         {'url': 'candidate_shortlist', 'target': STATUS.SHORTLISTED, 'label': 'Qualified', 'tone': 'advance'},
         {'url': 'candidate_screening_hold', 'target': STATUS.SCREENING_HOLD, 'label': 'Hold', 'tone': 'hold'},
         {'url': 'candidate_reject', 'target': STATUS.REJECTED, 'label': 'Reject', 'tone': 'reject'},
         {'url': 'candidate_blacklist', 'target': STATUS.BLACKLISTED, 'label': 'Blacklist', 'tone': 'blacklist', 'require_reason': True},
     ]},
    {'key': 'shortlisted', 'status': STATUS.SHORTLISTED, 'label': 'Tele Screening', 'short_label': 'Tele Screening',
     'comm_channel': CommunicationLog.Channel.PHONE, 'interview_rounds': (), 'actions': [
         {'url': 'candidate_round1', 'target': STATUS.ROUND1, 'label': 'Shortlisted', 'tone': 'advance'},
         {'url': 'candidate_screening_hold', 'target': STATUS.SCREENING_HOLD, 'label': 'Hold', 'tone': 'hold'},
         {'url': 'candidate_reject', 'target': STATUS.REJECTED, 'label': 'Reject', 'tone': 'reject'},
         {'url': 'candidate_blacklist', 'target': STATUS.BLACKLISTED, 'label': 'Blacklist', 'tone': 'blacklist', 'require_reason': True},
     ]},
    {'key': 'round1', 'status': STATUS.ROUND1, 'label': 'Round 1', 'short_label': 'Round 1',
     'schedule_label': 'Round 1 Schedule', 'decision_label': 'Round 1',
     'comm_channel': CommunicationLog.Channel.INTERVIEW, 'interview_rounds': ROUND1_TYPES, 'actions': [
         {'url': 'candidate_interview_stage', 'target': STATUS.INTERVIEW, 'label': 'Cleared', 'tone': 'advance'},
         {'url': 'candidate_screening_hold', 'target': STATUS.SCREENING_HOLD, 'label': 'Hold', 'tone': 'hold'},
         {'url': 'candidate_reject', 'target': STATUS.REJECTED, 'label': 'Reject', 'tone': 'reject'},
     ]},
    {'key': 'round2', 'status': STATUS.INTERVIEW, 'label': 'Round 2', 'short_label': 'Round 2',
     'schedule_label': 'Round 2 Schedule', 'decision_label': 'Round 2',
     'comm_channel': CommunicationLog.Channel.INTERVIEW, 'interview_rounds': ROUND2_TYPES, 'actions': [
         {'url': 'candidate_final_selection', 'target': STATUS.FINAL_SELECTION, 'label': 'Cleared', 'tone': 'advance'},
         {'url': 'candidate_screening_hold', 'target': STATUS.SCREENING_HOLD, 'label': 'Hold', 'tone': 'hold'},
         {'url': 'candidate_reject', 'target': STATUS.REJECTED, 'label': 'Reject', 'tone': 'reject'},
     ]},
    {'key': 'final', 'status': STATUS.FINAL_SELECTION, 'label': 'Final Decision', 'short_label': 'Final Decision',
     'comm_channel': None, 'interview_rounds': (), 'actions': [
         {'url': 'candidate_hire', 'target': STATUS.HIRED, 'label': 'Hire', 'tone': 'advance'},
         {'url': 'candidate_screening_hold', 'target': STATUS.SCREENING_HOLD, 'label': 'Hold', 'tone': 'hold'},
         {'url': 'candidate_reject', 'target': STATUS.REJECTED, 'label': 'Reject', 'tone': 'reject'},
     ]},
]

# Stage Dates (SLA) tracker labels - named after the decision that produced
# each status, not the status's own name, so the tracker reads as a story
# ("Qualified" -> "Shortlisted" -> "Round 1 Cleared") rather than a bare
# repeat of the Hiring block's stage names. See CandidateTimelineView.
SLA_ARRIVAL_LABELS = {
    STATUS.SHORTLISTED: 'Qualified',
    STATUS.ROUND1: 'Shortlisted',
    STATUS.INTERVIEW: 'Round 1 Cleared',
    STATUS.FINAL_SELECTION: 'Final Decision',
}


# Another application that is still being worked on (or ended in a hire), so
# whoever handles this one should know - see _other_applications.
CLOSED_APPLICATION_STATUSES = (STATUS.REJECTED, STATUS.BLACKLISTED)
# Rejections that only mean "this was a repeat copy" (the Duplicate Check /
# Blacklist Check auto-rejects, or HR picking Duplicate by hand). Listing them
# would make HR think the person was turned down before, so they're left out.
COPY_REJECT_REASONS = (reject_reasons.DUPLICATE, reject_reasons.BLACKLISTED_EARLIER)


def _other_applications(candidate):
    """The same person's other applications (same email, any role), newest
    first, for the note at the top of the candidate page - so the people
    handling two different roles each see that the candidate is also in
    process for the other one. Duplicate copies rejected as such are skipped."""
    if not (candidate.email or '').strip():
        return []
    latest_reason = (CandidateStatusHistory.objects
                     .filter(candidate=OuterRef('pk'), is_undone=False)
                     .order_by('-changed_at', '-pk').values('reject_reason')[:1])
    others = (Candidate.objects.filter(email__iexact=candidate.email.strip())
              .exclude(pk=candidate.pk)
              # Coalesce: a rejection with no reason gives NULL, and NULL in
              # the exclude below would hide the row instead of keeping it.
              .annotate(latest_reject_reason=Coalesce(Subquery(latest_reason), Value('')))
              .exclude(status=STATUS.REJECTED, latest_reject_reason__in=COPY_REJECT_REASONS)
              .select_related('job').order_by('-created_at', '-pk'))
    return [{
        'candidate': other,
        'role': (other.job.title if other.job else '') or other.role_applied or 'General Application',
        'status_label': other.status_label,
        'active': other.status not in CLOSED_APPLICATION_STATUSES,
    } for other in others]


def _build_hiring_stages(candidate, history):
    """Render data for the Hiring block's 5 stage cards: which stage is
    active, which are done (with their decision reconstructed from history),
    and which are still locked ahead. `history` must already be a list/qs
    fully evaluated (it's walked more than once)."""
    labels = dict(Candidate.Status.choices)
    # Undone transitions stay on the Activity History feed (the caller's own
    # `history` list is untouched) but must not count here - otherwise a
    # reverted "Cleared"/etc. would keep showing as this stage's decision.
    history = sorted((h for h in history if not h.is_undone), key=lambda h: (h.changed_at, h.id))

    if candidate.status == STATUS.SCREENING_HOLD:
        lookup_status = candidate.hold_from_status or STATUS.OPEN
    else:
        lookup_status = candidate.status
    try:
        active_index = STAGE_ORDER.index(lookup_status)
    except ValueError:
        active_index = None  # terminal: Hired / Rejected / Blacklisted

    def entered_row(stage_status):
        return next((h for h in history if h.new_status == stage_status), None)

    reached = [i for i, s in enumerate(HIRING_STAGES) if entered_row(s['status']) is not None]
    max_reached = max(reached) if reached else -1

    def decision_after(stage_status, since_row):
        """The history row that moved the candidate off `stage_status` for
        good: the next real stage or any terminal status, whichever comes
        first after they entered it. A Hold taken at this stage is skipped
        over (its own row lands here as SCREENING_HOLD, not a target) so the
        eventual resume-and-advance/reject row is what's reported."""
        idx = STAGE_ORDER.index(stage_status)
        targets = set(TERMINAL_STATUSES)
        if idx + 1 < len(STAGE_ORDER):
            targets.add(STAGE_ORDER[idx + 1])
        since = since_row.changed_at if since_row else None
        for h in history:
            if since is not None and h.changed_at <= since:
                continue
            if h.new_status in targets:
                return h
        return None

    stages = []
    for i, stage in enumerate(HIRING_STAGES):
        entry = dict(stage)
        if active_index is not None:
            is_done, is_active = i < active_index, i == active_index
        else:
            # No current stage (terminal candidate) - everything up to the
            # furthest stage ever reached is "done"; anything past where they
            # exited was never reached at all, so it stays locked.
            is_done, is_active = i <= max_reached, False
        entry.update(is_done=is_done, is_active=is_active,
                     is_locked=not is_done and not is_active, decision=None)
        entered = entered_row(stage['status'])
        entry['entered'] = entered
        if is_done:
            row = decision_after(stage['status'], entered)
            if row:
                action = next((a for a in stage['actions'] if a['target'] == row.new_status), None)
                entry['decision'] = {
                    'label': action['label'] if action else labels.get(row.new_status, row.new_status),
                    'tone': action['tone'] if action else 'advance',
                    'remarks': row.remarks, 'who': row.performed_by or row.changed_by, 'when': row.changed_at,
                    'reject_reason': row.reject_reason_label,
                }
        stages.append(entry)
    return stages, active_index


def _settle_round_interview(candidate, target_status):
    """The Round 1/Round 2 stage card's Cleared/Hold/Reject/Blacklist
    decides the candidate, but the interview that got them there might still
    be sitting unmarked - either "Done" (completed, no result yet - see
    interviews.views.InterviewMarkDoneView) or, if HR decided straight off
    the stage card without ever touching the interview itself, still
    Scheduled/Rescheduled. Either way, settle it to match now so it doesn't
    sit "Pending" (and, for the still-open case, cluttering the interviewer's
    Result Pending list) forever. Hold doesn't decide anything, so it's left
    alone. Shared by CandidateStatusActionView and CandidateSendRejectionView."""
    round_types = ROUND_INTERVIEW_TYPES.get(candidate.status)
    if not round_types or target_status == STATUS.SCREENING_HOLD:
        return
    interview = candidate.interviews.filter(
        round_type__in=round_types, result=Interview.Result.PENDING,
        status__in=(Interview.Status.COMPLETED, *Interview.OPEN_STATUSES),
    ).order_by('-scheduled_date').first()
    if not interview:
        return
    interview.result = Interview.Result.PASS_ if target_status in ADVANCE_STATUSES else Interview.Result.FAIL
    interview.status = Interview.Status.COMPLETED
    interview.save(update_fields=['result', 'status'])


def _auto_log_call_attended(candidate, source_status, message, user):
    """Tele Screening's Shortlist/Hold/Reject/Blacklist buttons double as
    logging the call as attended, instead of requiring a separate "Add Log"
    click first (see timeline.html's Phone Communication Log). `source_status`
    is the candidate's status *before* this action's transition, so a
    resumed Hold is attributed to the stage it was held from."""
    stage = next((s for s in HIRING_STAGES if s['status'] == source_status), None)
    if not stage or stage['comm_channel'] != CommunicationLog.Channel.PHONE:
        return
    CommunicationLog.objects.create(
        candidate=candidate, channel=CommunicationLog.Channel.PHONE,
        outcome=CommunicationLog.Outcome.ATTENDED, message=message or None, logged_by=user)


def _first_matching_history(history, predicate):
    """The earliest history row (oldest changed_at) matching predicate, or
    None. Used by the Stage Dates (SLA) tracker for one-off milestones -
    Future Prospect, a resumed Applied - that aren't a forward pipeline
    stage and so never come out of _build_hiring_stages's per-stage walk."""
    matches = [h for h in history if predicate(h)]
    return min(matches, key=lambda h: (h.changed_at, h.id)) if matches else None


def _insert_sla_checkpoint(stages, label, when, color=None):
    """Insert one checkpoint into the Stage Dates (SLA) tracker at the right
    chronological spot. The tracker is otherwise built stage-by-stage (not
    already date-sorted), so this finds the first already-dated entry that
    comes after `when` and inserts before it; undated/pending placeholders
    are skipped rather than reordered around."""
    entry = {'label': label, 'date': when}
    if color:
        entry['color'] = color
    idx = len(stages)
    for i, s in enumerate(stages):
        if s.get('date') is not None and s['date'] > when:
            idx = i
            break
    stages.insert(idx, entry)


REPOSITORY_TABS = [
    ('open', 'Open Applications', STATUS.OPEN),
    ('shortlisted', 'Qualified', STATUS.SHORTLISTED),
    ('round1', 'Round 1', STATUS.ROUND1),
    ('interview', 'Round 2', STATUS.INTERVIEW),
    ('final_selection', 'Final Selection', STATUS.FINAL_SELECTION),
    ('hired', 'Hired', STATUS.HIRED),
    ('rejected', 'Rejected', STATUS.REJECTED),
    ('blacklisted', 'Blacklisted', STATUS.BLACKLISTED),
    ('screening_hold', 'Hold', STATUS.SCREENING_HOLD),
]
HOLD_TAB = 'screening_hold'
TAB_STATUS_MAP = {key: status for key, _, status in REPOSITORY_TABS}
STATUS_TAB_MAP = {status: key for key, _, status in REPOSITORY_TABS}

# Candidate Repository's Score filter - non-overlapping bands over match_score
# (unscored candidates have match_score=None, which every lookup here excludes,
# so "no score selected" and "not yet scored" never get confused).
SCORE_BANDS = [
    ('lt20', 'Below 20', {'match_score__lt': 20}),
    ('20-50', '20 – 50', {'match_score__gte': 20, 'match_score__lte': 50}),
    ('50-80', '50 – 80', {'match_score__gt': 50, 'match_score__lte': 80}),
    ('gt80', 'Above 80', {'match_score__gt': 80}),
]
SCORE_BAND_FILTERS = {key: lookup for key, _, lookup in SCORE_BANDS}

# The Hold tab's "Hold Stage" filter: one option per named hold (see
# hold_label), as "<hold_from_status>" or, for Round 1/Round 2,
# "<hold_from_status>:<hold_kind>". Screening holds live on Future Prospects.
HOLD_STAGE_OPTIONS = [
    (STATUS.SHORTLISTED, None),
    (STATUS.ROUND1, Candidate.HoldKind.INTERVIEW), (STATUS.ROUND1, Candidate.HoldKind.RESULT),
    (STATUS.INTERVIEW, Candidate.HoldKind.INTERVIEW), (STATUS.INTERVIEW, Candidate.HoldKind.RESULT),
    (STATUS.FINAL_SELECTION, None),
]
HOLD_STAGE_FILTERS = [(f'{stage}:{kind}' if kind else stage, hold_label(stage, kind))
                      for stage, kind in HOLD_STAGE_OPTIONS]

# Tabs showing the Interviewer / Interview Score columns and Interviewer filter.
INTERVIEW_TABS = ('round1', 'interview', HOLD_TAB)
ROUND_TABS = ('round1', 'interview')
REJECTED_TAB = 'rejected'

# What the Rejected tab calls the stage someone was rejected at - the Hiring
# block's own stage names, not the raw status labels ("Tele Screening", not
# "Qualified").
REJECTION_STAGE_NAMES = {
    STATUS.OPEN: 'CV Screening', STATUS.SHORTLISTED: 'Tele Screening', STATUS.ROUND1: 'Round 1',
    STATUS.INTERVIEW: 'Round 2', STATUS.FINAL_SELECTION: 'Final Decision',
}


REJECTED_AT_FILTERS = (
    [(status, name) for status, name in REJECTION_STAGE_NAMES.items()]
    + [('HOLD:' + value, label) for value, label in HOLD_STAGE_FILTERS]
    + [('HOLD:' + STATUS.OPEN, 'Future Prospects')]
)
# Rejected tab's Reject Reason filter: rejections with no reason recorded
# (made before reasons existed, and not consolidated yet).
NO_REASON_FILTER = '__none__'
# Tabs where the Applied date range isn't offered (or applied).
NO_APPLIED_FILTER_TABS = (REJECTED_TAB, HOLD_TAB, 'round1', 'interview')


def _user_display_name(user_ref):
    """Subquery: full name of the user whose pk is `user_ref` (an OuterRef),
    falling back to their username - same as get_full_name() or username."""
    full = Trim(Concat('first_name', Value(' '), 'last_name', output_field=CharField()))
    return Subquery(get_user_model().objects.filter(pk=user_ref)
                    .annotate(display=Coalesce(NullIf(full, Value('')), 'username', output_field=CharField()))
                    .values('display')[:1])


def _with_interview_info(qs):
    """Annotate iv_interviewer_id / iv_interviewer / iv_score: the
    interviewer and score of the interview relevant to the row - the latest
    Round 1 interview for a Round 1 candidate (or a Round 1 hold), the latest
    Round 2 one for Round 2, the latest of any round otherwise. Before any
    interview is booked, the interviewer comes from the open allocation
    (InterviewRequest) instead, so a just-allocated candidate isn't blank."""
    def latest(model, field, round_types=None, extra=None):
        rows = model.objects.filter(candidate=OuterRef('pk'))
        if round_types is not None:
            rows = rows.filter(round_type__in=round_types)
        if extra:
            rows = rows.filter(**extra)
        return Subquery(rows.order_by('-pk').values(field)[:1])

    def per_stage(model, field, extra=None):
        r1 = latest(model, field, ROUND1_TYPES, extra)
        r2 = latest(model, field, ROUND2_TYPES, extra)
        return Case(
            When(Q(status=STATUS.ROUND1) | Q(status=STATUS.SCREENING_HOLD, hold_from_status=STATUS.ROUND1), then=r1),
            When(Q(status=STATUS.INTERVIEW) | Q(status=STATUS.SCREENING_HOLD, hold_from_status=STATUS.INTERVIEW),
                 then=r2),
            default=latest(model, field, None, extra))

    qs = qs.annotate(
        iv_interviewer_id=Coalesce(
            per_stage(Interview, 'interviewer_id'),
            per_stage(InterviewRequest, 'interviewer_id', {'status__in': InterviewRequest.OPEN_STATUSES})),
        iv_score=per_stage(Interview, 'score'),
    )
    return qs.annotate(iv_interviewer=_user_display_name(OuterRef('iv_interviewer_id')))


def _with_rejection_info(qs):
    """Annotate what the latest (not undone) Rejected history row says: the
    status the candidate was rejected from, its remarks, and - for a rejection
    taken while on Hold - which hold that was. See rejection_stage()."""
    rejected = (CandidateStatusHistory.objects
                .filter(candidate=OuterRef('pk'), new_status=STATUS.REJECTED, is_undone=False)
                .order_by('-changed_at', '-id'))
    held = (CandidateStatusHistory.objects
            .filter(candidate=OuterRef('pk'), new_status=STATUS.SCREENING_HOLD, is_undone=False)
            .order_by('-changed_at', '-id'))
    return qs.annotate(
        rej_from=Subquery(rejected.values('old_status')[:1]),
        rej_remarks=Subquery(rejected.values('remarks')[:1]),
        rej_reason=Subquery(rejected.values('reject_reason')[:1]),
        rej_at=Subquery(rejected.values('changed_at')[:1]),
        rej_reason_other=Subquery(rejected.values('reject_reason_other')[:1]),
        rej_hold_from=Subquery(held.values('old_status')[:1]),
        rej_hold_kind=Subquery(held.values('hold_kind')[:1]),
    )


def _with_previous_round_remarks(qs):
    """Round 2 list: annotate what was said when Round 1 was decided - the
    remark on the (latest, not undone) Round 1 -> Round 2 move, and the Round
    1 interview's own feedback. See previous_round_remarks()."""
    cleared = (CandidateStatusHistory.objects
               .filter(candidate=OuterRef('pk'), old_status=STATUS.ROUND1, new_status=STATUS.INTERVIEW,
                       is_undone=False)
               .order_by('-changed_at', '-id'))
    r1_interview = (Interview.objects
                    .filter(candidate=OuterRef('pk'), round_type__in=ROUND1_TYPES, status=Interview.Status.COMPLETED)
                    .order_by('-pk'))
    return qs.annotate(r1_remarks=Subquery(cleared.values('remarks')[:1]),
                       r1_feedback=Subquery(r1_interview.values('feedback')[:1]))


def previous_round_remarks(candidate):
    """The Round 1 decision remark, plus the interviewer's feedback when the
    remark doesn't already include it; '' when neither was recorded."""
    remarks = (getattr(candidate, 'r1_remarks', None) or '').strip()
    feedback = (getattr(candidate, 'r1_feedback', None) or '').strip()
    if feedback and feedback not in remarks:
        return f'{remarks} {feedback}'.strip()
    return remarks


def rejection_stage(candidate):
    """'Round 1', 'Tele Screening', 'Round 1 Interview Hold', ... for a row
    annotated by _with_rejection_info; '' when there's no record of it."""
    came_from = getattr(candidate, 'rej_from', None)
    if not came_from:
        return ''
    if came_from == STATUS.SCREENING_HOLD:
        if candidate.rej_hold_from == STATUS.OPEN:
            return 'Future Prospects'
        return hold_label(candidate.rej_hold_from, candidate.rej_hold_kind)
    return REJECTION_STAGE_NAMES.get(came_from) or dict(Candidate.Status.choices).get(came_from, came_from)


def _querystring_without_page(request):
    """The current filters as a query string, without `page` - none of the
    candidate list pages paginate any more (DataTables' own client-side
    search only ever covers whatever page loaded, which broke search - see
    git history), but this is still what the Export to Excel link on each
    one uses to carry the current filters over, so kept defensively in case
    pagination (with a `page` param) ever comes back on one of them."""
    params = request.GET.copy()
    params.pop('page', None)
    return params.urlencode()


LIST_URL_SESSION_KEY = 'last_candidate_list_url'


def _remember_list_url(request):
    """Record the candidate list the user is looking at (tab, filters, search and
    all) so that opening a candidate and then acting on them returns to exactly
    that list rather than a bare, unfiltered repository page."""
    request.session[LIST_URL_SESSION_KEY] = request.get_full_path()


def _remembered_list_url(request):
    return request.session.get(LIST_URL_SESSION_KEY) or ''


class RemembersListUrlMixin:
    """Mix into a candidate list page so it records itself as "where I was
    working"; candidate pages opened from here come back to it."""

    def get(self, request, *args, **kwargs):
        _remember_list_url(request)
        return super().get(request, *args, **kwargs)


def _repository_back_url(candidate, request=None):
    """Where "Back" goes from a candidate's own pages: the list the user came
    from, else the Candidate Repository on the tab this candidate sits in."""
    if request is not None:
        remembered = _remembered_list_url(request)
        if remembered:
            return remembered
    tab = STATUS_TAB_MAP.get(candidate.status, 'open')
    return f"{reverse('candidate_repository')}?tab={tab}"

# Readable titles for the dashboard funnel drill-downs (?flow=…)
FLOW_TITLES = {
    'all': 'All Candidates', 'open': 'Screening Pending', 'unfit': 'Unfit Resumes',
    'screened_out': 'Rejected at CV Screening',
    'ever_shortlisted': 'Screened & Qualified', 'call_pending': 'Yet to Call',
    'shortlisted_after_call': 'Shortlisted After Call', 'unable_to_connect': 'Unable to Connect',
    'call_decision_pending': 'Call — Decision Pending',
    'rejected_after_call': 'Rejected After Call',
    'r1_decision_pending': 'Round 1 — Decision Pending',
    'r2_decision_pending': 'Round 2 — Decision Pending',
    'r1_yet': 'Round 1 — Yet to Schedule', 'r1_cleared': 'Round 1 Cleared',
    'r1_scheduled': 'Round 1 Scheduled', 'r1_no_show': 'Round 1 — Not Turned Up',
    'rejected_after_round1': 'Rejected After Round 1',
    'r2_yet': 'Round 2 — Yet to Schedule', 'r2_cleared': 'Round 2 Cleared',
    'r2_scheduled': 'Round 2 Scheduled', 'r2_no_show': 'Round 2 — Not Turned Up',
    'rejected_after_round2': 'Rejected After Round 2',
    'on_hold': 'On Hold', 'hired': 'Hired', 'rejected': 'Rejected', 'blacklisted': 'Blacklisted',
    'rejected_after_final': 'Rejected After Final Round',
    'screening_hold': 'Hold', 'hold_before_shortlist': 'Future Prospects',
    'hold_before_round1': 'Hold (Before Round 1)', 'hold_before_round2': 'Hold (Before Round 2)',
    'hold_before_final': 'Hold (Before Final Decision)', 'hold_after_final': 'Hold (After Final Decision)',
}


class ApplicationCreateView(View):
    template_name = 'candidates/application_form.html'

    def get_job(self, job_code):
        return get_object_or_404(Job, job_code=job_code, status=Job.Status.OPEN, is_archived=False)

    def get(self, request, job_code):
        job = self.get_job(job_code)
        context = {
            'job': job,
            'form': CandidateApplicationForm(),
            'education_formset': EducationFormSet(prefix='edu'),
            'experience_formset': ExperienceFormSet(prefix='exp'),
        }
        return render(request, self.template_name, context)

    def post(self, request, job_code):
        job = self.get_job(job_code)
        form = CandidateApplicationForm(request.POST, request.FILES)
        education_formset = EducationFormSet(request.POST, prefix='edu')
        experience_formset = ExperienceFormSet(request.POST, prefix='exp')

        if form.is_valid() and education_formset.is_valid() and experience_formset.is_valid():
            candidate = form.save(commit=False)
            candidate.job = job
            # On the careers site the applicant picks the vacancy, so the position
            # they applied for is simply its title.
            candidate.role_applied = job.title
            # CAREERS (not 'Careers Portal') so this matches the Logic App intake proc
            candidate.source = candidate.source or CAREERS
            services.submit_application(candidate)

            education_formset.instance = candidate
            education_formset.save()
            experience_formset.instance = candidate
            experience_formset.save()

            return redirect('application_thank_you', candidate_code=candidate.candidate_code)

        return render(request, self.template_name, {
            'job': job,
            'form': form,
            'education_formset': education_formset,
            'experience_formset': experience_formset,
        })


class ApplicationThankYouView(DetailView):
    model = Candidate
    slug_field = 'candidate_code'
    slug_url_kwarg = 'candidate_code'
    context_object_name = 'candidate'
    template_name = 'candidates/thank_you.html'


# ---------------------------------------------------------------------------
# HR admin: Candidate Repository
# ---------------------------------------------------------------------------


class CandidateRepositoryListView(RemembersListUrlMixin, GroupRequiredMixin, ListView):
    model = Candidate
    template_name = 'candidates/repository.html'
    context_object_name = 'candidates'
    allowed_groups = ANY_STAFF

    def get_tab(self):
        return self.request.GET.get('tab', 'open')

    def _scope(self):
        # 'scoped' only appears once the filter form has actually been
        # submitted (it's a hidden field on it) - an unchecked checkbox isn't
        # sent at all, so that's indistinguishable from a fresh visit with no
        # query string otherwise. Every fresh arrival at the Repository
        # (nav link, a candidate page's Back link, ...) defaults to Open
        # vacancies only; explicitly unchecking it is still respected for
        # that request - same pattern as dashboard.views.HRDashboardView.
        if 'scoped' in self.request.GET:
            return self.request.GET.get('scope', '')
        return 'open'

    def _apply_flow(self, qs, flow):
        from .flows import flow_filter
        return flow_filter(qs, flow)

    def _filtered_queryset(self, applied_dates=True):
        """Candidates matching every filter that applies across tabs (vacancy,
        open-vacancies-only, source, CV score, applied date range, search) but not the
        tab/status itself. Shared by get_queryset() and the tab-pill counts,
        so switching a filter updates both the list and the counts together."""
        qs = Candidate.objects.all()

        job_id = self.request.GET.get('job')
        if job_id:
            qs = qs.filter(job_id=job_id)

        if self._scope() == 'open':
            qs = qs.filter(job__status=Job.Status.OPEN, job__is_archived=False)

        source = self.request.GET.get('source')
        if source:
            qs = qs.filter(source=source)

        score_band = SCORE_BAND_FILTERS.get(self.request.GET.get('score'))
        if score_band:
            qs = qs.filter(**score_band)

        date_from = self.request.GET.get('date_from') if applied_dates else None
        if date_from:
            qs = qs.filter(created_at__date__gte=date_from)
        date_to = self.request.GET.get('date_to') if applied_dates else None
        if date_to:
            qs = qs.filter(created_at__date__lte=date_to)

        q = self.request.GET.get('q')
        if q:
            qs = qs.filter(Q(full_name__icontains=q) | Q(email__icontains=q))

        return qs

    def selected_education(self):
        return [e for e in self.request.GET.getlist('edu') if e]

    def education_levels(self):
        """{candidate pk: education level} for everyone the list or the tab
        counts could show (candidates/education_level.py), once per request.
        Education isn't stored, so its filter is applied in Python."""
        if not hasattr(self, '_education_levels'):
            self._education_levels = education_level.levels_for(self._filtered_queryset(applied_dates=False))
        return self._education_levels

    def get_queryset(self):
        last_action = (CandidateStatusHistory.objects
                       .filter(candidate=OuterRef('pk')).order_by('-changed_at', '-id')
                       .values('changed_at')[:1])
        next_interview = (Interview.objects
                          .filter(candidate=OuterRef('pk')).order_by('-scheduled_date')
                          .values('scheduled_date')[:1])

        # The Round 1 / Round 2 tabs' "Round N Date" column: when that round's
        # latest (by pk - a reschedule rewrites the same row) not-cancelled
        # interview is/was booked for.
        def round_date(round_types):
            return Subquery(Interview.objects
                            .filter(candidate=OuterRef('pk'), round_type__in=round_types)
                            .exclude(status=Interview.Status.CANCELLED)
                            .order_by('-pk').values('scheduled_date')[:1])
        # 'reapply' = the same email exists on another candidate record.
        # 'reapply_same_role' = one of those other records is mapped to this
        # same vacancy - job=OuterRef('job') never matches when this row's
        # own job is NULL (General Application), which is what we want: two
        # General Application rows aren't "the same role" just because
        # neither has one.
        dup = Candidate.objects.filter(email=OuterRef('email')).exclude(pk=OuterRef('pk'))
        dup_same_role = dup.filter(job=OuterRef('job'))
        # 'called' = a phone call was already logged with an inconclusive outcome
        # (Unable to connect / Call back), so the candidate isn't a fresh, un-called one
        called = CommunicationLog.objects.filter(
            candidate=OuterRef('pk'), channel=CommunicationLog.Channel.PHONE,
            outcome__in=[CommunicationLog.Outcome.UNABLE, CommunicationLog.Outcome.CALLBACK])
        # Rejected/Hold don't offer the Applied range, so a date carried over
        # from another tab mustn't silently filter them either.
        applied_dates = self.request.GET.get('flow') or self.get_tab() not in NO_APPLIED_FILTER_TABS
        qs = (self._filtered_queryset(applied_dates=bool(applied_dates)).select_related('job')
              .annotate(last_action_at=Subquery(last_action),
                        interview_at=Subquery(next_interview),
                        round1_at=round_date(ROUND1_TYPES),
                        round2_at=round_date(ROUND2_TYPES),
                        reapply=Exists(dup),
                        reapply_same_role=Exists(dup_same_role),
                        called=Exists(called)))

        # A "flow" link (from the dashboard Overview) filters by a derived stage
        # set and overrides the normal current-status tab filter.
        flow = self.request.GET.get('flow')
        if flow:
            qs = self._apply_flow(qs, flow)
        else:
            status = TAB_STATUS_MAP.get(self.get_tab())
            if status is not None:
                qs = qs.filter(status=status)
                if self.get_tab() == HOLD_TAB:
                    # Future Prospects have their own page - see
                    # FutureProspectsListView. A plain Hold at CV screening
                    # stays here.
                    qs = qs.exclude(FUTURE_PROSPECT)

        # Status filter. On the Hold tab every row is the same stored status, so
        # what distinguishes them - and what the dropdown offers - is the stage
        # the hold was taken at ("Round 1 Hold").
        status_filter = self.request.GET.get('status')
        if status_filter:
            if self.get_tab() == HOLD_TAB and not flow:
                # "ROUND1:RESULT" = a Round 1 Interview Result Hold; a bare
                # stage matches every hold taken there.
                stage, _, kind = status_filter.partition(':')
                qs = qs.filter(hold_from_status=stage)
                if kind:
                    qs = qs.filter(hold_kind=kind)
            else:
                qs = qs.filter(status=status_filter)

        if self.get_tab() in INTERVIEW_TABS and not flow:
            qs = _with_interview_info(qs)
            interviewer = self.request.GET.get('interviewer')
            if interviewer:
                qs = qs.filter(iv_interviewer_id=interviewer)
            if self.get_tab() == 'interview':
                qs = _with_previous_round_remarks(qs)
        elif self.get_tab() == REJECTED_TAB and not flow:
            qs = _with_rejection_info(qs)
            rejected_at = self.request.GET.get('rejected_at', '')
            if rejected_at.startswith('HOLD:'):
                stage, _, kind = rejected_at[len('HOLD:'):].partition(':')
                qs = qs.filter(rej_from=STATUS.SCREENING_HOLD, rej_hold_from=stage)
                if kind:
                    qs = qs.filter(rej_hold_kind=kind)
            elif rejected_at:
                qs = qs.filter(rej_from=rejected_at)
            reject_reason = self.request.GET.get('reject_reason', '')
            if reject_reason == NO_REASON_FILTER:
                qs = qs.filter(Q(rej_reason__isnull=True) | Q(rej_reason=''))
            elif reject_reason:
                qs = qs.filter(rej_reason=reject_reason)

        # Tab-specific switches: hide reapplicants (Open list) / hide already-called (Shortlisted)
        if self.request.GET.get('hide_reapply'):
            # One row per applicant: hide an application only when the same
            # email has a NEWER application in this same list (same status),
            # so the latest one stays - filtering on `reapply` itself hid
            # every one of them, since all copies carry that flag. Blank
            # emails never count as the same person.
            newer_here = (Candidate.objects
                          .filter(email=OuterRef('email'), status=OuterRef('status'))
                          .exclude(email='')
                          .filter(Q(created_at__gt=OuterRef('created_at'))
                                  | Q(created_at=OuterRef('created_at'), pk__gt=OuterRef('pk'))))
            qs = qs.exclude(Exists(newer_here))
        if self.request.GET.get('hide_called'):
            qs = qs.filter(called=False)

        # A list from here on, which ListView and the Excel export both take.
        levels = self.education_levels()
        wanted = set(self.selected_education())
        rows = []
        # The Education dropdown's counts: this tab's list under every other
        # filter, before the Education filter itself - so "Btech+MBA (3)"
        # means 3 rows will show here.
        self.education_counts = {}
        for c in qs:
            c.education_level = levels.get(c.pk, education_level.NOT_CAPTURED)
            self.education_counts[c.education_level] = self.education_counts.get(c.education_level, 0) + 1
            if not wanted or c.education_level in wanted:
                rows.append(c)
        return rows

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # A flow view isn't a single status, so don't highlight/act on a tab.
        ctx['tab'] = 'all' if self.request.GET.get('flow') else self.get_tab()
        ctx['flow'] = self.request.GET.get('flow', '')
        ctx['flow_title'] = FLOW_TITLES.get(ctx['flow'])
        ctx['tabs'] = REPOSITORY_TABS
        # Counts for the tab pills - per status, under the vacancy/source/date/search
        # filters currently applied (but not the tab or its own status/hide switches,
        # so every pill stays comparable to the others). Held-before-screening
        # candidates are excluded here too - see FutureProspectsListView - so
        # the Hold pill (and the repository's total) matches what the Hold tab
        # actually lists.
        counted = self._filtered_queryset().exclude(FUTURE_PROSPECT)
        wanted = set(self.selected_education())
        if wanted:  # the Education filter applies to the counts too
            levels = self.education_levels()
            ctx['tab_counts'] = {}
            for pk, status in counted.values_list('id', 'status'):
                if levels.get(pk, education_level.NOT_CAPTURED) in wanted:
                    ctx['tab_counts'][status] = ctx['tab_counts'].get(status, 0) + 1
        else:
            ctx['tab_counts'] = {row['status']: row['n'] for row in
                                counted.values('status').annotate(n=Count('id'))}
        ctx['total_candidates'] = sum(ctx['tab_counts'].values())
        ctx['awaiting_count'] = ctx['tab_counts'].get(STATUS.OPEN, 0)
        scope = self._scope()
        job_list = Job.objects.all().order_by('title')
        if scope == 'open':
            job_list = job_list.filter(status=Job.Status.OPEN, is_archived=False)
        ctx['jobs'] = job_list
        ctx['scope'] = scope
        level_counts = getattr(self, 'education_counts', {})
        # Levels picked earlier stay listed (with 0) so they can be unticked.
        ctx['education_options'] = [{'level': level, 'n': level_counts.get(level, 0)}
                                    for level in education_level.LEVELS
                                    if level_counts.get(level) or level in self.selected_education()]
        ctx['selected_education'] = self.selected_education()
        ctx['sources'] = (Candidate.objects.exclude(source__isnull=True).exclude(source='')
                          .values_list('source', flat=True).distinct().order_by('source'))
        # Bulk Mapping: Open and Qualified tabs (only those two statuses can be mapped).
        ctx['show_bulk_map'] = ctx['tab'] in ('open', 'shortlisted')
        if ctx['show_bulk_map']:
            ctx['filtered_ids'] = [c.pk for c in ctx['candidates']]
            ctx['map_job_options'] = (Job.objects.filter(status=Job.Status.OPEN, is_archived=False)
                                      .exclude(title__iexact=GENERAL_APPLICATION).order_by('title'))
        ctx['score_bands'] = SCORE_BANDS
        ctx['score'] = self.request.GET.get('score', '')
        # The Hold tab lists one stored status, so it offers the named holds
        # instead; every other tab offers the pipeline statuses.
        if ctx['tab'] == HOLD_TAB:
            # Screening-stage holds live on Future Prospects now, not this tab.
            ctx['status_options'] = HOLD_STAGE_FILTERS
        else:
            ctx['status_options'] = list(Candidate.Status.choices)
        ctx['status_filter'] = self.request.GET.get('status', '')
        ctx['show_interview_cols'] = ctx['tab'] in INTERVIEW_TABS
        ctx['show_rejection_cols'] = ctx['tab'] == REJECTED_TAB
        ctx['show_applied_filter'] = ctx['tab'] not in NO_APPLIED_FILTER_TABS
        # Round 1/Round 2 lists are about the interview, not the application -
        # no Applied column; their Interview Score is shown on the candidate's
        # own Round card instead (the Hold list keeps both).
        ctx['show_applied_col'] = ctx['tab'] not in ROUND_TABS
        ctx['show_interview_score'] = ctx['tab'] == HOLD_TAB
        ctx['show_previous_round_remarks'] = ctx['tab'] == 'interview' and not ctx['flow']
        if ctx['show_previous_round_remarks']:
            for c in ctx['candidates']:
                c.previous_round_remarks = previous_round_remarks(c)
        if ctx['show_rejection_cols']:
            ctx['rejected_at_options'] = REJECTED_AT_FILTERS
            ctx['rejected_at_filter'] = self.request.GET.get('rejected_at', '')
            ctx['reject_reason_options'] = reject_reasons.ALL_CHOICES + [(NO_REASON_FILTER, 'Not recorded')]
            ctx['reject_reason_filter'] = self.request.GET.get('reject_reason', '')
        if ctx['show_interview_cols']:
            # Anyone who has interviewed, or been allocated to interview, a candidate.
            ids = (set(Interview.objects.exclude(interviewer=None).values_list('interviewer_id', flat=True))
                   | set(InterviewRequest.objects.values_list('interviewer_id', flat=True)))
            ctx['interviewer_options'] = sorted(
                ((u.pk, u.get_full_name() or u.get_username()) for u in get_user_model().objects.filter(pk__in=ids)),
                key=lambda o: o[1].lower())
            ctx['interviewer_filter'] = self.request.GET.get('interviewer', '')
        if ctx['show_rejection_cols']:
            for c in ctx['candidates']:
                c.rejection_stage = rejection_stage(c)
                c.reject_reason_label = reject_reasons.label(c.rej_reason, c.rej_reason_other)
        # every current filter except the tab, so switching tabs keeps the vacancy/scope/search
        # (the tab-specific switches are dropped so they reset when you leave their tab;
        # so is the status, which means a different thing on the Hold tab)
        params = self.request.GET.copy()
        for key in ('tab', 'hide_reapply', 'hide_called', 'status', 'interviewer', 'rejected_at', 'reject_reason'):
            params.pop(key, None)
        ctx['preserved_qs'] = params.urlencode()
        ctx['querystring'] = _querystring_without_page(self.request)
        u = self.request.user
        ctx['is_hr_admin'] = u.is_superuser or u.groups.filter(name=HR_ADMIN).exists()
        return ctx


class AllCandidatesListView(RemembersListUrlMixin, GroupRequiredMixin, ListView):
    """Flat, full list of every candidate — Name, Email, Job, Status, View —
    reached from the 'Candidate Repository' heading and exportable to Excel."""
    model = Candidate
    template_name = 'candidates/all_candidates.html'
    context_object_name = 'candidates'
    allowed_groups = ANY_STAFF

    def get_queryset(self):
        return Candidate.objects.select_related('job').order_by('full_name')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['querystring'] = _querystring_without_page(self.request)
        return ctx


GENERAL_APPLICATION = 'General Application'
# Filter value for candidates whose applied position was never captured.
NO_ROLE = '__none__'


class GeneralApplicationsListView(RemembersListUrlMixin, GroupRequiredMixin, ListView):
    """Everyone filed under the "General Application" vacancy - i.e. the intake
    couldn't match the position they asked for to an open vacancy - shown with the
    position they actually applied for and their education level
    (candidates/education_level.py), filterable by both, and mappable in bulk
    to an open vacancy (CandidateBulkMapView). No Status column: everyone
    here is Open."""
    model = Candidate
    template_name = 'candidates/general_applications.html'
    context_object_name = 'candidates'
    allowed_groups = ANY_STAFF

    def base_queryset(self):
        return (Candidate.objects.select_related('job')
                .filter(job__title__iexact=GENERAL_APPLICATION))

    def selected_roles(self):
        return [r for r in self.request.GET.getlist('role') if r]

    def selected_education(self):
        return [e for e in self.request.GET.getlist('edu') if e]

    def education_levels(self):
        """{candidate pk: education level} for everyone in General Application,
        worked out once per request."""
        if not hasattr(self, '_education_levels'):
            self._education_levels = education_level.levels_for(
                Candidate.objects.filter(job__title__iexact=GENERAL_APPLICATION))
        return self._education_levels

    def get_queryset(self):
        qs = self.base_queryset()

        roles = self.selected_roles()
        if roles:
            condition = Q(role_applied__in=[r for r in roles if r != NO_ROLE])
            if NO_ROLE in roles:
                condition |= Q(role_applied__isnull=True) | Q(role_applied='')
            qs = qs.filter(condition)

        q = self.request.GET.get('q')
        if q:
            qs = qs.filter(Q(full_name__icontains=q) | Q(email__icontains=q)
                           | Q(role_applied__icontains=q))

        # Education is worked out in Python (not stored), so filter here: a
        # list, which ListView and the Excel export both take as it is.
        levels = self.education_levels()
        wanted = set(self.selected_education())
        rows = []
        # The Education dropdown's counts: the list under the Applied Position
        # and search filters, before the Education filter itself - so each
        # number is how many rows that option will show.
        self.education_counts = {}
        for c in qs.defer('cv_text').order_by('-created_at'):
            c.education_level = levels.get(c.pk, education_level.NOT_CAPTURED)
            self.education_counts[c.education_level] = self.education_counts.get(c.education_level, 0) + 1
            if not wanted or c.education_level in wanted:
                rows.append(c)
        return rows

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        base = self.base_queryset()
        ctx['role_options'] = (base.exclude(role_applied__isnull=True).exclude(role_applied='')
                               .values('role_applied').annotate(n=Count('id'))
                               .order_by('role_applied'))
        ctx['no_role_count'] = base.filter(Q(role_applied__isnull=True) | Q(role_applied='')).count()
        ctx['no_role_value'] = NO_ROLE
        ctx['selected_roles'] = self.selected_roles()
        counts = getattr(self, 'education_counts', {})
        # Levels picked earlier stay listed (with 0) so they can be unticked.
        ctx['education_options'] = [{'level': level, 'n': counts.get(level, 0)}
                                    for level in education_level.LEVELS
                                    if counts.get(level) or level in self.selected_education()]
        ctx['selected_education'] = self.selected_education()
        ctx['q'] = self.request.GET.get('q', '')
        ctx['total'] = base.count()
        ctx['querystring'] = _querystring_without_page(self.request)
        ctx['filtered_ids'] = [c.pk for c in ctx['candidates']]
        ctx['map_job_options'] = (Job.objects.filter(status=Job.Status.OPEN)
                                  .exclude(title__iexact=GENERAL_APPLICATION).order_by('title'))
        u = self.request.user
        ctx['is_hr_admin'] = u.is_superuser or u.groups.filter(name=HR_ADMIN).exists()
        return ctx


TYPED_ROLE_PREFIX = 'text:'  # Future Prospects' role filter value prefix for a typed "Other" role


class FutureProspectsListView(RemembersListUrlMixin, GroupRequiredMixin, ListView):
    """Candidates shelved for future openings (Move to Future Prospects, or
    their vacancy was closed) - kept as a pool to revisit rather than counted
    as an active application. A plain Hold at CV screening is not listed
    here; it is on the Repository's Hold tab. Everyone here also counts as "Rejected" for this vacancy in
    the dashboard's Summary/Overview tabs - see dashboard.views.INITIAL_HOLD."""
    model = Candidate
    template_name = 'candidates/future_prospects.html'
    context_object_name = 'candidates'
    allowed_groups = ANY_STAFF

    def base_queryset(self):
        return Candidate.objects.select_related('job', 'suggested_role').filter(FUTURE_PROSPECT)

    def get_queryset(self):
        last_hold = (CandidateStatusHistory.objects
                     .filter(candidate=OuterRef('pk'), new_status=STATUS.SCREENING_HOLD)
                     .order_by('-changed_at').values('changed_at')[:1])
        hold_reason = (CandidateStatusHistory.objects
                       .filter(candidate=OuterRef('pk'), new_status=STATUS.SCREENING_HOLD)
                       .order_by('-changed_at').values('remarks')[:1])
        qs = self.base_queryset().annotate(held_at=Subquery(last_hold), hold_reason=Subquery(hold_reason))

        q = self.request.GET.get('q')
        if q:
            qs = qs.filter(Q(full_name__icontains=q) | Q(email__icontains=q))
        role = self.request.GET.get('role', '')
        if role.startswith(TYPED_ROLE_PREFIX):
            qs = qs.filter(suggested_role_text=role[len(TYPED_ROLE_PREFIX):])
        elif role:
            qs = qs.filter(suggested_role_id=role)

        # Education isn't stored (candidates/education_level.py), so it's
        # filtered in Python: a list, which ListView and the export both take.
        levels = self.education_levels()
        wanted = set(self.selected_education())
        rows = []
        # The Education dropdown's counts: the list under the Suggested Role
        # and search filters, before the Education filter itself.
        self.education_counts = {}
        for c in qs.order_by('-held_at'):
            c.education_level = levels.get(c.pk, education_level.NOT_CAPTURED)
            self.education_counts[c.education_level] = self.education_counts.get(c.education_level, 0) + 1
            if not wanted or c.education_level in wanted:
                rows.append(c)
        return rows

    def selected_education(self):
        return [e for e in self.request.GET.getlist('edu') if e]

    def education_levels(self):
        if not hasattr(self, '_education_levels'):
            self._education_levels = education_level.levels_for(self.base_queryset())
        return self._education_levels

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['q'] = self.request.GET.get('q', '')
        ctx['selected_role'] = self.request.GET.get('role', '')
        ctx['role_options'] = Job.objects.exclude(title__iexact=GENERAL_APPLICATION).order_by('title')
        # Roles typed into Move to Future's "Other" - filterable too, as
        # role=text:<typed value> (see get_queryset).
        ctx['typed_role_options'] = sorted(set(
            self.base_queryset().exclude(suggested_role_text='').values_list('suggested_role_text', flat=True)))
        ctx['typed_role_prefix'] = TYPED_ROLE_PREFIX
        level_counts = getattr(self, 'education_counts', {})
        # Levels picked earlier stay listed (with 0) so they can be unticked.
        ctx['education_options'] = [{'level': level, 'n': level_counts.get(level, 0)}
                                    for level in education_level.LEVELS
                                    if level_counts.get(level) or level in self.selected_education()]
        ctx['selected_education'] = self.selected_education()
        ctx['total'] = self.base_queryset().count()
        ctx['querystring'] = _querystring_without_page(self.request)
        u = self.request.user
        ctx['is_hr_admin'] = u.is_superuser or u.groups.filter(name=HR_ADMIN).exists()
        return ctx


class _ExcelExportMixin:
    """GET returns an .xlsx of every row `list_view_class`'s own
    get_queryset() matches under the request's current filters - built by
    instantiating that ListView and calling get_queryset() directly, which
    never applies pagination (only ListView.get()/paginate_queryset() does).
    Export to Excel must cover the whole filtered list, independent of how
    many pages the on-screen table is split into (see
    CANDIDATE_LIST_PAGE_SIZE)."""
    list_view_class = None
    filename = 'export.xlsx'
    columns = ()  # (header, attribute name or callable(obj) -> value)

    def get(self, request, *args, **kwargs):
        source = self.list_view_class()
        source.request = request
        source.args = args
        source.kwargs = kwargs
        queryset = source.get_queryset()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append([header for header, _ in self.columns])
        for obj in queryset:
            row = []
            for _, getter in self.columns:
                value = getter(obj) if callable(getter) else getattr(obj, getter, '')
                row.append('' if value is None else str(value))
            ws.append(row)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{self.filename}"'
        wb.save(response)
        return response


class CandidateRepositoryExportView(GroupRequiredMixin, _ExcelExportMixin, View):
    allowed_groups = ANY_STAFF
    list_view_class = CandidateRepositoryListView
    filename = 'candidate_repository.xlsx'
    columns = (
        ('Name', 'full_name'), ('Email', 'email'), ('Candidate Code', 'candidate_code'),
        ('Role', lambda c: c.job.title if c.job else ''),
        ('CV Score', lambda c: c.match_score if c.match_score is not None else ''),
        ('Experience (yrs)', 'total_experience_years'),
        ('Education', 'education_level'),
        ('Applied', lambda c: c.created_at.strftime('%Y-%m-%d') if c.created_at else ''),
        ('Round 1 Date', lambda c: (timezone.localtime(c.round1_at).strftime('%Y-%m-%d %H:%M')
                                    if c.round1_at else '')),
        ('Round 2 Date', lambda c: (timezone.localtime(c.round2_at).strftime('%Y-%m-%d %H:%M')
                                    if c.round2_at else '')),
        ('Interviewer', lambda c: getattr(c, 'iv_interviewer', None) or ''),
        ('Interview Score (/10)', lambda c: getattr(c, 'iv_score', None)),
        ('Previous Round Remarks', previous_round_remarks),
        ('Rejected At', rejection_stage),
        ('Reject Reason', lambda c: reject_reasons.label(getattr(c, 'rej_reason', None),
                                                         getattr(c, 'rej_reason_other', None))),
        ('Rejection Remarks', lambda c: getattr(c, 'rej_remarks', None) or ''),
        ('Status', 'status_label'),
    )


class AllCandidatesExportView(GroupRequiredMixin, _ExcelExportMixin, View):
    allowed_groups = ANY_STAFF
    list_view_class = AllCandidatesListView
    filename = 'all_candidates.xlsx'
    columns = (
        ('Name', 'full_name'), ('Email', 'email'),
        ('Job', lambda c: c.job.title if c.job else ''), ('Status', 'status_label'),
    )


class GeneralApplicationsExportView(GroupRequiredMixin, _ExcelExportMixin, View):
    allowed_groups = ANY_STAFF
    list_view_class = GeneralApplicationsListView
    filename = 'general_applications.xlsx'
    columns = (
        ('Name', 'full_name'), ('Email', 'email'), ('Candidate Code', 'candidate_code'),
        ('Applied Position', lambda c: c.role_applied or 'Not captured'),
        ('Education', 'education_level'),
        ('Source', lambda c: c.source or ''),
        ('Applied', lambda c: c.created_at.strftime('%Y-%m-%d') if c.created_at else ''),
    )


class FutureProspectsExportView(GroupRequiredMixin, _ExcelExportMixin, View):
    allowed_groups = ANY_STAFF
    list_view_class = FutureProspectsListView
    filename = 'future_prospects.xlsx'
    columns = (
        ('Name', 'full_name'), ('Email', 'email'), ('Candidate Code', 'candidate_code'),
        ('Role', lambda c: c.job.title if c.job else ''),
        ('Education', 'education_level'),
        ('Held At', lambda c: c.held_at.strftime('%Y-%m-%d') if c.held_at else ''),
        ('Hold Reason', lambda c: c.hold_reason or ''),
        ('Suggested Role', lambda c: (c.suggested_role.title if c.suggested_role
                                      else c.suggested_role_text or c.role_applied or '')),
    )


class CandidateTimelineView(GroupRequiredMixin, DetailView):
    model = Candidate
    template_name = 'candidates/timeline.html'
    context_object_name = 'candidate'
    allowed_groups = ANY_STAFF

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        candidate = self.object
        ctx['back_url'] = _repository_back_url(candidate, self.request)
        ctx['back_label'] = 'Back to Candidates'
        ctx['breadcrumb_current'] = candidate.full_name
        ctx['history'] = candidate.history.select_related('changed_by').all()
        ctx['notes'] = candidate.notes.select_related('author').all()
        ctx['communication_logs'] = candidate.communication_logs.select_related('logged_by').all()
        ctx['attachments'] = candidate.attachments.all()
        ctx['offers'] = candidate.offers.all()
        ctx['interviews'] = candidate.interviews.select_related('interviewer').all()
        ctx['interview_requests'] = (
            candidate.interview_requests.filter(status__in=InterviewRequest.OPEN_STATUSES)
            .select_related('interviewer', 'candidate_selected_slot').prefetch_related('slots'))
        ctx['note_form'] = CandidateNoteForm()
        # "Rejection email: Sent / Not sent / Failed" bar with Send/Resend/Retry,
        # and a warning for any upcoming interview whose invitation failed.
        ctx['rejection_email'] = email_log.rejection_state(candidate)
        ctx['failed_invites'] = email_log.failed_invites(candidate)

        # Unified activity feed: every action (status changes, notes, calls,
        # interviews, offers) in one chronological list with remarks.
        labels = dict(Candidate.Status.choices)
        # A hold is named after the stage it was taken at ("Interview Hold"), so
        # walk history oldest-first to note which stage each hold came from -
        # a row that *leaves* a hold has to name it the same way it was entered.
        held_from, hold_source = ('', None), {}
        for h in sorted(ctx['history'], key=lambda h: (h.changed_at, h.id)):
            hold_source[h.id] = held_from
            if h.new_status == STATUS.SCREENING_HOLD:
                held_from = (h.old_status, h.hold_kind)

        def status_label(status, came_from='', kind=None):
            if status == STATUS.SCREENING_HOLD:
                return hold_label(came_from, kind)
            return labels.get(status, status)

        events = []
        for h in ctx['history']:
            was = status_label(h.old_status, *hold_source[h.id]) if h.old_status else '—'
            title = f"Status: {was} → {status_label(h.new_status, h.old_status, h.hold_kind)}"
            if h.reject_reason:
                title += f' · Reason: {h.reject_reason_label}'
            if h.is_undone:
                title += ' (Undone)'
            events.append({
                'when': h.changed_at, 'icon': 'arrow-counterclockwise' if h.is_undone else 'arrow-right-circle',
                'title': title,
                'detail': h.remarks, 'who': h.performed_by or h.changed_by})
        for n in ctx['notes']:
            events.append({'when': n.created_at, 'icon': 'sticky',
                           'title': 'Note added', 'detail': n.text, 'who': n.author})
        for l in ctx['communication_logs']:
            title = l.get_channel_display() + (f": {l.subject}" if l.subject else " logged")
            events.append({'when': l.logged_at, 'icon': 'telephone',
                           'title': title, 'detail': l.message, 'who': l.logged_by})
        for i in ctx['interviews']:
            events.append({
                'when': i.scheduled_date, 'icon': 'calendar-event',
                'title': f"{i.get_round_type_display()} interview — {i.get_status_display()} / {i.get_result_display()}",
                'detail': i.feedback, 'who': i.interviewer or i.created_by})
        # Rescheduling rewrites the interview row, so the trail of what moved
        # lives in these rows rather than in the interview itself.
        reschedules = (InterviewReschedule.objects.filter(interview__candidate=candidate)
                       .select_related('interview', 'previous_interviewer',
                                       'new_interviewer', 'changed_by'))
        for r in reschedules:
            events.append({
                'when': r.changed_at, 'icon': 'calendar-event',
                'title': f"{r.interview.get_round_type_display()} interview rescheduled",
                'detail': r.summary, 'who': r.changed_by})
        for o in ctx['offers']:
            events.append({'when': o.sent_at or o.created_at, 'icon': 'file-earmark-text',
                           'title': f"Offer {o.get_status_display()}", 'detail': None, 'who': o.created_by})
        events.sort(key=lambda e: e['when'], reverse=True)
        ctx['activity'] = events

        # Most recent status change, shown above the Update Status form so HR can
        # see the current state and who set it (history is ordered -changed_at).
        # Skips undone rows - one of those no longer reflects candidate.status.
        last = next((h for h in ctx['history'] if not h.is_undone), None)
        ctx['last_status'] = last
        ctx['last_status_label'] = status_label(last.new_status, last.old_status, last.hold_kind) if last else ''

        u = self.request.user
        ctx['is_hr_admin'] = u.is_superuser or u.groups.filter(name=HR_ADMIN).exists()
        ctx['can_revert'] = ctx['is_hr_admin'] or u.groups.filter(name__in=(RECRUITER, HIRING_MANAGER)).exists()
        ctx['all_jobs'] = Job.objects.all().order_by('title')
        ctx['source_options'] = source_options()
        # same email seen on another record => reapply; same_role narrows that
        # to "one of those other records is mapped to this same vacancy" -
        # candidate.job=None (General Application) never matches here, same
        # reasoning as CandidateRepositoryListView's dup_same_role.
        other_applications = Candidate.objects.filter(email=candidate.email).exclude(pk=candidate.pk)
        ctx['reapply'] = other_applications.exists()
        ctx['reapply_same_role'] = bool(candidate.job) and other_applications.filter(job=candidate.job).exists()
        ctx['other_applications'] = _other_applications(candidate)
        ctx['other_applications_active'] = any(o['active'] for o in ctx['other_applications'])

        ctx['is_on_hold'] = candidate.status == STATUS.SCREENING_HOLD
        hiring_stages, active_stage_index = _build_hiring_stages(candidate, ctx['history'])
        # Scoped per stage (not candidate-wide): a still-open Round 1
        # interview must not read as a "Reschedule" once the candidate has
        # already moved on to Round 2 - each stage only looks at interviews
        # of its own round_type(s).
        for stage in hiring_stages:
            rounds = stage['interview_rounds']
            if not rounds:
                continue
            relevant = [i for i in ctx['interviews'] if i.round_type in rounds]
            # The interviewer-proposes-slots flow's in-progress request for this
            # stage, if any - takes over the Schedule subsection instead of the
            # plain Allocate button while it's awaiting slots/HR's pick.
            stage['interview_request'] = next(
                (r for r in ctx['interview_requests'] if r.round_type in rounds), None)
            stage['open_interview'] = next(
                (i for i in relevant if i.status in Interview.OPEN_STATUSES
                 and i.result == Interview.Result.PENDING), None)
            # Marked "Done" (see InterviewMarkDoneView) but not yet decided -
            # this is what flips the card from Schedule to Decision mode.
            stage['done_interview'] = next(
                (i for i in relevant if i.status == Interview.Status.COMPLETED
                 and i.result == Interview.Result.PENDING), None)
            # A cancelled interview prompts Reject/Hold - but only while
            # nothing newer has been scheduled since (the latest row by id).
            latest = max(relevant, key=lambda i: i.pk, default=None)
            stage['cancelled_interview'] = (
                latest if latest and latest.status == Interview.Status.CANCELLED else None)
            stage['round_phase'] = 'decision' if stage['done_interview'] else 'schedule'
            # An Interviewer's own Pass/Fail/Hold submission (InterviewResultView,
            # "cannot decide pipeline" branch) already auto-logs the interview as
            # Attended and prefixes the interview's feedback "Recommended: ..." -
            # HR re-logging attendance manually here would just be a duplicate.
            done = stage['done_interview']
            stage['attendance_already_logged'] = bool(
                done and (done.feedback or '').startswith('Recommended:'))
            # A finished round's card shows who interviewed, the score and
            # their feedback - read from the interview itself, so it's there
            # however the round was decided (Mark Result or the stage card).
            decided = max((i for i in relevant if i.status == Interview.Status.COMPLETED),
                          key=lambda i: i.pk, default=None)
            stage['decided_interview'] = decided if stage['is_done'] else None
            feedback = ((decided.feedback or '').strip() if decided else '')
            remarks = (stage['decision'] or {}).get('remarks') or ''
            # Skip it when the decision remark already carries it (Mark Result
            # copies the feedback into the remark, and HR's stage-card box is
            # pre-filled with it).
            stage['interview_feedback'] = feedback if feedback and feedback not in remarks else ''
        ctx['hiring_stages'] = hiring_stages
        ctx['active_stage_index'] = active_stage_index

        # Whether the Move to Future modal/trigger should exist on the page
        # at all - either the Final Status section's resume-while-on-Hold
        # trigger, or its own small "Move to Future" button offered any time
        # the candidate is still actively progressing (any hiring stage, not
        # just Round 1/2's schedule phase - see CandidateMoveToFutureView,
        # which puts the candidate on Hold first in that not-yet-on-Hold
        # case). Held-before-screening candidates (hold_from_status blank/
        # OPEN) are excluded - they already live on the Future Prospects
        # page, so a second "Move to Future" button for them is redundant.
        # Computed once here, rather than duplicating the condition in the
        # template, so the modal's own URL never renders onto the page for a
        # terminal (Hired/Rejected/Blacklisted) candidate.
        ctx['show_move_to_future_modal'] = (
            (ctx['is_on_hold'] and candidate.hold_from_status != STATUS.OPEN)
            or (not ctx['is_on_hold'] and active_stage_index is not None)
        )

        if active_stage_index is None:
            outcome_label = {STATUS.HIRED: 'Hired', STATUS.REJECTED: 'Rejected',
                             STATUS.BLACKLISTED: 'Blacklisted'}.get(candidate.status, candidate.status_label)
            outcome_color = {STATUS.HIRED: '#0e6f6b', STATUS.REJECTED: '#dc3545',
                             STATUS.BLACKLISTED: '#212529'}.get(candidate.status, '#6c757d')
            ctx['final_status'] = {'label': outcome_label, 'color': outcome_color}
        else:
            ctx['final_status'] = {'label': f'In Progress · {HIRING_STAGES[active_stage_index]["label"]}',
                                   'color': '#17a2b8'}

        # Stage Dates (SLA) tracker: Applied, plus every later checkpoint
        # actually reached so far (checkpoints the candidate hasn't gotten to
        # yet don't have a date and are left off rather than shown blank).
        # "Open" is skipped as its own node - it's set at intake, the same
        # moment as "Applied", so showing both is a redundant, same-day
        # duplicate. Each later status contributes an "arrival" checkpoint,
        # named after the decision that produced it (entering Shortlisted =
        # "Qualified", entering Round1 = "Shortlisted", etc. - see
        # SLA_ARRIVAL_LABELS); Round 1 and Round 2 additionally get a
        # "Scheduled" checkpoint - a real date once an interview of that round
        # is booked, or a not-yet-reached placeholder (dotted, see
        # .sla-pending) while the candidate is at that stage with nothing
        # booked yet - dropped entirely once the round is actually cleared
        # (that story is already told by "<Round> Cleared"/the next
        # checkpoint, so repeating "Scheduled" past that point is just
        # clutter). A candidate who exited to a terminal outcome
        # (Hired/Rejected/Blacklisted) gets that outcome appended too, so
        # e.g. someone rejected at screening shows "Applied -> Rejected"
        # instead of stopping at "Open" as if that were where they ended up.
        entered_by_status = {s['status']: s['entered'] for s in hiring_stages}
        NEXT_ROUND_STATUS = {STATUS.ROUND1: STATUS.INTERVIEW, STATUS.INTERVIEW: STATUS.FINAL_SELECTION}
        sla_stages = [{'label': 'Applied', 'date': candidate.created_at}]
        for stage in hiring_stages:
            if stage['status'] == STATUS.OPEN:
                continue
            if stage['entered']:
                sla_stages.append({'label': SLA_ARRIVAL_LABELS[stage['status']],
                                   'date': stage['entered'].changed_at})
            cleared_this_round = bool(entered_by_status.get(NEXT_ROUND_STATUS.get(stage['status'])))
            if stage['interview_rounds'] and stage['entered'] and not cleared_this_round:
                first_interview = min(
                    (i for i in ctx['interviews'] if i.round_type in stage['interview_rounds']),
                    key=lambda i: i.created_at, default=None)
                if first_interview:
                    # The date shown is when the interview actually happens
                    # (or is due to), not when the Schedule action was taken -
                    # rescheduling moves this checkpoint's date along with it,
                    # since it rewrites the same row (see InterviewReschedule).
                    # Still in the future = not reached yet, drawn dotted/hollow
                    # below rather than as a completed step.
                    sla_stages.append({
                        'label': f"{stage['decision_label']} Scheduled",
                        'date': first_interview.scheduled_date,
                        'pending': (first_interview.status != Interview.Status.COMPLETED
                                   and first_interview.scheduled_date > timezone.now()),
                    })
                else:
                    # Reached this round but nothing booked yet.
                    sla_stages.append({
                        'label': f"{stage['decision_label']} Scheduled",
                        'date': None, 'pending': True,
                    })
        # Future Prospect (held before ever being screened - or explicitly
        # re-tagged as one later, see services.move_to_future_prospects) and
        # a subsequent resume back to Applied (HOLD_RESUME_ACTIONS[OPEN])
        # are one-off milestones, not a forward pipeline stage, so the loop
        # above never produces them - inserted by date instead. Only the
        # first occurrence of each is shown, same convention as every other
        # checkpoint here (first arrival at a stage, not every visit).
        future_prospect_row = _first_matching_history(
            ctx['history'], lambda h: not h.is_undone and h.new_status == STATUS.SCREENING_HOLD
            and h.old_status in (STATUS.OPEN, STATUS.SCREENING_HOLD))
        if future_prospect_row:
            _insert_sla_checkpoint(sla_stages, 'Future Prospect', future_prospect_row.changed_at, color='#e0c97e')
        reapplied_row = _first_matching_history(
            ctx['history'], lambda h: not h.is_undone and h.new_status == STATUS.OPEN and h.old_status)
        if reapplied_row:
            _insert_sla_checkpoint(sla_stages, 'Applied', reapplied_row.changed_at)

        if active_stage_index is None and last and last.new_status == candidate.status:
            sla_stages.append({'label': ctx['final_status']['label'], 'date': last.changed_at,
                               'color': ctx['final_status']['color']})
        ctx['sla_stages'] = sla_stages

        comm_logs_by_channel = {}
        for log in ctx['communication_logs']:
            comm_logs_by_channel.setdefault(log.channel, []).append(log)

        # Round 1 and Round 2 share the same channel (CommunicationLog.
        # Channel.INTERVIEW) - without scoping by stage too, Round 2's card
        # would inherit Round 1's own (older) "Attended" log as its own
        # latest call, and keep showing it as if it were current even once
        # a brand new Round 2 interview cycle is underway (reschedule, a
        # freshly proposed/selected slot, ...). Scoped to logs recorded
        # since actually entering that stage - same idea as
        # decision_after()'s own time-scoping above.
        for stage in hiring_stages:
            logs = comm_logs_by_channel.get(stage['comm_channel']) if stage['comm_channel'] else None
            if logs and stage['entered']:
                logs = [l for l in logs if l.logged_at >= stage['entered'].changed_at]
            stage['comm_logs'] = logs or []
            # Latest call outcome (e.g. "Unable to connect"), shown as a badge
            # in the stage card's header while the stage is still active - a
            # done stage already shows its final decision badge instead.
            # communication_logs is ordered -logged_at, so [0] is the latest.
            stage['latest_call'] = stage['comm_logs'][0] if stage['comm_logs'] and not stage['is_done'] and not stage['is_locked'] else None

        return ctx


class CandidateUpdateView(GroupRequiredMixin, UpdateView):
    model = Candidate
    form_class = CandidateApplicationForm
    template_name = 'candidates/candidate_form.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['back_url'] = _repository_back_url(self.object, self.request)
        ctx['back_label'] = 'Back to Candidates'
        ctx['breadcrumb_current'] = f'Edit {self.object.full_name}'
        # The CV a candidate already came in with - either a link (a blob
        # this app itself signs, or a legacy SharePoint sharing URL) or a
        # file HR uploaded by hand. Every view of it goes through
        # candidate_cv (CandidateCvView), which resolves and redirects with
        # this exact same resume_url-wins-over-resume_blob_url precedence -
        # never link resume_url or resume_blob_url.url directly, a blob URL
        # has no SAS token attached and a bare FileField.url raises
        # ValueError when no file is present.
        resume_url = (self.object.resume_url or '').strip()
        if resume_url:
            ctx['has_cv'] = True
            # SharePoint sharing links refuse to render inside another
            # site's iframe (X-Frame-Options) - tried the action=embedview
            # trick and a dedicated Graph API proxy; neither panned out
            # (tenant setting wasn't it, and SharePoint CVs live in a
            # separate M365 tenant from the one this app's Azure AD access
            # covers). A blob-stored CV embeds fine via our own SAS
            # redirect; a non-blob resume_url (SharePoint) can't.
            ctx['cv_is_previewable'] = cv_storage.is_our_blob_url(resume_url)
        elif self.object.resume_blob_url:
            ctx['has_cv'] = True
            ctx['cv_is_previewable'] = True  # served same-origin by this app
        else:
            ctx['has_cv'] = False
            ctx['cv_is_previewable'] = False
        return ctx

    def form_valid(self, form):
        messages.success(self.request, f'{form.instance.full_name} updated.')
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('candidate_timeline', args=[self.object.pk])


# Characters Windows won't allow in a file name (plus line breaks).
_UNSAFE_FILENAME_CHARS = set('/:*?"<>|') | {chr(92), chr(13), chr(10)}


def _cv_disposition(candidate, content_type):
    """Shown inline, but named "<Candidate> - CV.pdf" (or .docx/.doc) so a
    downloaded copy opens. It used to be just "candidate-cv" with no extension,
    so Windows couldn't tell it was a PDF - for the interviewer or anyone they
    shared it with (Shenzy / Alan, Adwaith A S, 2026-11-30)."""
    ext = mimetypes.guess_extension((content_type or '').split(';')[0].strip()) or '.pdf'
    if ext in ('.htm', '.html', '.bin', '.txt'):
        ext = '.pdf'
    name = ''.join(' ' if ch in _UNSAFE_FILENAME_CHARS else ch for ch in (candidate.full_name or '')).strip() or 'Candidate'
    return content_disposition_header(as_attachment=False, filename=f'{name} - CV{ext}')


def _is_sharepoint(url):
    host = (urlparse(url).hostname or '').lower()
    return host == 'sharepoint.com' or host.endswith('.sharepoint.com')


@method_decorator(xframe_options_exempt, name='dispatch')
class CandidateCvView(GroupRequiredMixin, View):
    """The one place any template links to view a candidate's CV. Resolves
    resume_url (signing it if it's one of our own blobs, redirecting as-is
    if it's an external link like a legacy SharePoint sharing URL) or falls
    back to resume_blob_url - same precedence CandidateUpdateView uses to
    decide has_cv/cv_is_previewable, so what's promised as previewable there
    is exactly what this view can actually serve.

    xframe_options_exempt because this is exactly what the Edit Candidate
    page's iframe preview loads: XFrameOptionsMiddleware puts X-Frame-Options:
    DENY on every response by default (including a redirect), and a browser
    enforces that on the very first hop - our own 302 - before it ever
    reaches the blob's response. Without this, the frame silently renders
    blank even though the signed blob URL is fine on its own (confirmed:
    "Open in new tab" on the exact same link worked).

    Also reachable by an Interviewer (outside ANY_STAFF) so they can open a
    CV from their portal ahead of an interview - but only for a candidate
    they're actually (or about to be) interviewing: either a real Interview
    row, or still just a Prospect they've been allocated to via an
    InterviewRequest (no round scoping - once assigned to any round for this
    candidate, CV access isn't taken away once that round is over)."""
    allowed_groups = ALL_GROUPS

    def get(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        is_interviewer = is_interviewer_only(request.user)
        if is_interviewer and not (
            candidate.interviews.filter(Q(interviewer=request.user) | Q(co_interviewer=request.user)).exists()
            or candidate.interview_requests.filter(
                Q(interviewer=request.user) | Q(co_interviewer=request.user)).exists()
        ):
            raise Http404('No CV on file.')
        resume_url = (candidate.resume_url or '').strip()
        local_file = None  # the app's own uploaded copy, when that's what we serve
        if (is_interviewer and resume_url and not cv_storage.is_our_blob_url(resume_url)
                and candidate.resume_blob_url
                and candidate.resume_blob_url.storage.exists(candidate.resume_blob_url.name)):
            # An Interviewer's CV is fetched server-side (below), and the server
            # has no SharePoint sign-in - a SharePoint link always failed for
            # them (404). Bulk Upload also keeps its own copy, so serve that.
            resume_url = ''
        load_bytes = None  # set when we can read the file ourselves (Word preview)
        if resume_url:
            if cv_storage.is_our_blob_url(resume_url):
                target = cv_storage.sas_url(resume_url)
                if cv_preview.is_docx(resume_url):
                    def load_bytes():
                        upstream = requests.get(target, timeout=(10, 30))
                        upstream.raise_for_status()
                        return upstream.content
            else:
                target = resume_url
        elif candidate.resume_blob_url:
            target = candidate.resume_blob_url.url
            local_file = candidate.resume_blob_url
            if cv_preview.is_docx(candidate.resume_blob_url.name):
                def load_bytes():
                    with candidate.resume_blob_url.open('rb') as f:
                        return f.read()
        else:
            raise Http404('No CV on file.')

        # Browsers can't show a .docx inline (it just downloads, and the Edit
        # page's preview frame stays blank), so render it as a web page here.
        # ?download=1 is the page's "Download original" link.
        if load_bytes and request.GET.get('download') != '1':
            try:
                content = load_bytes()
            except Exception as exc:  # noqa: BLE001 - fall through to the normal path
                logger.warning('Could not load Word CV for candidate %s: %s', candidate.pk, exc)
            else:
                download_url = reverse('candidate_cv', args=[candidate.pk]) + '?download=1'
                response = cv_preview.docx_response(content, f'{candidate.full_name} - CV', download_url)
                if response is not None:
                    return response

        if is_interviewer and local_file is None and _is_sharepoint(target):
            # A SharePoint CV goes to the Interviewer's own browser, exactly as
            # for HR: the intake makes "anyone in the organisation" links, so
            # their own turnb.com sign-in opens it. Fetching it server-side
            # (below) can never work - the server has no SharePoint login, so
            # this 404'd for every SharePoint CV. Agreed with HR 2026-11-25
            # that interviewers seeing the CV in SharePoint is fine.
            return redirect(target)
        if is_interviewer:
            # Otherwise keep the Interviewer on our own domain: fetch and
            # stream the bytes instead of redirecting.
            if local_file is not None:
                # Our own upload: read it off storage - its .url is a relative
                # /media/ path, which requests.get can't fetch.
                try:
                    with local_file.open('rb') as f:
                        body = f.read()
                except OSError:
                    raise Http404('Could not load the CV.')
                content_type = mimetypes.guess_type(local_file.name)[0] or 'application/pdf'
                response = HttpResponse(body, content_type=content_type)
                response['Content-Disposition'] = _cv_disposition(candidate, content_type)
                return response
            try:
                upstream = requests.get(target, timeout=(10, 30))
                upstream.raise_for_status()
            except requests.RequestException:
                raise Http404('Could not load the CV.')
            content_type = upstream.headers.get('Content-Type') or 'application/pdf'
            response = HttpResponse(upstream.content, content_type=content_type)
            response['Content-Disposition'] = _cv_disposition(candidate, content_type)
            return response
        return redirect(target)


class CandidateAttachmentView(GroupRequiredMixin, View):
    """Opens one of a candidate's extra documents (Attachment) - an uploaded
    file, or a link the careers-mailbox intake filed (a cover letter sent with
    the CV), signed here when it's one of our own blobs, same as
    CandidateCvView does for the CV itself. Staff only - unlike the CV,
    interviewers have no reason to open these."""
    allowed_groups = ANY_STAFF

    def get(self, request, pk, attachment_pk):
        attachment = get_object_or_404(Attachment, pk=attachment_pk, candidate_id=pk)
        url = (attachment.url or '').strip()
        if url:
            return redirect(cv_storage.sas_url(url) if cv_storage.is_our_blob_url(url) else url)
        if attachment.file:
            return redirect(attachment.file.url)
        raise Http404('No file on this attachment.')


def _clear_match_score(candidate):
    """A score reflects the JD it was matched against - moving vacancies
    makes it stale, so clear it rather than leave a misleading number, and
    mark the candidate as waiting to be scored. Returns the changed fields."""
    candidate.match_score = None
    candidate.match_breakdown = None
    candidate.match_rationale = None
    candidate.match_error = None
    candidate.match_scored_at = None
    candidate.match_state = Candidate.MatchState.PENDING
    return ['match_score', 'match_breakdown', 'match_rationale',
            'match_error', 'match_scored_at', 'match_state']


def _after_vacancy_change(candidates):
    """Treat moving these candidates onto their (new) vacancy like a fresh
    application to it: the 6-month repeat rule runs
    (duplicate_rule.apply_on_mapping), then whoever is still Open on a real
    vacancy is scored automatically in the background once the transaction
    commits, and the score cut-off applies as for any new application
    (scoring.score_one). Call inside transaction.atomic(), after the
    candidates' job is saved. Returns (how many were auto-rejected as repeat
    applications, pks queued for scoring)."""
    rejected = 0
    for candidate in candidates:
        if not candidate.job_id or (candidate.job.title or '').strip().lower() == GENERAL_APPLICATION.lower():
            continue
        try:
            with transaction.atomic():
                result = duplicate_rule.apply_on_mapping(candidate)
        except Exception:  # noqa: BLE001 - one bad row must not undo the whole change
            logger.exception('Duplicate rule failed on the vacancy change of candidate %s', candidate.pk)
            result = None
        if result and result.startswith('rejected new'):
            rejected += 1
    pks = [c.pk for c in candidates]
    eligible = [c.pk for c in Candidate.objects.select_related('job').filter(pk__in=pks)
                if scoring.auto_score_eligible(c)]
    if eligible:
        transaction.on_commit(lambda: scoring.start_scoring(eligible))
    return rejected, eligible


class CandidateBulkMapView(GroupRequiredMixin, View):
    """Bulk Mapping (General Applications, and the Repository's Open and
    Qualified tabs): move the chosen candidates onto one open vacancy. Only
    Open and Qualified candidates are moved - a Qualified one restarts as
    Open for the new vacancy (logged in status history); anyone further
    along, rejected or on hold is skipped, as is anyone already on that
    vacancy. Treated like a fresh application to the vacancy: the 6-month
    repeat rule runs, then whoever is still Open is scored automatically in
    the background, with the score cut-off applied as for any new
    application (_after_vacancy_change)."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        back = request.POST.get('next') or reverse('candidate_general_applications')
        job = Job.objects.filter(pk=request.POST.get('job') or None, status=Job.Status.OPEN).exclude(
            title__iexact=GENERAL_APPLICATION).first()
        if job is None:
            messages.error(request, 'Pick an open position to map the candidates to.')
            return redirect(back)
        ids = list(dict.fromkeys(i for i in request.POST.getlist('ids') if i.isdigit()))
        candidates = []
        for i in range(0, len(ids), education_level.CHUNK):
            candidates += Candidate.objects.select_related('job').filter(
                pk__in=ids[i:i + education_level.CHUNK],
                status__in=(STATUS.OPEN, STATUS.SHORTLISTED)).exclude(job=job)
        candidates.sort(key=lambda c: c.pk)
        skipped = len(ids) - len(candidates)
        if not candidates:
            messages.info(request, 'Nothing was mapped: only Open or Qualified candidates who aren\'t '
                                   f'already on "{job.title}" can be mapped.')
            return redirect(back)

        performed_by = _performed_by(request)
        restarted = 0
        with transaction.atomic():
            for candidate in candidates:
                old = candidate.job.title if candidate.job else 'None'
                if candidate.status != STATUS.OPEN:
                    services.change_status(
                        candidate, STATUS.OPEN, user=request.user, performed_by=performed_by,
                        remarks=f'Restarted as Open: moved from {old} to {job.title} by Bulk Mapping.')
                    restarted += 1
                candidate.job = job
                candidate.save(update_fields=['job', 'updated_at'] + _clear_match_score(candidate))
                Note.objects.create(candidate=candidate, author=request.user,
                                    text=f'Vacancy changed: {old} -> {job.title} (Bulk Mapping)')
            rejected, eligible = _after_vacancy_change(candidates)

        mapped = len(candidates)
        message = (f'{mapped} candidate{"s" if mapped != 1 else ""} mapped to "{job.title}" '
                   f'(Open Applications).')
        if restarted:
            message += f' {restarted} Qualified candidate{"s" if restarted != 1 else ""} restarted as Open.'
        if eligible:
            message += f' Scoring {len(eligible)} in the background.'
        if rejected:
            message += (f' {rejected} auto-rejected as repeat application{"s" if rejected != 1 else ""} '
                        f'for this position (6-month rule).')
        if skipped:
            message += (f' {skipped} skipped: not Open or Qualified, or already on this position.')
        messages.success(request, message)
        return redirect(back)


class CandidateChangeJobView(GroupRequiredMixin, View):
    """Manually re-map a candidate to a different vacancy (e.g. move a
    'General Application' to a specific opening). Same follow-up as Bulk
    Mapping (_after_vacancy_change): the repeat rule runs and an Open
    candidate is scored automatically against the new vacancy."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        old = candidate.job.title if candidate.job else 'None'
        job_id = request.POST.get('job') or None
        candidate.job = get_object_or_404(Job, pk=job_id) if job_id else None
        new = candidate.job.title if candidate.job else 'None'
        if old == new:
            return redirect('candidate_timeline', pk=pk)
        with transaction.atomic():
            candidate.save(update_fields=['job', 'updated_at'] + _clear_match_score(candidate))
            Note.objects.create(candidate=candidate, author=request.user,
                                text=f'Vacancy changed: {old} -> {new}')
            rejected, eligible = _after_vacancy_change([candidate])
        message = f'Vacancy updated to "{new}".'
        if rejected:
            message += (' Auto-rejected: a repeat application for this position within 6 months '
                        '(see the status history).')
        elif eligible:
            message += ' Scoring against the new vacancy in the background.'
        messages.success(request, message)
        return redirect('candidate_timeline', pk=pk)


class CandidateChangeSourceView(GroupRequiredMixin, View):
    """Manually edit a candidate's recruitment source."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        old = candidate.source or 'None'
        new = request.POST.get('source', '').strip() or None
        candidate.source = new
        candidate.save(update_fields=['source', 'updated_at'])
        if old != (new or 'None'):
            Note.objects.create(candidate=candidate, author=request.user,
                                text=f'Source changed: {old} -> {new or "None"}')
        messages.success(request, 'Source updated.')
        return redirect('candidate_timeline', pk=pk)


class CandidateSetStatusView(GroupRequiredMixin, View):
    """Move a candidate to a chosen status straight from their page (the
    'Update status' box), logging it to the activity history."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        target = request.POST.get('status')
        if target not in {s for s, _ in Candidate.Status.choices}:
            messages.error(request, 'Please choose a valid action.')
            return redirect('candidate_timeline', pk=pk)
        reason = request.POST.get('reason', '').strip()
        performed_by = _performed_by(request)
        if not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect('candidate_timeline', pk=pk)
        if target not in (STATUS.REJECTED, STATUS.BLACKLISTED) and services.locked_by_blacklist(candidate):
            messages.error(request, services.BLACKLIST_LOCKED)
            return redirect('candidate_timeline', pk=pk)

        _settle_round_interview(candidate, target)

        if target == STATUS.BLACKLISTED:
            services.blacklist_candidate(candidate, reason, user=request.user, performed_by=performed_by)
        else:
            services.change_status(candidate, target, user=request.user,
                                   remarks=reason or None, performed_by=performed_by)
        messages.success(request, f'{candidate.full_name} moved to "{candidate.status_label}".')
        return redirect('candidate_timeline', pk=pk)


class CandidateRescoreView(GroupRequiredMixin, View):
    """Recreate this one candidate's match score - after they're edited, the
    mapped role's JD changes, or the scoring prompt/model changes."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        MS = Candidate.MatchState
        if not candidate.job or candidate.job.title.strip().lower() == GENERAL_APPLICATION.lower():
            messages.error(request, "This candidate isn't mapped to a role, so they can't be scored.")
        elif not match_scoring.is_configured():
            messages.error(request, 'Scoring is not configured - set AZURE_OPENAI_ENDPOINT '
                                    'and AZURE_OPENAI_KEY.')
        elif candidate.match_state == MS.SCORING:
            messages.info(request, 'Already scoring this candidate.')
        else:
            # Reopen it for scoring even if it was already DONE - score_one()
            # only claims rows in PENDING_STATES (PENDING/ERROR).
            Candidate.objects.filter(pk=pk).update(match_state=MS.PENDING)
            scoring.start_one(candidate)
            messages.success(request, 'Re-scoring this candidate - refresh in a few seconds.')
        return redirect('candidate_timeline', pk=pk)


class CandidateScoreStatusView(GroupRequiredMixin, View):
    """Poll target for the profile page while a Re-score is running."""
    allowed_groups = ANY_STAFF

    def get(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        MS = Candidate.MatchState
        return JsonResponse({
            'state': candidate.match_state,
            'finished': candidate.match_state != MS.SCORING,
        })


class AddNoteView(GroupRequiredMixin, View):
    allowed_groups = ANY_STAFF

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        form = CandidateNoteForm(request.POST)
        if form.is_valid():
            note = form.save(commit=False)
            note.candidate = candidate
            note.author = request.user
            note.save()
            messages.success(request, 'Note added.')
        return redirect('candidate_timeline', pk=pk)


class AddCommunicationLogView(GroupRequiredMixin, View):
    allowed_groups = ANY_STAFF

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        data = request.POST.copy()
        # Tele Screening's merged form (timeline.html) shares one "reason" box
        # between this and the stage's status-change buttons, rather than a
        # second "message" box just for the call log.
        if not data.get('message') and data.get('reason'):
            data['message'] = data['reason']
        form = CommunicationLogForm(data)
        if form.is_valid():
            log = form.save(commit=False)
            log.candidate = candidate
            log.logged_by = request.user
            log.save()
            messages.success(request, 'Communication logged.')
        return redirect('candidate_timeline', pk=pk)


class CandidateScreeningQuestionsView(GroupRequiredMixin, View):
    """10 Tele Screening call questions, generated once from the candidate's
    CV and reused after that (Candidate.screening_questions) - reachable from
    the Tele Screening stage card, and from later stages once generated (so
    nothing is lost once the candidate moves on). HR/Recruiter/Hiring Manager
    only (the default ANY_STAFF) - not exposed to the Interviewer portal;
    Generate/View Questions was removed from there so an Interviewer can't
    view or trigger generation for a candidate they aren't interviewing."""

    def get(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        # ?regenerate=1 (the popup's Regenerate button) replaces a stored
        # guide - e.g. one made in the old 10-question format, or before the
        # CV was re-scored with new Key Concerns.
        guide = None if request.GET.get('regenerate') else screening_questions.load_questions(
            candidate.screening_questions)
        error = None
        if not guide:
            try:
                guide = screening_questions.generate_questions(candidate)
            except screening_questions.ScreeningQuestionsError as exc:
                error = str(exc)
                guide = screening_questions.load_questions(candidate.screening_questions)
            else:
                candidate.screening_questions = screening_questions.dump_questions(guide)
                candidate.save(update_fields=['screening_questions', 'updated_at'])
        return render(request, 'candidates/_screening_questions.html',
                     {'candidate': candidate, 'guide': guide, 'error': error})


def apply_stage_action(candidate, target_status, user, performed_by, reason, reject_code=None, reject_other=None):
    """The work behind a stage button (Qualified, Shortlisted, Cleared, Hold,
    Reject, Reopen, Blacklist) once its checks have passed: log a Tele
    Screening call as attended, settle the round's interview, then change
    the status with its history row. Shared by CandidateStatusActionView and
    Ask the ATS's confirmed actions (chatbot/actions.py), so both behave the
    same."""
    source_status = candidate.hold_from_status if candidate.status == STATUS.SCREENING_HOLD else candidate.status
    _auto_log_call_attended(candidate, source_status, reason, user)

    _settle_round_interview(candidate, target_status)

    if target_status == STATUS.BLACKLISTED:
        services.blacklist_candidate(candidate, reason, user=user, performed_by=performed_by)
    else:
        services.change_status(candidate, target_status, user=user,
                               remarks=reason or None, performed_by=performed_by,
                               reject_reason=reject_code, reject_reason_other=reject_other)


class CandidateStatusActionView(GroupRequiredMixin, View):
    """Generic POST-only status transition for the Candidate Repository
    workflow (Open -> Shortlisted -> Round1 -> Interview -> FinalSelection
    -> Hired, with Reject/Blacklist available from any stage)."""
    target_status = None
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        reason = request.POST.get('reason', '').strip()
        performed_by = _performed_by(request)
        reject_code = reject_other = None
        if (self.target_status not in (STATUS.REJECTED, STATUS.BLACKLISTED)
                and services.locked_by_blacklist(candidate)):
            messages.error(request, services.BLACKLIST_LOCKED)
            return redirect(request.POST.get('next') or reverse('candidate_timeline', args=[pk]))
        if self.target_status == STATUS.REJECTED:
            # Reject needs a Reject Reason; the remarks are optional extra detail.
            reject_code, reject_other, error = reject_reasons.from_post(request.POST)
            if error:
                messages.error(request, error)
                return redirect(request.POST.get('next') or reverse('candidate_timeline', args=[pk]))
        elif not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect(request.POST.get('next') or reverse('candidate_timeline', args=[pk]))

        apply_stage_action(candidate, self.target_status, request.user, performed_by, reason,
                           reject_code=reject_code, reject_other=reject_other)
        messages.success(request, f'{candidate.full_name} moved to "{candidate.status_label}".')
        next_url = request.POST.get('next')
        return redirect(next_url or reverse('candidate_timeline', args=[pk]))


class CandidateRejectionDraftView(GroupRequiredMixin, View):
    """Editable draft of the 'thank you for interviewing' rejection email -
    shown when Reject is clicked on the Round 1/Round 2/Final Decision stage
    cards (see rejection_emails.py). CV Screening/Tele Screening's Reject
    stays the plain immediate CandidateStatusActionView action, since the
    candidate was never actually interviewed."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        return render(request, 'candidates/_rejection_draft.html', {
            'candidate': candidate,
            'to_email': candidate.email,
            'cc_emails': rejection_emails.default_cc_list(),
            'subject': rejection_emails.default_subject(candidate),
            'body': rejection_emails.default_body(candidate),
        })


class CandidateSendRejectionView(GroupRequiredMixin, View):
    """Rejects the candidate (same transition as CandidateStatusActionView
    with target_status=REJECTED) and emails them the reviewed draft in one
    step. The internal reason/remarks field is separate from the email body -
    it's carried over from the stage card's own remarks box by JS so it still
    lands in CandidateStatusHistory.remarks as usual. The popup's "Reject
    Without Email" button posts skip_email=1: same rejection, no email (e.g.
    an interview that was cancelled / the candidate never turned up)."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        is_ajax = _is_ajax(request)
        to_email = request.POST.get('to_email', '').strip()
        subject = request.POST.get('subject', '').strip()
        body = request.POST.get('body', '')
        reason = request.POST.get('reason', '').strip()
        skip_email = request.POST.get('skip_email') == '1'
        performed_by = _performed_by(request)
        next_url = request.POST.get('next') or reverse('candidate_timeline', args=[pk])

        reject_code, reject_other, error = reject_reasons.from_post(request.POST)
        if error:
            if is_ajax:
                return JsonResponse({'ok': False, 'error': error}, status=400)
            messages.error(request, error)
            return redirect(next_url)
        reject_kwargs = dict(remarks=reason or None, performed_by=performed_by,
                             reject_reason=reject_code, reject_reason_other=reject_other)

        if skip_email:
            _settle_round_interview(candidate, STATUS.REJECTED)
            services.change_status(candidate, STATUS.REJECTED, user=request.user, **reject_kwargs)
            email_log.record(candidate, EmailLog.Kind.REJECTION, EmailLog.Status.SKIPPED,
                             to_email=candidate.email, user=request.user, performed_by=performed_by)
            if is_ajax:
                return JsonResponse({'ok': True})
            messages.success(request, f'{candidate.full_name} moved to "Rejected" (no email sent).')
            return redirect(next_url)

        if not to_email:
            error = 'A recipient email is required.'
            if is_ajax:
                return JsonResponse({'ok': False, 'error': error}, status=400)
            messages.error(request, error)
            return redirect(next_url)

        # The candidate is rejected first, then the email is attempted - a
        # failed send shouldn't leave the pipeline decision half-made, since
        # the decision itself (not the email) is the part HR can't easily redo.
        _settle_round_interview(candidate, STATUS.REJECTED)
        services.change_status(candidate, STATUS.REJECTED, user=request.user, **reject_kwargs)
        cc_emails = rejection_emails.default_cc_list()
        try:
            rejection_emails.send_rejection_email(
                to_email=to_email, cc_emails=cc_emails, subject=subject, body=body)
        except Exception as exc:  # noqa: BLE001 - surfaced to the HR user, not swallowed
            logger.exception('Failed to send rejection email for candidate %s', pk)
            email_log.record(candidate, EmailLog.Kind.REJECTION, EmailLog.Status.FAILED, to_email=to_email,
                             cc_emails=cc_emails, error=exc, user=request.user, performed_by=performed_by)
            error = f'{candidate.full_name} moved to "Rejected", but the email could not be sent: {exc}'
            if is_ajax:
                return JsonResponse({'ok': False, 'error': error}, status=502)
            messages.warning(request, error)
            return redirect(next_url)

        email_log.record(candidate, EmailLog.Kind.REJECTION, EmailLog.Status.SENT, to_email=to_email,
                         cc_emails=cc_emails, user=request.user, performed_by=performed_by)
        if is_ajax:
            return JsonResponse({'ok': True})
        messages.success(request, f'{candidate.full_name} moved to "Rejected" and notified by email.')
        return redirect(next_url)


class CandidateSendRejectionEmailView(GroupRequiredMixin, View):
    """Send (or resend / retry) the rejection email to a candidate who is
    already Rejected at Round 1 / Round 2 / Final Decision - e.g. after
    "Reject Without Email" by mistake, or a failed send. Only emails: status,
    reject reason and history are untouched. GET is the same editable draft
    as the reject popup, with just a Send button."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        if not email_log.rejection_email_applies(candidate):
            return HttpResponse('<div class="alert alert-warning mb-0">A rejection email only applies to a '
                                'candidate rejected at Round 1, Round 2 or Final Decision.</div>')
        state = email_log.rejection_state(candidate)
        return render(request, 'candidates/_rejection_draft.html', {
            'candidate': candidate, 'send_only': True, 'state': state,
            'to_email': candidate.email,
            'cc_emails': rejection_emails.default_cc_list(),
            'subject': rejection_emails.default_subject(candidate),
            'body': rejection_emails.default_body(candidate),
        })

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        next_url = reverse('candidate_timeline', args=[pk])
        to_email = request.POST.get('to_email', '').strip()
        subject = request.POST.get('subject', '').strip() or rejection_emails.default_subject(candidate)
        body = request.POST.get('body', '') or rejection_emails.default_body(candidate)
        performed_by = _performed_by(request)

        def fail(error, status=400):
            if _is_ajax(request):
                return JsonResponse({'ok': False, 'error': error}, status=status)
            messages.error(request, error)
            return redirect(next_url)

        if not email_log.rejection_email_applies(candidate):
            return fail('A rejection email only applies to a candidate rejected at Round 1, Round 2 or '
                        'Final Decision.')
        if not to_email:
            return fail('A recipient email is required.')
        cc_emails = rejection_emails.default_cc_list()
        try:
            rejection_emails.send_rejection_email(to_email=to_email, cc_emails=cc_emails, subject=subject, body=body)
        except Exception as exc:  # noqa: BLE001 - surfaced to the HR user
            logger.exception('Failed to send rejection email for candidate %s', pk)
            email_log.record(candidate, EmailLog.Kind.REJECTION, EmailLog.Status.FAILED, to_email=to_email,
                             cc_emails=cc_emails, error=exc, user=request.user, performed_by=performed_by)
            return fail(f'The email could not be sent: {exc}', status=502)
        email_log.record(candidate, EmailLog.Kind.REJECTION, EmailLog.Status.SENT, to_email=to_email,
                         cc_emails=cc_emails, user=request.user, performed_by=performed_by)
        if _is_ajax(request):
            return JsonResponse({'ok': True})
        messages.success(request, f'Rejection email sent to {to_email}.')
        return redirect(next_url)


OTHER_ROLE = '__other__'  # Move to Future's "Other (type manually)" option value


class CandidateMoveToFutureView(GroupRequiredMixin, View):
    """Re-tag a candidate as a Future Prospect - see
    services.move_to_future_prospects. Offered alongside the normal
    resume-the-pipeline action while on Hold, and as its own quick decision
    from an active stage (e.g. Round 1/Round 2 before an interview is even
    scheduled) - in that case the candidate is put on Hold first so
    move_to_future_prospects has a hold row to re-tag."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        reason = request.POST.get('reason', '').strip()
        if not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect(request.POST.get('next') or reverse('candidate_timeline', args=[pk]))
        role_id = request.POST.get('suggested_role', '').strip()
        suggested_role = None
        suggested_role_text = ''
        if role_id == OTHER_ROLE:
            # "Other" on the modal: a typed role that isn't one of our
            # vacancies. Checked before anything changes, so a blank box
            # can't leave the candidate half-moved.
            suggested_role_text = request.POST.get('suggested_role_other', '').strip()
            if not suggested_role_text:
                messages.error(request, 'Type the suggested role when choosing "Other".')
                return redirect(request.POST.get('next') or reverse('candidate_timeline', args=[pk]))
        elif role_id:
            suggested_role = get_object_or_404(Job, pk=role_id)
        performed_by = _performed_by(request)
        if candidate.status != STATUS.SCREENING_HOLD:
            services.change_status(candidate, STATUS.SCREENING_HOLD, user=request.user,
                                   remarks=reason or None, performed_by=performed_by)
        services.move_to_future_prospects(
            candidate, user=request.user, remarks=reason or None, performed_by=performed_by,
            suggested_role=suggested_role, suggested_role_text=suggested_role_text)
        messages.success(request, f'{candidate.full_name} moved to Future Prospects.')
        next_url = request.POST.get('next')
        return redirect(next_url or reverse('candidate_timeline', args=[pk]))


class CandidateRevertLastActionView(GroupRequiredMixin, View):
    """Undo whichever of the candidate's actions actually happened most
    recently: a status change, or - from the interviews app - scheduling/
    allocating an interview, or cancelling one. Reschedule and result-
    recording aren't covered here; those already have their own dedicated
    undo-ish paths (the invite-draft popup before sending, the Mark Result
    form itself) rather than needing this catch-all."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        next_url = request.POST.get('next') or reverse('candidate_timeline', args=[pk])

        # keep the very first 'Applied' entry (old_status is blank) — nothing
        # to undo before it; already-undone rows are kept for history (see
        # is_undone on CandidateStatusHistory) but must not be picked again.
        last_status = (candidate.history.exclude(old_status='').filter(is_undone=False)
                       .order_by('-changed_at', '-id').first())
        last_interview = candidate.interviews.order_by('-created_at', '-pk').first()
        last_request = candidate.interview_requests.order_by('-created_at', '-pk').first()
        last_cancelled = (candidate.interviews.filter(cancelled_at__isnull=False)
                          .order_by('-cancelled_at', '-pk').first())

        candidates_for_latest = [
            ('status', last_status, last_status.changed_at if last_status else None),
            ('interview', last_interview, last_interview.created_at if last_interview else None),
            ('request', last_request, last_request.created_at if last_request else None),
            ('cancel', last_cancelled, last_cancelled.cancelled_at if last_cancelled else None),
        ]
        candidates_for_latest = [c for c in candidates_for_latest if c[2] is not None]
        if not candidates_for_latest:
            messages.error(request, 'There is no action to undo.')
            return redirect(next_url)
        kind, obj, _ = max(candidates_for_latest, key=lambda c: c[2])

        if kind == 'status' and services.locked_by_blacklist(candidate):
            messages.error(request, services.BLACKLIST_LOCKED)
            return redirect(next_url)
        if kind == 'status':
            self._undo_status(request, candidate, obj)
        elif kind == 'interview':
            self._undo_interview_created(request, candidate, obj)
        elif kind == 'request':
            self._undo_request_created(request, candidate, obj)
        else:
            self._undo_cancel(request, candidate, obj)
        return redirect(next_url)

    def _undo_status(self, request, candidate, last):
        prev_status, undone = last.old_status, last.new_status
        # Undo doesn't erase the transition it's reversing from history -
        # like Ctrl+Z, the action stays on the record (marked is_undone
        # instead of hard-deleted) so the Activity History feed still shows
        # it happened; _build_hiring_stages excludes is_undone rows so the
        # Hiring block's stage cards don't keep showing a decision that no
        # longer holds. (Database rows an action actually *created* - an
        # Interview, an InterviewRequest - are still deleted below/in the
        # other _undo_* methods; only this history log entry is kept.)
        if undone == STATUS.BLACKLISTED:  # unwind blacklist side-effects
            candidate.is_blacklisted = False
            bl = candidate.blacklist_entries.order_by('-blacklisted_at').first()
            if bl:
                bl.delete()
            services.unblacklist_email_if_clear(candidate.email)
        # The status being undone may have had an interview allocated/scheduled
        # for it (e.g. Round 1 -> an interview, then Undo back to Tele Screening)
        # - that interview was only ever justified by the status change that no
        # longer holds, so it shouldn't keep sitting open for the interviewer.
        round_types = ROUND_INTERVIEW_TYPES.get(undone)
        if round_types:
            open_interviews = candidate.interviews.filter(
                round_type__in=round_types, status__in=Interview.OPEN_STATUSES)
            open_requests = candidate.interview_requests.filter(
                round_type__in=round_types, status__in=InterviewRequest.OPEN_STATUSES)
            # ...nor keep sitting on the interviewer's calendar.
            for interview in open_interviews.exclude(calendar_event_id=''):
                calendar_sync.cancel_interview_event(interview, 'This interview was withdrawn by HR.')
            for interview_request in open_requests.exclude(calendar_event_id=''):
                calendar_sync.cancel_request_event(interview_request, 'This interview was withdrawn by HR.')
            open_interviews.update(status=Interview.Status.CANCELLED)
            open_requests.update(status=InterviewRequest.Status.CANCELLED)
        # Mark the row undone first, so the hold read back from history is
        # the one before it (undoing a Move to Future Prospects puts the
        # candidate back on their earlier hold, not still in Future Prospects).
        last.is_undone = True
        last.save(update_fields=['is_undone'])
        candidate.status = prev_status
        candidate.hold_from_status = services.hold_source_from_history(candidate)
        candidate.hold_kind = services.hold_kind_from_history(candidate)
        candidate.save(update_fields=['status', 'hold_from_status', 'hold_kind', 'is_blacklisted', 'updated_at'])
        messages.success(request, f'Last action undone — {candidate.full_name} is back to "{candidate.status_label}".')

    def _undo_interview_created(self, request, candidate, interview):
        # If this interview came from HR approving a candidate's picked slot
        # (interviews.views.InterviewRequestApproveView) rather than a direct
        # schedule, put its InterviewRequest back to awaiting HR's approval -
        # the candidate's pick itself is still valid, only the approval is
        # being undone - instead of leaving it pointing at an interview
        # that's about to stop existing.
        req = InterviewRequest.objects.filter(interview=interview).first()
        if req:
            # The calendar block made at the candidate's pick stays with the
            # request, which is still waiting on HR to approve that pick.
            req.status = InterviewRequest.Status.AWAITING_HR_APPROVAL
            req.interview = None
            req.save(update_fields=['status', 'interview'])
        else:
            calendar_sync.cancel_interview_event(interview, 'This interview was withdrawn by HR.')
        interview.delete()
        messages.success(request, f'Interview schedule undone for {candidate.full_name}.')

    def _undo_request_created(self, request, candidate, interview_request):
        calendar_sync.cancel_request_event(interview_request, 'This interview was withdrawn by HR.')
        interview_request.delete()
        messages.success(request, f'Interviewer allocation undone for {candidate.full_name}.')

    def _undo_cancel(self, request, candidate, interview):
        interview.status = Interview.Status.SCHEDULED
        interview.cancelled_at = None
        interview.save(update_fields=['status', 'cancelled_at'])
        # Cancelling withdrew the meeting; put a fresh one back on the calendar.
        calendar_sync.sync_interview(interview, request.build_absolute_uri(
            reverse('interviewer_candidate', args=[candidate.pk])))
        messages.success(request, f'Interview cancellation undone for {candidate.full_name}.')


class CandidateDeleteView(GroupRequiredMixin, View):
    """Permanently delete a candidate and all their related records."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        candidate = get_object_or_404(Candidate, pk=pk)
        name = candidate.full_name
        candidate.delete()
        messages.success(request, f'Candidate "{name}" and all their records were deleted.')
        next_url = request.POST.get('next')
        if next_url and f'/candidates/{pk}/' in next_url:
            # Deleted from the candidate's own page - that URL is gone now, so
            # fall back to the list the user was working in.
            next_url = None
        return redirect(next_url or _remembered_list_url(request) or reverse('candidate_repository'))


class CandidateBulkRejectView(GroupRequiredMixin, View):
    """Reject several candidates at once, ticked on a list page. Each one gets
    its own history entry, exactly as rejecting them one by one would."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        ids = request.POST.getlist('ids')
        reason = request.POST.get('reason', '').strip()
        performed_by = _performed_by(request)
        reject_code, reject_other, error = reject_reasons.from_post(request.POST)
        if error:
            messages.error(request, error)
            return redirect(request.POST.get('next') or _remembered_list_url(request)
                            or reverse('candidate_repository'))
        candidates = Candidate.objects.filter(pk__in=ids).exclude(
            status__in=[STATUS.REJECTED, STATUS.BLACKLISTED])

        rejected = 0
        for candidate in candidates:
            services.change_status(candidate, STATUS.REJECTED, user=request.user,
                                   remarks=reason or None, performed_by=performed_by,
                                   reject_reason=reject_code, reject_reason_other=reject_other)
            rejected += 1

        skipped = len(ids) - rejected
        if rejected:
            message = f'{rejected} candidate{"s" if rejected != 1 else ""} moved to Rejected.'
            if skipped:
                message += f' {skipped} already rejected or blacklisted and left unchanged.'
            messages.success(request, message)
        else:
            messages.info(request, 'No candidates were rejected.')
        next_url = request.POST.get('next')
        return redirect(next_url or _remembered_list_url(request) or reverse('candidate_repository'))


class CandidateBulkStatusActionView(GroupRequiredMixin, View):
    """Move several ticked candidates to the same status at once (Shortlist,
    Hold, ...). Each one still gets its own history entry, exactly as acting
    on them one by one would; candidates already at that status or in a
    terminal one (Rejected/Blacklisted/Hired) are left untouched."""
    target_status = None
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        ids = request.POST.getlist('ids')
        reason = request.POST.get('reason', '').strip()
        performed_by = _performed_by(request)
        if not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect(request.POST.get('next') or _remembered_list_url(request)
                            or reverse('candidate_repository'))
        candidates = Candidate.objects.filter(pk__in=ids).exclude(
            status__in=[STATUS.REJECTED, STATUS.BLACKLISTED, STATUS.HIRED, self.target_status])

        moved = 0
        for candidate in candidates:
            services.change_status(candidate, self.target_status, user=request.user,
                                   remarks=reason or None, performed_by=performed_by)
            moved += 1

        skipped = len(ids) - moved
        label = self.target_status.label
        if moved:
            message = f'{moved} candidate{"s" if moved != 1 else ""} moved to {label}.'
            if skipped:
                message += f' {skipped} left unchanged (already {label} or a terminal status).'
            messages.success(request, message)
        else:
            messages.info(request, 'No candidates were updated.')
        next_url = request.POST.get('next')
        return redirect(next_url or _remembered_list_url(request) or reverse('candidate_repository'))


class CandidateBulkReopenRejectedView(GroupRequiredMixin, View):
    """Rejected tab: move several ticked Rejected candidates back to Open
    Applications at once, with a required remark (the bulk version of the
    single Reopen). CandidateBulkStatusActionView skips Rejected on purpose,
    so this is its own view. Applications locked by a blacklisted email stay
    Rejected, as with the single Reopen."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        ids = request.POST.getlist('ids')
        reason = request.POST.get('reason', '').strip()
        back = request.POST.get('next') or _remembered_list_url(request) or reverse('candidate_repository')
        if not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect(back)
        performed_by = _performed_by(request)
        moved = 0
        for candidate in Candidate.objects.filter(pk__in=ids, status=STATUS.REJECTED):
            if services.locked_by_blacklist(candidate):
                continue
            services.change_status(candidate, STATUS.OPEN, user=request.user,
                                   remarks=reason, performed_by=performed_by)
            moved += 1
        skipped = len(ids) - moved
        if moved:
            message = f'{moved} candidate(s) moved to Open Applications.'
            if skipped:
                message += f' {skipped} left unchanged (not Rejected, or locked by a blacklisted email).'
            messages.success(request, message)
        else:
            messages.info(request, 'No candidates were moved - only Rejected candidates not locked by a '
                                   'blacklisted email can be moved to Open Applications.')
        return redirect(back)


class CandidateBulkBlacklistView(GroupRequiredMixin, View):
    """Blacklist several ticked candidates at once - a reason is required,
    same as blacklisting one from their own page."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        ids = request.POST.getlist('ids')
        reason = request.POST.get('reason', '').strip()
        performed_by = _performed_by(request)
        if not reason:
            messages.error(request, REMARKS_REQUIRED)
            return redirect(request.POST.get('next') or reverse('candidate_repository'))

        candidates = Candidate.objects.filter(pk__in=ids).exclude(status=STATUS.BLACKLISTED)
        blacklisted = 0
        for candidate in candidates:
            services.blacklist_candidate(candidate, reason, user=request.user, performed_by=performed_by)
            blacklisted += 1

        if blacklisted:
            messages.success(
                request, f'{blacklisted} candidate{"s" if blacklisted != 1 else ""} blacklisted.')
        else:
            messages.info(request, 'No candidates were updated.')
        next_url = request.POST.get('next')
        return redirect(next_url or _remembered_list_url(request) or reverse('candidate_repository'))


class CandidateBulkDeleteView(GroupRequiredMixin, View):
    """Delete several candidates at once, ticked on the Candidate Repository
    (same access as deleting one)."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request):
        ids = request.POST.getlist('ids')
        candidates = list(Candidate.objects.filter(pk__in=ids))
        deleted = len(candidates)
        for candidate in candidates:
            candidate.delete()
        if deleted:
            messages.success(
                request, f'{deleted} candidate{"s" if deleted != 1 else ""} '
                         f'and all their records were deleted.')
        else:
            messages.info(request, 'No candidates were selected.')
        next_url = request.POST.get('next')
        return redirect(next_url or _remembered_list_url(request) or reverse('candidate_repository'))


# ---------------------------------------------------------------------------
# HR admin: Bulk Upload CV
# ---------------------------------------------------------------------------


ALLOWED_CV_EXTENSIONS = ('.pdf', '.doc', '.docx')

RECENT_BATCH_COUNT = 8


def source_options():
    """CANONICAL_SOURCES plus any custom value someone has already typed into
    an "Other" source combobox - Bulk Upload's or a candidate's own Mapped
    Source - so a typed-in value becomes a selectable option everywhere a
    source combobox appears from then on, not just remembered on that one
    candidate/batch. Checked against both Candidate and BulkUploadBatch so a
    custom value used on a batch still counts even if every CV in it failed
    to parse (so no Candidate row ever got created with it)."""
    extra = set(
        Candidate.objects.exclude(source__isnull=True).exclude(source='')
        .exclude(source__in=CANONICAL_SOURCES).values_list('source', flat=True)
    ) | set(
        BulkUploadBatch.objects.exclude(source__isnull=True).exclude(source='')
        .exclude(source__in=CANONICAL_SOURCES).values_list('source', flat=True)
    )
    return list(CANONICAL_SOURCES) + sorted(extra)


def recent_batches(limit=RECENT_BATCH_COUNT):
    """Last few bulk uploads with their counts, so HR can reopen the results of
    a batch after navigating away from the progress screen.

    order_by() is explicit here rather than relying on BulkUploadBatch.Meta's
    default ordering - on this backend (mssql-django), the default ordering
    silently gets dropped once annotate()'s GROUP BY is added, leaving the
    query with no ORDER BY at all and rows back in whatever arbitrary order
    SQL Server feels like - not "most recent first". Confirmed by inspecting
    the generated SQL: no ORDER BY clause without this."""
    waiting = (BulkUploadItem.Status.PENDING, BulkUploadItem.Status.PARSING)
    return (BulkUploadBatch.objects.select_related('job')
            .annotate(
                total=Count('items'),
                success=Count('items', filter=Q(items__status=BulkUploadItem.Status.SUCCESS)),
                errors=Count('items', filter=Q(items__status=BulkUploadItem.Status.ERROR)),
                waiting=Count('items', filter=Q(items__status__in=waiting)),
            ).order_by('-created_at')[:limit])


def _validate_cv_files(files):
    """Returns (errors, ok_files). Rejects the wrong file types / oversized files
    up front rather than paying for a Logic App run that is bound to fail."""
    max_files = int(getattr(settings, 'BULK_UPLOAD_MAX_FILES', 25))
    max_bytes = int(getattr(settings, 'BULK_UPLOAD_MAX_MB', 10)) * 1024 * 1024
    errors = []
    if len(files) > max_files:
        errors.append(f'Upload at most {max_files} CVs at a time (you selected {len(files)}).')
        return errors, []
    ok = []
    for f in files:
        if not f.name.lower().endswith(ALLOWED_CV_EXTENSIONS):
            errors.append(f'{f.name}: only PDF, DOC and DOCX files can be parsed.')
        elif f.size > max_bytes:
            errors.append(f'{f.name}: larger than {max_bytes // (1024 * 1024)} MB.')
        else:
            ok.append(f)
    return errors, ok


class BulkUploadCVView(GroupRequiredMixin, View):
    """Step 1: select vacancy + source, upload multiple CVs. Each file is queued
    as a BulkUploadItem and parsed in the background by the `cv-parse-single`
    Logic App (same extraction as the careers mailbox intake); candidates are
    created only for CVs that parse. HR watches progress on the results screen."""
    template_name = 'candidates/bulk_upload.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request):
        return render(request, self.template_name, {
            'form': BulkUploadForm(),
            'parser_configured': cv_parser.is_configured(),
            'recent_batches': recent_batches(),
            'source_options': source_options(),
        })

    def post(self, request):
        form = BulkUploadForm(request.POST)
        files = request.FILES.getlist('cvs')
        errors, files = _validate_cv_files(files)
        for error in errors:
            messages.error(request, error)
        if not files:
            messages.error(request, 'Select at least one CV file to upload.')
        elif form.is_valid():
            batch = BulkUploadBatch.objects.create(
                job=form.cleaned_data['job'],
                source=form.cleaned_data['source'],
                created_by=request.user,
                performed_by=_performed_by(request),
            )
            for f in files:
                BulkUploadItem.objects.create(batch=batch, filename=f.name[:255], cv_file=f)
            bulk.start_batch(batch)
            return redirect('candidate_bulk_progress', pk=batch.pk)
        return render(request, self.template_name, {
            'form': form,
            'parser_configured': cv_parser.is_configured(),
            'recent_batches': recent_batches(),
            'source_options': source_options(),
        })


class BulkUploadProgressView(GroupRequiredMixin, View):
    """Step 2: live progress while the CVs are parsed, then the results -
    which CVs became candidates and which failed, with a retry for the failures."""
    template_name = 'candidates/bulk_progress.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, pk):
        batch = get_object_or_404(BulkUploadBatch.objects.select_related('job'), pk=pk)
        items, counts = bulk.summarise(batch)
        return render(request, self.template_name, {
            'batch': batch, 'items': items, 'counts': counts,
            'back_url': reverse('candidate_bulk_upload'),
            'back_label': 'Back to Bulk Upload',
        })


class BulkUploadStatusView(GroupRequiredMixin, View):
    """Poll target for the progress page: just the counts, so the page can show
    a live bar and reload itself once the batch is finished."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, pk):
        batch = get_object_or_404(BulkUploadBatch, pk=pk)
        _, counts = bulk.summarise(batch)
        return JsonResponse(counts)


class BulkUploadRetryView(GroupRequiredMixin, View):
    """Re-queue the failed CVs in a batch (same files, no re-upload needed)."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, pk):
        batch = get_object_or_404(BulkUploadBatch, pk=pk)
        # An item that already made its candidate (it failed after the
        # candidate was saved) is not re-read: that would add a second copy.
        requeued = batch.items.filter(
            status=BulkUploadItem.Status.ERROR, candidate__isnull=True).update(
            status=BulkUploadItem.Status.PENDING, error_message=None)
        if requeued:
            bulk.start_batch(batch)
            messages.success(request, f'Retrying {requeued} CV(s).')
        else:
            messages.info(request, 'Nothing to retry in this batch.')
        return redirect('candidate_bulk_progress', pk=batch.pk)


@method_decorator(csrf_exempt, name='dispatch')
class CVExtractAPIView(View):
    """POST a CV (+ optional email context) here, get back every field
    candidates/cv_extraction.py can read from it, as JSON - plus a
    matched_job_id, the model's own best guess at which currently open
    vacancy this application is for (see prompts/cv_extraction.py's
    matched_job_title, rule 11), since sp_intake_add_candidate's own vacancy
    resolution is exact-title-match only and was missing most real
    applications (a vacancy title with a qualifier, an applicant's wording
    with an extra word, two roles named together). Passed through by the
    Logic App into the stored procedure's @matched_job_id parameter, which
    takes priority over that exact match when set. Resolved to an id here
    (not left as a title) since the model can only pick from the exact
    titles it was given, but a title could in principle go stale between
    that call and this lookup (a vacancy closing/archiving mid-request) -
    filtering to still-open here catches that edge case too.

    Also returns `document_type` ('cv' / 'cover_letter' / 'other'): the Logic
    App only creates a candidate for a 'cv', and attaches everything else to
    the candidate from the same email instead (sp_intake_add_attachments). An
    error response has no document_type at all - the Logic App then treats the
    file as a CV, same as before this existed.

    Built for CV-Automation-Flow-Final (see logic_apps/README.md) - the
    careers-mailbox intake Logic App's equivalent of what Bulk Upload CV
    already does in-process via candidates/bulk.py, so that flow can also
    stop depending on Form Recognizer. Called by a Logic App, not a browser,
    so it authenticates via a shared X-Api-Key header (CV_EXTRACT_API_KEY)
    rather than a Django session, and is CSRF-exempt like any other
    machine-to-machine JSON endpoint.
    """

    def post(self, request):
        api_key = getattr(settings, 'CV_EXTRACT_API_KEY', '')
        if not api_key or request.headers.get('X-Api-Key') != api_key:
            return JsonResponse({'status': 'error', 'message': 'Unauthorized.'}, status=401)

        try:
            payload = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'status': 'error', 'message': 'Invalid JSON body.'}, status=400)

        content_b64 = payload.get('content_base64')
        if not content_b64:
            return JsonResponse({'status': 'error', 'message': 'content_base64 is required.'}, status=400)
        try:
            content = base64.b64decode(content_b64, validate=True)
        except (ValueError, TypeError):
            return JsonResponse({'status': 'error', 'message': 'content_base64 is not valid base64.'}, status=400)

        email_context = None
        if payload.get('email_subject') or payload.get('email_body'):
            email_context = (f"Email Subject: {payload.get('email_subject') or ''}\n\n"
                             f"Email Body: {payload.get('email_body') or ''}")

        open_job_titles = list(
            Job.objects.filter(status=Job.Status.OPEN, is_archived=False).values_list('title', flat=True))
        try:
            fields = cv_extraction.extract_profile(
                content, role_hint=payload.get('role_hint'), source_hint=payload.get('source_hint'),
                email_context=email_context, open_job_titles=open_job_titles,
                filename=payload.get('filename'))
        except cv_extraction.CVExtractionError as exc:
            # HTTP 200 with status: error, same convention as the Logic Apps
            # this replaces - the caller reads the body, not the status code.
            return JsonResponse({'status': 'error', 'message': str(exc)})

        matched_title = fields.pop('matched_job_title', None)
        matched_job_id = None
        if matched_title:
            matched_job_id = Job.objects.filter(
                title=matched_title, status=Job.Status.OPEN, is_archived=False).values_list('pk', flat=True).first()
        return JsonResponse({'status': 'ok', 'matched_job_id': matched_job_id, **fields})


class ScoreCandidatesView(GroupRequiredMixin, View):
    """Step 1: pick a role. Shows every vacancy (never "General Application" -
    those candidates aren't mapped to a role to score against) with how many of
    its candidates are still pending a score."""
    template_name = 'candidates/score_candidates.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request):
        jobs = (Job.objects.exclude(title__iexact=GENERAL_APPLICATION)
                .annotate(
                    candidate_total=Count('candidates'),
                    candidate_scored=Count('candidates', filter=Q(
                        candidates__match_state=Candidate.MatchState.DONE)),
                )
                .filter(candidate_total__gt=0)
                .order_by('-created_on'))
        # Pending = unscored AND still worth scoring (scoring.SCORING_SCOPE) -
        # what the Score button will actually work through.
        pending = dict(Candidate.objects.filter(scoring.SCORING_SCOPE, match_state__in=scoring.PENDING_STATES)
                       .values_list('job_id').annotate(n=Count('id')))
        jobs = list(jobs)
        for job in jobs:
            job.candidate_pending = pending.get(job.pk, 0)
        return render(request, self.template_name, {
            'jobs': jobs,
            'scoring_configured': match_scoring.is_configured(),
        })


class ScoreCandidatesRunView(GroupRequiredMixin, View):
    """Kick off (or resume) scoring every pending candidate on one vacancy."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, job_id):
        job = get_object_or_404(Job, pk=job_id)
        if job.title.strip().lower() == GENERAL_APPLICATION.lower():
            messages.error(request, 'General Application candidates aren\'t mapped to a '
                                    'role, so they can\'t be scored.')
            return redirect('candidate_score')
        if not match_scoring.is_configured():
            messages.error(request, 'Scoring is not configured - set AZURE_OPENAI_ENDPOINT '
                                    'and AZURE_OPENAI_KEY.')
            return redirect('candidate_score')
        scoring.start_job_scoring(job)
        return redirect('candidate_score_progress', job_id=job.pk)


class ScoreCandidatesProgressView(GroupRequiredMixin, View):
    """Step 2: live progress while candidates are scored, then the results -
    every candidate mapped to the role with their score."""
    template_name = 'candidates/score_progress.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, job_id):
        job = get_object_or_404(Job, pk=job_id)
        counts = scoring.summarise(job.pk)
        candidates = (job.candidates.order_by(
            F('match_score').desc(nulls_last=True), '-match_scored_at'))
        return render(request, self.template_name, {
            'job': job, 'counts': counts, 'candidates': candidates,
            'back_url': reverse('candidate_score'),
            'back_label': 'Back to Score Candidates',
            'breadcrumb_current': job.title,
        })


class ScoreCandidatesStatusView(GroupRequiredMixin, View):
    """Poll target for the progress page: just the counts, so the page can
    show a live bar and reload itself once the run is finished."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def get(self, request, job_id):
        return JsonResponse(scoring.summarise(job_id))


class ScoringCriteriaView(GroupRequiredMixin, View):
    """HR-editable free text layered on top of match_scoring.py's base
    rubric (e.g. "weight AI/ML skills higher") - one role at a time, since
    what should score higher for an AI role and a Sales role are rarely the
    same thing (see ScoringCriteria's own docstring for how it reaches the
    prompt). Open to Recruiter as well as HR Admin, same as the
    extra_scoring_criteria field on the Vacancy form itself (jobs.views.
    _can_set_scoring_criteria) - there's no reason this dedicated page should
    be more locked down than the other place the same field is edited."""
    template_name = 'candidates/scoring_criteria.html'
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def _job_list(self):
        return (Job.objects.exclude(title__iexact=GENERAL_APPLICATION)
                .select_related('scoring_criteria').order_by('title'))

    def get(self, request):
        job_id = request.GET.get('job') or ''
        job = get_object_or_404(Job, pk=job_id) if job_id else None
        if job is not None and 'preview' in request.GET:
            # How many Open candidates a new cut-off would reject - for the
            # page's confirm before saving.
            cutoff = _parse_cutoff(request.GET.get('preview'))
            count = score_cutoff.below_cutoff(job, cutoff).count() if cutoff is not None else 0
            return JsonResponse({'count': count})
        ctx = {
            'jobs': self._job_list(),
            'selected_job': job_id,
            'job': job,
            'criteria': ScoringCriteria.load_for(job) if job else None,
        }
        return render(request, self.template_name, ctx)

    def post(self, request):
        job = get_object_or_404(Job, pk=request.POST.get('job'))
        page = f"{reverse('scoring_criteria')}?job={job.pk}"
        criteria = ScoringCriteria.load_for(job)
        cutoff = criteria.reject_below
        if 'reject_below' in request.POST:
            cutoff = _parse_cutoff(request.POST.get('reject_below'))
            if cutoff is None:
                messages.error(request, CUTOFF_INVALID)
                return redirect(page)
        cutoff_changed = cutoff != criteria.reject_below
        criteria.extra_instructions = request.POST.get('extra_instructions', '').strip()
        criteria.reject_below = cutoff
        criteria.updated_by = request.user
        criteria.save(update_fields=['extra_instructions', 'reject_below', 'updated_by', 'updated_at'])
        message = (f'Scoring criteria for "{job.title}" saved. New scores for this role will use it '
                   'right away - already-scored candidates keep their old score until re-scored.')
        if cutoff_changed:
            rejected = score_cutoff.apply_cutoff_for_job(job, cutoff)
            if rejected:
                message += f' {rejected} open candidate(s) below {cutoff} were rejected.'
        messages.success(request, message)
        return redirect(page)


CUTOFF_INVALID = 'Cut-off must be a whole number from 0 to 100.'


def _parse_cutoff(value):
    """A cut-off typed by HR as an int 0-100, or None if it isn't one."""
    value = (value or '').strip()
    if not value.isdigit():
        return None
    number = int(value)
    return number if number <= 100 else None


class ScoringCriteriaRescoreView(GroupRequiredMixin, View):
    """Force every Active Pool / Open Applications candidate for one role to
    be re-scored in the background - offered right on the Scoring Criteria
    page, since saving new criteria text has no effect on anyone already
    scored until they're re-scored (see candidates.scoring.start_bulk_rescore).
    Scoped to this one role, not every role - criteria (and so the reason to
    re-score) is per-role now. Same access as ScoringCriteriaView itself -
    Recruiter can save criteria on this page, so it needs this button to
    work too."""
    allowed_groups = (HR_ADMIN, RECRUITER, HIRING_MANAGER)

    def post(self, request, job_id):
        job = get_object_or_404(Job, pk=job_id)
        if not match_scoring.is_configured():
            messages.error(request, 'Scoring is not configured - set AZURE_OPENAI_ENDPOINT '
                                    'and AZURE_OPENAI_KEY.')
        else:
            count = scoring.start_bulk_rescore(job=job)
            messages.success(request, f'Re-scoring {count} candidate(s) for "{job.title}" in the '
                                      'background - scores will update over the next few minutes.')
        return redirect(f"{reverse('scoring_criteria')}?job={job.pk}")
