"""Actions Ask the ATS can take on a candidate - only after the user clicks
Confirm.

The AI never changes anything itself. Its `propose_action` tool only checks
that the action is allowed right now and builds a proposal; the chat shows
it as a card with Confirm / Cancel. The proposal travels as a signed,
short-lived token, so the browser can't alter it. Confirm posts the token
to ConfirmActionView, which checks everything again against the
candidate's current state and then runs the same code as the app's own
buttons (candidates.views.apply_stage_action).

Allowed: add a note, move to the next stage (Qualified / Shortlisted /
Cleared - never Hire), Hold, Reject (with a Reject Reason, no email) and
Reopen a Rejected candidate. One candidate per action. HR Admin and
Recruiter only. Recorded as "<user> (via Ask the ATS)".
"""
import hashlib

from django.core import signing
from django.core.cache import cache
from django.urls import reverse

from candidates import reject_reasons, services
from candidates.models import Candidate, Note
from candidates.permissions import HR_ADMIN, RECRUITER

S = Candidate.Status
ACTIONS = ('add_note', 'advance', 'hold', 'reject', 'reopen')
ACTION_GROUPS = (HR_ADMIN, RECRUITER)
TOKEN_SALT = 'askats-action'
TOKEN_MAX_AGE = 15 * 60
VIA = ' (via Ask the ATS)'
MAX_REMARKS = 2000


class ActionError(Exception):
    """Why the action can't be done - shown to the user (and the AI)."""


def can_act(user):
    if not (user and user.is_authenticated):
        return False
    return user.is_superuser or user.groups.filter(name__in=ACTION_GROUPS).exists()


def _stage_status(candidate):
    """The stage a candidate is at - for a Hold, the stage it was taken at."""
    if candidate.status == S.SCREENING_HOLD:
        return candidate.hold_from_status or S.OPEN
    return candidate.status


def _advance_action(candidate):
    """The stage card's forward button for this candidate, or None. Hire is
    left to the candidate's page."""
    from candidates.views import HIRING_STAGES
    stage = next((st for st in HIRING_STAGES if st['status'] == _stage_status(candidate)), None)
    if not stage:
        return None
    action = next((a for a in stage['actions'] if a['tone'] == 'advance'), None)
    if not action or action['target'] == S.HIRED:
        return None
    return {'target': action['target'], 'label': action['label'], 'stage': stage['label']}


def _vacancy(candidate):
    return candidate.job.title if candidate.job else 'no vacancy'


def check(args):
    """A proposal dict for an allowed action, or ActionError saying why not.
    `args` comes from the AI's propose_action call."""
    action = str(args.get('action') or '').strip().lower()
    if action not in ACTIONS:
        raise ActionError(f'Unknown action - use one of {", ".join(ACTIONS)}.')
    try:
        candidate = Candidate.objects.select_related('job').get(pk=int(args.get('candidate_id')))
    except (TypeError, ValueError, Candidate.DoesNotExist):
        raise ActionError('No candidate with that id - use search_candidates to find the id first.')
    remarks = str(args.get('remarks') or '').strip()[:MAX_REMARKS]
    proposal = {'action': action, 'candidate_id': candidate.pk, 'remarks': remarks,
                'expect_status': candidate.status, 'expect_hold_from': candidate.hold_from_status or ''}
    current = candidate.status_label

    if action == 'add_note':
        if not remarks:
            raise ActionError('What should the note say? Ask the user for the note text.')
        proposal.update(title=f'Add a note to {candidate.full_name}', target_label='Note')
        return proposal

    terminal = (S.REJECTED, S.BLACKLISTED, S.HIRED)
    if action in ('advance', 'hold', 'reopen') and services.locked_by_blacklist(candidate):
        raise ActionError(services.BLACKLIST_LOCKED)

    if action == 'advance':
        step = _advance_action(candidate) if candidate.status not in terminal else None
        if not step:
            raise ActionError(f'{candidate.full_name} is "{current}" - there is no next stage to move them to '
                              'from the chat (Hire is done on the candidate\'s page).')
        proposal.update(target=step['target'], title=f'{step["label"]}: {candidate.full_name}',
                        target_label=f'{step["label"]} (moves to {S(step["target"]).label})')
    elif action == 'hold':
        if candidate.status in terminal or candidate.status == S.SCREENING_HOLD:
            raise ActionError(f'{candidate.full_name} is "{current}" and can\'t be put on Hold.')
        proposal.update(target=S.SCREENING_HOLD, title=f'Hold {candidate.full_name}', target_label='Hold')
    elif action == 'reopen':
        if candidate.status != S.REJECTED:
            raise ActionError(f'Only a Rejected candidate can be reopened - {candidate.full_name} is "{current}".')
        proposal.update(target=S.OPEN, title=f'Reopen {candidate.full_name}',
                        target_label='Open Applications (CV Screening)')
    elif action == 'reject':
        if candidate.status in terminal:
            raise ActionError(f'{candidate.full_name} is already "{current}".')
        code = str(args.get('reject_reason') or '').strip().upper()
        other = str(args.get('reject_reason_other') or '').strip()[:255]
        if code not in reject_reasons.SELECTABLE:
            raise ActionError('Pick a Reject Reason from the list: '
                              + '; '.join(f'{c} = {label}' for c, label in reject_reasons.CHOICES) + '.')
        if code == reject_reasons.OTHER and not other:
            raise ActionError('For "Other", ask the user to say the reason.')
        proposal.update(target=S.REJECTED, reject_reason=code,
                        reject_other=other if code == reject_reasons.OTHER else '',
                        title=f'Reject {candidate.full_name}', target_label='Rejected (no email is sent)')

    if action != 'reject' and not remarks:
        raise ActionError('Remarks are required for this action - ask the user for them.')
    return proposal


def card(proposal):
    """What the chat shows for a proposal: title, detail rows and a token."""
    candidate = Candidate.objects.select_related('job').get(pk=proposal['candidate_id'])
    rows = [('Candidate', f'{candidate.full_name} - {_vacancy(candidate)}'),
            ('Now', candidate.status_label)]
    if proposal['action'] == 'add_note':
        rows.append(('Note', proposal['remarks']))
    else:
        rows.append(('Change to', proposal['target_label']))
        if proposal.get('reject_reason'):
            rows.append(('Reason', reject_reasons.label(proposal['reject_reason'], proposal.get('reject_other'))))
        if proposal['remarks']:
            rows.append(('Remarks', proposal['remarks']))
    return {'title': proposal['title'], 'rows': [{'label': k, 'value': v} for k, v in rows],
            'url': reverse('candidate_timeline', args=[candidate.pk]), 'kind': proposal['action']}


def make_token(proposal, user):
    return signing.dumps({'p': proposal, 'u': user.pk}, salt=TOKEN_SALT, compress=True)


def run(token, user):
    """Carry out a confirmed proposal. Returns (message, candidate url)."""
    if not can_act(user):
        raise ActionError('Only HR Admin and Recruiter can make changes from the chat.')
    try:
        data = signing.loads(token or '', salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
    except signing.SignatureExpired:
        raise ActionError('This suggestion has expired - ask again.')
    except signing.BadSignature:
        raise ActionError('This action could not be verified - ask again.')
    if data.get('u') != user.pk:
        raise ActionError('This action was suggested to someone else.')
    proposal = data['p']
    candidate = Candidate.objects.select_related('job').filter(pk=proposal['candidate_id']).first()
    if candidate is None:
        raise ActionError('That candidate no longer exists.')
    if (candidate.status != proposal['expect_status']
            or (candidate.hold_from_status or '') != proposal['expect_hold_from']):
        raise ActionError(f'{candidate.full_name} is now "{candidate.status_label}" - their status changed after '
                          'this was suggested, so nothing was done. Ask again.')
    fresh = check({**proposal, 'reject_reason': proposal.get('reject_reason'),
                   'reject_reason_other': proposal.get('reject_other')})
    url = reverse('candidate_timeline', args=[candidate.pk])
    used_key = 'askats-action-used:' + hashlib.sha256(token.encode()).hexdigest()
    if not cache.add(used_key, 1, TOKEN_MAX_AGE * 2):
        raise ActionError('This action was already done.')
    performed_by = ((user.get_full_name() or user.get_username())[:150 - len(VIA)] + VIA)

    if fresh['action'] == 'add_note':
        Note.objects.create(candidate=candidate, author=user, text=fresh['remarks'] + VIA)
        return f'Note added to {candidate.full_name}.', url

    from candidates.views import apply_stage_action
    apply_stage_action(candidate, fresh['target'], user, performed_by, fresh['remarks'],
                       reject_code=fresh.get('reject_reason'), reject_other=fresh.get('reject_other'))
    candidate.refresh_from_db()
    message = f'{candidate.full_name} moved to "{candidate.status_label}".'
    if fresh['action'] == 'reject':
        message += ' No rejection email was sent - send one from their page if needed.'
    return message, url
