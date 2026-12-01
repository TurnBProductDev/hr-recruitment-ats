"""Rejection / invitation email tracking and the Send Rejection Email button
(candidates/email_log.py).

    DB_ENGINE=sqlite python manage.py test candidates.test_email_log
"""
import importlib
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from interviews.models import Interview
from jobs.models import Job

from . import email_log, services
from .models import Candidate, EmailLog

S = Candidate.Status
SEND = 'candidates.views.rejection_emails.send_rejection_email'


class _Base(TestCase):
    def setUp(self):
        self.job = Job.objects.create(title='HRBP', job_code='HR1', status=Job.Status.OPEN)
        self.candidate = Candidate.objects.create(full_name='Ajmal Sha', email='ajmal@example.com', job=self.job)
        services.record_creation(self.candidate)
        self.hr = get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw', first_name='Fathima')
        self.client.force_login(self.hr)
        self.timeline = reverse('candidate_timeline', args=[self.candidate.pk])

    def _to(self, *statuses):
        for status in statuses:
            services.change_status(self.candidate, status)

    def _reject_via_popup(self, **extra):
        data = {'to_email': 'ajmal@example.com', 'subject': 'S', 'body': 'B', 'reject_reason': 'ROLE_FIT',
                'reason': 'r', **extra}
        return self.client.post(reverse('candidate_send_rejection', args=[self.candidate.pk]), data)

    def _logs(self, kind=EmailLog.Kind.REJECTION):
        return list(self.candidate.email_logs.filter(kind=kind).values_list('status', flat=True))


class RejectPopupRecordsTheOutcomeTests(_Base):
    def setUp(self):
        super().setUp()
        self._to(S.SHORTLISTED, S.ROUND1)

    def test_reject_and_send_records_sent(self):
        with mock.patch(SEND):
            self._reject_via_popup()
        self.assertEqual(self._logs(), [EmailLog.Status.SENT])
        log = self.candidate.email_logs.get()
        self.assertEqual(log.to_email, 'ajmal@example.com')
        self.assertIn('careers@turnb.com', log.cc)

    def test_reject_without_email_records_not_sent(self):
        with mock.patch(SEND) as send:
            self._reject_via_popup(skip_email='1')
        send.assert_not_called()
        self.assertEqual(self._logs(), [EmailLog.Status.SKIPPED])

    def test_failed_send_records_failed_with_the_error(self):
        with mock.patch(SEND, side_effect=ValueError('Attachments must be an array')):
            self._reject_via_popup()
        log = self.candidate.email_logs.get()
        self.assertEqual(log.status, EmailLog.Status.FAILED)
        self.assertIn('Attachments must be an array', log.error)


class SendRejectionEmailButtonTests(_Base):
    def _url(self):
        return reverse('candidate_rejection_email', args=[self.candidate.pk])

    def _send(self, **extra):
        data = {'to_email': 'ajmal@example.com', 'subject': 'S', 'body': 'B', **extra}
        return self.client.post(self._url(), data, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def _rejected_at_round1_without_email(self):
        self._to(S.SHORTLISTED, S.ROUND1)
        with mock.patch(SEND):
            self._reject_via_popup(skip_email='1')

    def test_sends_without_touching_status_or_history(self):
        self._rejected_at_round1_without_email()
        history_before = self.candidate.history.count()
        with mock.patch(SEND) as send:
            response = self._send()
        self.assertEqual(response.json(), {'ok': True})
        send.assert_called_once()
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, S.REJECTED)
        self.assertEqual(self.candidate.history.count(), history_before)
        self.assertEqual(self._logs(), [EmailLog.Status.SENT, EmailLog.Status.SKIPPED])

    def test_failed_send_is_recorded_and_reported(self):
        self._rejected_at_round1_without_email()
        with mock.patch(SEND, side_effect=ValueError('boom')):
            response = self._send()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(self._logs()[0], EmailLog.Status.FAILED)

    def test_refused_for_a_cv_screening_rejection(self):
        self._to(S.REJECTED)  # straight from Open
        with mock.patch(SEND) as send:
            response = self._send()
        self.assertEqual(response.status_code, 400)
        send.assert_not_called()

    def test_refused_for_a_candidate_who_is_not_rejected(self):
        self._to(S.SHORTLISTED, S.ROUND1)
        with mock.patch(SEND) as send:
            self._send()
        send.assert_not_called()

    def test_a_rejection_from_a_round1_hold_counts_as_round1(self):
        """Roshini K: Round 1 -> Hold -> Rejected."""
        self._to(S.SHORTLISTED, S.ROUND1, S.SCREENING_HOLD, S.REJECTED)
        self.assertEqual(email_log.rejection_stage(self.candidate), S.ROUND1)
        self.assertTrue(email_log.rejection_email_applies(self.candidate))

    def test_draft_warns_when_already_sent(self):
        self._rejected_at_round1_without_email()
        self.assertNotContains(self.client.get(self._url()), 'already sent')
        with mock.patch(SEND):
            self._send()
        page = self.client.get(self._url())
        self.assertContains(page, 'A rejection email was already sent')
        self.assertContains(page, 'Resend Email')


class CandidatePageBarTests(_Base):
    def test_bar_states_and_button_labels(self):
        self._to(S.SHORTLISTED, S.ROUND1)
        with mock.patch(SEND):
            self._reject_via_popup(skip_email='1')
        page = self.client.get(self.timeline)
        self.assertContains(page, 'Not sent - rejected without email')
        self.assertContains(page, 'Send Rejection Email')

        with mock.patch(SEND, side_effect=ValueError('boom')):
            self.client.post(reverse('candidate_rejection_email', args=[self.candidate.pk]),
                             {'to_email': 'ajmal@example.com', 'subject': 'S', 'body': 'B'})
        page = self.client.get(self.timeline)
        self.assertContains(page, 'Sending failed')
        self.assertContains(page, 'Retry Rejection Email')

        with mock.patch(SEND):
            self.client.post(reverse('candidate_rejection_email', args=[self.candidate.pk]),
                             {'to_email': 'ajmal@example.com', 'subject': 'S', 'body': 'B'})
        page = self.client.get(self.timeline)
        self.assertContains(page, 'Sent to ajmal@example.com')
        self.assertContains(page, 'Resend Rejection Email')

    def test_no_bar_for_screening_rejections_or_active_candidates(self):
        self.assertNotContains(self.client.get(self.timeline), 'Rejection email:')
        self._to(S.REJECTED)
        self.assertNotContains(self.client.get(self.timeline), 'Rejection email:')


class LegacyRejectionsShownAsSentTests(_Base):
    """Migration 0030: rejections from before tracking began count as sent."""

    def _backfill(self):
        from django.apps import apps
        migration = importlib.import_module('candidates.migrations.0030_email_log')
        migration.mark_existing_rejections_sent(apps, None)

    def test_interview_stage_rejection_is_recorded_as_sent(self):
        self._to(S.SHORTLISTED, S.ROUND1, S.SCREENING_HOLD, S.REJECTED)
        self._backfill()
        log = self.candidate.email_logs.get()
        self.assertEqual((log.status, log.is_legacy), (EmailLog.Status.SENT, True))
        page = self.client.get(self.timeline)
        self.assertContains(page, 'recorded before email tracking began')
        self.assertContains(page, 'Resend Rejection Email')

    def test_screening_rejection_gets_no_record(self):
        self._to(S.SHORTLISTED, S.REJECTED)
        self._backfill()
        self.assertFalse(self.candidate.email_logs.exists())


class FailedInviteWarningTests(_Base):
    def setUp(self):
        super().setUp()
        self._to(S.SHORTLISTED, S.ROUND1)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1, mode=Interview.Mode.VIDEO,
            scheduled_date=timezone.now() + timezone.timedelta(days=2))
        self.url = reverse('interview_send_invite', args=[self.interview.pk])

    def _send(self):
        return self.client.post(self.url, {'to_email': 'ajmal@example.com', 'subject': 'S', 'body': 'B',
                                           'cc_emails': ''}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_failed_invite_shows_a_warning_until_resent(self):
        with mock.patch('interviews.views.invites.send_invite', side_effect=ValueError('Attachments must be an array')):
            self._send()
        self.assertEqual(self._logs(EmailLog.Kind.INVITE), [EmailLog.Status.FAILED])
        page = self.client.get(self.timeline)
        self.assertContains(page, 'Interview invitation not delivered')
        self.assertContains(page, 'Send Invite Again')

        with mock.patch('interviews.views.invites.send_invite', return_value='email'):
            self._send()
        self.assertEqual(self._logs(EmailLog.Kind.INVITE), [EmailLog.Status.SENT, EmailLog.Status.FAILED])
        self.assertNotContains(self.client.get(self.timeline), 'Interview invitation not delivered')

    def test_no_warning_once_the_interview_is_over(self):
        with mock.patch('interviews.views.invites.send_invite', side_effect=ValueError('boom')):
            self._send()
        Interview.objects.filter(pk=self.interview.pk).update(status=Interview.Status.COMPLETED)
        self.assertNotContains(self.client.get(self.timeline), 'Interview invitation not delivered')
