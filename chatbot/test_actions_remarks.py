"""Ask the ATS actions (propose -> Confirm), the remarks clean-up endpoint
and the remarks helper on the pages. Azure OpenAI is mocked.

    DB_ENGINE=sqlite python manage.py test chatbot
"""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from candidates.models import Candidate, CommunicationLog, Note
from candidates.permissions import HIRING_MANAGER, HR_ADMIN, INTERVIEWER, RECRUITER
from jobs.models import Job

from . import actions, engine, remarks

S = Candidate.Status
AI = dict(AZURE_OPENAI_ENDPOINT='https://x.openai.azure.com', AZURE_OPENAI_KEY='k')


def _user(name, group):
    u = get_user_model().objects.create_user(name, f'{name}@example.com', 'pw', first_name=name.title())
    u.groups.add(Group.objects.get_or_create(name=group)[0])
    return u


def _resp(message):
    r = mock.Mock(status_code=200)
    r.json.return_value = {'choices': [{'message': message}]}
    return r


class ActionCheckTests(TestCase):
    def setUp(self):
        cache.clear()
        self.job = Job.objects.create(job_code='SA1', title='Sales Associate')
        self.c = Candidate.objects.create(full_name='Ajay Anand', email='ajay@example.com', job=self.job)
        self.hr = _user('hr', HR_ADMIN)

    def propose(self, **args):
        return actions.check({'candidate_id': self.c.pk, **args})

    def confirm(self, proposal, user=None):
        return actions.run(actions.make_token(proposal, user or self.hr), user or self.hr)

    def test_advance_follows_the_stage_buttons(self):
        p = self.propose(action='advance', remarks='Good CV')
        self.assertEqual(p['target'], S.SHORTLISTED)
        self.confirm(p)
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.SHORTLISTED)
        row = self.c.history.latest('changed_at')
        self.assertEqual(row.performed_by, 'Hr (via Ask the ATS)')
        self.assertEqual(row.remarks, 'Good CV')
        # From Tele Screening, "advance" = Shortlisted (Round 1), and logs the call as attended - like the button.
        self.confirm(self.propose(action='advance', remarks='Call went well'))
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.ROUND1)
        self.assertTrue(CommunicationLog.objects.filter(candidate=self.c, outcome='ATTENDED').exists())

    def test_hire_is_not_offered(self):
        self.c.status = S.FINAL_SELECTION
        self.c.save()
        with self.assertRaises(actions.ActionError):
            self.propose(action='advance', remarks='Hire')

    def test_remarks_required_except_reject(self):
        with self.assertRaises(actions.ActionError):
            self.propose(action='hold')
        with self.assertRaises(actions.ActionError):
            self.propose(action='reject')  # no reason
        p = self.propose(action='reject', reject_reason='ctc_mismatch')
        self.confirm(p)
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.REJECTED)
        self.assertEqual(self.c.history.latest('changed_at').reject_reason, 'CTC_MISMATCH')

    def test_hold_and_reopen(self):
        self.confirm(self.propose(action='hold', remarks='Waiting for budget'))
        self.c.refresh_from_db()
        self.assertEqual((self.c.status, self.c.hold_from_status), (S.SCREENING_HOLD, S.OPEN))
        with self.assertRaises(actions.ActionError):
            self.propose(action='reopen', remarks='x')   # only Rejected can be reopened
        self.c.status = S.REJECTED
        self.c.save()
        self.confirm(self.propose(action='reopen', remarks='Budget approved'))
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.OPEN)

    def test_note(self):
        self.confirm(self.propose(action='add_note', remarks='Prefers Kochi'))
        self.assertEqual(Note.objects.get(candidate=self.c).text, 'Prefers Kochi (via Ask the ATS)')

    def test_token_is_single_use_and_status_must_not_change(self):
        p = self.propose(action='hold', remarks='Later')
        token = actions.make_token(p, self.hr)
        actions.run(token, self.hr)
        with self.assertRaises(actions.ActionError):
            actions.run(token, self.hr)
        stale = self.propose(action='reject', reject_reason='ROLE_FIT')
        self.c.status = S.SHORTLISTED   # someone acted in the app meanwhile
        self.c.hold_from_status = ''
        self.c.save()
        with self.assertRaises(actions.ActionError):
            self.confirm(stale)
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.SHORTLISTED)

    def test_tampered_or_foreign_token_refused(self):
        p = self.propose(action='hold', remarks='Later')
        token = actions.make_token(p, self.hr)
        with self.assertRaises(actions.ActionError):
            actions.run(token[:-2] + 'xx', self.hr)
        other = _user('rec', RECRUITER)
        with self.assertRaises(actions.ActionError):
            actions.run(token, other)

    def test_hiring_manager_cannot_act(self):
        hm = _user('hm', HIRING_MANAGER)
        self.assertFalse(actions.can_act(hm))
        p = self.propose(action='hold', remarks='Later')
        with self.assertRaises(actions.ActionError):
            actions.run(actions.make_token(p, hm), hm)


@override_settings(**AI)
class ChatActionFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.job = Job.objects.create(job_code='SA1', title='Sales Associate')
        self.c = Candidate.objects.create(full_name='Ajay Anand', email='ajay@example.com', job=self.job)

    def ask(self, user):
        call = _resp({'content': None, 'tool_calls': [{'id': 't1', 'type': 'function', 'function': {
            'name': 'propose_action',
            'arguments': json.dumps({'action': 'hold', 'candidate_id': self.c.pk, 'remarks': 'Budget on hold'})}}]})
        final = _resp({'content': 'Click Confirm to put Ajay on Hold.'})
        self.client.force_login(user)
        with mock.patch('chatbot.engine.requests.post', side_effect=[call, final]) as post:
            resp = self.client.post(reverse('chatbot_ask'), json.dumps(
                {'messages': [{'role': 'user', 'content': 'hold ajay, budget on hold'}]}),
                content_type='application/json')
        return resp.json(), post

    def test_recruiter_gets_card_and_confirm_applies_it(self):
        data, post = self.ask(_user('rec', RECRUITER))
        self.assertIn('propose_action', [t['function']['name'] for t in post.call_args_list[0].kwargs['json']['tools']])
        self.assertEqual(len(data['actions']), 1)
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.OPEN)          # nothing changed yet
        resp = self.client.post(reverse('chatbot_confirm_action'), json.dumps({'token': data['actions'][0]['token']}),
                                content_type='application/json').json()
        self.assertTrue(resp['ok'], resp)
        self.c.refresh_from_db()
        self.assertEqual(self.c.status, S.SCREENING_HOLD)

    def test_hiring_manager_is_read_only(self):
        hm = _user('hm', HIRING_MANAGER)
        self.client.force_login(hm)
        with mock.patch('chatbot.engine.requests.post', return_value=_resp({'content': 'ok'})) as post:
            engine.answer(engine.clean_history([{'role': 'user', 'content': 'hold ajay'}]), user=hm)
        body = post.call_args.kwargs['json']
        self.assertNotIn('propose_action', [t['function']['name'] for t in body['tools']])
        self.assertIn('You are read-only', body['messages'][0]['content'])
        resp = self.client.post(reverse('chatbot_confirm_action'), json.dumps({'token': 'x'}),
                                content_type='application/json')
        self.assertIn(resp.status_code, (302, 403))


@override_settings(**AI)
class TidyRemarksTests(TestCase):
    def test_suggestion_and_changed_flag(self):
        with mock.patch('chatbot.remarks.requests.post',
                        return_value=_resp({'content': 'Candidate has good communication. Expected CTC is 6 LPA.'})) as post:
            out = remarks.tidy('candidate have good communication um expected see tc is 6 lpa')
        self.assertTrue(out['changed'])
        self.assertIn('6 LPA', out['suggestion'])
        system = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertIn('100 words', system)
        self.assertIn('CTC', system)
        with mock.patch('chatbot.remarks.requests.post', return_value=_resp({'content': 'Good fit for the role.'})):
            self.assertFalse(remarks.tidy('Good fit for the role.')['changed'])

    def test_short_text_skips_ai(self):
        with mock.patch('chatbot.remarks.requests.post') as post:
            self.assertEqual(remarks.tidy('ok'), {'suggestion': 'ok', 'changed': False})
        post.assert_not_called()

    def test_endpoint_open_to_interviewers_not_anonymous(self):
        url = reverse('tidy_remarks')
        resp = self.client.post(url, json.dumps({'text': 'a b c'}), content_type='application/json')
        self.assertEqual(resp.status_code, 302)
        self.client.force_login(_user('panel', INTERVIEWER))
        with mock.patch('chatbot.remarks.requests.post', return_value=_resp({'content': 'A b c.'})):
            resp = self.client.post(url, json.dumps({'text': 'a b c'}), content_type='application/json')
        self.assertEqual(resp.json(), {'suggestion': 'A b c.', 'changed': True})

    def test_ai_error_keeps_remarks(self):
        with mock.patch('chatbot.remarks.requests.post', return_value=mock.Mock(status_code=500, text='boom')):
            with self.assertRaises(remarks.RemarksError):
                remarks.tidy('one two three four')


class PageWiringTests(TestCase):
    def test_remarks_boxes_and_script_on_candidate_page(self):
        job = Job.objects.create(job_code='SA1', title='Sales Associate')
        c = Candidate.objects.create(full_name='Ajay Anand', email='ajay@example.com', job=job)
        self.client.force_login(_user('hr', HR_ADMIN))
        page = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertContains(page, 'js/remark_assist.js')
        self.assertContains(page, 'id="decisionRemarks" class="form-control" rows="4" data-remark-assist')
        self.assertContains(page, 'id="askats-mic"')


class SqlToolTests(TestCase):
    """run_sql: read-only checks and the ask_* views (SQLite in tests)."""
    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        from candidates.models import CandidateStatusHistory
        job = Job.objects.create(job_code='MA1', title='Marketing Associate')
        now = timezone.now()
        self.a = Candidate.objects.create(full_name='Anu', email='anu@example.com', job=job, status=S.ROUND1)
        self.b = Candidate.objects.create(full_name='Bala', email='bala@example.com', job=job, status=S.REJECTED)
        Candidate.objects.filter(pk__in=[self.a.pk, self.b.pk]).update(created_at=now - timedelta(days=10))
        # Anu: unable to connect (attempt) on day 2, attended on day 4.
        CommunicationLog.objects.create(candidate=self.a, channel='PHONE', outcome='UNABLE',
                                        logged_at=now - timedelta(days=8))
        CommunicationLog.objects.create(candidate=self.a, channel='PHONE', outcome='ATTENDED',
                                        logged_at=now - timedelta(days=6))
        # Bala: no call logged, rejected at Tele Screening on day 3 - still counts as telecalling done.
        h = CandidateStatusHistory.objects.create(candidate=self.b, old_status=S.SHORTLISTED,
                                                  new_status=S.REJECTED, reject_reason='CTC_MISMATCH')
        CandidateStatusHistory.objects.filter(pk=h.pk).update(changed_at=now - timedelta(days=7))

    def run_sql(self, sql):
        from . import sql_tool
        return json.loads(sql_tool.run(sql))

    def test_milestones_telecalling_rule(self):
        out = self.run_sql('SELECT c.full_name, m.call_attempts, '
                           'julianday(m.telecalling_done_at) - julianday(m.applied_at) AS days '
                           'FROM ask_candidate_milestones m JOIN ask_candidates c ON c.candidate_id = m.candidate_id '
                           'ORDER BY c.full_name')
        self.assertNotIn('error', out, out)
        rows = {r[0]: r for r in out['rows']}
        self.assertEqual(rows['Anu'][1], 2)
        self.assertAlmostEqual(rows['Anu'][2], 4, places=2)       # the attended call, not the attempt
        self.assertAlmostEqual(rows['Bala'][2], 3, places=2)      # the Tele Screening rejection
        # The ready-made delay columns (migration 0002) give the same answer.
        out = self.run_sql("SELECT c.full_name, m.days_to_telecalling_done, m.vacancy_title, m.vacancy_status "
                           "FROM ask_candidate_milestones m JOIN ask_candidates c ON c.candidate_id = m.candidate_id "
                           "ORDER BY full_name")
        self.assertNotIn('error', out, out)
        self.assertEqual([(r[0], round(r[1]), r[2], r[3]) for r in out['rows']],
                         [('Anu', 4, 'Marketing Associate', 'OPEN'), ('Bala', 3, 'Marketing Associate', 'OPEN')])

    def test_read_only_checks(self):
        for bad in ('DELETE FROM ask_candidates', 'SELECT 1; DROP TABLE x', 'SELECT * FROM candidates_candidate',
                    'UPDATE ask_candidates SET status = 1', 'SELECT 1 -- hi', 'PRAGMA query_only = OFF',
                    'SELECT * INTO x FROM ask_candidates'):
            with self.subTest(sql=bad):
                self.assertIn('error', self.run_sql(bad))
        # LIKE with % and GROUP BY in one query returns the right rows.
        out = self.run_sql("SELECT vacancy_title, COUNT(*) FROM ask_candidates "
                           "WHERE vacancy_title LIKE '%Marketing%' GROUP BY vacancy_title")
        self.assertEqual(out['rows'], [['Marketing Associate', 2]])
        # Words inside quotes are fine.
        self.assertNotIn('error', self.run_sql("SELECT COUNT(*) FROM ask_notes WHERE text LIKE '%update%'"))
        # Data is unchanged and the connection is writable again for the app.
        self.assertEqual(Candidate.objects.count(), 2)
        Note.objects.create(candidate=self.a, text='still writable')

    def test_sql_error_comes_back_for_the_ai(self):
        self.assertIn('error', self.run_sql('SELECT no_such_column FROM ask_candidates'))

    @override_settings(**AI)
    def test_engine_runs_sql_and_returns_the_query(self):
        hr = _user('hr', HR_ADMIN)
        call = _resp({'content': None, 'tool_calls': [{'id': 's1', 'type': 'function', 'function': {
            'name': 'run_sql', 'arguments': json.dumps({'query': 'SELECT COUNT(*) AS n FROM ask_candidates',
                                                        'purpose': 'Count applications'})}}]})
        final = _resp({'content': 'There are 2.'})
        self.client.force_login(hr)
        with mock.patch('chatbot.engine.requests.post', side_effect=[call, final]) as post:
            data = self.client.post(reverse('chatbot_ask'), json.dumps(
                {'messages': [{'role': 'user', 'content': 'how many applications?'}]}),
                content_type='application/json').json()
        self.assertEqual(data['queries'], [{'purpose': 'Count applications',
                                            'sql': 'SELECT COUNT(*) AS n FROM ask_candidates', 'ok': True}])
        system = post.call_args_list[0].kwargs['json']['messages'][0]['content']
        self.assertIn('ask_candidate_milestones', system)
        self.assertIn('telecalling_done_at', system)
        tool_result = json.loads(post.call_args_list[1].kwargs['json']['messages'][-1]['content'])
        self.assertEqual(tool_result['rows'], [[2]])
