"""CV score cut-off auto-reject and bulk Rejected -> Open
(candidates/score_cutoff.py, docs/superpowers/specs/2026-12-03-score-cutoff-and-bulk-reopen-design.md).

    DB_ENGINE=sqlite python manage.py test candidates.test_score_cutoff
"""
from django.test import TestCase

from jobs.models import Job

from . import reject_reasons, score_cutoff, services
from .models import Candidate, ScoringCriteria

S = Candidate.Status


def make_candidate(job, score, status=S.OPEN, name='Cand'):
    return Candidate.objects.create(full_name=name, email=f'{name.lower().replace(" ", "")}@example.com',
                                    job=job, status=status, match_score=score)


class ScoreCutoffTests(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='Sales Associate', job_code='SA1', status=Job.Status.OPEN)

    def test_open_below_cutoff_is_rejected(self):
        c = make_candidate(self.job, 39)
        self.assertTrue(score_cutoff.apply_cutoff(c))
        c.refresh_from_db()
        self.assertEqual(c.status, S.REJECTED)
        row = c.history.order_by('-pk').first()
        self.assertEqual(row.performed_by, 'Score Check')
        self.assertEqual(row.reject_reason, 'SCORE_CUTOFF')
        self.assertIn('CV Score 39 is below the 40 cut-off', row.remarks)

    def test_equal_to_cutoff_is_kept(self):
        c = make_candidate(self.job, 40)
        self.assertFalse(score_cutoff.apply_cutoff(c))
        c.refresh_from_db()
        self.assertEqual(c.status, S.OPEN)

    def test_unscored_is_kept(self):
        c = make_candidate(self.job, None)
        self.assertFalse(score_cutoff.apply_cutoff(c))
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_not_open_is_kept(self):
        c = make_candidate(self.job, 10, status=S.SHORTLISTED)
        self.assertFalse(score_cutoff.apply_cutoff(c))
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.SHORTLISTED)

    def test_general_application_is_kept(self):
        general = Job.objects.create(title='General Application', job_code='GA1', status=Job.Status.OPEN)
        c = make_candidate(general, 5)
        self.assertFalse(score_cutoff.apply_cutoff(c))
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_zero_cutoff_is_off(self):
        ScoringCriteria.objects.create(job=self.job, reject_below=0)
        c = make_candidate(self.job, 5)
        self.assertFalse(score_cutoff.apply_cutoff(c))
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_per_role_cutoff(self):
        ScoringCriteria.objects.create(job=self.job, reject_below=60)
        c = make_candidate(self.job, 55)
        self.assertTrue(score_cutoff.apply_cutoff(c))
        self.assertEqual(score_cutoff.cutoff_for(self.job), 60)

    def test_default_cutoff_without_criteria_row(self):
        self.assertEqual(score_cutoff.cutoff_for(self.job), 40)
        self.assertFalse(ScoringCriteria.objects.filter(job=self.job).exists())

    def test_reopened_after_cutoff_not_rejected_again(self):
        c = make_candidate(self.job, 20)
        self.assertTrue(score_cutoff.apply_cutoff(c))
        c.refresh_from_db()
        services.change_status(c, S.OPEN, remarks='HR wants a look', performed_by='HR')
        self.assertFalse(score_cutoff.apply_cutoff(c))
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)
        self.assertEqual(score_cutoff.below_cutoff(self.job, 40).count(), 0)

    def test_apply_for_job_counts(self):
        for i, score in enumerate((20, 45, 70)):
            make_candidate(self.job, score, name=f'C{i}')
        make_candidate(self.job, 10, status=S.SHORTLISTED, name='Past')
        self.assertEqual(score_cutoff.below_cutoff(self.job, 50).count(), 2)
        self.assertEqual(score_cutoff.apply_cutoff_for_job(self.job, 50), 2)
        self.assertEqual(Candidate.objects.filter(job=self.job, status=S.REJECTED).count(), 2)
        self.assertEqual(Candidate.objects.get(full_name='Past').status, S.SHORTLISTED)

    def test_below_cutoff_zero_is_empty(self):
        make_candidate(self.job, 5)
        self.assertEqual(score_cutoff.below_cutoff(self.job, 0).count(), 0)

    def test_label(self):
        self.assertEqual(reject_reasons.label('SCORE_CUTOFF'), 'CV Score Below Cut-off')
        self.assertNotIn('SCORE_CUTOFF', reject_reasons.SELECTABLE)


class ScoreOneCutoffTests(TestCase):
    """score_one applies the cut-off right after a successful score."""

    def setUp(self):
        self.job = Job.objects.create(title='Sales Associate', job_code='SA1', status=Job.Status.OPEN)

    def _score(self, candidate, score=None, error=None):
        from unittest import mock

        from . import scoring
        from .match_scoring import ScoreError
        side = ScoreError(error) if error else None
        with mock.patch('candidates.scoring.profile_extraction.apply_missing_fields'), \
             mock.patch('candidates.scoring.match_scoring.score_candidate',
                        return_value={'score': score, 'rationale': 'r'}, side_effect=side):
            scoring.score_one(candidate)
        candidate.refresh_from_db()
        return candidate

    def test_score_one_rejects_low_open(self):
        c = self._score(make_candidate(self.job, None), score=30)
        self.assertEqual(c.status, S.REJECTED)
        self.assertEqual(c.match_score, 30)

    def test_score_one_keeps_high_open(self):
        c = self._score(make_candidate(self.job, None), score=80)
        self.assertEqual(c.status, S.OPEN)

    def test_score_one_error_does_not_reject(self):
        c = self._score(make_candidate(self.job, None), error='boom')
        self.assertEqual(c.status, S.OPEN)
        self.assertEqual(c.match_state, Candidate.MatchState.ERROR)

    def test_score_one_never_rejects_active_pool(self):
        c = self._score(make_candidate(self.job, None, status=S.SHORTLISTED), score=10)
        self.assertEqual(c.status, S.SHORTLISTED)


class ScoringCriteriaCutoffViewTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group

        from .permissions import HR_ADMIN
        self.admin = get_user_model().objects.create_user('admin1', password='pw')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.admin)
        self.job = Job.objects.create(title='Sales Associate', job_code='SA1', status=Job.Status.OPEN)

    def _url(self):
        from django.urls import reverse
        return reverse('scoring_criteria')

    def _post(self, value):
        return self.client.post(self._url(), {'job': self.job.pk, 'extra_instructions': '',
                                              'reject_below': value}, follow=True)

    def test_page_shows_default_40(self):
        r = self.client.get(self._url(), {'job': self.job.pk})
        self.assertContains(r, 'name="reject_below"')
        self.assertContains(r, 'value="40"')

    def test_save_new_cutoff_rejects_open_below(self):
        low = make_candidate(self.job, 45, name='Low')
        high = make_candidate(self.job, 55, name='High')
        r = self._post('50')
        self.assertEqual(ScoringCriteria.objects.get(job=self.job).reject_below, 50)
        self.assertEqual(Candidate.objects.get(pk=low.pk).status, S.REJECTED)
        self.assertEqual(Candidate.objects.get(pk=high.pk).status, S.OPEN)
        self.assertContains(r, '1 open candidate(s) below 50 were rejected')

    def test_save_unchanged_cutoff_rejects_nobody(self):
        ScoringCriteria.objects.create(job=self.job, reject_below=40)
        c = make_candidate(self.job, 30)
        self._post('40')
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_invalid_cutoff_rejected(self):
        c = make_candidate(self.job, 30)
        for bad in ('', 'abc', '150', '-5', '4.5'):
            with self.subTest(value=bad):
                r = self._post(bad)
                self.assertContains(r, 'Cut-off must be a whole number from 0 to 100.')
                self.assertEqual(score_cutoff.cutoff_for(self.job), 40)
                self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_preview_count(self):
        make_candidate(self.job, 45, name='Low')
        make_candidate(self.job, 55, name='High')
        r = self.client.get(self._url(), {'job': self.job.pk, 'preview': '50'})
        self.assertEqual(r.json(), {'count': 1})


class BulkReopenRejectedTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group

        from .permissions import HR_ADMIN
        self.admin = get_user_model().objects.create_user('admin1', password='pw')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.admin)
        self.job = Job.objects.create(title='Sales Associate', job_code='SA1', status=Job.Status.OPEN)

    def _url(self):
        from django.urls import reverse
        return reverse('candidate_bulk_reopen_rejected')

    def _rejected(self, name):
        c = make_candidate(self.job, 50, name=name)
        services.change_status(c, S.REJECTED, remarks='no', performed_by='HR', reject_reason='ROLE_FIT')
        return c

    def test_moves_rejected_to_open(self):
        a, b = self._rejected('A'), self._rejected('B')
        r = self.client.post(self._url(), {'ids': [a.pk, b.pk], 'reason': 'Second look'}, follow=True)
        for c in (a, b):
            c.refresh_from_db()
            self.assertEqual(c.status, S.OPEN)
            self.assertEqual(c.history.order_by('-pk').first().remarks, 'Second look')
        self.assertContains(r, '2 candidate(s) moved to Open Applications.')

    def test_requires_remarks(self):
        a = self._rejected('A')
        self.client.post(self._url(), {'ids': [a.pk], 'reason': ' '})
        self.assertEqual(Candidate.objects.get(pk=a.pk).status, S.REJECTED)

    def test_skips_locked_and_non_rejected(self):
        plain = self._rejected('Plain')
        original = make_candidate(self.job, 50, name='Orig')
        services.blacklist_candidate(original, 'Fake documents', user=self.admin, performed_by='HR')
        locked = Candidate.objects.create(full_name='Again', email=original.email, job=self.job,
                                          status=S.REJECTED, match_score=50)
        self.assertTrue(services.locked_by_blacklist(locked))
        active = make_candidate(self.job, 50, status=S.SHORTLISTED, name='Active')
        r = self.client.post(self._url(), {'ids': [plain.pk, locked.pk, active.pk], 'reason': 'Look'}, follow=True)
        self.assertEqual(Candidate.objects.get(pk=plain.pk).status, S.OPEN)
        self.assertEqual(Candidate.objects.get(pk=locked.pk).status, S.REJECTED)
        self.assertEqual(Candidate.objects.get(pk=active.pk).status, S.SHORTLISTED)
        self.assertContains(r, '2 left unchanged')

    def test_interviewer_forbidden(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Group

        from .permissions import INTERVIEWER
        user = get_user_model().objects.create_user('int1', password='pw')
        user.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(user)
        a = self._rejected('A')
        r = self.client.post(self._url(), {'ids': [a.pk], 'reason': 'x'})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(Candidate.objects.get(pk=a.pk).status, S.REJECTED)

    def test_button_on_rejected_tab_only(self):
        from django.urls import reverse
        repo = reverse('candidate_repository')
        self.assertContains(self.client.get(repo, {'tab': 'rejected'}), self._url())
        self.assertNotContains(self.client.get(repo, {'tab': 'open'}), self._url())


class ApplyScoreCutoffCommandTests(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='Sales Associate', job_code='SA1', status=Job.Status.OPEN)

    def _run(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command('apply_score_cutoff', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        c = make_candidate(self.job, 30, name='Low')
        out = self._run()
        self.assertIn('Sales Associate (cut-off 40)', out)
        self.assertIn('score 30', out)
        self.assertIn('1 candidate(s) would be rejected', out)
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.OPEN)

    def test_apply_rejects(self):
        c = make_candidate(self.job, 30, name='Low')
        out = self._run('--apply')
        self.assertIn('1 candidate(s) rejected.', out)
        self.assertEqual(Candidate.objects.get(pk=c.pk).status, S.REJECTED)

    def test_respects_per_role_cutoff_and_skips_shortlisted(self):
        other = Job.objects.create(title='Analyst', job_code='AN1', status=Job.Status.OPEN)
        ScoringCriteria.objects.create(job=other, reject_below=20)
        make_candidate(self.job, 35, name='SalesLow')
        make_candidate(self.job, 10, status=S.SHORTLISTED, name='SalesPast')
        make_candidate(other, 30, name='AnalystOk')
        make_candidate(other, 15, name='AnalystLow')
        self._run('--apply')
        statuses = dict(Candidate.objects.values_list('full_name', 'status'))
        self.assertEqual(statuses, {'SalesLow': S.REJECTED, 'SalesPast': S.SHORTLISTED,
                                    'AnalystOk': S.OPEN, 'AnalystLow': S.REJECTED})

    def test_job_option_limits_to_one_role(self):
        other = Job.objects.create(title='Analyst', job_code='AN1', status=Job.Status.OPEN)
        make_candidate(self.job, 30, name='SalesLow')
        make_candidate(other, 30, name='AnalystLow')
        self._run('--apply', '--job', str(other.pk))
        self.assertEqual(Candidate.objects.get(full_name='SalesLow').status, S.OPEN)
        self.assertEqual(Candidate.objects.get(full_name='AnalystLow').status, S.REJECTED)
