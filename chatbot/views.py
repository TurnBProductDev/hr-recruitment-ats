import json

from django.http import JsonResponse
from django.views import View

from candidates.permissions import ALL_GROUPS, ANY_STAFF, GroupRequiredMixin

from . import actions, engine, remarks


def _json_body(request):
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


class AskView(GroupRequiredMixin, View):
    """POST {messages: [{role, content}...], candidate_id?} -> {reply, actions}.
    HR Admin / Recruiter / Hiring Manager only (ANY_STAFF) - not the
    Interviewer portal. Reads through chatbot/tools.py; for HR Admin and
    Recruiter it may also return action cards (chatbot/actions.py), which
    change nothing until confirmed through ConfirmActionView."""
    allowed_groups = ANY_STAFF

    def post(self, request):
        body = _json_body(request)
        if body is None:
            return JsonResponse({'error': 'Bad request.'}, status=400)
        cards, queries = [], []
        try:
            history = engine.clean_history(body.get('messages'))
            candidate_id = body.get('candidate_id')
            candidate_id = int(candidate_id) if str(candidate_id or '').isdigit() else None
            reply = engine.answer(history, candidate_id=candidate_id, user=request.user, cards=cards,
                                  queries=queries)
        except engine.AssistantError as exc:
            return JsonResponse({'reply': str(exc), 'error': True})
        # Only the queries that ran, for the answer's "How I calculated this" box.
        return JsonResponse({'reply': reply, 'actions': cards, 'queries': [q for q in queries if q['ok']]})


class ConfirmActionView(GroupRequiredMixin, View):
    """POST {token} -> {ok, message, url}: carry out an action card the user
    confirmed. HR Admin / Recruiter only; everything is checked again."""
    allowed_groups = actions.ACTION_GROUPS

    def post(self, request):
        body = _json_body(request)
        if body is None:
            return JsonResponse({'ok': False, 'message': 'Bad request.'}, status=400)
        try:
            message, url = actions.run(str(body.get('token') or ''), request.user)
        except actions.ActionError as exc:
            return JsonResponse({'ok': False, 'message': str(exc)})
        return JsonResponse({'ok': True, 'message': message, 'url': url})


class TidyRemarksView(GroupRequiredMixin, View):
    """POST {text} -> {suggestion, changed}: the AI clean-up suggestion under
    a remarks box (static/js/remark_assist.js). Saves nothing. Open to every
    signed-in role, including Interviewers writing feedback."""
    allowed_groups = ALL_GROUPS

    def post(self, request):
        body = _json_body(request)
        if body is None:
            return JsonResponse({'error': 'Bad request.'}, status=400)
        try:
            return JsonResponse(remarks.tidy(str(body.get('text') or '')))
        except remarks.RemarksError as exc:
            return JsonResponse({'error': str(exc)})
