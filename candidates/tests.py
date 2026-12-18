"""Tests for Bulk Upload CV: the Logic App client, the field mapping and the
upload -> parse -> candidate pipeline.

Run against sqlite so the live Azure DB is never touched:
    DB_ENGINE=sqlite python manage.py test candidates
"""
import base64
import datetime
import io
import json
from unittest import mock

import openpyxl
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from interviews.models import Interview, InterviewRequest
from jobs.models import Job

from . import (
    bulk, cv_extraction, cv_parser, job_matching, logic_app_mail, match_scoring, rejection_emails,
    screening_questions, scoring, services, views,
)
from .cv_extraction import CVExtractionError
from .cv_parser import CVParseError
from .models import (
    BulkUploadBatch, BulkUploadItem, Candidate, CandidateEducation, CandidateExperience, CommunicationLog,
    EmailRegistry, Note, ScoringCriteria,
)
from .permissions import HIRING_MANAGER, HR_ADMIN, INTERVIEWER, RECRUITER
from .screening_questions import ScreeningQuestionsError
from .views import HOLD_TAB

PARSED = {
    'status': 'ok',
    'Name': 'Asha Menon',
    'Email': 'Asha.Menon@example.com',
    'Mobile': '+91-9876543210',
    'Education': 'MBA - DC School of Management & Technology - 2019',
    'Role_Applied': 'Data Analyst',
    'Source': 'Careers',
    'Summary': 'Five years in analytics.',
    'CV_Link': 'https://sharepoint.example/cv.pdf',
}

# candidates.cv_extraction.extract_profile's return shape - see BulkProcessingTests.
PROFILE = {
    'matched_job_title': None,
    'full_name': 'Asha Menon',
    'email': 'asha.menon@example.com',
    'phone': '+91-9876543210',
    'dob': None,
    'current_location': None,
    'linkedin': None,
    'portfolio_url': None,
    'qualification': 'MBA - DC School of Management & Technology - 2019',
    'last_role': None,
    'last_company': None,
    'total_experience_years': None,
    'skills': None,
    'notice_period': None,
    'expected_salary': None,
    'current_salary': None,
    'role_applied': 'Data Analyst',
    'cv_summary': 'Five years in analytics.',
    'experience': [],
}


class SplitEducationTests(TestCase):
    """Must match the parse in sql/sp_intake_add_candidate.sql so bulk rows and
    careers-intake rows produce identical education records."""

    def test_degree_college_year(self):
        self.assertEqual(
            cv_parser.split_education('MBA - DC School of Management & Technology - 2019'),
            ('MBA', 'DC School of Management & Technology', 2019))

    def test_degree_and_college_without_year(self):
        self.assertEqual(cv_parser.split_education('B.Tech - NIT Calicut'),
                         ('B.Tech', 'NIT Calicut', None))

    def test_degree_only(self):
        self.assertEqual(cv_parser.split_education('B.Sc Physics'),
                         ('B.Sc Physics', None, None))

    def test_trailing_number_that_is_not_a_year_stays_in_the_name(self):
        self.assertEqual(cv_parser.split_education('MBA - College - 19'),
                         ('MBA', 'College - 19', None))

    def test_blank(self):
        self.assertEqual(cv_parser.split_education(''), (None, None, None))


class CVExtractionHelperTests(TestCase):
    """Pure-Python helpers in candidates/cv_extraction.py that clean up
    whatever Azure OpenAI returns - no network calls, so these run without
    mocking anything."""

    def test_clean_strips_and_drops_nullish_values(self):
        self.assertEqual(cv_extraction._clean('  Python, SQL  '), 'Python, SQL')
        for nullish in ('', '  ', 'null', 'None', 'N/A', 'Not mentioned'):
            self.assertIsNone(cv_extraction._clean(nullish))
        self.assertIsNone(cv_extraction._clean(None))
        self.assertIsNone(cv_extraction._clean(42))  # not a string at all

    def test_clean_respects_limit(self):
        self.assertEqual(cv_extraction._clean('abcdef', limit=3), 'abc')

    def test_clean_decimal(self):
        self.assertEqual(cv_extraction._clean_decimal('5.567'), 5.6)
        self.assertEqual(cv_extraction._clean_decimal(3), 3.0)
        self.assertIsNone(cv_extraction._clean_decimal(None))
        self.assertIsNone(cv_extraction._clean_decimal('not a number'))

    def test_clean_date_formats(self):
        self.assertEqual(cv_extraction._clean_date('2024-03-15'), datetime.date(2024, 3, 15))
        self.assertEqual(cv_extraction._clean_date('2024-03'), datetime.date(2024, 3, 1))
        self.assertEqual(cv_extraction._clean_date('2024'), datetime.date(2024, 1, 1))
        self.assertIsNone(cv_extraction._clean_date('Present'))
        self.assertIsNone(cv_extraction._clean_date(None))
        self.assertIsNone(cv_extraction._clean_date('2024-13'))  # invalid month, never raises

    def test_clean_experience_drops_entries_with_no_company(self):
        entries = cv_extraction._clean_experience([
            {'company_name': 'Acme Corp', 'designation': 'Analyst',
             'start_date': '2022-01', 'end_date': None, 'skills': 'SQL'},
            {'company_name': '', 'designation': 'Ghost Role'},  # no company - dropped
            'not even a dict',  # dropped
        ])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['company_name'], 'Acme Corp')
        self.assertEqual(entries[0]['start_date'], datetime.date(2022, 1, 1))
        self.assertIsNone(entries[0]['end_date'])

    def test_clean_experience_caps_at_thirty(self):
        raw = [{'company_name': f'Co {i}'} for i in range(40)]
        self.assertEqual(len(cv_extraction._clean_experience(raw)), 30)


@override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
class ExtractProfileMatchedJobTests(TestCase):
    """candidates.cv_extraction.extract_profile's open_job_titles ->
    matched_job_title round trip (see CVExtractAPIView, which is what
    actually supplies open_job_titles - Bulk Upload never does)."""

    def _response(self, matched_job_title=None):
        body = {'matched_job_title': matched_job_title, 'name': 'Rose E G', 'email': 'rose@example.com',
                'mobile': None, 'dob': None, 'current_location': None, 'linkedin': None, 'portfolio_url': None,
                'qualification': None, 'last_role': None, 'last_company': None, 'total_experience_years': None,
                'skills': None, 'notice_period': None, 'expected_salary': None, 'current_salary': None,
                'role_applied': 'HR Role', 'source': None, 'summary': None, 'experience': [], 'education': []}
        response = mock.Mock(status_code=200, text='')
        response.json.return_value = {'choices': [{'message': {'content': json.dumps(body)}}]}
        return response

    def test_open_job_titles_become_a_strict_enum_on_the_schema(self):
        with mock.patch('candidates.cv_extraction.pdf_text.extract_text', return_value='some cv text'), \
             mock.patch('candidates.cv_extraction.requests.post', return_value=self._response()) as post:
            cv_extraction.extract_profile(b'%PDF-1.4', open_job_titles=['HRBP', 'Marketing Associate'])
        schema = post.call_args.kwargs['json']['response_format']['json_schema']
        self.assertEqual(
            schema['schema']['properties']['matched_job_title']['enum'],
            ['HRBP', 'Marketing Associate', None])

    def test_no_open_job_titles_means_the_model_can_only_return_null(self):
        with mock.patch('candidates.cv_extraction.pdf_text.extract_text', return_value='some cv text'), \
             mock.patch('candidates.cv_extraction.requests.post', return_value=self._response()) as post:
            cv_extraction.extract_profile(b'%PDF-1.4')
        schema = post.call_args.kwargs['json']['response_format']['json_schema']
        self.assertEqual(schema['schema']['properties']['matched_job_title']['enum'], [None])

    def test_matched_job_title_passes_through_to_the_result(self):
        with mock.patch('candidates.cv_extraction.pdf_text.extract_text', return_value='some cv text'), \
             mock.patch('candidates.cv_extraction.requests.post',
                        return_value=self._response(matched_job_title='HRBP')):
            fields = cv_extraction.extract_profile(b'%PDF-1.4', open_job_titles=['HRBP'])
        self.assertEqual(fields['matched_job_title'], 'HRBP')


@override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
class JobMatchingTests(TestCase):
    """candidates.job_matching.match_job_title - the General Application
    re-matcher (see rematch_general_applications). Mocked Azure OpenAI,
    never touches the real API."""

    def _candidate(self, role_applied='HR Role', **extra):
        candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', role_applied=role_applied, **extra)
        return candidate

    def _response(self, matched_job_title):
        body = {'matched_job_title': matched_job_title}
        response = mock.Mock(status_code=200, text='')
        response.json.return_value = {'choices': [{'message': {'content': json.dumps(body)}}]}
        return response

    def test_no_open_titles_short_circuits_without_calling_azure(self):
        with mock.patch('candidates.job_matching.requests.post') as post:
            result = job_matching.match_job_title(self._candidate(), [])
        self.assertIsNone(result)
        post.assert_not_called()

    def test_returns_the_matched_title(self):
        with mock.patch('candidates.job_matching.requests.post', return_value=self._response('HRBP')):
            result = job_matching.match_job_title(self._candidate(), ['HRBP', 'Sales Associate'])
        self.assertEqual(result, 'HRBP')

    def test_null_match_returns_none(self):
        with mock.patch('candidates.job_matching.requests.post', return_value=self._response(None)):
            result = job_matching.match_job_title(self._candidate(), ['HRBP'])
        self.assertIsNone(result)

    def test_a_title_not_in_the_given_list_is_ignored(self):
        # Defensive: the strict schema enum should already prevent this, but
        # never trust an invented title even if it somehow got through.
        with mock.patch('candidates.job_matching.requests.post',
                        return_value=self._response('Some Made Up Role')):
            result = job_matching.match_job_title(self._candidate(), ['HRBP'])
        self.assertIsNone(result)

    def test_not_configured_raises(self):
        with override_settings(AZURE_OPENAI_ENDPOINT='', AZURE_OPENAI_KEY=''):
            with self.assertRaises(job_matching.JobMatchError):
                job_matching.match_job_title(self._candidate(), ['HRBP'])

    def test_http_error_raises(self):
        response = mock.Mock(status_code=500, text='boom')
        with mock.patch('candidates.job_matching.requests.post', return_value=response):
            with self.assertRaises(job_matching.JobMatchError):
                job_matching.match_job_title(self._candidate(), ['HRBP'])


class RematchGeneralApplicationsCommandTests(TestCase):
    """The rematch_general_applications management command - scoping,
    dry-run, and that a real match is applied the same way the manual
    Change Vacancy action (CandidateChangeJobView) does it."""

    def setUp(self):
        self.hrbp = Job.objects.create(title='HRBP', status=Job.Status.OPEN)
        self.general = Job.objects.create(title='General Application', status=Job.Status.CLOSED)
        self.candidate = Candidate.objects.create(
            full_name='Vyshnavi K', email='vyshnavi@example.com', job=self.general,
            role_applied='HRBP Role', match_score=72, match_state=Candidate.MatchState.DONE)
        # Excluded from scope: blank role_applied, or not in General Application at all.
        Candidate.objects.create(full_name='No Role', email='norole@example.com', job=self.general)
        Candidate.objects.create(
            full_name='Already Mapped', email='mapped@example.com', job=self.hrbp, role_applied='HRBP')

    @override_settings(AZURE_OPENAI_ENDPOINT='', AZURE_OPENAI_KEY='')
    def test_raises_when_not_configured(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('rematch_general_applications')

    @override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
    def test_dry_run_reports_but_does_not_move_the_candidate(self):
        with mock.patch('candidates.job_matching.match_job_title', return_value='HRBP'):
            call_command('rematch_general_applications', '--dry-run')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.job, self.general)
        self.assertEqual(self.candidate.match_score, 72)
        self.assertFalse(Note.objects.filter(candidate=self.candidate).exists())

    @override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
    def test_a_real_match_moves_the_candidate_and_clears_the_stale_score(self):
        with mock.patch('candidates.job_matching.match_job_title', return_value='HRBP') as match:
            call_command('rematch_general_applications')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.job, self.hrbp)
        self.assertIsNone(self.candidate.match_score)
        self.assertEqual(self.candidate.match_state, Candidate.MatchState.PENDING)
        note = Note.objects.get(candidate=self.candidate)
        self.assertIn('General Application -> HRBP', note.text)
        # Only the in-scope candidate (General Application + non-blank role_applied) was checked.
        match.assert_called_once()
        self.assertEqual(match.call_args.args[0], self.candidate)

    @override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
    def test_no_match_leaves_the_candidate_untouched(self):
        with mock.patch('candidates.job_matching.match_job_title', return_value=None):
            call_command('rematch_general_applications')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.job, self.general)

    @override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com', AZURE_OPENAI_KEY='fake-key')
    def test_a_failed_match_is_reported_and_does_not_stop_the_batch(self):
        with mock.patch('candidates.job_matching.match_job_title',
                        side_effect=job_matching.JobMatchError('boom')):
            call_command('rematch_general_applications')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.job, self.general)


class MapFieldsTests(TestCase):
    def test_maps_and_cleans(self):
        fields, warning = cv_parser.map_to_candidate_fields(PARSED)
        self.assertIsNone(warning)
        self.assertEqual(fields['full_name'], 'Asha Menon')
        self.assertEqual(fields['email'], 'asha.menon@example.com')
        self.assertEqual(fields['phone'], '+91-9876543210')
        self.assertEqual(fields['resume_url'], 'https://sharepoint.example/cv.pdf')

    def test_missing_email_warns_instead_of_failing(self):
        fields, warning = cv_parser.map_to_candidate_fields({**PARSED, 'Email': 'N/A'})
        self.assertEqual(fields['email'], '')
        self.assertIn('email', warning.lower())

    def test_missing_sharepoint_link_is_flagged(self):
        _, warning = cv_parser.map_to_candidate_fields({**PARSED, 'CV_Link': ''})
        self.assertIn('SharePoint', warning)

    @override_settings(CV_PARSER_UPLOAD_TO_SHAREPOINT=False)
    def test_missing_link_is_not_flagged_when_upload_is_off(self):
        _, warning = cv_parser.map_to_candidate_fields({**PARSED, 'CV_Link': ''})
        self.assertIsNone(warning)

    def test_several_problems_are_reported_together(self):
        _, warning = cv_parser.map_to_candidate_fields(
            {**PARSED, 'Email': '', 'Summary': ''})
        self.assertIn('email', warning.lower())
        self.assertIn('summary', warning.lower())
        self.assertLessEqual(len(warning), 255)

    def test_missing_name_falls_back_to_filename(self):
        fields, warning = cv_parser.map_to_candidate_fields(
            {**PARSED, 'Name': ''}, fallback_name='Asha Menon Cv')
        self.assertEqual(fields['full_name'], 'Asha Menon Cv')
        self.assertIn('name', warning.lower())


@override_settings(LOGIC_APP_CV_PARSER_URL='https://logic.example/invoke')
class ParseCVTests(TestCase):
    def _response(self, status_code=200, json_body=None, headers=None, text=''):
        response = mock.Mock(status_code=status_code, headers=headers or {}, text=text)
        response.json.return_value = json_body if json_body is not None else {}
        return response

    def test_returns_parsed_body(self):
        with mock.patch('candidates.cv_parser.requests.post',
                        return_value=self._response(json_body=PARSED)) as post:
            data = cv_parser.parse_cv('cv.pdf', b'bytes', role_hint='Data Analyst')
        self.assertEqual(data['Email'], 'Asha.Menon@example.com')
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['filename'], 'cv.pdf')
        self.assertEqual(payload['role_hint'], 'Data Analyst')

    def test_workflow_error_becomes_readable_message(self):
        body = {'status': 'error', 'action': 'AnalyzeCV', 'message': 'Unsupported file.'}
        with mock.patch('candidates.cv_parser.requests.post',
                        return_value=self._response(json_body=body)):
            with self.assertRaises(CVParseError) as ctx:
                cv_parser.parse_cv('cv.pdf', b'bytes')
        self.assertIn('Unsupported file.', str(ctx.exception))
        self.assertIn('AnalyzeCV', str(ctx.exception))

    def test_http_error_is_reported(self):
        with mock.patch('candidates.cv_parser.requests.post',
                        return_value=self._response(status_code=502, text='Bad gateway')):
            with self.assertRaises(CVParseError) as ctx:
                cv_parser.parse_cv('cv.pdf', b'bytes')
        self.assertIn('502', str(ctx.exception))

    def test_202_is_polled_until_the_run_finishes(self):
        accepted = self._response(status_code=202, headers={'Location': 'https://logic.example/status'})
        with mock.patch('candidates.cv_parser.requests.post', return_value=accepted), \
             mock.patch('candidates.cv_parser.requests.get',
                        return_value=self._response(json_body=PARSED)) as get, \
             mock.patch('candidates.cv_parser.time.sleep'):
            data = cv_parser.parse_cv('cv.pdf', b'bytes')
        self.assertEqual(data['Name'], 'Asha Menon')
        get.assert_called_once()

    @override_settings(LOGIC_APP_CV_PARSER_URL='')
    def test_unconfigured_is_a_clear_error(self):
        with self.assertRaises(CVParseError) as ctx:
            cv_parser.parse_cv('cv.pdf', b'bytes')
        self.assertIn('not configured', str(ctx.exception))


@override_settings(LOGIC_APP_EMAIL_SENDER_URL='https://logic.example/send-email')
class LogicAppMailTests(TestCase):
    """Every outbound email goes through the Send-Email-Notifier Logic App
    (see candidates/logic_app_mail.py) instead of Django's own mail backend -
    same request/error-handling shape as candidates/cv_parser.py."""

    def _response(self, status_code=200, text=''):
        return mock.Mock(status_code=status_code, text=text)

    def test_posts_the_expected_payload(self):
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._response()) as post:
            logic_app_mail.send_email(
                to_email='rose@example.com', subject='Hello', body='Body text.',
                cc_emails=['careers@turnb.com', 'amrita@turnb.com'])
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['to'], 'rose@example.com')
        self.assertEqual(payload['subject'], 'Hello')
        self.assertEqual(payload['body'], 'Body text.')
        self.assertEqual(payload['cc'], 'careers@turnb.com; amrita@turnb.com')

    def test_no_cc_sends_an_empty_string(self):
        with mock.patch('candidates.logic_app_mail.requests.post', return_value=self._response()) as post:
            logic_app_mail.send_email(to_email='rose@example.com', subject='Hello', body='Body text.')
        self.assertEqual(post.call_args.kwargs['json']['cc'], '')

    def test_attachments_are_passed_through(self):
        attachments = [{'Name': 'invite.ics', 'ContentBytes': 'YWJj', 'ContentType': 'text/calendar'}]
        with mock.patch('candidates.logic_app_mail.requests.post', return_value=self._response()) as post:
            logic_app_mail.send_email(
                to_email='rose@example.com', subject='Hello', body='Body.', attachments=attachments)
        self.assertEqual(post.call_args.kwargs['json']['attachments'], attachments)

    def test_no_attachments_sends_an_empty_list(self):
        """Outlook's connector rejects a missing/null Attachments ("Attachments
        must be an array") - every rejection/interview-result email failed
        from 2026-11-20 until this was always sent as a list."""
        with mock.patch('candidates.logic_app_mail.requests.post', return_value=self._response()) as post:
            logic_app_mail.send_email(to_email='rose@example.com', subject='Hello', body='Body.')
        self.assertEqual(post.call_args.kwargs['json']['attachments'], [])

    def test_http_error_is_reported(self):
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._response(status_code=502, text='Bad gateway')):
            with self.assertRaises(logic_app_mail.EmailSendError) as ctx:
                logic_app_mail.send_email(to_email='rose@example.com', subject='Hello', body='Body.')
        self.assertIn('502', str(ctx.exception))

    @override_settings(LOGIC_APP_EMAIL_SENDER_URL='')
    def test_unconfigured_is_a_clear_error(self):
        with self.assertRaises(logic_app_mail.EmailSendError) as ctx:
            logic_app_mail.send_email(to_email='rose@example.com', subject='Hello', body='Body.')
        self.assertIn('not configured', str(ctx.exception))


class BulkProcessingTests(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='Data Analyst')
        self.batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        self.item = BulkUploadItem.objects.create(
            batch=self.batch, filename='Asha_Menon_CV.pdf',
            cv_file=SimpleUploadedFile('Asha_Menon_CV.pdf', b'%PDF-1.4 fake'))

    def _mock_sharepoint(self, link='https://sharepoint.example/cv.pdf'):
        """CV filing (candidates.bulk._file_to_sharepoint) is independent of
        CV reading now - patch it separately so each test only asserts what
        it actually cares about."""
        return mock.patch('candidates.bulk._file_to_sharepoint', return_value=link)

    def test_success_creates_candidate_with_parsed_fields(self):
        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=PROFILE), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, BulkUploadItem.Status.SUCCESS)
        candidate = self.item.candidate
        self.assertEqual(candidate.email, 'asha.menon@example.com')
        self.assertEqual(candidate.cv_summary, 'Five years in analytics.')
        self.assertEqual(candidate.resume_url, 'https://sharepoint.example/cv.pdf')
        # Vacancy and source come from the upload screen, not from the CV.
        self.assertEqual(candidate.job, self.job)
        self.assertEqual(candidate.source, 'Naukri')
        self.assertEqual(candidate.status, Candidate.Status.OPEN)
        # Structured education record, same shape as the intake proc builds.
        education = candidate.education.get()
        self.assertEqual(education.qualification, 'MBA')
        self.assertEqual(education.institution, 'DC School of Management & Technology')
        self.assertEqual(education.year_completed, 2019)
        self.assertTrue(EmailRegistry.objects.filter(email='asha.menon@example.com').exists())
        self.assertTrue(candidate.resume_blob_url)

    def test_cv_with_date_of_birth_is_a_success(self):
        # dob comes back as a date; saving the parsed fields used to fail
        # with "Object of type date is not JSON serializable" after the
        # candidate had already been created.
        profile = {**PROFILE, 'dob': datetime.date(2000, 3, 26)}
        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=profile), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, BulkUploadItem.Status.SUCCESS)
        self.assertIsNone(self.item.error_message)
        self.assertEqual(self.item.candidate.dob, datetime.date(2000, 3, 26))
        self.assertIn('2000-03-26', self.item.parsed_json)

    def test_experience_entries_become_candidateexperience_rows(self):
        profile = {**PROFILE, 'experience': [
            {'company_name': 'Acme Corp', 'designation': 'Analyst',
             'start_date': None, 'end_date': None, 'skills': 'SQL, Power BI'},
        ]}
        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=profile), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        experience = self.item.candidate.experience_set.get()
        self.assertEqual(experience.company_name, 'Acme Corp')
        self.assertEqual(experience.designation, 'Analyst')
        self.assertEqual(experience.skills, 'SQL, Power BI')

    def test_failure_creates_no_candidate(self):
        with mock.patch('candidates.bulk.cv_extraction.extract_profile',
                        side_effect=CVExtractionError('Could not read this CV - the file may be corrupted.')):
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, BulkUploadItem.Status.ERROR)
        self.assertIn('could not read this cv', self.item.error_message.lower())
        self.assertIsNone(self.item.candidate)
        self.assertEqual(Candidate.objects.count(), 0)

    def test_unexpected_error_is_contained(self):
        with mock.patch('candidates.bulk.cv_extraction.extract_profile', side_effect=ValueError('boom')):
            bulk.process_item(self.item)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, BulkUploadItem.Status.ERROR)
        self.assertEqual(Candidate.objects.count(), 0)

    def test_missing_email_still_creates_a_flagged_candidate(self):
        with mock.patch('candidates.bulk.cv_extraction.extract_profile',
                        return_value={**PROFILE, 'email': None}), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        self.assertEqual(self.item.status, BulkUploadItem.Status.SUCCESS)
        self.assertTrue(self.item.warning)
        self.assertTrue(self.item.candidate.email_is_placeholder)
        # A placeholder address must never enter the duplicate registry.
        self.assertEqual(EmailRegistry.objects.count(), 0)

    def test_repeat_email_is_flagged_as_duplicate(self):
        first = Candidate.objects.create(full_name='Asha', email='asha.menon@example.com', job=self.job)
        services.register_application(first)

        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=PROFILE), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        self.assertTrue(self.item.candidate.is_duplicate)
        self.assertEqual(EmailRegistry.objects.get(email='asha.menon@example.com').application_count, 2)

    def test_auto_reject_during_the_file_upload_is_not_overwritten(self):
        # Any signed-in page view runs the repeat rule too, so it can reject
        # the new candidate while its CV file is still uploading. Saving the
        # file must not write the old Open status back over that.
        from django.db.models.fields.files import FieldFile
        from candidates import duplicate_rule
        duplicate_rule.run_pending()  # start the rule's high-water mark
        earlier = Candidate.objects.create(full_name='Asha', email='asha.menon@example.com', job=self.job)
        services.change_status(earlier, Candidate.Status.REJECTED)
        real_save = FieldFile.save

        def save_while_another_page_runs_the_rule(field_file, *args, **kwargs):
            duplicate_rule.run_pending()
            return real_save(field_file, *args, **kwargs)

        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=PROFILE), \
             mock.patch.object(FieldFile, 'save', save_while_another_page_runs_the_rule), \
             self._mock_sharepoint():
            bulk.process_item(self.item)

        self.item.refresh_from_db()
        candidate = self.item.candidate
        self.assertEqual(candidate.status, Candidate.Status.REJECTED)
        self.assertTrue(candidate.resume_blob_url)

    def test_an_already_claimed_item_is_not_parsed_twice(self):
        BulkUploadItem.objects.filter(pk=self.item.pk).update(status=BulkUploadItem.Status.PARSING)
        with mock.patch('candidates.bulk.cv_extraction.extract_profile', return_value=PROFILE) as extract:
            self.assertIsNone(bulk.process_item(self.item))
        extract.assert_not_called()
        self.assertEqual(Candidate.objects.count(), 0)

    def test_summarise_counts(self):
        BulkUploadItem.objects.create(
            batch=self.batch, filename='b.pdf',
            cv_file=SimpleUploadedFile('b.pdf', b'x'), status=BulkUploadItem.Status.SUCCESS)
        BulkUploadItem.objects.create(
            batch=self.batch, filename='c.pdf',
            cv_file=SimpleUploadedFile('c.pdf', b'x'), status=BulkUploadItem.Status.ERROR)
        _, counts = bulk.summarise(self.batch)
        self.assertEqual(counts, {'total': 3, 'success': 1, 'error': 1, 'waiting': 1,
                                  'done': 2, 'finished': False})


@override_settings(CV_EXTRACT_API_KEY='test-key')
class CVExtractAPIViewTests(TestCase):
    """candidates.views.CVExtractAPIView - the machine-to-machine endpoint
    CV-Automation-Flow-Final calls instead of Form Recognizer. No Django
    session/CSRF involved - it's a Logic App, not a browser."""

    def _post(self, body, api_key='test-key'):
        headers = {'X-Api-Key': api_key} if api_key is not None else {}
        return self.client.post(
            reverse('cv_extract_api'), data=json.dumps(body), content_type='application/json',
            **{f'HTTP_{k.upper().replace("-", "_")}': v for k, v in headers.items()})

    def test_wrong_or_missing_api_key_is_rejected(self):
        response = self._post({'content_base64': 'eA=='}, api_key='nope')
        self.assertEqual(response.status_code, 401)
        response = self._post({'content_base64': 'eA=='}, api_key=None)
        self.assertEqual(response.status_code, 401)

    @override_settings(CV_EXTRACT_API_KEY='')
    def test_unconfigured_api_key_rejects_everything(self):
        response = self._post({'content_base64': 'eA=='}, api_key='anything')
        self.assertEqual(response.status_code, 401)

    def test_invalid_json_body(self):
        response = self.client.post(
            reverse('cv_extract_api'), data='not json', content_type='application/json',
            HTTP_X_API_KEY='test-key')
        self.assertEqual(response.status_code, 400)

    def test_missing_content_base64(self):
        response = self._post({})
        self.assertEqual(response.status_code, 400)

    def test_invalid_base64(self):
        response = self._post({'content_base64': 'not-valid-base64!!'})
        self.assertEqual(response.status_code, 400)

    def test_success_returns_extracted_profile(self):
        with mock.patch('candidates.views.cv_extraction.extract_profile', return_value=PROFILE) as extract:
            response = self._post({
                'content_base64': base64.b64encode(b'%PDF-1.4 fake').decode(),
                'email_subject': 'Application for Data Analyst',
                'email_body': 'Please find my CV attached.',
                'source_hint': 'Naukri',
            })
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['full_name'], 'Asha Menon')
        # Email subject/body reached extract_profile as email_context, not lost.
        call_kwargs = extract.call_args.kwargs
        self.assertIn('Application for Data Analyst', call_kwargs['email_context'])
        self.assertEqual(call_kwargs['source_hint'], 'Naukri')

    def test_extraction_error_returns_ok_http_status_with_error_body(self):
        """Same convention as the old Logic Apps: HTTP 200, status: error in
        the body - the caller reads the body, not the status code."""
        with mock.patch('candidates.views.cv_extraction.extract_profile',
                        side_effect=CVExtractionError('Could not read this CV - the file may be corrupted.')):
            response = self._post({'content_base64': base64.b64encode(b'junk').decode()})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['status'], 'error')
        self.assertIn('could not read this cv', data['message'].lower())

    def test_open_job_titles_are_passed_to_extraction(self):
        Job.objects.create(title='HRBP', status=Job.Status.OPEN)
        Job.objects.create(title='General Application', status=Job.Status.CLOSED)
        Job.objects.create(title='Archived Role', status=Job.Status.OPEN, is_archived=True)
        with mock.patch('candidates.views.cv_extraction.extract_profile', return_value=PROFILE) as extract:
            self._post({'content_base64': base64.b64encode(b'%PDF-1.4 fake').decode()})
        # Only still-open, non-archived titles are offered - not General
        # Application (closed) or the archived one.
        self.assertEqual(extract.call_args.kwargs['open_job_titles'], ['HRBP'])

    def test_matched_job_id_is_null_when_the_model_returns_no_match(self):
        with mock.patch('candidates.views.cv_extraction.extract_profile', return_value=PROFILE):
            response = self._post({'content_base64': base64.b64encode(b'%PDF-1.4 fake').decode()})
        self.assertIsNone(response.json()['matched_job_id'])

    def test_matched_job_id_resolves_the_models_matched_title_to_a_real_id(self):
        job = Job.objects.create(title='HRBP', status=Job.Status.OPEN)
        result = {**PROFILE, 'matched_job_title': 'HRBP'}
        with mock.patch('candidates.views.cv_extraction.extract_profile', return_value=result):
            response = self._post({'content_base64': base64.b64encode(b'%PDF-1.4 fake').decode()})
        data = response.json()
        self.assertEqual(data['matched_job_id'], job.pk)
        # The raw title isn't leaked into the response - only the resolved id.
        self.assertNotIn('matched_job_title', data)

    def test_matched_job_id_is_null_if_the_matched_title_is_no_longer_open(self):
        # Defensive: the model can only pick from titles it was given, but
        # one could in principle close/archive between that call and this
        # lookup - treat a stale title the same as no match, not a crash.
        Job.objects.create(title='HRBP', status=Job.Status.CLOSED)
        result = {**PROFILE, 'matched_job_title': 'HRBP'}
        with mock.patch('candidates.views.cv_extraction.extract_profile', return_value=result):
            response = self._post({'content_base64': base64.b64encode(b'%PDF-1.4 fake').decode()})
        self.assertIsNone(response.json()['matched_job_id'])


class ReapplyBadgeTests(TestCase):
    """The Reapply badge (Repository list + Timeline page) distinguishes
    reapplying for the same role from applying for a different one - both
    just mean "this email exists on another candidate record", but only the
    same-role case is the one worth a second look."""

    def setUp(self):
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)
        self.job_a = Job.objects.create(title='Data Analyst')
        self.job_b = Job.objects.create(title='Marketing Associate')

    def test_no_other_application_shows_no_badge(self):
        c = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertEqual(response.context['reapply'], False)
        self.assertEqual(response.context['reapply_same_role'], False)
        self.assertNotContains(response, 'Reapply')

    def test_same_role_reapply_on_timeline(self):
        Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        c = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertTrue(response.context['reapply_same_role'])
        self.assertContains(response, 'Reapply · Same Role')
        self.assertNotContains(response, 'Reapply · Other Role')

    def test_different_role_reapply_on_timeline(self):
        Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        c = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_b)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertTrue(response.context['reapply'])
        self.assertFalse(response.context['reapply_same_role'])
        self.assertContains(response, 'Reapply · Other Role')
        self.assertNotContains(response, 'Reapply · Same Role')

    def test_two_general_application_records_are_not_treated_as_same_role(self):
        Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=None)
        c = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=None)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertTrue(response.context['reapply'])
        self.assertFalse(response.context['reapply_same_role'])

    def test_repository_list_shows_the_right_badge_per_row(self):
        Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        same_role = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_a)
        other_role = Candidate.objects.create(full_name='Rose E G', email='rose@example.com', job=self.job_b)
        for c in (same_role, other_role):
            services.record_creation(c)

        response = self.client.get(reverse('candidate_repository'))
        by_pk = {c.pk: c for c in response.context['candidates']}
        self.assertTrue(by_pk[same_role.pk].reapply_same_role)
        self.assertFalse(by_pk[other_role.pk].reapply_same_role)
        self.assertTrue(by_pk[other_role.pk].reapply)


class BackButtonTests(TestCase):
    """Back from a candidate's own pages goes to the repository tab the
    candidate is in, not back through browser history."""

    def setUp(self):
        self.job = Job.objects.create(title='Data Analyst')
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Asha Menon', email='asha@example.com', job=self.job,
            status=Candidate.Status.SHORTLISTED)

    def test_timeline_back_points_at_the_candidates_tab(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        expected = f"{reverse('candidate_repository')}?tab=shortlisted"
        self.assertEqual(response.context['back_url'], expected)
        # Rendered as a breadcrumb crumb now, not a "Back to Candidates" button.
        self.assertContains(response, f'<a href="{expected}">Candidates</a>')
        # A multi-line {# #} comment renders as visible text - never ship one.
        self.assertNotContains(response, '{#')

    def test_edit_page_back_points_at_the_candidates_tab(self):
        response = self.client.get(reverse('candidate_edit', args=[self.candidate.pk]))
        self.assertEqual(response.context['back_url'],
                         f"{reverse('candidate_repository')}?tab=shortlisted")

    def test_back_follows_the_candidates_current_status(self):
        self.candidate.status = Candidate.Status.HIRED
        self.candidate.save(update_fields=['status'])
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(response.context['back_url'],
                         f"{reverse('candidate_repository')}?tab=hired")

    def test_home_keeps_the_history_button(self):
        """Every other page now gets a breadcrumb trail (see
        dashboard.templatetags.dashboard_extras.BREADCRUMB_REGISTRY) - Home
        itself is the one page deliberately excluded, since it's already the
        root of the trail."""
        response = self.client.get(reverse('hr_dashboard'))
        self.assertIsNone(response.context.get('back_url'))
        self.assertContains(response, 'goBack()')


class TemplateHygieneTests(TestCase):
    def test_no_multiline_django_comments(self):
        """`{# #}` only comments out a single line - spanning two prints the
        comment on the page for users to read. Caught this twice by hand."""
        import re
        from pathlib import Path

        from django.conf import settings

        offenders = []
        roots = [Path(settings.BASE_DIR)]
        for root in roots:
            for path in root.rglob('*.html'):
                if any(part in ('.venv', 'staticfiles', 'node_modules') for part in path.parts):
                    continue
                text = path.read_text(encoding='utf-8', errors='replace')
                for match in re.finditer(r'\{#', text):
                    end_of_line = text.find('\n', match.start())
                    line = text[match.start():end_of_line if end_of_line != -1 else len(text)]
                    if '#}' not in line:
                        offenders.append(f"{path.name}:{text[:match.start()].count(chr(10)) + 1}")
        self.assertEqual(offenders, [], f"multi-line {{# #}} comments render as text: {offenders}")


class ListReturnTests(TestCase):
    """Acting on a candidate returns to the list the user was working in,
    filters and all - not a bare repository page."""

    def setUp(self):
        self.job = Job.objects.create(title='Data Analyst')
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Asha Menon', email='asha@example.com', job=self.job,
            status=Candidate.Status.SHORTLISTED)
        self.list_url = f"{reverse('candidate_repository')}?tab=shortlisted&q=asha"

    def test_back_returns_to_the_filtered_list(self):
        self.client.get(self.list_url)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(response.context['back_url'], self.list_url)

    def test_delete_from_the_candidate_page_returns_to_that_list(self):
        self.client.get(self.list_url)
        response = self.client.post(
            reverse('candidate_delete', args=[self.candidate.pk]),
            {'next': reverse('candidate_timeline', args=[self.candidate.pk])})
        self.assertRedirects(response, self.list_url, fetch_redirect_response=False)
        self.assertFalse(Candidate.objects.filter(pk=self.candidate.pk).exists())

    def test_falls_back_to_the_repository_without_a_remembered_list(self):
        response = self.client.post(reverse('candidate_delete', args=[self.candidate.pk]), {})
        self.assertRedirects(response, reverse('candidate_repository'),
                             fetch_redirect_response=False)


class BulkDeleteTests(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='Data Analyst')
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)
        self.candidates = [
            Candidate.objects.create(full_name=f'C{i}', email=f'c{i}@example.com', job=self.job)
            for i in range(3)]

    def test_deletes_only_the_selected_candidates(self):
        keep = self.candidates[2]
        response = self.client.post(reverse('candidate_bulk_delete'), {
            'ids': [self.candidates[0].pk, self.candidates[1].pk],
            'next': reverse('candidate_repository'),
        })
        self.assertRedirects(response, reverse('candidate_repository'),
                             fetch_redirect_response=False)
        self.assertEqual([c.pk for c in Candidate.objects.all()], [keep.pk])

    def test_nothing_selected_is_harmless(self):
        self.client.post(reverse('candidate_bulk_delete'), {'ids': []})
        self.assertEqual(Candidate.objects.count(), 3)

    def test_recruiters_can_bulk_delete_too(self):
        recruiter = get_user_model().objects.create_user('rec', 'rec@example.com', 'pw')
        recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        self.client.force_login(recruiter)
        response = self.client.post(reverse('candidate_bulk_delete'),
                                    {'ids': [self.candidates[0].pk]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Candidate.objects.count(), 2)

    def test_hiring_managers_can_bulk_delete_too(self):
        manager = get_user_model().objects.create_user('mgr', 'mgr@example.com', 'pw')
        manager.groups.add(Group.objects.get_or_create(name=HIRING_MANAGER)[0])
        self.client.force_login(manager)
        response = self.client.post(reverse('candidate_bulk_delete'),
                                    {'ids': [self.candidates[0].pk]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Candidate.objects.count(), 2)

    def test_other_roles_cannot_bulk_delete(self):
        viewer = get_user_model().objects.create_user('view', 'view@example.com', 'pw')
        viewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(viewer)
        response = self.client.post(reverse('candidate_bulk_delete'),
                                    {'ids': [self.candidates[0].pk]})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Candidate.objects.count(), 3)

    def test_repository_shows_tick_boxes_for_hr_recruiter_and_hiring_manager(self):
        # Every ANY_STAFF role now sees them - Hiring Manager has the same
        # create/modify/delete access as HR Admin/Recruiter throughout the
        # main app. Interviewer never reaches this page at all (not in
        # ANY_STAFF - see CandidateRepositoryListView), so there's no longer
        # an in-scope role that can view this page without tick boxes.
        response = self.client.get(reverse('candidate_repository'))
        self.assertContains(response, 'row-select')

        manager = get_user_model().objects.create_user('mgr', 'mgr@example.com', 'pw')
        manager.groups.add(Group.objects.get_or_create(name=HIRING_MANAGER)[0])
        self.client.force_login(manager)
        response = self.client.get(reverse('candidate_repository'))
        self.assertContains(response, 'row-select')

    def test_bulk_delete_form_is_not_nested_inside_the_filter_form(self):
        """Regression guard: #bulkDeleteForm used to sit inside
        #repoFilterForm - forms can't nest in HTML, so the browser silently
        dropped it and clicking Delete did nothing (the Django test client
        posting straight to the URL, like every other test in this class,
        never caught this - only a real browser's HTML parser does).
        #bulkDeleteForm's own <form ...> tag must come after
        #repoFilterForm's closing </form>."""
        response = self.client.get(reverse('candidate_repository'))
        content = response.content.decode()
        # The base template (nav's mark-read/logout forms) has its own
        # </form> tags earlier on the page - anchor to repoFilterForm's own
        # opening tag first, so "the next </form> after that" is unambiguous.
        filter_form_start = content.index('id="repoFilterForm"')
        filter_form_close = content.index('</form>', filter_form_start)
        bulk_form_open = content.index('id="bulkDeleteForm"')
        self.assertLess(filter_form_close, bulk_form_open)


class GeneralApplicationsTests(TestCase):
    def setUp(self):
        self.general = Job.objects.create(title='General Application')
        self.analyst = Job.objects.create(title='Data Analyst')
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)
        self.designer = Candidate.objects.create(
            full_name='Dev One', email='dev1@example.com', job=self.general,
            role_applied='UI Designer')
        self.tester = Candidate.objects.create(
            full_name='Dev Two', email='dev2@example.com', job=self.general,
            role_applied='QA Tester')
        self.uncaptured = Candidate.objects.create(
            full_name='Dev Three', email='dev3@example.com', job=self.general)
        # Not a general application - must never appear.
        Candidate.objects.create(full_name='Ana Lyst', email='ana@example.com', job=self.analyst,
                                 role_applied='Data Analyst')
        self.url = reverse('candidate_general_applications')

    def test_lists_only_general_application_candidates(self):
        response = self.client.get(self.url)
        names = [c.full_name for c in response.context['candidates']]
        self.assertCountEqual(names, ['Dev One', 'Dev Two', 'Dev Three'])
        self.assertContains(response, 'UI Designer')

    def test_role_options_carry_counts_and_an_uncaptured_bucket(self):
        response = self.client.get(self.url)
        options = {o['role_applied']: o['n'] for o in response.context['role_options']}
        self.assertEqual(options, {'QA Tester': 1, 'UI Designer': 1})
        self.assertEqual(response.context['no_role_count'], 1)

    def test_filter_by_a_single_role(self):
        response = self.client.get(self.url, {'role': 'UI Designer'})
        self.assertEqual([c.pk for c in response.context['candidates']], [self.designer.pk])

    def test_filter_by_several_roles(self):
        response = self.client.get(self.url, {'role': ['UI Designer', 'QA Tester']})
        self.assertCountEqual([c.pk for c in response.context['candidates']],
                              [self.designer.pk, self.tester.pk])

    def test_filter_for_candidates_whose_role_was_never_captured(self):
        response = self.client.get(self.url, {'role': '__none__'})
        self.assertEqual([c.pk for c in response.context['candidates']], [self.uncaptured.pk])

    def test_search_matches_the_applied_position(self):
        response = self.client.get(self.url, {'q': 'designer'})
        self.assertEqual([c.pk for c in response.context['candidates']], [self.designer.pk])

    def test_page_offers_view_reject_and_delete_per_row(self):
        response = self.client.get(self.url)
        self.assertContains(response, reverse('candidate_timeline', args=[self.designer.pk]))
        self.assertContains(response, reverse('candidate_reject', args=[self.designer.pk]))
        self.assertContains(response, reverse('candidate_delete', args=[self.designer.pk]))
        self.assertContains(response, 'row-select')

    def test_already_rejected_rows_hide_the_reject_button(self):
        self.designer.status = Candidate.Status.REJECTED
        self.designer.save(update_fields=['status'])
        response = self.client.get(self.url)
        self.assertNotContains(response, reverse('candidate_reject', args=[self.designer.pk]))

    def test_bulk_reject_moves_each_candidate_and_logs_history(self):
        response = self.client.post(reverse('candidate_bulk_reject'), {
            'ids': [self.designer.pk, self.tester.pk],
            'reason': 'No suitable opening', 'reject_reason': 'ROLE_FIT',
            'next': self.url,
        })
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        for candidate in (self.designer, self.tester):
            candidate.refresh_from_db()
            self.assertEqual(candidate.status, Candidate.Status.REJECTED)
            entry = candidate.history.latest('changed_at')
            self.assertEqual(entry.new_status, Candidate.Status.REJECTED)
            self.assertEqual(entry.remarks, 'No suitable opening')
        self.uncaptured.refresh_from_db()
        self.assertEqual(self.uncaptured.status, Candidate.Status.OPEN)

    def test_bulk_reject_skips_already_rejected_candidates(self):
        self.designer.status = Candidate.Status.REJECTED
        self.designer.save(update_fields=['status'])
        self.client.post(reverse('candidate_bulk_reject'),
                         {'ids': [self.designer.pk, self.tester.pk], 'reason': 'x', 'reject_reason': 'ROLE_FIT'})
        self.assertEqual(self.designer.history.count(), 0)
        self.tester.refresh_from_db()
        self.assertEqual(self.tester.status, Candidate.Status.REJECTED)

    def test_interviewers_cannot_bulk_reject(self):
        interviewer = get_user_model().objects.create_user('int', 'int@example.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(interviewer)
        response = self.client.post(reverse('candidate_bulk_reject'),
                                    {'ids': [self.designer.pk], 'reason': 'x'})
        self.assertEqual(response.status_code, 403)
        self.designer.refresh_from_db()
        self.assertEqual(self.designer.status, Candidate.Status.OPEN)

    def test_careers_application_records_the_position_applied_for(self):
        from candidates import services
        candidate = Candidate(full_name='Web App', email='web@example.com', job=self.analyst)
        candidate.role_applied = self.analyst.title
        services.submit_application(candidate)
        self.assertEqual(Candidate.objects.get(pk=candidate.pk).role_applied, 'Data Analyst')


class BulkUploadViewTests(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='Data Analyst')
        self.user = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw')
        self.client.force_login(self.user)

    def _upload(self, files):
        return self.client.post(reverse('candidate_bulk_upload'), {
            'job': self.job.pk, 'source': 'Naukri', 'cvs': files,
        })

    def test_upload_queues_items_and_starts_the_worker(self):
        files = [SimpleUploadedFile('a.pdf', b'%PDF a'), SimpleUploadedFile('b.docx', b'docx')]
        with mock.patch('candidates.views.bulk.start_batch') as start:
            response = self._upload(files)

        batch = BulkUploadBatch.objects.get()
        self.assertRedirects(response, reverse('candidate_bulk_progress', args=[batch.pk]))
        self.assertEqual(batch.items.count(), 2)
        self.assertEqual(batch.job, self.job)
        self.assertEqual(batch.source, 'Naukri')
        # Nothing enters the repository until a CV actually parses.
        self.assertEqual(Candidate.objects.count(), 0)
        start.assert_called_once()

    def test_rejects_unsupported_file_types(self):
        with mock.patch('candidates.views.bulk.start_batch'):
            response = self._upload([SimpleUploadedFile('notes.txt', b'hello')])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(BulkUploadBatch.objects.count(), 0)

    @override_settings(BULK_UPLOAD_MAX_MB=0)
    def test_rejects_oversized_files(self):
        with mock.patch('candidates.views.bulk.start_batch'):
            self._upload([SimpleUploadedFile('big.pdf', b'%PDF' * 100)])
        self.assertEqual(BulkUploadBatch.objects.count(), 0)

    def test_status_endpoint_reports_progress(self):
        batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        BulkUploadItem.objects.create(batch=batch, filename='a.pdf',
                                      cv_file=SimpleUploadedFile('a.pdf', b'x'),
                                      status=BulkUploadItem.Status.SUCCESS)
        response = self.client.get(reverse('candidate_bulk_status', args=[batch.pk]))
        self.assertEqual(response.json()['finished'], True)
        self.assertEqual(response.json()['success'], 1)

    def test_progress_page_renders_while_running_and_when_finished(self):
        batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        waiting = BulkUploadItem.objects.create(
            batch=batch, filename='a.pdf', cv_file=SimpleUploadedFile('a.pdf', b'x'))
        BulkUploadItem.objects.create(
            batch=batch, filename='b.pdf', cv_file=SimpleUploadedFile('b.pdf', b'x'),
            status=BulkUploadItem.Status.ERROR, error_message='Password-protected PDF.')
        url = reverse('candidate_bulk_progress', args=[batch.pk])

        running = self.client.get(url)
        self.assertEqual(running.status_code, 200)
        self.assertContains(running, 'bulk-bar')

        waiting.status = BulkUploadItem.Status.SUCCESS
        waiting.candidate = Candidate.objects.create(
            full_name='Asha Menon', email='asha.menon@example.com', job=self.job)
        waiting.save()

        finished = self.client.get(url)
        self.assertContains(finished, '1 CV uploaded successfully')
        self.assertContains(finished, '1 error')
        self.assertContains(finished, 'Password-protected PDF.')
        self.assertContains(finished, 'Retry 1 failed CV')

    def test_source_field_is_a_dropdown_with_an_other_option(self):
        response = self.client.get(reverse('candidate_bulk_upload'))
        content = response.content.decode()
        self.assertIn('id="sourceSelect"', content)
        self.assertIn('id="sourceCustomInput"', content)
        self.assertIn('Other (type manually)', content)
        for source in ('Careers', 'Linked In', 'Referral', 'Naukri', 'Agency'):
            self.assertIn(f'>{source}</option>', content)

    def test_a_custom_source_can_be_submitted_and_is_then_offered_next_time(self):
        files = [SimpleUploadedFile('a.pdf', b'%PDF a')]
        with mock.patch('candidates.views.bulk.start_batch'):
            response = self.client.post(reverse('candidate_bulk_upload'), {
                'job': self.job.pk, 'source': 'Campus Drive - IIT Kochi', 'cvs': files,
            })
        self.assertEqual(response.status_code, 302)
        batch = BulkUploadBatch.objects.get()
        self.assertEqual(batch.source, 'Campus Drive - IIT Kochi')

        response = self.client.get(reverse('candidate_bulk_upload'))
        self.assertContains(response, '>Campus Drive - IIT Kochi</option>')

    def test_upload_page_lists_recent_batches(self):
        batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        BulkUploadItem.objects.create(batch=batch, filename='a.pdf',
                                      cv_file=SimpleUploadedFile('a.pdf', b'x'),
                                      status=BulkUploadItem.Status.SUCCESS)
        BulkUploadItem.objects.create(batch=batch, filename='b.pdf',
                                      cv_file=SimpleUploadedFile('b.pdf', b'x'),
                                      status=BulkUploadItem.Status.ERROR)

        response = self.client.get(reverse('candidate_bulk_upload'))
        self.assertContains(response, 'Recent Uploads')
        self.assertContains(response, '1 added')
        self.assertContains(response, '1 failed')
        self.assertContains(response, reverse('candidate_bulk_progress', args=[batch.pk]))

    def test_recent_batches_are_ordered_newest_first(self):
        # Explicit created_at values, out of insertion order - a query that
        # (incorrectly) relies on default row/insertion order instead of an
        # explicit ORDER BY could still pass a naive version of this test by
        # accident, so the batches are created in an order that only a real
        # "order by created_at desc" gets right.
        older = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        newer = BulkUploadBatch.objects.create(job=self.job, source='Careers')
        BulkUploadBatch.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - datetime.timedelta(days=5))
        BulkUploadBatch.objects.filter(pk=newer.pk).update(
            created_at=timezone.now() - datetime.timedelta(days=1))

        batches = list(views.recent_batches())
        self.assertEqual([b.pk for b in batches], [newer.pk, older.pk])

    def test_retry_requeues_failed_items(self):
        batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        item = BulkUploadItem.objects.create(
            batch=batch, filename='a.pdf', cv_file=SimpleUploadedFile('a.pdf', b'x'),
            status=BulkUploadItem.Status.ERROR, error_message='boom')
        with mock.patch('candidates.views.bulk.start_batch') as start:
            self.client.post(reverse('candidate_bulk_retry', args=[batch.pk]))
        item.refresh_from_db()
        self.assertEqual(item.status, BulkUploadItem.Status.PENDING)
        self.assertIsNone(item.error_message)
        start.assert_called_once()

    def test_retry_skips_failed_items_that_already_made_a_candidate(self):
        batch = BulkUploadBatch.objects.create(job=self.job, source='Naukri')
        made = Candidate.objects.create(full_name='Hitha Joshi', email='h@example.com')
        item = BulkUploadItem.objects.create(
            batch=batch, filename='a.pdf', cv_file=SimpleUploadedFile('a.pdf', b'x'),
            status=BulkUploadItem.Status.ERROR, error_message='boom', candidate=made)
        with mock.patch('candidates.views.bulk.start_batch') as start:
            self.client.post(reverse('candidate_bulk_retry', args=[batch.pk]))
        item.refresh_from_db()
        self.assertEqual(item.status, BulkUploadItem.Status.ERROR)
        start.assert_not_called()


class HoldNamingTests(TestCase):
    """Hold can be taken at any stage, and is named after the stage it was
    taken at: held after Round 2 reads "Round 2 Hold"."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)

    def _hold(self):
        return self.client.post(reverse('candidate_set_status', args=[self.candidate.pk]),
                                {'reason': 'Test remarks.', 'status': Candidate.Status.SCREENING_HOLD})

    def test_hold_after_round_2_is_called_round_2_hold(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.INTERVIEW)
        self.assertEqual(self.candidate.status_label, 'Round 2 Interview Hold')

    def test_hold_at_round1_is_called_round_1_hold(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        self._hold()
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status_label, 'Round 1 Interview Hold')

    def test_hold_during_screening_keeps_the_name_screening_hold(self):
        self._hold()
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status_label, 'Screening Hold')

    def test_hold_with_no_recorded_stage_is_just_hold(self):
        self.candidate.status = Candidate.Status.SCREENING_HOLD
        self.assertEqual(self.candidate.status_label, 'Hold')

    def test_leaving_hold_clears_the_stage(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        self.candidate.refresh_from_db()
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.hold_from_status, '')
        self.assertEqual(self.candidate.status_label, 'Qualified')

    def test_activity_history_names_the_hold(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Status: Round 2 → Round 2 Interview Hold')
        self.assertEqual(response.context['last_status_label'], 'Round 2 Interview Hold')

    def test_activity_history_names_the_hold_being_left_too(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        self.candidate.refresh_from_db()
        services.change_status(self.candidate, Candidate.Status.FINAL_SELECTION)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Status: Round 2 Interview Hold → Final Selection')

    def test_the_action_is_offered_as_hold(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'stage-tone-hold')
        self.assertNotContains(response, 'Move to Screening Hold')

    def test_the_repository_tab_is_called_hold(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        response = self.client.get(f"{reverse('candidate_repository')}?tab=screening_hold&scoped=1")
        self.assertContains(response, '>Hold</a>')  # the tab itself
        self.assertContains(response, 'badge-screening_hold">Round 2 Interview Hold')

    def test_hold_is_offered_on_every_pipeline_stage(self):
        """Hold now happens from the Candidate Details page only - not the
        Repository row, which keeps just View/Delete/Blacklist."""
        hold_url = reverse('candidate_screening_hold', args=[self.candidate.pk])
        stages = [Candidate.Status.OPEN, Candidate.Status.SHORTLISTED, Candidate.Status.ROUND1,
                  Candidate.Status.INTERVIEW, Candidate.Status.FINAL_SELECTION]
        for status in stages:
            with self.subTest(status=status):
                services.change_status(self.candidate, status)
                response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
                self.assertContains(response, hold_url)

    def test_hold_is_not_offered_on_repository_tabs(self):
        hold_url = reverse('candidate_screening_hold', args=[self.candidate.pk])
        stages = [('open', Candidate.Status.OPEN), ('round1', Candidate.Status.ROUND1),
                  ('rejected', Candidate.Status.REJECTED)]
        for tab, status in stages:
            with self.subTest(tab=tab):
                services.change_status(self.candidate, status)
                response = self.client.get(f"{reverse('candidate_repository')}?tab={tab}&scoped=1")
                self.assertNotContains(response, hold_url)

    def test_holding_from_the_repository_names_the_stage(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        self.client.post(reverse('candidate_screening_hold', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status_label, 'Round 1 Interview Hold')

    def test_undo_restores_the_hold_stage(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        self._hold()
        self.candidate.refresh_from_db()
        services.change_status(self.candidate, Candidate.Status.FINAL_SELECTION)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.SCREENING_HOLD)
        self.assertEqual(self.candidate.status_label, 'Round 2 Interview Hold')

    def test_undo_cancels_the_interview_scheduled_at_the_undone_stage(self):
        """Advancing to Round 1, scheduling an interview there, then undoing
        the advance while that interview is still open (nothing scheduled
        since) must not leave it dangling open - it was only ever justified
        by the status change being undone."""
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.SHORTLISTED)
        interview.refresh_from_db()
        self.assertEqual(interview.status, Interview.Status.CANCELLED)

    def test_undo_targets_the_truly_latest_action_one_step_at_a_time(self):
        """If an interview is scheduled *after* the status change that (in
        the app's own stage-card ordering) would normally justify it, Undo
        reverses exactly the most recent thing - the interview - first, and
        only a second Undo reaches the status change underneath it."""
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)  # untouched by the first Undo
        self.assertEqual(self.candidate.interviews.count(), 0)  # the interview is gone instead

        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.SHORTLISTED)

    def _interviewer(self):
        interviewer = get_user_model().objects.create_user('panel', 'panel@example.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        return interviewer

    def test_undo_right_after_scheduling_deletes_the_interview(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)  # interviews are allocated at Round 1/2
        self.client.post(reverse('interview_schedule', args=[self.candidate.pk]), {
            'round_type': Interview.RoundType.ROUND1, 'interviewer': '',
            'scheduled_date': '2026-09-01T10:00', 'mode': Interview.Mode.VIDEO, 'meeting_link': ''})
        self.assertEqual(self.candidate.interviews.count(), 1)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.assertEqual(self.candidate.interviews.count(), 0)

    def test_undo_right_after_allocating_deletes_the_request(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)  # interviews are allocated at Round 1/2
        interviewer = self._interviewer()
        self.client.post(reverse('interview_allocate', args=[self.candidate.pk]), {
            'round_type': Interview.RoundType.ROUND1, 'interviewer': interviewer.pk,
            'mode': Interview.Mode.VIDEO})
        self.assertEqual(self.candidate.interview_requests.count(), 1)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.assertEqual(self.candidate.interview_requests.count(), 0)

    def test_undo_right_after_approving_a_selected_slot_reverts_to_awaiting_hr_approval(self):
        interviewer = self._interviewer()
        req = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=interviewer, status=InterviewRequest.Status.AWAITING_HR_APPROVAL)
        slot = req.slots.create(start_datetime=timezone.now() + timezone.timedelta(days=1))
        req.candidate_selected_slot = slot
        req.save(update_fields=['candidate_selected_slot'])
        self.client.post(reverse('interview_request_approve', args=[req.pk]))
        self.assertEqual(self.candidate.interviews.count(), 1)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.assertEqual(self.candidate.interviews.count(), 0)
        req.refresh_from_db()
        self.assertEqual(req.status, InterviewRequest.Status.AWAITING_HR_APPROVAL)
        self.assertIsNone(req.interview_id)

    def test_undo_right_after_cancelling_restores_the_interview(self):
        interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.client.post(reverse('interview_cancel', args=[interview.pk]))
        interview.refresh_from_db()
        self.assertEqual(interview.status, Interview.Status.CANCELLED)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        interview.refresh_from_db()
        self.assertEqual(interview.status, Interview.Status.SCHEDULED)
        self.assertIsNone(interview.cancelled_at)

    def test_undo_prefers_whichever_action_is_actually_most_recent(self):
        """Scheduling, then later deciding a status - Undo must undo the
        status change, not the older schedule (and vice versa)."""
        interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.OPEN)
        interview.refresh_from_db()
        self.assertEqual(interview.status, Interview.Status.SCHEDULED)  # untouched

    def test_undo_keeps_the_history_row_but_flags_it_undone(self):
        """Ctrl+Z, not erase: the reversed transition stays on the record
        (is_undone=True) instead of being deleted or a new row appearing."""
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        before = self.candidate.history.count()
        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        self.assertEqual(self.candidate.history.count(), before)  # no row added or removed
        row = self.candidate.history.get(old_status=Candidate.Status.OPEN,
                                         new_status=Candidate.Status.SHORTLISTED)
        self.assertTrue(row.is_undone)

    def test_undone_decision_no_longer_shows_on_the_stage_card(self):
        """Once undone, the Hiring block must stop showing the reversed
        decision as if it still held (it would otherwise keep reporting
        "Qualified" on the CV Screening stage forever)."""
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'stage-decision-badge stage-tone-advance">Qualified')

        self.client.post(reverse('candidate_revert', args=[self.candidate.pk]))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, 'stage-decision-badge stage-tone-advance">Qualified')
        # ...but it's still visible, marked undone, on the Activity History feed.
        self.assertContains(response, 'Status: Open → Qualified (Undone)')


class SetStatusSettlesTheOpenInterviewTests(TestCase):
    """The generic 'Update status' dropdown (CandidateSetStatusView) used to
    skip _settle_round_interview() - unlike the stage-card buttons
    (CandidateStatusActionView) - leaving a Round 1/Round 2 interview stuck
    "Pending" forever if HR decided via the dropdown instead. Now it settles
    the same way: Cleared/advanced -> Pass, anything else (e.g. Rejected) ->
    Fail."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr9', 'hr9@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', status=Candidate.Status.ROUND1)
        services.record_creation(self.candidate)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, scheduled_date=timezone.now())

    def _set_status(self, status):
        return self.client.post(reverse('candidate_set_status', args=[self.candidate.pk]), {'reason': 'Test remarks.', 'status': status})

    def test_moving_to_the_next_round_settles_the_interview_as_pass(self):
        self._set_status(Candidate.Status.INTERVIEW)
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.PASS_)

    def test_rejecting_settles_the_interview_as_fail(self):
        self._set_status(Candidate.Status.REJECTED)
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.FAIL)


class HoldResumeActionTests(TestCase):
    """Taking a candidate off hold puts them back in the pipeline at the stage
    after the one they were held at - a Round 1 Hold resumes at Round 2."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)

    def _hold_at(self, stage):
        if stage != Candidate.Status.OPEN:
            services.change_status(self.candidate, stage)
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        self.candidate.refresh_from_db()

    def test_the_offered_move_follows_the_stage_held_at(self):
        expected = {
            Candidate.Status.OPEN: ('Move to Applied', 'candidate_reopen'),
            Candidate.Status.SHORTLISTED: ('Move to Round 1', 'candidate_round1'),
            Candidate.Status.ROUND1: ('Move to Round 2', 'candidate_interview_stage'),
            Candidate.Status.INTERVIEW: ('Move to Final Selection', 'candidate_final_selection'),
            Candidate.Status.FINAL_SELECTION: ('Move to Hired', 'candidate_hire'),
        }
        for stage, (label, url_name) in expected.items():
            with self.subTest(stage=stage):
                self.candidate.hold_from_status = stage
                self.assertEqual(self.candidate.resume_action['label'], label)
                self.assertEqual(self.candidate.resume_action['url_name'], url_name)

    def test_an_unrecorded_stage_falls_back_to_applied(self):
        self.candidate.hold_from_status = ''
        self.assertEqual(self.candidate.resume_action['label'], 'Move to Applied')

    def test_the_repository_row_no_longer_offers_the_resume_button(self):
        """Stage-decision actions (including resuming from Hold) now live only
        on the Candidate Details page - the Repository row keeps just
        View/Delete/Blacklist."""
        self._hold_at(Candidate.Status.ROUND1)
        response = self.client.get(f"{reverse('candidate_repository')}?tab={HOLD_TAB}&scoped=1")
        self.assertNotContains(
            response, reverse('candidate_interview_stage', args=[self.candidate.pk]))

    def test_the_candidate_page_shows_the_matching_resume_button(self):
        self._hold_at(Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Move to Round 2')
        self.assertContains(
            response, reverse('candidate_interview_stage', args=[self.candidate.pk]))
        self.assertNotContains(response, 'Move to Applied')

    def test_the_button_actually_resumes_the_pipeline(self):
        self._hold_at(Candidate.Status.ROUND1)
        self.client.post(reverse('candidate_interview_stage', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.INTERVIEW)
        self.assertEqual(self.candidate.hold_from_status, '')


class RepositoryStatusFilterTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)

    def _candidate(self, name, stage, held=False):
        c = Candidate.objects.create(full_name=name, email=f'{name}@example.com')
        services.record_creation(c)
        if stage != Candidate.Status.OPEN:
            services.change_status(c, stage)
        if held:
            services.change_status(c, Candidate.Status.SCREENING_HOLD)
        return c

    def test_round_tabs_show_that_rounds_interview_date(self):
        # Fixed future date in IST working hours, so the rendered day is stable.
        when = timezone.make_aware(timezone.datetime(2030, 3, 14, 11, 0))
        r1 = self._candidate('Round one', Candidate.Status.ROUND1)
        Interview.objects.create(candidate=r1, round_type=Interview.RoundType.ROUND1, scheduled_date=when)
        r2 = self._candidate('Round two', Candidate.Status.INTERVIEW)
        Interview.objects.create(candidate=r2, round_type=Interview.RoundType.ROUND2,
                                 scheduled_date=when + timezone.timedelta(days=1))

        response = self.client.get(reverse('candidate_repository'), {'tab': 'round1', 'scoped': '1'})
        self.assertContains(response, '<th>Round 1 Date</th>', html=True)
        self.assertContains(response, '14 Mar 2030')

        response = self.client.get(reverse('candidate_repository'), {'tab': 'interview', 'scoped': '1'})
        self.assertContains(response, '<th>Round 2 Date</th>', html=True)
        self.assertContains(response, '15 Mar 2030')

        response = self.client.get(reverse('candidate_repository'), {'tab': 'open', 'scoped': '1'})
        self.assertNotContains(response, 'Round 1 Date')

    def test_called_icon_only_on_the_qualified_tab(self):
        c = self._candidate('Called one', Candidate.Status.SHORTLISTED)
        CommunicationLog.objects.create(candidate=c, channel=CommunicationLog.Channel.PHONE,
                                        outcome=CommunicationLog.Outcome.UNABLE)
        icon = 'repo-called-icon'
        response = self.client.get(reverse('candidate_repository'), {'tab': 'shortlisted', 'scoped': '1'})
        self.assertContains(response, f'class="bi bi-telephone-fill {icon}"')
        services.change_status(c, Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_repository'), {'tab': 'round1', 'scoped': '1'})
        self.assertNotContains(response, f'class="bi bi-telephone-fill {icon}"')

    def test_round_date_skips_a_cancelled_interview(self):
        c = self._candidate('Cancelled one', Candidate.Status.ROUND1)
        Interview.objects.create(candidate=c, round_type=Interview.RoundType.ROUND1,
                                 status=Interview.Status.CANCELLED,
                                 scheduled_date=timezone.make_aware(timezone.datetime(2030, 3, 14, 11, 0)))
        response = self.client.get(reverse('candidate_repository'), {'tab': 'round1', 'scoped': '1'})
        self.assertNotContains(response, '14 Mar 2030')
        self.assertContains(response, 'Not scheduled')

    def test_min_experience_filter_is_gone(self):
        response = self.client.get(reverse('candidate_repository'))
        self.assertNotContains(response, 'Min Exp.')
        self.assertNotContains(response, 'min_experience')

    def test_status_filter_dropdown_is_gone(self):
        """The Status filter dropdown was removed from the toolbar - the
        underlying ?status= filtering it used to drive (still exercised
        directly below and by the flow/hold-stage tests) is otherwise
        untouched, so a link built elsewhere with ?status= still works."""
        response = self.client.get(reverse('candidate_repository'))
        self.assertNotContains(response, 'All statuses')

    def test_clear_filters_link_drops_every_filter_but_keeps_the_tab(self):
        """Resets to a fresh visit's defaults (all vacancies, open only) and,
        via setfilter=1, also forgets the vacancy remembered across pages
        (dashboard/sticky_filter.py) - every other filter is dropped."""
        response = self.client.get(
            f"{reverse('candidate_repository')}?tab={HOLD_TAB}&q=rose&source=Careers&scoped=1&scope=open")
        self.assertContains(
            response, f'href="?tab={HOLD_TAB}&amp;setfilter=1&amp;scoped=1&amp;scope=open&amp;job="')

    def test_hold_tab_filters_by_the_stage_held_at(self):
        self._candidate('Held at round 1', Candidate.Status.ROUND1, held=True)
        self._candidate('Held at screening', Candidate.Status.OPEN, held=True)
        response = self.client.get(
            f"{reverse('candidate_repository')}?tab={HOLD_TAB}&status={Candidate.Status.ROUND1}&scoped=1")
        self.assertContains(response, 'Held at round 1')
        self.assertNotContains(response, 'Held at screening')

    def test_hold_tab_lists_screening_holds_but_not_future_prospects(self):
        self._candidate('Held at round 1', Candidate.Status.ROUND1, held=True)
        self._candidate('Held at screening', Candidate.Status.OPEN, held=True)
        shelved = self._candidate('Shelved for later', Candidate.Status.OPEN, held=True)
        services.move_to_future_prospects(shelved)
        response = self.client.get(f"{reverse('candidate_repository')}?tab={HOLD_TAB}&scoped=1")
        self.assertContains(response, 'Held at round 1')
        self.assertContains(response, 'Held at screening')
        self.assertNotContains(response, 'Shelved for later')
        self.assertEqual(response.context['tab_counts'].get(Candidate.Status.SCREENING_HOLD), 2)

    def test_future_prospects_page_lists_only_moved_candidates(self):
        self._candidate('Held at screening', Candidate.Status.OPEN, held=True)
        shelved = self._candidate('Shelved for later', Candidate.Status.OPEN, held=True)
        services.move_to_future_prospects(shelved)
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Shelved for later')
        self.assertNotContains(response, 'Held at screening')

    def test_undo_move_to_future_prospects_restores_the_plain_hold(self):
        c = self._candidate('Held at screening', Candidate.Status.OPEN, held=True)
        services.move_to_future_prospects(c, remarks='Maybe later')
        c.refresh_from_db()
        self.assertEqual(c.hold_kind, Candidate.HoldKind.FUTURE)
        self.client.post(reverse('candidate_revert', args=[c.pk]))
        c.refresh_from_db()
        self.assertEqual(c.status, Candidate.Status.SCREENING_HOLD)
        self.assertEqual(c.hold_from_status, Candidate.Status.OPEN)
        self.assertIsNone(c.hold_kind)

    def test_flow_view_filters_by_status(self):
        self._candidate('Shortlisted one', Candidate.Status.SHORTLISTED)
        self._candidate('Open one', Candidate.Status.OPEN)
        response = self.client.get(
            f"{reverse('candidate_repository')}?flow=all&status={Candidate.Status.SHORTLISTED}&scoped=1")
        self.assertContains(response, 'Shortlisted one')
        self.assertNotContains(response, 'Open one')

    def test_the_status_resets_when_switching_tabs(self):
        """It means the held-at stage on the Hold tab and the current status
        everywhere else, so carrying it across would empty the next list."""
        response = self.client.get(
            f"{reverse('candidate_repository')}?tab={HOLD_TAB}&status={Candidate.Status.ROUND1}&q=rose")
        self.assertNotIn('status', response.context['preserved_qs'])
        self.assertIn('q=rose', response.context['preserved_qs'])


class FutureProspectsPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('hr4', 'hr4@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)

    def _candidate(self, name, stage, held=False):
        c = Candidate.objects.create(full_name=name, email=f'{name}@example.com')
        services.record_creation(c)
        if stage != Candidate.Status.OPEN:
            services.change_status(c, stage)
        if held:
            services.change_status(c, Candidate.Status.SCREENING_HOLD)
            if stage == Candidate.Status.OPEN:
                # A plain Hold at CV screening stays on the Hold tab; only a
                # deliberate move makes a Future Prospect.
                services.move_to_future_prospects(c)
        return c

    def test_lists_only_candidates_held_before_screening(self):
        self._candidate('Held Early', Candidate.Status.OPEN, held=True)
        self._candidate('Held At Round1', Candidate.Status.ROUND1, held=True)
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Held Early')
        self.assertNotContains(response, 'Held At Round1')

    def test_resume_button_starts_the_application_over_at_applied(self):
        """Resuming a Future Prospect doesn't jump straight to Qualified - it
        starts over at Applied, same as a brand new application, so it goes
        through CV Screening's own Qualify step again."""
        c = self._candidate('Held Early', Candidate.Status.OPEN, held=True)
        self.assertEqual(c.resume_action['url_name'], 'candidate_reopen')
        self.client.post(reverse('candidate_reopen', args=[c.pk]), {'reason': 'Test remarks.'})
        c.refresh_from_db()
        self.assertEqual(c.status, Candidate.Status.OPEN)
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertNotIn(c, response.context['candidates'])

    def test_resume_button_reads_move_to_screening_not_applied(self):
        """The underlying action/URL is unchanged (still candidate_reopen,
        landing back at Applied) - only this page's own button wording
        differs from the shared resume_action.label ("Move to Applied")."""
        self._candidate('Held Early', Candidate.Status.OPEN, held=True)
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Move to Screening')
        self.assertNotContains(response, 'Move to Applied')

    def test_suggested_role_falls_back_to_applied_position_when_unset(self):
        c = self._candidate('Held Early', Candidate.Status.OPEN, held=True)
        c.role_applied = 'Data Analyst'
        c.save(update_fields=['role_applied'])
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Data Analyst')

    def test_suggested_role_takes_priority_over_applied_position(self):
        job = Job.objects.create(title='Sales Associate')
        c = self._candidate('Held Early', Candidate.Status.OPEN, held=True)
        c.role_applied = 'Data Analyst'
        c.suggested_role = job
        c.save(update_fields=['role_applied', 'suggested_role'])
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Sales Associate')
        self.assertNotContains(response, 'Data Analyst')


class MoveToFutureProspectsTests(TestCase):
    """A hold taken at any stage can be moved to Future Prospects, alongside
    (not instead of) the normal resume-the-pipeline action - see
    services.move_to_future_prospects."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr5', 'hr5@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Amal Raj', email='amal@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)

    def test_move_to_future_retags_the_hold_and_lists_on_future_prospects(self):
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertNotIn(self.candidate, response.context['candidates'])

        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.SCREENING_HOLD)  # unchanged
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.OPEN)  # re-tagged

        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertIn(self.candidate, response.context['candidates'])

    def test_move_to_future_counts_as_rejected_afterwards(self):
        from dashboard.views import _summary_counts_qs
        counts = _summary_counts_qs(Candidate.objects.filter(pk=self.candidate.pk))
        self.assertEqual(counts['shortlisted'], 1)  # later-stage hold = Active Pool today

        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        counts = _summary_counts_qs(Candidate.objects.filter(pk=self.candidate.pk))
        self.assertEqual(counts['rejected'], 1)
        self.assertEqual(counts['shortlisted'], 0)

    def test_move_to_future_also_works_from_an_active_stage(self):
        """Not just while already on Hold - CandidateMoveToFutureView puts
        the candidate on Hold first when they're still active (e.g. the
        Round 1/Round 2 schedule card's own "Move to Future" quick action,
        offered before an interview is even allocated)."""
        services.change_status(self.candidate, Candidate.Status.ROUND1)  # resumed off hold
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.SCREENING_HOLD)
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.OPEN)

    def test_final_status_box_offers_resume_reject_and_move_to_future(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, reverse('candidate_interview_stage', args=[self.candidate.pk]))
        self.assertContains(response, reverse('candidate_reject', args=[self.candidate.pk]))
        self.assertContains(response, reverse('candidate_move_to_future', args=[self.candidate.pk]))

    def test_final_status_box_hides_move_to_future_once_already_there(self):
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, reverse('candidate_move_to_future', args=[self.candidate.pk]))

    def test_move_to_future_saves_suggested_role(self):
        job = Job.objects.create(title='Data Analyst')
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]),
                         {'reason': 'Test remarks.', 'suggested_role': job.pk})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.suggested_role, job)

    def test_future_prospects_filters_by_suggested_role(self):
        job = Job.objects.create(title='Data Analyst')
        other_job = Job.objects.create(title='Sales Associate')
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]),
                         {'reason': 'Test remarks.', 'suggested_role': job.pk})

        response = self.client.get(reverse('candidate_future_prospects'), {'role': job.pk})
        self.assertIn(self.candidate, response.context['candidates'])

        response = self.client.get(reverse('candidate_future_prospects'), {'role': other_job.pk})
        self.assertNotIn(self.candidate, response.context['candidates'])

    def _move_with_typed_role(self, text='Product Designer'):
        return self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.', 
            'suggested_role': '__other__', 'suggested_role_other': text})

    def test_modal_offers_an_other_option_with_a_text_box(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'value="__other__"')
        self.assertContains(response, 'name="suggested_role_other"')

    def test_other_saves_the_typed_role_and_leaves_the_vacancy_unset(self):
        self._move_with_typed_role('  Product Designer  ')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.suggested_role_text, 'Product Designer')
        self.assertIsNone(self.candidate.suggested_role)
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.OPEN)  # actually moved

    def test_other_with_a_blank_box_is_rejected_and_moves_nothing(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)  # active, not on hold
        response = self._move_with_typed_role('   ')
        self.assertEqual(response.status_code, 302)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)  # untouched
        self.assertEqual(self.candidate.suggested_role_text, '')

    def test_picking_a_vacancy_clears_a_previously_typed_role(self):
        self._move_with_typed_role('Product Designer')
        job = Job.objects.create(title='Data Analyst')
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]),
                         {'reason': 'Test remarks.', 'suggested_role': job.pk})
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.suggested_role, job)
        self.assertEqual(self.candidate.suggested_role_text, '')

    def test_future_prospects_shows_and_filters_the_typed_role(self):
        self._move_with_typed_role('Product Designer')
        response = self.client.get(reverse('candidate_future_prospects'))
        self.assertContains(response, 'Product Designer')
        self.assertIn('Product Designer', response.context['typed_role_options'])

        response = self.client.get(reverse('candidate_future_prospects'), {'role': 'text:Product Designer'})
        self.assertIn(self.candidate, response.context['candidates'])
        response = self.client.get(reverse('candidate_future_prospects'), {'role': 'text:Someone Else'})
        self.assertNotIn(self.candidate, response.context['candidates'])

    def test_export_includes_the_typed_role(self):
        self._move_with_typed_role('Product Designer')
        response = self.client.get(reverse('candidate_future_prospects_export'))
        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        values = [cell.value for row in workbook.active.iter_rows() for cell in row]
        self.assertIn('Product Designer', values)


class MoveToFutureAlwaysAvailableTests(TestCase):
    """The Final Status box's own small "Move to Future" button - available
    from any active hiring stage, not just while already on Hold or from
    Round 1/2's own schedule-phase quick action (see
    CandidateTimelineView.get_context_data's show_move_to_future_modal)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr12', 'hr12@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)

    def _move_to_future_url(self):
        return reverse('candidate_move_to_future', args=[self.candidate.pk])

    def test_offered_at_cv_screening(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, self._move_to_future_url())

    def test_offered_at_tele_screening(self):
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, self._move_to_future_url())

    def test_offered_at_final_decision(self):
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        services.change_status(self.candidate, Candidate.Status.FINAL_SELECTION)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, self._move_to_future_url())

    def test_not_offered_once_hired(self):
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        services.change_status(self.candidate, Candidate.Status.FINAL_SELECTION)
        services.change_status(self.candidate, Candidate.Status.HIRED)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, self._move_to_future_url())

    def test_still_offered_while_on_hold_from_a_later_stage(self):
        """Unchanged existing behaviour - not a regression from adding the
        new always-available case."""
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, self._move_to_future_url())

    def test_not_offered_while_on_initial_hold(self):
        """Held before ever being screened - already lives on the Future
        Prospects page, so a second "Move to Future" button is redundant."""
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, self._move_to_future_url())


class SourceMappingTests(TestCase):
    """Mapped Source stays a free-text field (any value can still be typed),
    but now suggests the same canonical names the rest of the app already
    normalises onto - see candidates.models.CANONICAL_SOURCES."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr13', 'hr13@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)

    def test_canonical_sources_are_offered_as_dropdown_options(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        content = response.content.decode()
        self.assertIn('id="sourceSelect"', content)
        self.assertIn('id="sourceCustomInput"', content)
        for source in ('Careers', 'Linked In', 'Referral', 'Naukri', 'Agency', 'Other'):
            self.assertIn(f'value="{source}"', content)
            self.assertIn(f'>{source}</option>', content)

    def test_an_existing_custom_source_still_shows_up_selected(self):
        """A source that predates the canonical list (or was typed as
        something else entirely) must still show as the current value, not
        silently reset to blank just because it isn't one of the presets."""
        self.candidate.source = 'Some Job Fair'
        self.candidate.save(update_fields=['source'])
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, '<option value="Some Job Fair" selected>Some Job Fair</option>')

    def test_a_custom_source_typed_on_one_candidate_is_offered_on_another(self):
        """Once "Other" produces a real value anywhere in the app, it becomes
        a selectable option everywhere a source combobox appears, not just
        remembered on the one record it was typed on."""
        other = Candidate.objects.create(full_name='Someone Else', email='else@example.com')
        other.source = 'Campus Drive - IIT Kochi'
        other.save(update_fields=['source'])
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, '>Campus Drive - IIT Kochi</option>')


class HiringBlockStageLabelTests(TestCase):
    """The Hiring block's stage headings and decision-button text."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr6', 'hr6@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)

    def _candidate(self, status=Candidate.Status.OPEN):
        c = Candidate.objects.create(full_name='Devi Menon', email='devi@example.com')
        services.record_creation(c)
        if status != Candidate.Status.OPEN:
            services.change_status(c, status)
        return c

    def test_cv_screening_stage(self):
        c = self._candidate(Candidate.Status.OPEN)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertContains(response, 'CV Screening')
        self.assertContains(response, 'Update CV Screening Status')
        self.assertContains(response, 'Qualified')

    def test_tele_screening_stage(self):
        c = self._candidate(Candidate.Status.SHORTLISTED)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertContains(response, 'Tele Screening')
        self.assertContains(response, 'Update Tele Screening Status')
        self.assertContains(response, 'Shortlist')

    def test_round1_schedule_phase_shows_schedule_heading(self):
        c = self._candidate(Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertContains(response, 'Round 1 Schedule')
        # The full decision card (its own "Update Round 1 Status" heading) is
        # still hidden until the interview is marked Done, but a quick "Or
        # Decide Without an Interview" row (Cleared/Hold/Reject/Move to
        # Future) is available even before one is scheduled/allocated, for
        # candidates who don't need to go through this round at all.
        self.assertNotContains(response, 'Update Round 1 Status')
        self.assertContains(response, 'Or Decide Without an Interview')
        self.assertContains(response, reverse('candidate_interview_stage', args=[c.pk]))

    def test_round1_decision_options_have_no_blacklist(self):
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED,
            scheduled_date=timezone.now())
        response = self.client.get(reverse('candidate_timeline', args=[c.pk]))
        self.assertContains(response, 'Update Round 1 Status')
        self.assertContains(response, 'Cleared')
        # No Blacklist action button at Round 1 (a JS comment on the page
        # mentions the word generically, so check for the actual action URL).
        self.assertNotContains(response, reverse('candidate_blacklist', args=[c.pk]))


class ScheduledFlowTests(TestCase):
    """An interview whose scheduled time has passed with no result recorded
    must stay counted as "Scheduled" (candidates/flows.py's _still_open) -
    not silently reclassified into a separate bucket a candidate could
    appear to vanish from. "Decision Pending" is reserved for an interview
    actually marked Done with no pass/fail ever recorded."""

    def _candidate(self, status):
        c = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(c)
        if status != Candidate.Status.OPEN:
            services.change_status(c, status)
        return c

    def test_overdue_open_interview_still_counts_as_scheduled(self):
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=2))
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'r1_scheduled'))
        self.assertNotIn(c, flow_filter(Candidate.objects.all(), 'r1_decision_pending'))

    def test_upcoming_open_interview_counts_as_scheduled_too(self):
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() + timezone.timedelta(days=2))
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'r1_scheduled'))

    def test_completed_with_no_result_is_decision_pending_not_scheduled(self):
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'r1_decision_pending'))
        self.assertNotIn(c, flow_filter(Candidate.objects.all(), 'r1_scheduled'))

    def test_rejected_candidate_does_not_also_show_as_not_turned_up(self):
        """HR rejecting a candidate straight from the Hiring block (skipping
        'Mark Result') leaves the interview row sitting as Cancelled - that
        must not make the candidate double-count under both Rejected and Not
        Turned Up."""
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.CANCELLED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        services.change_status(c, Candidate.Status.REJECTED)
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'rejected_after_round1'))
        self.assertNotIn(c, flow_filter(Candidate.objects.all(), 'r1_no_show'))

    def test_rejected_candidate_does_not_also_show_as_scheduled(self):
        """Same double-counting risk for a dangling Scheduled (not Cancelled)
        interview left behind by a direct Reject."""
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        services.change_status(c, Candidate.Status.REJECTED)
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'rejected_after_round1'))
        self.assertNotIn(c, flow_filter(Candidate.objects.all(), 'r1_scheduled'))

    def test_held_candidate_does_not_also_show_as_not_turned_up(self):
        c = self._candidate(Candidate.Status.ROUND1)
        Interview.objects.create(
            candidate=c, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.CANCELLED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        services.change_status(c, Candidate.Status.SCREENING_HOLD)
        from .flows import flow_filter
        self.assertIn(c, flow_filter(Candidate.objects.all(), 'hold_before_round2'))
        self.assertNotIn(c, flow_filter(Candidate.objects.all(), 'r1_no_show'))


class SlaTrackerInterviewDateTests(TestCase):
    """The Stage Dates (SLA) tracker's "Round 1/2 Scheduled" checkpoint shows
    the interview's actual date (and moves with a reschedule, since that
    rewrites the same row) rather than when the Schedule action was first
    taken - and marks it as not-yet-reached while that date is still ahead."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr7', 'hr7@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.ROUND1)

    def test_shows_the_interview_date_not_the_booking_date(self):
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() + timezone.timedelta(days=5))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        due = (timezone.now() + timezone.timedelta(days=5))
        self.assertContains(response, due.strftime('%d %b %Y'))

    def test_future_interview_is_marked_not_yet_reached(self):
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() + timezone.timedelta(days=5))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        # 'sla-pending' alone would also match the page's <style> block (the
        # CSS rule exists regardless of whether it's ever applied) - check
        # for the class actually landing on an element instead.
        self.assertContains(response, 'sla-stage sla-pending')
        self.assertContains(response, '(upcoming)')

    def test_overdue_interview_is_not_marked_pending(self):
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.SCHEDULED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, 'sla-stage sla-pending')

    def test_round1_scheduled_placeholder_shown_before_anything_is_booked(self):
        """Reached Round 1 (Shortlisted -> Round 1) but nothing scheduled yet -
        a dotted, not-yet-reached placeholder, not just a missing node."""
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Round 1 Scheduled')
        self.assertContains(response, 'Not yet scheduled')
        self.assertContains(response, 'sla-stage sla-pending')

    def test_round1_scheduled_checkpoint_disappears_once_round1_is_cleared(self):
        """Once Round 1 is actually cleared, "Round 1 Scheduled" is no longer
        shown at all - "Round 1 Cleared" already tells that story."""
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PASS_,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Round 1 Cleared')
        self.assertNotContains(response, 'Round 1 Scheduled')

    def test_round2_scheduled_placeholder_shown_once_round1_is_cleared(self):
        """Symmetric case one stage further: Round 1 cleared, nothing booked
        for Round 2 yet - Round 2's own dotted placeholder, not Round 1's."""
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PASS_,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Round 2 Scheduled')
        self.assertContains(response, 'Not yet scheduled')
        self.assertNotContains(response, 'Round 1 Scheduled')


class SlaTrackerFutureProspectTests(TestCase):
    """Future Prospect (held before ever being screened) and a subsequent
    resume back to Applied both show up as their own Stage Dates (SLA)
    checkpoints - milestones the normal per-stage walk never produces."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr8', 'hr8@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)

    def _labels(self, response):
        return [s['label'] for s in response.context['sla_stages']]

    def test_future_prospect_checkpoint_shows_once_held_before_screening(self):
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(self._labels(response), ['Applied', 'Future Prospect'])

    def test_resuming_adds_a_second_applied_checkpoint(self):
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        self.client.post(reverse('candidate_reopen', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(self._labels(response), ['Applied', 'Future Prospect', 'Applied'])

    def test_hold_taken_later_and_moved_to_future_still_shows_the_checkpoint(self):
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        services.change_status(self.candidate, Candidate.Status.SCREENING_HOLD)
        self.client.post(reverse('candidate_move_to_future', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        labels = self._labels(response)
        self.assertIn('Future Prospect', labels)
        self.assertEqual(labels.index('Future Prospect'), len(labels) - 1)  # after Shortlisted

    def test_no_future_prospect_checkpoint_for_a_normal_application(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(self._labels(response), ['Applied'])


@override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com',
                   AZURE_OPENAI_KEY='fake-key')
class ScreeningQuestionsGenerationTests(TestCase):
    """candidates/screening_questions.py's Azure OpenAI call, mocked - never
    touches the real API."""

    def _candidate(self):
        return Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', cv_summary='Five years in analytics.')

    def _response(self, status_code=200, json_body=None, text=''):
        response = mock.Mock(status_code=status_code, text=text)
        response.json.return_value = {} if json_body is None else json_body
        return response

    def test_is_configured_false_when_unset(self):
        with override_settings(AZURE_OPENAI_ENDPOINT='', AZURE_OPENAI_KEY=''):
            self.assertFalse(screening_questions.is_configured())

    def test_returns_a_sectioned_guide(self):
        guide = {'sections': [{'title': f'Section {n}', 'questions': [f'Question {n}.{i}?' for i in range(1, 6)]}
                          for n in range(1, 5)],
             'role_play': {'scenario': 'You are approaching a CFO.', 'client_challenges': ['Poor forecasting'],
                           'ask_candidate_to': ['Handle an objection']},
             'must_ask': ['Question 1.1?', 'Question 2.1?']}
        body = {'choices': [{'message': {'content': json.dumps(guide)}}]}
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=self._response(json_body=body)):
            result = screening_questions.generate_questions(self._candidate())
        self.assertEqual(len(result['sections']), 4)
        self.assertEqual(result['sections'][0]['questions'][0], 'Question 1.1?')
        self.assertEqual(result['must_ask'], ['Question 1.1?', 'Question 2.1?'])
        self.assertEqual(result['role_play']['scenario'], 'You are approaching a CFO.')

    def test_http_error_is_reported(self):
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=self._response(status_code=500, text='boom')):
            with self.assertRaises(ScreeningQuestionsError):
                screening_questions.generate_questions(self._candidate())

    def test_malformed_response_is_reported(self):
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=self._response(json_body={'choices': []})):
            with self.assertRaises(ScreeningQuestionsError):
                screening_questions.generate_questions(self._candidate())

    def test_not_configured_is_reported(self):
        with override_settings(AZURE_OPENAI_ENDPOINT='', AZURE_OPENAI_KEY=''):
            with self.assertRaises(ScreeningQuestionsError):
                screening_questions.generate_questions(self._candidate())

    def test_dump_and_load_round_trip(self):
        guide = {'must_ask': ['Q1?'], 'sections': [{'title': 'Current role', 'questions': ['Q1?', 'Q2?']}],
                 'role_play': None}
        text = screening_questions.dump_questions(guide)
        self.assertEqual(screening_questions.load_questions(text), guide)

    def test_old_flat_list_still_loads_as_one_untitled_section(self):
        guide = screening_questions.load_questions(json.dumps(['Q1?', 'Q2?']))
        self.assertEqual(guide['sections'], [{'title': '', 'questions': ['Q1?', 'Q2?']}])

    def test_load_questions_handles_blank_and_junk(self):
        self.assertIsNone(screening_questions.load_questions(None))
        self.assertIsNone(screening_questions.load_questions(''))
        self.assertIsNone(screening_questions.load_questions('not json'))

    def test_profile_text_uses_full_work_and_education_history_when_present(self):
        # Two candidates sharing the same flat qualification/last_role/skills
        # snapshot but different full history - the profile text (and so the
        # questions built from it) must still differ, since that history is
        # what makes a question specific instead of generic.
        candidate = self._candidate()
        candidate.qualification = 'B.Tech'
        candidate.last_role = 'Analyst'
        candidate.last_company = 'Acme'
        candidate.save()
        CandidateEducation.objects.create(
            candidate=candidate, qualification='M.Sc. Data Science',
            institution='University of Kerala', year_completed=2024, specialization='NLP')
        CandidateExperience.objects.create(
            candidate=candidate, company_name='Traitz IT Solutions', designation='Data Scientist',
            skills='LangChain, Vector Embeddings')

        text = screening_questions._profile_text(candidate)

        self.assertIn('M.Sc. Data Science (NLP) - University of Kerala, 2024', text)
        self.assertIn('Data Scientist at Traitz IT Solutions', text)
        self.assertIn('LangChain, Vector Embeddings', text)
        # The flat single-snapshot fields are superseded once real history exists.
        self.assertNotIn('Qualification: B.Tech', text)
        self.assertNotIn('Last role: Analyst', text)

    def test_profile_text_falls_back_to_flat_fields_when_no_history_rows(self):
        candidate = self._candidate()
        candidate.qualification = 'B.Tech'
        candidate.last_role = 'Analyst'
        candidate.last_company = 'Acme'
        candidate.save()

        text = screening_questions._profile_text(candidate)

        self.assertIn('Qualification: B.Tech', text)
        self.assertIn('Last role: Analyst at Acme', text)


@override_settings(AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com',
                   AZURE_OPENAI_KEY='fake-key')
class ScreeningQuestionsViewTests(TestCase):
    """The Tele Screening Questions popup: generated once, then reused - and
    still reachable (view button) once the candidate has moved past Tele
    Screening. HR/Recruiter/Hiring Manager only - not the Interviewer portal
    (removed from there: an Interviewer could otherwise view or trigger
    generation for a candidate they aren't interviewing, via this same URL)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr8', 'hr8@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', cv_summary='Five years in analytics.')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)

    def _mock_response(self):
        guide = {'sections': [{'title': f'Section {n}', 'questions': [f'Question {n}.{i}?' for i in range(1, 6)]}
                          for n in range(1, 5)],
             'role_play': {'scenario': 'You are approaching a CFO.', 'client_challenges': ['Poor forecasting'],
                           'ask_candidate_to': ['Handle an objection']},
             'must_ask': ['Question 1.1?', 'Question 2.1?']}
        body = {'choices': [{'message': {'content': json.dumps(guide)}}]}
        response = mock.Mock(status_code=200, text='')
        response.json.return_value = body
        return response

    def test_first_view_generates_and_persists(self):
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=self._mock_response()) as post:
            response = self.client.get(reverse('candidate_screening_questions', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Question 1.1?')
        self.assertContains(response, 'Practical role-play')
        post.assert_called_once()
        self.candidate.refresh_from_db()
        guide = screening_questions.load_questions(self.candidate.screening_questions)
        self.assertEqual(guide['sections'][0]['questions'][0], 'Question 1.1?')

    def test_regenerate_replaces_the_stored_guide(self):
        self.candidate.screening_questions = screening_questions.dump_questions(['Old question?'])
        self.candidate.save(update_fields=['screening_questions'])
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=self._mock_response()) as post:
            response = self.client.get(
                reverse('candidate_screening_questions', args=[self.candidate.pk]) + '?regenerate=1')
        post.assert_called_once()
        self.assertContains(response, 'Question 1.1?')
        self.assertNotContains(response, 'Old question?')

    def test_second_view_does_not_regenerate(self):
        self.candidate.screening_questions = screening_questions.dump_questions(['Already there?'])
        self.candidate.save(update_fields=['screening_questions'])
        with mock.patch('candidates.screening_questions.requests.post') as post:
            response = self.client.get(reverse('candidate_screening_questions', args=[self.candidate.pk]))
        self.assertContains(response, 'Already there?')
        post.assert_not_called()

    def test_generation_failure_shows_an_error_without_crashing(self):
        with mock.patch('candidates.screening_questions.requests.post',
                        return_value=mock.Mock(status_code=500, text='boom')):
            response = self.client.get(reverse('candidate_screening_questions', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'alert-danger')

    def test_button_shows_on_the_active_tele_screening_card(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Generate Questions')
        self.assertContains(response, reverse('candidate_screening_questions', args=[self.candidate.pk]))

    def test_view_button_still_shows_once_shortlisted_past_tele_screening(self):
        self.candidate.screening_questions = screening_questions.dump_questions(['Q?'])
        self.candidate.save(update_fields=['screening_questions'])
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'View Questions')

    def test_interviewer_cannot_view_questions_even_for_a_candidate_they_interview(self):
        interviewer = get_user_model().objects.create_user('panel9', 'panel9@example.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.candidate.screening_questions = screening_questions.dump_questions(['Q?'])
        self.candidate.save(update_fields=['screening_questions'])
        Interview.objects.create(
            candidate=self.candidate, interviewer=interviewer, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.client.force_login(interviewer)
        response = self.client.get(reverse('candidate_screening_questions', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 403)


class TeleScreeningMergedRemarksTests(TestCase):
    """Tele Screening's card uses one shared Remarks box for both the call
    log and the status decision, instead of two separate ones."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr9', 'hr9@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)

    def test_only_one_remarks_box_is_rendered(self):
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Phone Communication Log')
        self.assertContains(response, 'Update Tele Screening Status')
        # The old second box (the call log's own "message" field) is gone -
        # only the shared "reason" textarea remains anywhere on the page,
        # since Round 1/2's cards are locked (not yet reached) for this candidate.
        self.assertNotContains(response, 'name="message"')

    def test_shared_remarks_box_logs_the_call_with_that_text(self):
        response = self.client.post(reverse('candidate_add_log', args=[self.candidate.pk]), {
            'channel': 'PHONE', 'outcome': 'UNABLE', 'reason': 'Tried twice, no answer.',
        })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        log = self.candidate.communication_logs.get()
        self.assertEqual(log.message, 'Tried twice, no answer.')
        self.assertEqual(log.outcome, 'UNABLE')

    def test_shared_remarks_box_also_drives_the_shortlist_decision(self):
        response = self.client.post(reverse('candidate_round1', args=[self.candidate.pk]), {
            'reason': 'Sounded strong on the call.',
        })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)
        self.assertEqual(self.candidate.history.latest('changed_at').remarks, 'Sounded strong on the call.')

    def test_latest_call_outcome_badge_shows_in_the_stage_header(self):
        CommunicationLog.objects.create(
            candidate=self.candidate, channel=CommunicationLog.Channel.PHONE,
            outcome=CommunicationLog.Outcome.UNABLE, logged_by=self.user)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        # 'call-status-badge' alone would also match the page's <style> block
        # (the CSS rule exists regardless of whether it's applied) - check for
        # the class actually landing on an element instead.
        self.assertContains(response, 'class="call-status-badge"')
        self.assertContains(response, 'Unable to connect')

    def test_no_badge_once_the_stage_is_done(self):
        """Once Tele Screening is done, the decision badge takes over - the
        call-outcome badge (meant for the still-active stage) doesn't linger."""
        CommunicationLog.objects.create(
            candidate=self.candidate, channel=CommunicationLog.Channel.PHONE,
            outcome=CommunicationLog.Outcome.UNABLE, logged_by=self.user)
        services.change_status(self.candidate, Candidate.Status.ROUND1)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, 'class="call-status-badge"')


class RoundCallBadgeScopingTests(TestCase):
    """Round 1 and Round 2 share CommunicationLog.Channel.INTERVIEW - the
    "latest call" badge shown in a stage's header must not leak an older
    round's own log into a later round's card. Real reported bug: Round 2
    kept showing "Attended" carried over from Round 1's own log, even
    before Round 2 had any interview of its own yet."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr11', 'hr11@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)

    def test_round2_does_not_inherit_round1s_attended_badge(self):
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PASS_,
            scheduled_date=timezone.now())
        CommunicationLog.objects.create(
            candidate=self.candidate, channel=CommunicationLog.Channel.INTERVIEW,
            outcome=CommunicationLog.Outcome.ATTENDED, logged_by=self.user)
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)  # advance to Round 2

        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, 'class="call-status-badge"')

    def test_round2_shows_its_own_attended_badge_once_logged(self):
        services.change_status(self.candidate, Candidate.Status.INTERVIEW)  # now at Round 2
        CommunicationLog.objects.create(
            candidate=self.candidate, channel=CommunicationLog.Channel.INTERVIEW,
            outcome=CommunicationLog.Outcome.ATTENDED, logged_by=self.user)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'class="call-status-badge"')


class RejectionEmailPopupTests(TestCase):
    """Round 1/Round 2/Final Decision's Reject button opens an editable
    "thank you for interviewing" email draft (CandidateRejectionDraftView)
    that Send both rejects the candidate and emails on
    (CandidateSendRejectionView) - see rejection_emails.py. CV Screening/Tele
    Screening's Reject stays the plain immediate action, since the candidate
    was never interviewed."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr10', 'hr10@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.candidate = Candidate.objects.create(full_name='Rose E G', email='rose@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)

    def test_draft_view_prefills_the_email_from_defaults(self):
        response = self.client.get(reverse('candidate_rejection_draft', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="rose@example.com"')
        self.assertContains(response, rejection_emails.default_subject(self.candidate))
        self.assertContains(response, 'Rose E G')
        self.assertContains(response, 'careers@turnb.com')
        self.assertContains(response, 'Amrita.Sunilkumar@turnb.com')

    def test_send_rejects_the_candidate_and_emails_them(self):
        with mock.patch('candidates.views.rejection_emails.send_rejection_email') as send:
            response = self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), {
                'to_email': 'rose@example.com', 'subject': 'Custom subject', 'body': 'Custom body.',
                'reason': 'Did not meet the bar.', 'reject_reason': 'ROLE_FIT', 'next': reverse('candidate_timeline', args=[self.candidate.pk]),
            })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.REJECTED)
        self.assertEqual(self.candidate.history.latest('changed_at').remarks, 'Did not meet the bar.')

        send.assert_called_once()
        kwargs = send.call_args.kwargs
        self.assertEqual(kwargs['to_email'], 'rose@example.com')
        self.assertEqual(kwargs['subject'], 'Custom subject')
        self.assertEqual(kwargs['body'], 'Custom body.')
        self.assertIn('careers@turnb.com', kwargs['cc_emails'])
        self.assertIn('Amrita.Sunilkumar@turnb.com', kwargs['cc_emails'])

    def test_send_settles_a_pending_interview_result_as_fail(self):
        interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), {'reason': 'Test remarks.', 
            'reject_reason': 'ROLE_FIT', 'to_email': 'rose@example.com', 'subject': 'S', 'body': 'B',
        })
        interview.refresh_from_db()
        self.assertEqual(interview.result, Interview.Result.FAIL)

    def test_missing_recipient_email_does_not_reject_the_candidate(self):
        response = self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), {'reason': 'Test remarks.', 
            'to_email': '', 'subject': 'S', 'body': 'B',
        })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)
        self.assertEqual(len(mail.outbox), 0)

    def test_email_failure_still_rejects_the_candidate(self):
        """The pipeline decision is the part HR can't easily redo - it should
        stick even if the email send itself blows up."""
        with mock.patch('candidates.views.rejection_emails.send_rejection_email', side_effect=ValueError('boom')):
            response = self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), {'reason': 'Test remarks.', 
                'reject_reason': 'ROLE_FIT', 'to_email': 'rose@example.com', 'subject': 'S', 'body': 'B',
            })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.REJECTED)

    def test_ajax_send_returns_json(self):
        with mock.patch('candidates.views.rejection_emails.send_rejection_email'):
            response = self.client.post(
                reverse('candidate_send_rejection', args=[self.candidate.pk]),
                {'reason': 'Test remarks.', 'reject_reason': 'ROLE_FIT', 'to_email': 'rose@example.com',
                 'subject': 'S', 'body': 'B'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'ok': True})

    def test_interviewer_cannot_reach_either_view(self):
        interviewer = get_user_model().objects.create_user('panel10', 'panel10@example.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(interviewer)
        get_response = self.client.get(reverse('candidate_rejection_draft', args=[self.candidate.pk]))
        self.assertEqual(get_response.status_code, 403)
        post_response = self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), {'reason': 'Test remarks.', 
            'to_email': 'rose@example.com', 'subject': 'S', 'body': 'B',
        })
        self.assertEqual(post_response.status_code, 403)

    def test_round1_reject_button_opens_the_modal(self):
        # The decision actions (incl. Reject) only render once the round's
        # interview is Done - see round_phase in CandidateTimelineView.
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.COMPLETED, result=Interview.Result.PENDING,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        # Reject opens the Confirm popup (Reject Reason) and then the email draft.
        self.assertContains(response, 'data-decision="reject"')
        self.assertContains(response, reverse('candidate_rejection_draft', args=[self.candidate.pk]))

    def test_tele_screening_reject_button_stays_plain(self):
        """CV Screening/Tele Screening's Reject must not pop the interview
        rejection email - the candidate hasn't been interviewed yet."""
        c2 = Candidate.objects.create(full_name='Ann K', email='ann@example.com')
        services.record_creation(c2)
        services.change_status(c2, Candidate.Status.SHORTLISTED)
        response = self.client.get(reverse('candidate_timeline', args=[c2.pk]))
        self.assertContains(response, reverse('candidate_reject', args=[c2.pk]))
        self.assertNotContains(response, reverse('candidate_rejection_draft', args=[c2.pk]))

    def test_reject_without_email_rejects_but_sends_nothing(self):
        with mock.patch('candidates.views.rejection_emails.send_rejection_email') as send:
            response = self.client.post(
                reverse('candidate_send_rejection', args=[self.candidate.pk]),
                {'skip_email': '1', 'to_email': '', 'reason': 'No-show.', 'reject_reason': 'ROLE_FIT'},
                HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.json(), {'ok': True})
        send.assert_not_called()
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.REJECTED)
        self.assertEqual(self.candidate.history.latest('changed_at').remarks, 'No-show.')

    def test_draft_offers_reject_without_email(self):
        response = self.client.get(reverse('candidate_rejection_draft', args=[self.candidate.pk]))
        self.assertContains(response, 'name="skip_email"')

    def test_cancelled_interview_card_offers_one_click_reject_without_email(self):
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            status=Interview.Status.CANCELLED,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Reject (No Email)')
        self.assertContains(response, reverse('candidate_reject', args=[self.candidate.pk]))


class RoundStatusLabelTests(TestCase):
    """The header badge for Round 1/Round 2 says what HR has to do next."""

    def setUp(self):
        self.candidate = Candidate.objects.create(full_name='Sam P', email='sam@example.com')
        services.record_creation(self.candidate)
        services.change_status(self.candidate, Candidate.Status.SHORTLISTED)
        services.change_status(self.candidate, Candidate.Status.ROUND1)

    def _interview(self, status):
        return Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1, status=status,
            scheduled_date=timezone.now() - timezone.timedelta(days=1))

    def test_nothing_booked_is_schedule_pending(self):
        self.assertEqual(self.candidate.status_label, 'Round 1 - Schedule Pending')

    def test_open_interview_is_scheduled(self):
        self._interview(Interview.Status.SCHEDULED)
        self.assertEqual(self.candidate.status_label, 'Round 1 - Scheduled')

    def test_done_interview_is_decision_pending(self):
        self._interview(Interview.Status.COMPLETED)
        self.assertEqual(self.candidate.status_label, 'Round 1 - Decision Pending')

    def test_cancelled_interview_says_so(self):
        self._interview(Interview.Status.CANCELLED)
        self.assertEqual(self.candidate.status_label, 'Round 1 - Interview Cancelled')

    def test_rebooked_after_cancel_is_scheduled(self):
        self._interview(Interview.Status.CANCELLED)
        self._interview(Interview.Status.SCHEDULED)
        self.assertEqual(self.candidate.status_label, 'Round 1 - Scheduled')


class CandidateListPaginationAndExportTests(TestCase):
    """None of the candidate lists paginate by default any more - it broke
    DataTables' client-side search, which only ever covers whatever page
    loaded (see git history) - but Export to Excel must still cover every
    row matching the current filters even if pagination is ever turned back
    on for one of them, not just whatever page is visible - see
    views._ExcelExportMixin. Forces paginate_by on with mock.patch since
    CandidateRepositoryListView doesn't set it any more."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr10', 'hr10@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        for i in range(5):
            c = Candidate.objects.create(full_name=f'Candidate {i}', email=f'c{i}@example.com', job=self.job)
            services.record_creation(c)

    def test_the_list_page_is_capped_and_paginates(self):
        with mock.patch.object(views.CandidateRepositoryListView, 'paginate_by', 2):
            response = self.client.get(reverse('candidate_repository'))
        self.assertTrue(response.context['is_paginated'])
        self.assertEqual(len(response.context['candidates']), 2)
        self.assertEqual(response.context['page_obj'].paginator.count, 5)

    def test_export_to_excel_returns_every_matching_row_not_just_one_page(self):
        with mock.patch.object(views.CandidateRepositoryListView, 'paginate_by', 2):
            response = self.client.get(reverse('candidate_repository_export'))
        self.assertEqual(response.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(response.content))
        ws = wb.active
        self.assertEqual(ws.max_row, 6)  # header + all 5 candidates, not just one page's 2


class ScoringCriteriaPromptAndCacheTests(TestCase):
    """ScoringCriteria - HR-editable text layered on top of
    match_scoring.py's base rubric - and its two effects: the prompt sent to
    Azure OpenAI, and the scoring cache key (so editing it can't silently
    keep serving a stale cached score)."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_load_for_creates_one_row_per_job(self):
        job_a = Job.objects.create(job_code='JA', title='Role A')
        job_b = Job.objects.create(job_code='JB', title='Role B')
        self.assertEqual(ScoringCriteria.objects.count(), 0)

        a_first = ScoringCriteria.load_for(job_a)
        a_second = ScoringCriteria.load_for(job_a)
        b = ScoringCriteria.load_for(job_b)

        self.assertEqual(a_first.pk, a_second.pk)
        self.assertNotEqual(a_first.pk, b.pk)
        self.assertEqual(ScoringCriteria.objects.count(), 2)

    def test_prompt_includes_criteria_when_set(self):
        prompt = match_scoring._build_system_prompt([], 'Weight AI/ML skills higher.')
        self.assertIn('Weight AI/ML skills higher.', prompt)
        self.assertIn('Additional scoring criteria set by HR', prompt)

    def test_prompt_omits_the_block_entirely_when_blank(self):
        prompt = match_scoring._build_system_prompt([], '')
        self.assertNotIn('Additional scoring criteria set by HR', prompt)

    def test_prompt_carries_todays_date(self):
        """Without an actual date anchor the model has no way to know a
        given year/'Present' is in the past or current, not upcoming - see
        the {today} note in prompts/match_scoring.py."""
        prompt = match_scoring._build_system_prompt([], '')
        self.assertIn(timezone.localdate().strftime('%d %B %Y'), prompt)

    def test_candidate_text_includes_experience_date_ranges(self):
        """A regression guard: work experience dates used to be dropped
        entirely from the text sent to the scorer, so it had no way to tell
        a candidate currently employed since 2024 from one who never was."""
        candidate = Candidate.objects.create(full_name='Dated Candidate', email='dated@example.com')
        CandidateExperience.objects.create(
            candidate=candidate, company_name='Zealogics Inc', designation='Software Engineer',
            start_date=datetime.date(2024, 6, 1), end_date=None)  # still current - "Present"
        CandidateExperience.objects.create(
            candidate=candidate, company_name='Old Co', designation='Intern',
            start_date=datetime.date(2023, 1, 1), end_date=datetime.date(2023, 6, 30))

        text = match_scoring._candidate_text(candidate)
        self.assertIn('Software Engineer at Zealogics Inc (Jun 2024 - Present)', text)
        self.assertIn('Intern at Old Co (Jan 2023 - Jun 2023)', text)

    def test_cache_key_changes_when_criteria_changes(self):
        key_a = match_scoring.build_cache_key('job', 'candidate', [], '')
        key_b = match_scoring.build_cache_key('job', 'candidate', [], 'Weight AI/ML skills higher.')
        self.assertNotEqual(key_a, key_b)

    def _openai_response(self, score=70):
        body = {'choices': [{'message': {'content': json.dumps(
            {'overall_score': score, 'likes': ['Good fit'], 'not_matched': [], 'rationale': 'Solid.'})}}]}
        response = mock.Mock(status_code=200, text='')
        response.json.return_value = body
        return response

    def test_score_candidate_sends_the_saved_criteria_to_azure_openai(self):
        job = Job.objects.create(job_code='J1', title='Analyst')
        criteria = ScoringCriteria.load_for(job)
        criteria.extra_instructions = 'Prefer candidates with hands-on AI/ML project experience.'
        criteria.save()

        candidate = Candidate.objects.create(full_name='Test Candidate', email='test@example.com', job=job)

        with self.settings(AZURE_OPENAI_ENDPOINT='https://example.test', AZURE_OPENAI_KEY='key'):
            with mock.patch('candidates.match_scoring.requests.post',
                            return_value=self._openai_response()) as post:
                match_scoring.score_candidate(candidate, job)

        system_message = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertIn('Prefer candidates with hands-on AI/ML project experience.', system_message)

    def test_blank_criteria_never_shows_up_in_the_prompt(self):
        job = Job.objects.create(job_code='J2', title='Analyst')
        candidate = Candidate.objects.create(full_name='Blank Criteria', email='blank@example.com', job=job)

        with self.settings(AZURE_OPENAI_ENDPOINT='https://example.test', AZURE_OPENAI_KEY='key'):
            with mock.patch('candidates.match_scoring.requests.post',
                            return_value=self._openai_response()) as post:
                match_scoring.score_candidate(candidate, job)

        system_message = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertNotIn('Additional scoring criteria set by HR', system_message)

    def test_criteria_set_for_one_role_does_not_leak_into_another(self):
        ai_job = Job.objects.create(job_code='J3', title='AI Engineer')
        sales_job = Job.objects.create(job_code='J4', title='Sales Associate')
        ai_criteria = ScoringCriteria.load_for(ai_job)
        ai_criteria.extra_instructions = 'Weight AI/ML skills higher.'
        ai_criteria.save()
        # sales_job's own row never gets any text - load_for() creates it blank on first touch.

        candidate = Candidate.objects.create(full_name='Sales Candidate', email='sales@example.com', job=sales_job)
        with self.settings(AZURE_OPENAI_ENDPOINT='https://example.test', AZURE_OPENAI_KEY='key'):
            with mock.patch('candidates.match_scoring.requests.post',
                            return_value=self._openai_response()) as post:
                match_scoring.score_candidate(candidate, sales_job)

        system_message = post.call_args.kwargs['json']['messages'][0]['content']
        self.assertNotIn('Weight AI/ML skills higher.', system_message)


class ScoringCriteriaViewTests(TestCase):
    """HR Admin and Recruiter (same access as the extra_scoring_criteria
    field on the Vacancy form itself - see jobs.views._can_set_scoring_criteria)."""

    def setUp(self):
        self.admin = get_user_model().objects.create_user('admin1', password='pw')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.recruiter = get_user_model().objects.create_user('rec1', password='pw')
        self.recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        self.job = Job.objects.create(job_code='J1', title='Analytics Consultant AI')

    def test_recruiter_can_reach_the_page(self):
        self.client.login(username='rec1', password='pw')
        response = self.client.get(f"{reverse('scoring_criteria')}?job={self.job.pk}")
        self.assertEqual(response.status_code, 200)

    def test_no_role_selected_shows_the_picker_only(self):
        self.client.login(username='admin1', password='pw')
        response = self.client.get(reverse('scoring_criteria'))
        self.assertIsNone(response.context['job'])
        self.assertIsNone(response.context['criteria'])

    def test_admin_can_view_and_save(self):
        self.client.login(username='admin1', password='pw')
        response = self.client.post(reverse('scoring_criteria'),
                                    {'job': self.job.pk, 'extra_instructions': 'Weight AI/ML skills higher.'})
        self.assertRedirects(response, f"{reverse('scoring_criteria')}?job={self.job.pk}")
        criteria = ScoringCriteria.load_for(self.job)
        self.assertEqual(criteria.extra_instructions, 'Weight AI/ML skills higher.')
        self.assertEqual(criteria.updated_by, self.admin)

    def test_recruiter_can_save(self):
        self.client.login(username='rec1', password='pw')
        response = self.client.post(reverse('scoring_criteria'),
                                    {'job': self.job.pk, 'extra_instructions': 'Weight AI/ML skills higher.'})
        self.assertRedirects(response, f"{reverse('scoring_criteria')}?job={self.job.pk}")
        criteria = ScoringCriteria.load_for(self.job)
        self.assertEqual(criteria.extra_instructions, 'Weight AI/ML skills higher.')
        self.assertEqual(criteria.updated_by, self.recruiter)

    def test_rescore_this_role_allows_recruiter(self):
        self.client.login(username='rec1', password='pw')
        with self.settings(AZURE_OPENAI_ENDPOINT='https://example.test', AZURE_OPENAI_KEY='key'):
            with mock.patch('candidates.views.scoring.start_bulk_rescore', return_value=3) as start:
                response = self.client.post(reverse('scoring_criteria_rescore', args=[self.job.pk]))
        start.assert_called_once_with(job=self.job)
        self.assertRedirects(response, f"{reverse('scoring_criteria')}?job={self.job.pk}")

    def test_rescore_this_role_triggers_a_scoped_bulk_rescore(self):
        self.client.login(username='admin1', password='pw')
        with self.settings(AZURE_OPENAI_ENDPOINT='https://example.test', AZURE_OPENAI_KEY='key'):
            with mock.patch('candidates.views.scoring.start_bulk_rescore', return_value=3) as start:
                response = self.client.post(reverse('scoring_criteria_rescore', args=[self.job.pk]))
        start.assert_called_once_with(job=self.job)
        self.assertRedirects(response, f"{reverse('scoring_criteria')}?job={self.job.pk}")

    def test_rescore_this_role_reports_when_scoring_is_not_configured(self):
        self.client.login(username='admin1', password='pw')
        with self.settings(AZURE_OPENAI_ENDPOINT='', AZURE_OPENAI_KEY=''):
            with mock.patch('candidates.views.scoring.start_bulk_rescore') as start:
                self.client.post(reverse('scoring_criteria_rescore', args=[self.job.pk]))
        start.assert_not_called()


class BulkRescoreScopeTests(TestCase):
    """scoring.start_bulk_rescore()'s scope: Active Pool + Open Applications,
    General Application excluded - same membership as
    candidates.management.commands.rescore_candidates --pool all."""

    def setUp(self):
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.general = Job.objects.create(job_code='GA0', title=views.GENERAL_APPLICATION)

    def _candidate(self, name, status, job=None):
        c = Candidate.objects.create(
            full_name=name, email=f'{name}@example.com', job=job or self.job, status=status)
        return c

    def test_start_bulk_rescore_resets_and_scopes_correctly(self):
        S = Candidate.Status
        in_scope_open = self._candidate('OpenOne', S.OPEN)
        in_scope_active = self._candidate('ActiveOne', S.SHORTLISTED)
        out_of_scope_rejected = self._candidate('RejectedOne', S.REJECTED)
        out_of_scope_general = self._candidate('GeneralOne', S.OPEN, job=self.general)
        # Already scored under an old prompt/criteria - must be reset to PENDING.
        Candidate.objects.filter(pk=in_scope_active.pk).update(match_state=Candidate.MatchState.DONE)

        with mock.patch('candidates.scoring.threading.Thread') as thread_cls:
            count = scoring.start_bulk_rescore()

        self.assertEqual(count, 2)
        thread_cls.assert_called_once()
        in_scope_open.refresh_from_db()
        in_scope_active.refresh_from_db()
        out_of_scope_rejected.refresh_from_db()
        out_of_scope_general.refresh_from_db()
        self.assertEqual(in_scope_open.match_state, Candidate.MatchState.PENDING)
        self.assertEqual(in_scope_active.match_state, Candidate.MatchState.PENDING)
        # Untouched - never in scope, so never reset either.
        self.assertEqual(out_of_scope_rejected.match_state, Candidate.MatchState.PENDING)
        self.assertEqual(out_of_scope_general.match_state, Candidate.MatchState.PENDING)

    def test_start_bulk_rescore_scoped_to_one_job_leaves_other_jobs_alone(self):
        """The Scoring Criteria page's "Rescore This Role" button - criteria
        is per-role now, so the rescore it triggers must only touch that
        one role's candidates, not every role's."""
        other_job = Job.objects.create(job_code='J2', title='Other Role')
        S = Candidate.Status
        MS = Candidate.MatchState
        this_role = self._candidate('ThisRole', S.OPEN)
        other_role = self._candidate('OtherRole', S.OPEN, job=other_job)
        Candidate.objects.filter(pk__in=[this_role.pk, other_role.pk]).update(match_state=MS.DONE)

        with mock.patch('candidates.scoring.threading.Thread') as thread_cls:
            count = scoring.start_bulk_rescore(job=self.job)

        self.assertEqual(count, 1)
        thread_cls.assert_called_once()
        this_role.refresh_from_db()
        other_role.refresh_from_db()
        self.assertEqual(this_role.match_state, MS.PENDING)
        self.assertEqual(other_role.match_state, MS.DONE)  # a different role - left alone

    def test_run_scope_scores_every_candidate_in_the_batch_once(self):
        S = Candidate.Status
        c1 = self._candidate('One', S.OPEN)
        c2 = self._candidate('Two', S.OPEN)
        Candidate.objects.filter(pk__in=[c1.pk, c2.pk]).update(match_state=Candidate.MatchState.PENDING)

        with mock.patch('candidates.scoring.score_one') as score_one:
            scoring._run_scope([c1.pk, c2.pk])

        self.assertEqual(score_one.call_count, 2)
        scored_ids = {call.args[0].pk for call in score_one.call_args_list}
        self.assertEqual(scored_ids, {c1.pk, c2.pk})

    def test_run_scope_does_not_loop_forever_on_a_failing_candidate(self):
        """A candidate that keeps landing back in ERROR (still a
        PENDING_STATE) must still only be attempted once per batch - see
        start_bulk_rescore's docstring for why _run(job_id)'s "keep
        re-querying whatever's still pending" pattern isn't used here."""
        S = Candidate.Status
        c1 = self._candidate('AlwaysFails', S.OPEN)
        Candidate.objects.filter(pk=c1.pk).update(match_state=Candidate.MatchState.PENDING)

        def _always_error(candidate):
            candidate.match_state = Candidate.MatchState.ERROR
            candidate.match_error = 'boom'
            candidate.save(update_fields=['match_state', 'match_error'])
            return candidate

        with mock.patch('candidates.scoring.score_one', side_effect=_always_error) as score_one:
            scoring._run_scope([c1.pk])

        self.assertEqual(score_one.call_count, 1)
