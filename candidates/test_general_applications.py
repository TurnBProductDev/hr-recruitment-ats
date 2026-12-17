"""General Applications: the Education column/slicer
(candidates/education_level.py) and Bulk Mapping (views.CandidateBulkMapView).

    DB_ENGINE=sqlite python manage.py test candidates.test_general_applications
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job

from . import education_level as E
from .models import Candidate, CandidateEducation, Note

S = Candidate.Status
MS = Candidate.MatchState


class ClassifyTests(SimpleTestCase):
    def test_levels_from_the_education_fields(self):
        cases = [
            ('B.Tech Computer Science - VIT - 2026', [], E.BTECH),
            ('Bachelor of Engineering - Mumbai University - 2016', [], E.BTECH),
            ('B.E. - Unknown College', [], E.BTECH),
            ('MBA - TKM Institute of Management - 2019', ['MBA', 'B.Tech'], E.BTECH_MBA),
            ('MBA - IPS Academy - 2018', ['MBA', 'BBA'], E.DEGREE_MBA),
            ('PGDM in Business Analytics - Jaipuria', ['PGDM in Business Analytics', 'Bachelor of Commerce (B.Com)'],
             E.DEGREE_PGDM),
            ('PGDM - XLRI', ['PGDM', 'B.E. Mechanical'], E.BTECH_PGDM),
            ('Master of Technology (M.Tech) - IIIT Delhi', ['Master of Technology (M.Tech)', 'B.Tech'], E.BTECH_MTECH),
            ('M.Tech - VIT - 2026', [], E.MTECH),
            ('MSc in Statistics - Kannur University', ['MSc in Statistics', 'BSc in Mathematics'], E.MASTERS),
            ('MCA - HP University - 2026', [], E.MASTERS),
            ('Master of Social Work (MSW) - IGNOU', [], E.MASTERS),
            ('BCA - Mahatma Gandhi University - 2023', [], E.DEGREE),
            ('B.Com - Aman College of Science & Technology', [], E.DEGREE),
            ('Graduation - P.K University', ['Graduation', 'Class XII'], E.DEGREE),
            ('Executive PG Certification in Data Analytics - IIT Roorkee',
             ['Executive PG Certification in Data Analytics', 'Bachelor of Business Administration (BBA)'], E.DEGREE),
            ('Diploma in Mechanical Engineering - Govt Polytechnic', [], E.DIPLOMA),
            ('Higher Secondary (12th)', [], E.SCHOOL),
            ('QSpiders Testing', [], E.OTHER),
            ('', [], E.NOT_CAPTURED),
        ]
        for qualification, rows, expected in cases:
            with self.subTest(qualification=qualification):
                self.assertEqual(E.classify(qualification, rows), expected)

    def test_bachelors_found_in_the_cv_text_when_only_the_mba_was_extracted(self):
        self.assertEqual(E.classify('MBA - IIM Bodh Gaya', ['MBA'], 'EDUCATION\nB.Tech in ECE, 2020'), E.BTECH_MBA)
        self.assertEqual(E.classify('MBA - IIM Bodh Gaya', ['MBA'], 'Bachelor of Commerce, 2019'), E.DEGREE_MBA)
        self.assertEqual(E.classify('MBA', [], 'I will be in Kochi'), E.MBA)  # "be" is not B.E.

    def test_cv_text_is_used_when_nothing_was_extracted(self):
        self.assertEqual(E.classify('', [], 'Qualifications: BCA (2022)'), E.DEGREE)
        self.assertEqual(E.classify('', [], 'no degrees mentioned here'), E.NOT_CAPTURED)

    def test_every_level_is_in_the_slicer_order(self):
        for level in (E.BTECH_MBA, E.DEGREE_PGDM, E.NOT_CAPTURED, E.OTHER):
            self.assertIn(level, E.LEVELS)


@mock.patch('candidates.education_level.queue_cv_reads')
class GeneralApplicationsPageTests(TestCase):
    def setUp(self):
        cache.clear()  # cached education levels must not leak between tests
        self.general = Job.objects.create(title='General Application', job_code='GENERAL', status=Job.Status.OPEN)
        self.analyst = Job.objects.create(title='Data Analyst', job_code='DA1', status=Job.Status.OPEN)
        self.closed = Job.objects.create(title='Old Role', job_code='OLD', status=Job.Status.CLOSED)
        self.client.force_login(get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw'))
        self.btech = self._ga('Asha', 'asha@example.com', 'B.Tech - VIT - 2026', role='Data Analyst')
        self.mba = self._ga('Binu', 'binu@example.com', 'MBA - Amity', role='Business Analyst', rows=['MBA', 'BBA'])
        self.url = reverse('candidate_general_applications')

    def _ga(self, name, email, qualification, role='', rows=()):
        c = Candidate.objects.create(full_name=name, email=email, job=self.general, qualification=qualification,
                                     role_applied=role)
        for q in rows:
            CandidateEducation.objects.create(candidate=c, qualification=q)
        return c

    def test_education_column_and_no_status_column(self, _read):
        page = self.client.get(self.url)
        self.assertContains(page, '<th>Education</th>', html=True)
        self.assertNotContains(page, '<th>Status</th>', html=True)
        self.assertContains(page, 'Degree+MBA')
        self.assertContains(page, 'Bulk Mapping')

    def test_education_slicer_filters(self, _read):
        page = self.client.get(self.url, {'edu': E.DEGREE_MBA})
        self.assertEqual([c.pk for c in page.context['candidates']], [self.mba.pk])
        self.assertEqual(page.context['filtered_ids'], [self.mba.pk])
        options = {o['level']: o['n'] for o in page.context['education_options']}
        self.assertEqual(options, {E.BTECH: 1, E.DEGREE_MBA: 1})  # counts cover everyone, not just the filter

    def test_education_and_position_filters_combine(self, _read):
        page = self.client.get(self.url, {'edu': [E.BTECH, E.DEGREE_MBA], 'role': 'Data Analyst'})
        self.assertEqual([c.pk for c in page.context['candidates']], [self.btech.pk])
        # The dropdown counts follow the Applied Position filter.
        options = {o['level']: o['n'] for o in page.context['education_options']}
        self.assertEqual(options, {E.BTECH: 1, E.DEGREE_MBA: 0})

    def test_export_has_education_and_no_status(self, _read):
        import io
        import openpyxl
        response = self.client.get(reverse('candidate_general_applications_export'), {'edu': E.BTECH})
        ws = openpyxl.load_workbook(io.BytesIO(response.content)).active
        rows = list(ws.values)
        self.assertIn('Education', rows[0])
        self.assertNotIn('Status', rows[0])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][rows[0].index('Education')], E.BTECH)

    @mock.patch('candidates.scoring.match_scoring.is_configured', return_value=True)
    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_moves_to_open_applications_and_scores(self, start_scoring, _configured, _read):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('candidate_bulk_map'), {
                'job': self.analyst.pk, 'ids': [self.btech.pk, self.mba.pk], 'next': self.url})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        for c in (self.btech, self.mba):
            c.refresh_from_db()
            self.assertEqual(c.job, self.analyst)
            self.assertEqual(c.status, S.OPEN)
            self.assertEqual(c.match_state, MS.PENDING)
            self.assertTrue(Note.objects.filter(candidate=c, text__contains='Bulk Mapping').exists())
        start_scoring.assert_called_once()
        self.assertEqual(sorted(start_scoring.call_args[0][0]), sorted([self.btech.pk, self.mba.pk]))

    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_skips_candidates_who_are_not_open(self, _start, _read):
        rejected = Candidate.objects.create(full_name='Chitra', email='c@example.com', job=self.closed,
                                            status=S.REJECTED)
        self.client.post(reverse('candidate_bulk_map'), {'job': self.analyst.pk, 'ids': [rejected.pk]})
        rejected.refresh_from_db()
        self.assertEqual(rejected.job, self.closed)

    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_refuses_a_closed_position(self, _start, _read):
        self.client.post(reverse('candidate_bulk_map'), {'job': self.closed.pk, 'ids': [self.btech.pk]})
        self.btech.refresh_from_db()
        self.assertEqual(self.btech.job, self.general)

    @mock.patch('candidates.scoring.match_scoring.is_configured', return_value=True)
    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_runs_the_repeat_application_rule(self, start_scoring, _configured, _read):
        earlier = Candidate.objects.create(full_name='Asha', email='ASHA@example.com', job=self.analyst,
                                           status=S.REJECTED)
        Candidate.objects.filter(pk=earlier.pk).update(created_at=timezone.now() - timedelta(days=30))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('candidate_bulk_map'), {'job': self.analyst.pk, 'ids': [self.btech.pk]})
        self.btech.refresh_from_db()
        self.assertEqual(self.btech.status, S.REJECTED)
        start_scoring.assert_not_called()  # a rejected application isn't worth an AI call

    @mock.patch('candidates.scoring.match_scoring.is_configured', return_value=True)
    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_supersedes_an_older_open_application(self, start_scoring, _configured, _read):
        older = Candidate.objects.create(full_name='Asha', email='asha@example.com', job=self.analyst)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('candidate_bulk_map'), {'job': self.analyst.pk, 'ids': [self.btech.pk]})
        older.refresh_from_db()
        self.btech.refresh_from_db()
        self.assertEqual(older.status, S.REJECTED)
        self.assertEqual(self.btech.status, S.OPEN)


@mock.patch('candidates.scoring.match_scoring.is_configured', return_value=True)
@mock.patch('candidates.scoring.start_scoring')
class SingleVacancyChangeTests(TestCase):
    def setUp(self):
        self.general = Job.objects.create(title='General Application', job_code='GENERAL', status=Job.Status.OPEN)
        self.analyst = Job.objects.create(title='Data Analyst', job_code='DA1', status=Job.Status.OPEN)
        self.client.force_login(get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw'))
        self.cand = Candidate.objects.create(full_name='Asha', email='asha@example.com', job=self.general)

    def _change(self, job):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse('candidate_change_job', args=[self.cand.pk]),
                                    {'job': job.pk if job else ''})

    def test_open_candidate_is_scored_against_the_new_vacancy(self, start_scoring, _configured):
        self._change(self.analyst)
        self.cand.refresh_from_db()
        self.assertEqual(self.cand.job, self.analyst)
        self.assertEqual(self.cand.match_state, MS.PENDING)
        start_scoring.assert_called_once_with([self.cand.pk])

    def test_repeat_application_rule_runs(self, start_scoring, _configured):
        earlier = Candidate.objects.create(full_name='Asha', email='asha@example.com', job=self.analyst,
                                           status=S.REJECTED)
        Candidate.objects.filter(pk=earlier.pk).update(created_at=timezone.now() - timedelta(days=30))
        self._change(self.analyst)
        self.cand.refresh_from_db()
        self.assertEqual(self.cand.status, S.REJECTED)
        start_scoring.assert_not_called()

    def test_moving_to_general_application_is_not_scored(self, start_scoring, _configured):
        self.cand.job = self.analyst
        self.cand.save()
        self._change(self.general)
        start_scoring.assert_not_called()

    def test_candidate_in_process_is_not_auto_scored(self, start_scoring, _configured):
        Candidate.objects.filter(pk=self.cand.pk).update(status=S.ROUND1)
        self._change(self.analyst)
        self.cand.refresh_from_db()
        self.assertEqual(self.cand.status, S.ROUND1)
        start_scoring.assert_not_called()

    def test_unchanged_vacancy_does_nothing(self, start_scoring, _configured):
        self._change(self.general)
        self.assertFalse(Note.objects.filter(candidate=self.cand).exists())
        start_scoring.assert_not_called()


@mock.patch('candidates.education_level.queue_cv_reads')
class RepositoryTests(TestCase):
    """Repository: Education column/filter in place of Source, Bulk Mapping on the Open tab."""
    def setUp(self):
        cache.clear()  # cached education levels must not leak between tests
        self.closed = Job.objects.create(title='Old Analyst', job_code='OA1', status=Job.Status.CLOSED)
        self.analyst = Job.objects.create(title='Data Analyst', job_code='DA1', status=Job.Status.OPEN)
        self.client.force_login(get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw'))
        self.btech = Candidate.objects.create(full_name='Asha', email='asha@example.com', job=self.closed,
                                              qualification='B.Tech - VIT', source='Careers')
        self.mba = Candidate.objects.create(full_name='Binu', email='binu@example.com', job=self.closed,
                                            qualification='MBA', source='LinkedIn')
        CandidateEducation.objects.create(candidate=self.mba, qualification='BBA')
        self.qualified = Candidate.objects.create(full_name='Chitra', email='chitra@example.com', job=self.closed,
                                                  qualification='B.Tech', status=S.SHORTLISTED)
        self.round1 = Candidate.objects.create(full_name='Dev', email='dev@example.com', job=self.closed,
                                               qualification='BCA', status=S.ROUND1)
        self.url = reverse('candidate_repository')
        self.all_scopes = {'scoped': '1', 'scope': ''}  # include closed positions

    def test_education_column_and_source_filter(self, _read):
        page = self.client.get(self.url, self.all_scopes)
        self.assertContains(page, '<th>Education</th>', html=True)
        self.assertContains(page, 'Degree+MBA')
        self.assertContains(page, 'All sources')
        self.assertContains(page, 'Bulk Mapping')

    def test_source_filter_works_on_every_tab(self, _read):
        page = self.client.get(self.url, {**self.all_scopes, 'source': 'Linked In'})
        self.assertEqual([c.pk for c in page.context['candidates']], [self.mba.pk])
        self.assertEqual(page.context['tab_counts'], {S.OPEN: 1})
        page = self.client.get(self.url, {**self.all_scopes, 'source': 'Linked In', 'tab': 'shortlisted'})
        self.assertEqual(list(page.context['candidates']), [])

    def test_education_filter_applies_to_list_and_tab_counts(self, _read):
        page = self.client.get(self.url, {**self.all_scopes, 'edu': E.BTECH})
        self.assertEqual([c.pk for c in page.context['candidates']], [self.btech.pk])
        self.assertEqual(page.context['tab_counts'], {S.OPEN: 1, S.SHORTLISTED: 1})
        # The dropdown counts only the tab being looked at (Open), so each
        # number matches the rows that option will show.
        options = {o['level']: o['n'] for o in page.context['education_options']}
        self.assertEqual(options, {E.BTECH: 1, E.DEGREE_MBA: 1})
        page = self.client.get(self.url, {**self.all_scopes, 'tab': 'round1', 'edu': E.BTECH})
        self.assertEqual(list(page.context['candidates']), [])
        options = {o['level']: o['n'] for o in page.context['education_options']}
        self.assertEqual(options, {E.DEGREE: 1, E.BTECH: 0})   # a ticked level stays listed to untick

    def test_bulk_mapping_offered_on_open_and_qualified_tabs_only(self, _read):
        for tab, shown in (('open', True), ('shortlisted', True), ('round1', False), ('rejected', False)):
            with self.subTest(tab=tab):
                page = self.client.get(self.url, {**self.all_scopes, 'tab': tab})
                (self.assertContains if shown else self.assertNotContains)(page, 'id="bulkMapBtn"')

    def test_export_has_education(self, _read):
        import io
        import openpyxl
        response = self.client.get(reverse('candidate_repository_export'), {**self.all_scopes, 'edu': E.DEGREE_MBA})
        rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.values)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][rows[0].index('Education')], E.DEGREE_MBA)

    @mock.patch('candidates.scoring.match_scoring.is_configured', return_value=True)
    @mock.patch('candidates.scoring.start_scoring')
    def test_bulk_mapping_maps_open_and_qualified_and_qualified_restart_as_open(self, start_scoring, _configured,
                                                                                _read):
        from .models import CandidateStatusHistory
        ids = [self.btech.pk, self.mba.pk, self.qualified.pk, self.round1.pk]
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('candidate_bulk_map'), {
                'job': self.analyst.pk, 'ids': ids, 'next': self.url})
        for c in (self.btech, self.mba, self.qualified, self.round1):
            c.refresh_from_db()
        for c in (self.btech, self.mba, self.qualified):
            self.assertEqual(c.job, self.analyst)
            self.assertEqual(c.status, S.OPEN)
        self.assertEqual(self.round1.job, self.closed)  # Round 1: skipped
        self.assertEqual(self.round1.status, S.ROUND1)
        h = CandidateStatusHistory.objects.get(candidate=self.qualified, new_status=S.OPEN)
        self.assertEqual(h.old_status, S.SHORTLISTED)
        self.assertIn('Restarted as Open', h.remarks)
        self.assertTrue(Note.objects.filter(candidate=self.btech, text__contains='Old Analyst -> Data Analyst').exists())
        self.assertEqual(sorted(start_scoring.call_args[0][0]),
                         sorted([self.btech.pk, self.mba.pk, self.qualified.pk]))
        messages = ' '.join(str(m) for m in response.wsgi_request._messages)
        self.assertIn('1 Qualified candidate restarted as Open', messages)
        self.assertIn('1 skipped', messages)

    @mock.patch('candidates.scoring.start_scoring')
    def test_candidates_already_on_the_position_are_skipped(self, start_scoring, _read):
        self.client.post(reverse('candidate_bulk_map'), {'job': self.closed.pk, 'ids': [self.btech.pk]})
        self.assertFalse(Note.objects.filter(candidate=self.btech).exists())


class LevelsForTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    @mock.patch('candidates.education_level.threading.Thread')
    def test_levels_for_uses_cv_text_only_where_it_helps_and_queues_unread_cvs(self, thread):
        btech = Candidate.objects.create(full_name='A', email='a@example.com', qualification='B.Tech')
        mba_read = Candidate.objects.create(full_name='B', email='b@example.com', qualification='MBA',
                                            cv_text='Education: B.Tech (2019), MBA (2023)')
        mba_unread = Candidate.objects.create(full_name='C', email='c@example.com', qualification='MBA')
        levels = E.levels_for(Candidate.objects.all())
        self.assertEqual(levels, {btech.pk: E.BTECH, mba_read.pk: E.BTECH_MBA, mba_unread.pk: E.MBA})
        thread.assert_called_once()
        self.assertEqual(thread.call_args.kwargs['args'], ([mba_unread.pk],))

    @mock.patch('candidates.education_level.threading.Thread')
    def test_each_cv_is_queued_at_most_once_a_day(self, thread):
        self.assertEqual(E.queue_cv_reads([1, 2]), [1, 2])
        self.assertEqual(E.queue_cv_reads([1, 2, 3]), [3])
        self.assertEqual(thread.call_count, 2)


class CvLevelCacheTests(TestCase):
    def setUp(self):
        cache.clear()

    @mock.patch('candidates.education_level.threading.Thread')
    def test_sharpened_level_is_cached_and_cleared_when_the_cv_is_read(self, _thread):
        c = Candidate.objects.create(full_name='A', email='a@example.com', qualification='MBA',
                                     cv_summary='MBA graduate.')
        self.assertEqual(E.levels_for(Candidate.objects.all())[c.pk], E.MBA)
        Candidate.objects.filter(pk=c.pk).update(cv_text='B.Tech in ECE; MBA')
        self.assertEqual(E.levels_for(Candidate.objects.all())[c.pk], E.MBA)  # still cached

        with mock.patch('candidates.cv_text.get_cv_text'):
            E._read_cv_texts([c.pk])  # the background reader clears the cached level
        self.assertEqual(E.levels_for(Candidate.objects.all())[c.pk], E.BTECH_MBA)


@mock.patch('candidates.education_level.queue_cv_reads')
class FutureProspectsEducationTests(TestCase):
    def setUp(self):
        cache.clear()
        job = Job.objects.create(title='Data Analyst', job_code='DA1', status=Job.Status.OPEN)
        self.client.force_login(get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw'))
        mk = lambda name, q: Candidate.objects.create(  # noqa: E731
            full_name=name, email=f'{name}@example.com', job=job, qualification=q,
            status=S.SCREENING_HOLD, hold_from_status=S.OPEN, hold_kind='FUTURE')
        self.btech = mk('asha', 'B.Tech - VIT')
        self.msc = mk('binu', 'MSc Statistics')

    def test_education_column_and_filter(self, _read):
        url = reverse('candidate_future_prospects')
        page = self.client.get(url)
        self.assertContains(page, '<th>Education</th>', html=True)
        self.assertContains(page, 'Clear Filters')
        page = self.client.get(url, {'edu': E.MASTERS})
        self.assertEqual([c.pk for c in page.context['candidates']], [self.msc.pk])
        # The dropdown counts follow the search filter.
        page = self.client.get(url, {'q': 'asha', 'edu': E.MASTERS})
        self.assertEqual(list(page.context['candidates']), [])
        options = {o['level']: o['n'] for o in page.context['education_options']}
        self.assertEqual(options, {E.BTECH: 1, E.MASTERS: 0})

    def test_export_has_education(self, _read):
        import io
        import openpyxl
        response = self.client.get(reverse('candidate_future_prospects_export'), {'edu': E.BTECH})
        rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.values)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][rows[0].index('Education')], E.BTECH)
