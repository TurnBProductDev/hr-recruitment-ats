import json
import os
import re
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job


# Canonical recruitment-source names. Every writer (careers form, bulk upload,
# the Logic App intake proc, the legacy importer) must use these exact strings —
# a variant spelling silently splits one source into two on the dashboard.
CAREERS = 'Careers'
CANONICAL_SOURCES = [CAREERS, 'Linked In', 'Referral', 'Naukri', 'Agency', 'Other']

# Known messy spellings -> canonical. Keyed by the value lowercased with spaces
# removed, so 'LinkedIn', 'linked in', 'LINKEDIN' all collapse to 'Linked In'.
# The SQL mirror of this lives in sql/sp_intake_add_candidate.sql — keep them in sync.
_SOURCE_ALIASES = {
    'linkedin': 'Linked In',
    'careers': CAREERS,
    'careersportal': CAREERS,
    'referral': 'Referral',
    'employeereference': 'Referral',
    'naukri': 'Naukri',
    'agency': 'Agency',
}


# Stand-in address for a candidate whose CV had no readable email (bulk upload).
# Never entered into the email registry, so it can't count as a duplicate.
PLACEHOLDER_EMAIL_DOMAIN = 'placeholder.local'


def canonical_source(value):
    """Map a raw source string onto its canonical name (leaves unknown ones as-is,
    only trimmed). Applied on every save so the dashboard never splits a source."""
    if not value:
        return value
    s = value.strip()
    return _SOURCE_ALIASES.get(s.lower().replace(' ', ''), s)


def generate_candidate_code():
    """Candidate code: ID + current year + 5-digit sequence, resetting per year.
    e.g. ID202600001. Sequence continues from the highest code for this year."""
    prefix = f"ID{timezone.now():%Y}"
    last = (Candidate.objects.filter(candidate_code__startswith=prefix)
            .order_by('-candidate_code').values_list('candidate_code', flat=True).first())
    seq = 1
    if last:
        tail = last[len(prefix):]
        if tail.isdigit():
            seq = int(tail) + 1
    return f"{prefix}{seq:05d}"


def candidate_resume_path(instance, filename):
    """cvs/<job_id>/<candidate_code>/resume.<ext> - matches the Blob Storage
    layout the design calls for; swapping DEFAULT_FILE_STORAGE to Azure Blob
    later needs no change here."""
    ext = filename.rsplit('.', 1)[-1] if '.' in filename else 'pdf'
    job_part = instance.job_id or 'general'
    return f"cvs/{job_part}/{instance.candidate_code}/resume.{ext}"


class Candidate(models.Model):
    class MatchState(models.TextChoices):
        PENDING = 'PENDING', 'Not scored'
        SCORING = 'SCORING', 'Scoring'
        DONE = 'DONE', 'Scored'
        ERROR = 'ERROR', 'Failed'

    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Open'
        SHORTLISTED = 'SHORTLISTED', 'Qualified'
        ROUND1 = 'ROUND1', 'Round 1'
        INTERVIEW = 'INTERVIEW', 'Round 2'
        FINAL_SELECTION = 'FINAL_SELECTION', 'Final Selection'
        HIRED = 'HIRED', 'Hired'
        REJECTED = 'REJECTED', 'Rejected'
        BLACKLISTED = 'BLACKLISTED', 'Blacklisted'
        # Hold can be applied from any stage, not just screening. The stored
        # value stays SCREENING_HOLD so existing rows, links and the badge
        # colour keep working; what the user sees is the stage they were held
        # at - "Interview Hold", "Round 1 Hold" - see hold_label().
        SCREENING_HOLD = 'SCREENING_HOLD', 'Hold'

    class HoldKind(models.TextChoices):
        # Only meaningful for a hold taken at Round 1/Round 2 - whether the
        # round's interview had actually taken place yet. See
        # services.hold_kind_for and hold_label().
        INTERVIEW = 'INTERVIEW', 'Interview Hold'
        RESULT = 'RESULT', 'Interview Result Hold'
        # Shelved for future openings (Move to Future Prospects, or closing
        # the vacancy) - see FUTURE_PROSPECT below. A plain Hold at CV
        # screening is not one: it stays on the Repository's Hold tab.
        FUTURE = 'FUTURE', 'Future Prospect'

    candidate_code = models.CharField(max_length=20, unique=True, blank=True)
    job = models.ForeignKey(Job, on_delete=models.SET_NULL, null=True, blank=True, related_name='candidates')

    full_name = models.CharField(max_length=255)
    email = models.EmailField()
    phone = models.CharField(max_length=20, blank=True, null=True)
    dob = models.DateField(blank=True, null=True)
    current_location = models.CharField(max_length=255, blank=True, null=True)

    qualification = models.CharField('Last Education', max_length=255, blank=True, null=True)
    institution = models.CharField('Last Institution', max_length=255, blank=True, null=True)
    last_role = models.CharField(max_length=255, blank=True, null=True)
    last_company = models.CharField(max_length=255, blank=True, null=True)
    total_experience_years = models.DecimalField(max_digits=5, decimal_places=1, null=True, blank=True)
    skills = models.TextField(blank=True, null=True)

    linkedin = models.URLField(blank=True, null=True)
    portfolio_url = models.URLField(blank=True, null=True)
    notice_period = models.CharField(max_length=100, blank=True, null=True)
    expected_salary = models.CharField(max_length=100, blank=True, null=True)
    current_salary = models.CharField(max_length=100, blank=True, null=True)

    status = models.CharField(max_length=30, choices=Status.choices, default=Status.OPEN)
    # Which stage the candidate was at when put on Hold, so the hold can be
    # named after it. Blank for anyone not on hold. Kept on the row (the same
    # thing is derivable from history) so candidate lists need no extra query.
    hold_from_status = models.CharField(max_length=30, blank=True, default='')
    # For a Round 1/Round 2 hold: held before the interview took place
    # (INTERVIEW - not scheduled yet, cancelled, no-show) or after it
    # (RESULT - Hold picked as the result, or after the interview was marked
    # Done). Null for every other hold and anyone not on hold. Nullable, not
    # default='', so sp_intake_add_candidate's INSERT needn't list it.
    hold_kind = models.CharField(max_length=20, choices=HoldKind.choices, blank=True, null=True)
    # Which role HR thinks might suit this candidate later, set when moving
    # them to Future Prospects (services.move_to_future_prospects) - distinct
    # from `job` (the vacancy they actually applied to), so Future Prospects
    # can be filtered by it.
    suggested_role = models.ForeignKey(
        Job, on_delete=models.SET_NULL, null=True, blank=True, related_name='future_prospect_candidates')
    # "Other" on the Move to Future modal: a role HR typed in that isn't one of
    # our vacancies. Mutually exclusive with suggested_role - see
    # services.move_to_future_prospects, which clears whichever isn't used.
    suggested_role_text = models.CharField(max_length=255, blank=True, default='')
    source = models.CharField(max_length=255, blank=True, null=True)
    # The position the applicant actually asked for, as written on the CV / in the
    # application email. `job` is where we filed them, which is often
    # "General Application" when the text matched no open vacancy - this keeps the
    # original wording so those applicants can still be sorted by what they wanted.
    role_applied = models.CharField('Applied Position', max_length=255, blank=True, null=True)
    resume_blob_url = models.FileField('Resume', upload_to=candidate_resume_path, blank=True, null=True)
    resume_url = models.URLField('Resume Link', max_length=1000, blank=True, null=True,
                                 help_text='External link to the resume (e.g. SharePoint/Drive).')
    # The careers-mailbox email this candidate came from (its Internet
    # Message-ID), set by sp_intake_add_candidate. Lets the intake skip a
    # second row for the same person from the same email (a CV sent as both
    # .pdf and .docx) and find the candidate to attach that email's cover
    # letter to (sp_intake_add_attachments). Null for every other source.
    source_message_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)

    is_duplicate = models.BooleanField(default=False)
    is_blacklisted = models.BooleanField(default=False)
    is_on_hold = models.BooleanField(default=False)
    cv_summary = models.TextField('AI CV Summary', blank=True, null=True,
                                  help_text='Short AI-generated summary of the resume.')
    # The resume's full text, read from the CV file itself (see
    # candidates/cv_text.py) so Score Candidates judges the whole CV, not just
    # the parsed fields/summary. cv_text_ref records which file it came from,
    # so replacing the resume makes it re-read instead of scoring stale text.
    cv_text = models.TextField('CV Text', blank=True, null=True)
    # Nullable on purpose: rows are also inserted outside Django (the careers
    # mailbox Logic App's sp_intake_add_candidate), which doesn't list this
    # column - NOT NULL with only a Django-side default made those INSERTs
    # fail (2026-11-13). Every column added to Candidate must be nullable or
    # carry a database default for the same reason.
    cv_text_ref = models.CharField(max_length=1000, blank=True, null=True, default='')

    # 10 AI-generated Tele Screening call questions, based on the CV - see
    # candidates/screening_questions.py. Generated once (on first View/Generate
    # click) and reused after that; JSON list of strings.
    screening_questions = models.TextField('Tele Screening Questions', blank=True, null=True)

    # AI match score against the mapped vacancy's JD (0-100). Never computed for
    # "General Application" - see candidates/match_scoring.py. match_breakdown
    # holds the raw JSON (sub-scores + matched/missing skills) for the detail page.
    match_score = models.PositiveSmallIntegerField(blank=True, null=True)
    match_breakdown = models.TextField(blank=True, null=True)
    match_rationale = models.TextField(blank=True, null=True)
    match_state = models.CharField(max_length=10, choices=MatchState.choices, default=MatchState.PENDING)
    match_error = models.TextField(blank=True, null=True)
    match_scored_at = models.DateTimeField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.full_name} ({self.email})"

    def save(self, *args, **kwargs):
        if not self.candidate_code:
            self.candidate_code = generate_candidate_code()
        self.source = canonical_source(self.source)
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse('candidate_timeline', args=[self.pk])

    @property
    def status_label(self):
        """What the status is called on screen. A hold is named after the stage
        it was taken at, so the badge reads "Round 2 Hold", not just "Hold".
        Round 1/Round 2 additionally say whether an interview is actually
        booked yet - "Round 1" alone doesn't tell HR whether they still need
        to act, so it reads "Round 1 - Schedule Pending" until an Interview
        row for that round is actually Scheduled/Rescheduled. Once that
        round's latest interview is marked Done it reads "Decision Pending"
        (HR still has to Clear/Reject), and if it was cancelled, "Interview
        Cancelled" - the same latest-row rule the timeline's stage card uses."""
        if self.status == self.Status.SCREENING_HOLD:
            return hold_label(self.hold_from_status, self.hold_kind)
        if self.status in (self.Status.ROUND1, self.Status.INTERVIEW):
            from interviews.models import Interview  # local: interviews.models imports Candidate
            round_types = (
                (Interview.RoundType.ROUND1,) if self.status == self.Status.ROUND1 else
                (Interview.RoundType.ROUND2, Interview.RoundType.TECHNICAL, Interview.RoundType.MANAGERIAL,
                 Interview.RoundType.FINAL, Interview.RoundType.HR))
            statuses = list(self.interviews.filter(round_type__in=round_types)
                            .order_by('-pk').values_list('status', flat=True))
            latest = statuses[0] if statuses else None
            if any(s in Interview.OPEN_STATUSES for s in statuses):
                suffix = 'Scheduled'
            elif latest == Interview.Status.COMPLETED:
                suffix = 'Decision Pending'
            elif latest == Interview.Status.CANCELLED:
                suffix = 'Interview Cancelled'
            else:
                suffix = 'Schedule Pending'
            return f'{self.get_status_display()} - {suffix}'
        return self.get_status_display()

    @property
    def resume_action(self):
        """The move offered to a held candidate: the stage after the one they
        were held at, so a Round 1 Hold is taken off hold into Round 2.
        Falls back to Qualified when the stage was never recorded."""
        url_name, stage = HOLD_RESUME_ACTIONS.get(
            self.hold_from_status, HOLD_RESUME_ACTIONS[self.Status.OPEN])
        return {'url_name': url_name, 'stage': stage, 'label': f'Move to {stage}'}

    @property
    def email_is_placeholder(self):
        """True when no real email was found (bulk upload / unparsed CV) - the
        row carries a pending-*@placeholder.local stand-in for HR to replace."""
        return (self.email or '').endswith(f'@{PLACEHOLDER_EMAIL_DOMAIN}')

    @property
    def latest_interview(self):
        """Most recent interview (uses the prefetch cache when available)."""
        ivs = list(self.interviews.all())
        return ivs[-1] if ivs else None

    @property
    def match_breakdown_parsed(self):
        if not self.match_breakdown:
            return {}
        try:
            return json.loads(self.match_breakdown)
        except ValueError:
            return {}

    @property
    def cv_summary_markdown(self):
        """cv_summary as Markdown for the profile page's client-side renderer.
        Summaries from before the CV-summary prompt switched to Markdown are
        one plain paragraph - split those into sentence bullets here so they
        read as a scannable list instead of a wall of text. Summaries that
        already carry real Markdown (headings/tables/bullets) pass through
        untouched."""
        text = (self.cv_summary or '').strip()
        if not text or re.search(r'(^|\n)\s*(#{1,6}\s|[-*]\s|\|)', text):
            return text
        sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+(?=[A-Z])', text) if s.strip()]
        if len(sentences) < 2:
            return text
        return '\n'.join(f'- {s}' for s in sentences)

    @property
    def cv_summary_details_markdown(self):
        """cv_summary_markdown minus its own generic "Candidate Overview"
        section - shown instead of the full summary once CV scoring has
        written a role-specific Candidate Overview (match_breakdown
        'overview'), so the profile page doesn't show two overviews."""
        text = self.cv_summary_markdown
        stripped = re.sub(r'(?ims)^#{1,6}\s*candidate overview\s*$.*?(?=^#{1,6}\s|\Z)', '', text).strip()
        return stripped or text


# A Future Prospect: on hold and shelved for future openings - moved there
# with the Move to Future Prospects button or when its vacancy was closed
# (services.move_to_future_prospects). Listed on the Future Prospects page
# and counted as Rejected on the dashboard. Any other hold, including a plain
# Hold at CV screening, is an active hold on the Repository's Hold tab.
FUTURE_PROSPECT = models.Q(status=Candidate.Status.SCREENING_HOLD, hold_kind=Candidate.HoldKind.FUTURE)

# A hold taken at the Open stage is what this app has always called a
# "Screening Hold"; every other stage simply names itself.
HOLD_STAGE_NAMES = {Candidate.Status.OPEN: 'Screening'}

# The pipeline stages a hold can be taken at, and where lifting it goes: back
# into the pipeline at the next stage, so a Round 1 Hold resumes at Round 2.
# A Future Prospect (held before ever being screened - see
# services.move_to_future_prospects) is the one exception: resuming them
# doesn't jump straight to Qualified, it starts the application over at
# Applied, so they go through CV Screening's own Qualify step again.
HOLD_RESUME_ACTIONS = {
    Candidate.Status.OPEN: ('candidate_reopen', 'Applied'),
    Candidate.Status.SHORTLISTED: ('candidate_round1', 'Round 1'),
    Candidate.Status.ROUND1: ('candidate_interview_stage', 'Round 2'),
    Candidate.Status.INTERVIEW: ('candidate_final_selection', 'Final Selection'),
    Candidate.Status.FINAL_SELECTION: ('candidate_hire', 'Hired'),
}
HOLD_STAGES = tuple(HOLD_RESUME_ACTIONS)


# Stages whose hold is further split by Candidate.HoldKind.
INTERVIEW_HOLD_STAGES = (Candidate.Status.ROUND1, Candidate.Status.INTERVIEW)


def hold_label(from_status, kind=None):
    """Name a hold after the stage it was taken at - "Final Selection Hold".
    A Round 1/Round 2 hold also says whether the interview had happened:
    "Round 1 Interview Hold" (before) vs "Round 1 Interview Result Hold"
    (after). Plain "Hold" when the stage was never recorded."""
    plain = Candidate.Status.SCREENING_HOLD.label
    if kind == Candidate.HoldKind.FUTURE:
        return Candidate.HoldKind.FUTURE.label
    if not from_status or from_status == Candidate.Status.SCREENING_HOLD:
        return plain
    stage = (HOLD_STAGE_NAMES.get(from_status)
             or dict(Candidate.Status.choices).get(from_status, from_status))
    if from_status in INTERVIEW_HOLD_STAGES and kind in Candidate.HoldKind.values:
        return f'{stage} {Candidate.HoldKind(kind).label}'
    return f'{stage} {plain}'


class CandidateEducation(models.Model):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='education')
    qualification = models.CharField(max_length=255)
    institution = models.CharField(max_length=255, blank=True, null=True)
    year_completed = models.PositiveIntegerField(blank=True, null=True)
    percentage = models.DecimalField(max_digits=5, decimal_places=2, blank=True, null=True)
    specialization = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        ordering = ['-year_completed']

    def __str__(self):
        return f"{self.qualification} - {self.institution or ''}"


class CandidateExperience(models.Model):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='experience_set')
    company_name = models.CharField(max_length=255)
    designation = models.CharField(max_length=255, blank=True, null=True)
    start_date = models.DateField(blank=True, null=True)
    end_date = models.DateField(blank=True, null=True)
    total_experience = models.DecimalField(max_digits=5, decimal_places=1, blank=True, null=True)
    skills = models.CharField(max_length=500, blank=True, null=True)

    class Meta:
        ordering = ['-start_date']

    def __str__(self):
        return f"{self.designation or ''} @ {self.company_name}"


class CandidateStatusHistory(models.Model):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='history')
    old_status = models.CharField(max_length=30, blank=True)
    new_status = models.CharField(max_length=30)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    performed_by = models.CharField('Done by', max_length=150, blank=True, null=True,
                                    help_text='Who actually performed this action (free text).')
    remarks = models.TextField(blank=True, null=True)
    # default (not auto_now_add) so historical dates can be backfilled on import
    changed_at = models.DateTimeField(default=timezone.now, db_index=True)
    # Set by CandidateRevertLastActionView instead of deleting this row - the
    # transition still happened and stays visible on the Activity History
    # feed, but is excluded when reconstructing the Hiring block's stage
    # decisions/dates (see candidates.views._build_hiring_stages) so an
    # undone "Cleared"/"Reject"/etc. doesn't keep showing as if it still held.
    is_undone = models.BooleanField(default=False)
    # Candidate.HoldKind for a row that put a Round 1/Round 2 candidate on
    # hold, so the Activity History and Undo name that hold the same way the
    # candidate's own badge did. Null otherwise.
    hold_kind = models.CharField(max_length=20, blank=True, null=True)
    # On a row that rejected the candidate: which Reject Reason HR picked
    # (candidates/reject_reasons.py - a code, e.g. 'TECHNICAL_GAP') and, for
    # "Other", the reason they typed. `remarks` holds any extra detail.
    # Nullable on purpose: the careers-intake stored procedure inserts history
    # rows with an explicit column list that doesn't include these.
    reject_reason = models.CharField(max_length=40, blank=True, null=True, db_index=True)
    reject_reason_other = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        ordering = ['-changed_at']
        verbose_name_plural = 'Candidate status histories'
        indexes = [models.Index(fields=['new_status', 'changed_at'])]

    @property
    def reject_reason_label(self):
        from .reject_reasons import label
        return label(self.reject_reason, self.reject_reason_other)

    def __str__(self):
        return f"{self.candidate.full_name}: {self.old_status} -> {self.new_status}"


class Blacklist(models.Model):
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='blacklist_entries')
    reason = models.TextField()
    blacklisted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    blacklisted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-blacklisted_at']

    def __str__(self):
        return f"{self.candidate.full_name} blacklisted on {self.blacklisted_at:%Y-%m-%d}"


class EmailRegistry(models.Model):
    """Fast duplicate-detection lookup: one row per unique applicant email."""
    email = models.EmailField(unique=True)
    first_candidate = models.ForeignKey(
        Candidate, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    application_count = models.PositiveIntegerField(default=1)
    last_applied_at = models.DateTimeField(auto_now=True)
    # Set the first time any application from this email is blacklisted;
    # cleared only when that blacklisting is undone. Lives here rather than
    # only in Blacklist (which cascades away with its candidate) so deleting
    # the blacklisted record never lets the email back in - see
    # candidates/duplicate_rule.py.
    blacklisted_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.email} ({self.application_count} applications)"


class DuplicateRuleState(models.Model):
    """Single row: the highest Candidate id the 6-month duplicate rule
    (candidates/duplicate_rule.py) has already checked. Every candidate above
    it is new and still to be checked - whichever route created it, including
    the careers-mailbox stored procedure, which never runs Python."""
    last_candidate_id = models.BigIntegerField(default=0)

    def __str__(self):
        return f"Duplicate rule checked up to candidate {self.last_candidate_id}"


class EmailLog(models.Model):
    """One row per rejection / interview-invite email the app tried to send to
    a candidate - sent, failed, or deliberately skipped ("Reject Without
    Email"). Answers "was this candidate emailed?" in-app; before this the
    only record was the Logic App's own run history in Azure (see
    candidates/email_log.py)."""

    class Kind(models.TextChoices):
        REJECTION = 'REJECTION', 'Rejection email'
        INVITE = 'INVITE', 'Interview invitation'

    class Status(models.TextChoices):
        SENT = 'SENT', 'Sent'
        FAILED = 'FAILED', 'Failed'
        SKIPPED = 'SKIPPED', 'Not sent'

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='email_logs')
    interview = models.ForeignKey('interviews.Interview', on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='email_logs')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=20, choices=Status.choices)
    to_email = models.CharField(max_length=254, blank=True, default='')
    cc = models.CharField(max_length=1000, blank=True, default='')
    error = models.CharField(max_length=500, blank=True, default='')
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    performed_by = models.CharField(max_length=255, blank=True, default='')
    # Rejections from before tracking began (migration 0030), recorded as sent.
    is_legacy = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.get_kind_display()} to {self.to_email}: {self.get_status_display()}'


class Note(models.Model):
    """Free-text HR notes on a candidate, e.g. "Strong communication,
    salary expectation high"."""
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='notes')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Note on {self.candidate.full_name} by {self.author}"


class CommunicationLog(models.Model):
    class Channel(models.TextChoices):
        PHONE = 'PHONE', 'Phone'
        INTERVIEW = 'INTERVIEW', 'Interview'
        EMAIL = 'EMAIL', 'Email'
        OTHER = 'OTHER', 'Other'

    class Outcome(models.TextChoices):
        UNABLE = 'UNABLE', 'Unable to connect'
        CALLBACK = 'CALLBACK', 'Call back'
        NOT_TURNED_UP = 'NOT_TURNED_UP', 'Not turned up'
        ATTENDED = 'ATTENDED', 'Attended'
        SHORTLISTED = 'SHORTLISTED', 'Shortlisted after call'
        NOT_SHORTLISTED = 'NOT_SHORTLISTED', 'Not shortlisted'

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='communication_logs')
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.EMAIL)
    outcome = models.CharField(max_length=20, choices=Outcome.choices, blank=True, null=True)
    subject = models.CharField(max_length=255, blank=True, null=True)
    message = models.TextField(blank=True, null=True)
    logged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    # default (not auto_now_add) so the real call date can be set on import
    logged_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ['-logged_at']

    def __str__(self):
        return f"{self.get_channel_display()} with {self.candidate.full_name} on {self.logged_at:%Y-%m-%d}"


class Attachment(models.Model):
    """Extra documents beyond the resume (ID proof, certificates, etc.).

    Either an uploaded `file`, or a `url` - a document the careers-mailbox
    intake already filed to blob storage/SharePoint (a cover letter sent with
    the CV, see sp_intake_add_attachments). Open it via `candidate_attachment`,
    never `url` directly: a blob URL needs signing."""
    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to='attachments/', blank=True)
    url = models.URLField(max_length=1000, blank=True, null=True)
    label = models.CharField(max_length=255, blank=True, null=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return self.label or self.file.name


def bulk_cv_path(instance, filename):
    """bulk_cvs/<batch_id>/<uuid>_<original name> - the uploaded file is kept
    even when parsing fails, so HR can retry the same file later."""
    stem = os.path.basename(filename)[-120:]
    return f"bulk_cvs/{instance.batch_id or 'pending'}/{uuid.uuid4().hex[:8]}_{stem}"


class BulkUploadBatch(models.Model):
    """One "Bulk Upload CV" submission: the vacancy + source HR picked, plus one
    BulkUploadItem per file. Candidates are only created for items that parse
    successfully, so a failed CV never leaves a half-filled row in the
    repository."""
    job = models.ForeignKey(Job, on_delete=models.SET_NULL, null=True, blank=True, related_name='bulk_batches')
    source = models.CharField(max_length=255, blank=True, null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    performed_by = models.CharField('Done by', max_length=150, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Bulk upload #{self.pk} ({self.job.title if self.job else 'no vacancy'})"

    @property
    def is_finished(self):
        return not self.items.filter(
            status__in=[BulkUploadItem.Status.PENDING, BulkUploadItem.Status.PARSING]
        ).exists()


class BulkUploadItem(models.Model):
    """One CV inside a batch, tracked from upload through parsing to the
    candidate row it produced (or the error that stopped it)."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Waiting'
        PARSING = 'PARSING', 'Parsing'
        SUCCESS = 'SUCCESS', 'Added'
        ERROR = 'ERROR', 'Failed'

    batch = models.ForeignKey(BulkUploadBatch, on_delete=models.CASCADE, related_name='items')
    filename = models.CharField(max_length=255)
    cv_file = models.FileField(upload_to=bulk_cv_path)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    # Non-fatal note, e.g. "no email found in the CV" - the candidate is still created.
    warning = models.CharField(max_length=255, blank=True, null=True)
    error_message = models.TextField(blank=True, null=True)
    # Raw JSON the Logic App returned, kept for troubleshooting. TextField rather
    # than JSONField so the Azure SQL backend needs no JSON column support.
    parsed_json = models.TextField(blank=True, null=True)
    candidate = models.ForeignKey(Candidate, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['pk']

    def __str__(self):
        return f"{self.filename} ({self.get_status_display()})"

    @property
    def parsed(self):
        if not self.parsed_json:
            return {}
        try:
            return json.loads(self.parsed_json)
        except ValueError:
            return {}


class Offer(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Draft'
        SENT = 'SENT', 'Sent'
        ACCEPTED = 'ACCEPTED', 'Accepted'
        DECLINED = 'DECLINED', 'Declined'

    candidate = models.ForeignKey(Candidate, on_delete=models.CASCADE, related_name='offers')
    offer_letter = models.FileField(upload_to='offers/', blank=True, null=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    sent_at = models.DateTimeField(blank=True, null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Offer for {self.candidate.full_name} ({self.get_status_display()})"


DEFAULT_REJECT_BELOW = 40


class ScoringCriteria(models.Model):
    """Free-text criteria HR can layer on top of the base scoring rubric
    (candidates/match_scoring.py's SYSTEM_PROMPT) for one specific role -
    e.g. "weight AI/ML skills higher" for an AI role, "prefer 3+ years in
    IT" for a technical one. Criteria genuinely differs by role, so this is
    one row per Job (load_for(job) gets or creates it), not a single global
    row. Edited from the web app (candidates/views.py::ScoringCriteriaView),
    not code, so it can change without a deploy - see match_scoring.py's
    docstring for how it's folded into the prompt and the scoring cache key."""
    job = models.OneToOneField(Job, on_delete=models.CASCADE, related_name='scoring_criteria')
    extra_instructions = models.TextField(blank=True, default='')
    # CV score cut-off: an Open Applications candidate for this role scored
    # below it is rejected automatically (candidates/score_cutoff.py). 0 = off.
    reject_below = models.PositiveSmallIntegerField(
        default=DEFAULT_REJECT_BELOW, validators=[MaxValueValidator(100)],
        help_text='Open Applications scored below this are auto-rejected. 0 turns it off.')
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = 'Scoring Criteria'
        verbose_name_plural = 'Scoring Criteria'

    def __str__(self):
        return f'Scoring Criteria for {self.job.title}'

    @classmethod
    def load_for(cls, job):
        obj, _ = cls.objects.get_or_create(job=job)
        return obj
