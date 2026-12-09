"""General Applications: the Education column/slicer
(candidates/education_level.py) and Bulk Mapping (views.CandidateBulkMapView).

    DB_ENGINE=sqlite python manage.py test candidates.test_general_applications
"""
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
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


@mock.patch('candidates.education_level.read_missing_cv_text')
class GeneralApplicationsPageTests(TestCase):
    def setUp(self):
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
    def test_bulk_mapping_ignores_candidates_not_in_general_application(self, _start, _read):
        elsewhere = Candidate.objects.create(full_name='Chitra', email='c@example.com', job=self.closed)
        self.client.post(reverse('candidate_bulk_map'), {'job': self.analyst.pk, 'ids': [elsewhere.pk]})
        elsewhere.refresh_from_db()
        self.assertEqual(elsewhere.job, self.closed)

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


class ReadMissingCvTextTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    @mock.patch('candidates.education_level.threading.Thread')
    def test_only_unsharpened_levels_without_cv_text_are_read_once(self, thread):
        mba = Candidate.objects.create(full_name='A', email='a@example.com')
        btech = Candidate.objects.create(full_name='B', email='b@example.com')
        has_text = Candidate.objects.create(full_name='C', email='c@example.com', cv_text='MBA, B.Tech')
        pairs = [(mba, E.MBA), (btech, E.BTECH), (has_text, E.MBA)]
        self.assertEqual(E.read_missing_cv_text(pairs), [mba.pk])
        self.assertEqual(E.read_missing_cv_text(pairs), [])  # not retried straight away
        thread.assert_called_once()
