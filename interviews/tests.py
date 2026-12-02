"""Tests for the interview scheduling rules.

Run against sqlite so the live Azure DB is never touched:
    DB_ENGINE=sqlite python manage.py test interviews
"""
from datetime import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from candidates.models import Candidate
from candidates.permissions import HIRING_MANAGER, HR_ADMIN, INTERVIEWER, RECRUITER
from jobs.models import Job

from . import graph_client, invites, slot_emails
from .forms import InterviewAllocationForm, InterviewForm
from .graph_client import GraphError
from .models import INTERVIEW_DURATION, Interview, InterviewReschedule, InterviewRequest, InterviewSlot


@override_settings(
    GRAPH_TENANT_ID='tenant-id', GRAPH_CLIENT_ID='client-id',
    GRAPH_CLIENT_SECRET='client-secret', GRAPH_ORGANIZER_EMAIL='careers@turnb.com')
class GraphClientTests(TestCase):
    """Unit tests for the Graph HTTP mechanics themselves - token fetch/cache
    and response parsing. GraphSchedulingIntegrationTests below covers how
    the rest of the app reacts to what this module reports."""

    def setUp(self):
        # The token cache is process-wide (LocMemCache) - clear it so one
        # test's cached token can't leak into the next.
        cache.clear()

    def _response(self, status_code=200, json_body=None, text=''):
        response = mock.Mock(status_code=status_code, text=text, content=b'{}')
        response.json.return_value = {} if json_body is None else json_body
        return response

    def test_is_configured_true_once_all_settings_are_set(self):
        self.assertTrue(graph_client.is_configured())

    @override_settings(GRAPH_CLIENT_SECRET='')
    def test_is_configured_false_if_any_setting_is_missing(self):
        self.assertFalse(graph_client.is_configured())

    def test_token_is_cached_across_calls(self):
        token_response = self._response(json_body={'access_token': 'abc123', 'expires_in': 3600})
        busy_response = self._response(json_body={'value': [{'availabilityView': '00'}]})
        start = timezone.now()
        with mock.patch('interviews.graph_client.requests.post', return_value=token_response) as post, \
             mock.patch('interviews.graph_client.requests.request', return_value=busy_response):
            graph_client.is_interviewer_busy('a@turnb.com', start, start + INTERVIEW_DURATION)
            graph_client.is_interviewer_busy('a@turnb.com', start, start + INTERVIEW_DURATION)
        post.assert_called_once()  # second call reused the cached token, no new token request

    def test_token_http_error_raises_graph_error(self):
        with mock.patch('interviews.graph_client.requests.post',
                        return_value=self._response(status_code=401, text='bad secret')):
            with self.assertRaises(GraphError):
                graph_client._get_token()

    def test_is_interviewer_busy_true_when_any_slot_is_busy(self):
        token_response = self._response(json_body={'access_token': 'abc123', 'expires_in': 3600})
        busy_response = self._response(json_body={'value': [{'availabilityView': '0010'}]})
        start = timezone.now()
        with mock.patch('interviews.graph_client.requests.post', return_value=token_response), \
             mock.patch('interviews.graph_client.requests.request', return_value=busy_response):
            self.assertTrue(graph_client.is_interviewer_busy('a@turnb.com', start, start + INTERVIEW_DURATION))

    def test_is_interviewer_busy_false_when_all_free(self):
        token_response = self._response(json_body={'access_token': 'abc123', 'expires_in': 3600})
        free_response = self._response(json_body={'value': [{'availabilityView': '0000'}]})
        start = timezone.now()
        with mock.patch('interviews.graph_client.requests.post', return_value=token_response), \
             mock.patch('interviews.graph_client.requests.request', return_value=free_response):
            self.assertFalse(graph_client.is_interviewer_busy('a@turnb.com', start, start + INTERVIEW_DURATION))

    def test_create_online_meeting_returns_join_url(self):
        token_response = self._response(json_body={'access_token': 'abc123', 'expires_in': 3600})
        meeting_response = self._response(json_body={'joinWebUrl': 'https://teams.microsoft.com/l/meetup/abc'})
        start = timezone.now()
        with mock.patch('interviews.graph_client.requests.post', return_value=token_response), \
             mock.patch('interviews.graph_client.requests.request', return_value=meeting_response):
            url = graph_client.create_online_meeting('Interview', start, start + INTERVIEW_DURATION)
        self.assertEqual(url, 'https://teams.microsoft.com/l/meetup/abc')

    def test_create_online_meeting_without_join_url_raises_graph_error(self):
        token_response = self._response(json_body={'access_token': 'abc123', 'expires_in': 3600})
        empty_response = self._response(json_body={})
        start = timezone.now()
        with mock.patch('interviews.graph_client.requests.post', return_value=token_response), \
             mock.patch('interviews.graph_client.requests.request', return_value=empty_response):
            with self.assertRaises(GraphError):
                graph_client.create_online_meeting('Interview', start, start + INTERVIEW_DURATION)


class OneOpenInterviewTests(TestCase):
    """A candidate may only have one interview awaiting a result at a time.
    A second one must not be schedulable - not even for a different role."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.other_job = Job.objects.create(job_code='J2', title='Analytics Consultant')
        self.candidate = Candidate.objects.create(status=Candidate.Status.ROUND1, 
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=(timezone.now() + timezone.timedelta(days=1))
                           .replace(second=0, microsecond=0))

    def _schedule(self, **overrides):
        data = {
            'round_type': Interview.RoundType.ROUND1,
            'interviewer': '',
            'scheduled_date': '2026-09-01T10:00',
            'mode': Interview.Mode.VIDEO,
            'meeting_link': '',
        }
        data.update(overrides)
        return self.client.post(
            reverse('interview_schedule', args=[self.candidate.pk]), data)

    def test_schedule_form_is_refused_while_an_interview_awaits_a_result(self):
        response = self.client.get(
            reverse('interview_schedule', args=[self.candidate.pk]))
        self.assertRedirects(
            response, reverse('candidate_timeline', args=[self.candidate.pk]))

    def test_posting_a_second_interview_is_rejected(self):
        response = self._schedule()
        self.assertEqual(response.status_code, 200)  # redisplayed with the error
        self.assertContains(response, 'already has an open')
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_a_different_round_is_still_rejected(self):
        self._schedule(round_type=Interview.RoundType.ROUND2)
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_a_different_role_is_still_rejected(self):
        self.candidate.job = self.other_job
        self.candidate.save()
        self._schedule()
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_scheduling_works_once_the_result_is_marked(self):
        self.interview.status = Interview.Status.COMPLETED
        self.interview.result = Interview.Result.PASS_
        self.interview.save()
        self._schedule(round_type=Interview.RoundType.ROUND2)
        self.assertEqual(self.candidate.interviews.count(), 2)

    def test_a_cancelled_interview_does_not_block(self):
        self.interview.status = Interview.Status.CANCELLED
        self.interview.save()
        self._schedule()
        self.assertEqual(self.candidate.interviews.count(), 2)

    def test_another_candidate_is_unaffected(self):
        other = Candidate.objects.create(status=Candidate.Status.ROUND1,
            full_name='Nikhil Shaji', email='nikhil@example.com', job=self.job)
        self.client.post(reverse('interview_schedule', args=[other.pk]), {
            'round_type': Interview.RoundType.ROUND1, 'interviewer': '',
            'scheduled_date': '2026-09-01T10:00', 'mode': Interview.Mode.VIDEO,
            'meeting_link': ''})
        self.assertEqual(other.interviews.count(), 1)


class InterviewerFieldIncludesHiringManagerTests(TestCase):
    """Hiring Manager can take interviews themselves, not just delegate them -
    the interviewer dropdown on both InterviewForm (direct scheduling) and
    InterviewAllocationForm (Allocate Interviewer) offers Interviewer-group
    and Hiring Manager accounts. HR Admin is deliberately not offered here -
    Admin is the oversight role (sees every interviewer's assignments in the
    portal, never assigned to one themselves)."""

    def setUp(self):
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.manager = get_user_model().objects.create_user(
            'mgr', 'mgr@turnb.com', 'pw', first_name='Amrita', last_name='S')
        self.manager.groups.add(Group.objects.get_or_create(name=HIRING_MANAGER)[0])
        self.admin = get_user_model().objects.create_user(
            'admin', 'admin@turnb.com', 'pw', first_name='Someone', last_name='Else')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.recruiter = get_user_model().objects.create_user(
            'rec', 'rec@turnb.com', 'pw', first_name='Another', last_name='Person')
        self.recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])

    def test_interview_form_offers_interviewer_and_hiring_manager_not_admin(self):
        # interviews.0002_seed_interviewers seeds real interviewer accounts
        # into every fresh database - assert on membership, not an exact set.
        form = InterviewForm(candidate=self.candidate)
        choices = set(form.fields['interviewer'].queryset)
        self.assertIn(self.interviewer, choices)
        self.assertIn(self.manager, choices)
        self.assertNotIn(self.admin, choices)
        self.assertNotIn(self.recruiter, choices)

    def test_allocation_form_offers_interviewer_and_hiring_manager_not_admin(self):
        form = InterviewAllocationForm(candidate=self.candidate)
        choices = set(form.fields['interviewer'].queryset)
        self.assertIn(self.interviewer, choices)
        self.assertIn(self.manager, choices)
        self.assertNotIn(self.admin, choices)
        self.assertNotIn(self.recruiter, choices)

    def test_an_account_in_both_groups_is_not_listed_twice(self):
        self.manager.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        form = InterviewForm(candidate=self.candidate)
        self.assertEqual(list(form.fields['interviewer'].queryset).count(self.manager), 1)


class RoundTypeChoicesTests(TestCase):
    """Round is never picked by hand - it used to be a dropdown that always
    started on Round 1, so a Round 2 interview got saved as Round 1 and
    blocked every later Round 2 allocation (Anna Theresa Antony, 2026-11-25).
    It is shown read-only and set from the candidate's stage, the allocation
    being resolved, or (editing) the record's own round - see
    interviews.forms._fix_round_field."""

    def setUp(self):
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])

    def _at(self, status, hold_from=''):
        Candidate.objects.filter(pk=self.candidate.pk).update(status=status, hold_from_status=hold_from)
        self.candidate.refresh_from_db()

    def _future(self, days=2):
        return (timezone.now() + timezone.timedelta(days=days)).strftime('%Y-%m-%dT%H:%M')

    def test_round_is_fixed_to_the_candidates_stage(self):
        S = Candidate.Status
        for status, hold_from, expected, label in (
                (S.ROUND1, '', Interview.RoundType.ROUND1, 'Round 1'),
                (S.INTERVIEW, '', Interview.RoundType.ROUND2, 'Round 2'),
                (S.SCREENING_HOLD, S.ROUND1, Interview.RoundType.ROUND1, 'Round 1'),
                (S.SCREENING_HOLD, S.INTERVIEW, Interview.RoundType.ROUND2, 'Round 2')):
            with self.subTest(status=status, hold_from=hold_from):
                self._at(status, hold_from)
                for form in (InterviewForm(candidate=self.candidate),
                             InterviewAllocationForm(candidate=self.candidate)):
                    self.assertTrue(form.fields['round_type'].disabled)
                    self.assertEqual(form.fields['round_type'].initial, expected)
                    self.assertEqual(form.round_label, label)

    def test_a_posted_round_is_ignored_and_the_stage_round_saved(self):
        """Even a tampered POST asking for Round 1 saves Round 2 for a
        candidate at Round 2 - the exact mistake from 2026-11-25."""
        self._at(Candidate.Status.INTERVIEW)
        form = InterviewAllocationForm(candidate=self.candidate, data={
            'round_type': Interview.RoundType.ROUND1, 'interviewer': self.interviewer.pk, 'mode': 'VIDEO'})
        self.assertTrue(form.is_valid(), form.errors)
        form.instance.candidate = self.candidate
        self.assertEqual(form.save().round_type, Interview.RoundType.ROUND2)
        form = InterviewForm(candidate=self.candidate, data={
            'round_type': Interview.RoundType.ROUND1, 'interviewer': '', 'mode': 'VIDEO',
            'scheduled_date': self._future()})
        # The allocation above is open, so scheduling is refused - but never
        # because of the round.
        form.is_valid()
        self.assertNotIn('round_type', form.errors)

    def test_schedule_view_saves_the_stage_round(self):
        self._at(Candidate.Status.INTERVIEW)
        hr = get_user_model().objects.create_superuser('hr', 'hr@turnb.com', 'pw')
        self.client.force_login(hr)
        self.client.post(reverse('interview_schedule', args=[self.candidate.pk]), {
            'round_type': Interview.RoundType.ROUND1, 'interviewer': '',
            'scheduled_date': self._future(), 'mode': Interview.Mode.VIDEO, 'meeting_link': ''})
        self.assertEqual(list(self.candidate.interviews.values_list('round_type', flat=True)),
                         [Interview.RoundType.ROUND2])

    def test_candidate_not_at_a_round_is_refused(self):
        for status in (Candidate.Status.OPEN, Candidate.Status.SHORTLISTED, Candidate.Status.FINAL_SELECTION):
            with self.subTest(status=status):
                self._at(status)
                form = InterviewAllocationForm(candidate=self.candidate, data={
                    'interviewer': self.interviewer.pk, 'mode': 'VIDEO'})
                self.assertFalse(form.is_valid())
                self.assertIn("isn't at Round 1 or Round 2", ' '.join(form.non_field_errors()))

    def test_editing_keeps_the_records_own_round_even_a_legacy_subtype(self):
        """Rescheduling an interview made before this change - one of the
        older Technical/Managerial/Final/HR values, or saved as the 'wrong'
        round - keeps that round instead of re-deriving it."""
        self._at(Candidate.Status.INTERVIEW)
        interview = Interview.objects.create(
            candidate=self.candidate, interviewer=self.interviewer,
            round_type=Interview.RoundType.TECHNICAL,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        form = InterviewForm(instance=interview, candidate=self.candidate, data={
            'interviewer': self.interviewer.pk, 'mode': 'VIDEO', 'scheduled_date': self._future(3)})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().round_type, Interview.RoundType.TECHNICAL)

    def test_manual_slot_allocate_uses_the_allocations_round(self):
        self._at(Candidate.Status.INTERVIEW)
        req = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND2, interviewer=self.interviewer)
        form = InterviewForm(candidate=self.candidate, resolving_request=req)
        self.assertEqual(form.fields['round_type'].initial, Interview.RoundType.ROUND2)

    def test_round2_counts_as_a_non_r1_round_everywhere_it_used_to(self):
        """The three hardcoded Round-2 tuples (candidates.views.ROUND2_TYPES,
        candidates.models.Candidate.status_label, dashboard.daily_view's
        NON_R1_ROUNDS) all need the new plain ROUND2 value added, or a
        freshly-allocated "Round 2" interview would silently stop being
        recognised as Round 2 at all."""
        from candidates.views import ROUND2_TYPES
        from dashboard.daily_view import NON_R1_ROUNDS
        self.assertIn(Interview.RoundType.ROUND2, ROUND2_TYPES)
        self.assertIn(Interview.RoundType.ROUND2, NON_R1_ROUNDS)

    def test_status_label_recognises_a_plain_round2_interview_as_scheduled(self):
        from candidates import services
        from candidates.models import Candidate as CandidateModel
        services.change_status(self.candidate, CandidateModel.Status.SHORTLISTED)
        services.change_status(self.candidate, CandidateModel.Status.INTERVIEW)
        Interview.objects.create(
            candidate=self.candidate, interviewer=self.interviewer,
            round_type=Interview.RoundType.ROUND2, status=Interview.Status.SCHEDULED,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status_label, 'Round 2 - Scheduled')


class InterviewerConflictTests(TestCase):
    """The same interviewer cannot be double-booked into two overlapping
    interview slots scheduled through the ATS (see Interview.conflicts_for)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        interviewer_group = Group.objects.get_or_create(name=INTERVIEWER)[0]
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@example.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(interviewer_group)
        self.other_interviewer = get_user_model().objects.create_user(
            'panel2', 'panel2@example.com', 'pw', first_name='Amrita', last_name='S')
        self.other_interviewer.groups.add(interviewer_group)
        self.candidate = Candidate.objects.create(status=Candidate.Status.ROUND1, 
            full_name='Rose E G', email='rose@example.com', job=self.job)
        # Occupies 10:00-11:00 local time - matching how the form interprets
        # the naive datetime-local strings posted below.
        self.existing = Interview.objects.create(
            candidate=self.candidate, interviewer=self.interviewer,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.make_aware(datetime(2026, 9, 1, 10, 0)))
        self.other = Candidate.objects.create(status=Candidate.Status.ROUND1, 
            full_name='Nikhil Shaji', email='nikhil@example.com', job=self.job)

    def _schedule(self, candidate, **overrides):
        data = {
            'round_type': Interview.RoundType.ROUND1,
            'interviewer': self.interviewer.pk,
            'scheduled_date': '2026-09-01T10:20',  # overlaps the 10:00-10:45 slot above
            'mode': Interview.Mode.VIDEO,
            'meeting_link': '',
        }
        data.update(overrides)
        return self.client.post(reverse('interview_schedule', args=[candidate.pk]), data)

    def test_overlapping_slot_for_same_interviewer_is_rejected(self):
        response = self._schedule(self.other)
        self.assertEqual(response.status_code, 200)  # redisplayed with the error
        self.assertContains(response, 'already interviewing')
        self.assertEqual(self.other.interviews.count(), 0)

    def test_non_overlapping_slot_is_accepted(self):
        self._schedule(self.other, scheduled_date='2026-09-01T11:00')
        self.assertEqual(self.other.interviews.count(), 1)

    def test_different_interviewer_at_the_same_time_is_unaffected(self):
        self._schedule(self.other, interviewer=self.other_interviewer.pk)
        self.assertEqual(self.other.interviews.count(), 1)

    def test_a_cancelled_interview_does_not_block(self):
        self.existing.status = Interview.Status.CANCELLED
        self.existing.save()
        self._schedule(self.other)
        self.assertEqual(self.other.interviews.count(), 1)

    # --- Onsite interviews may share a time (HR decision 2026-12-01) ---

    def test_two_onsite_interviews_at_the_same_time_are_allowed(self):
        Interview.objects.filter(pk=self.existing.pk).update(mode=Interview.Mode.ONSITE)
        self._schedule(self.other, mode=Interview.Mode.ONSITE)
        self.assertEqual(self.other.interviews.count(), 1)

    def test_onsite_still_clashes_with_a_video_interview(self):
        """Existing video call, new onsite at the same time - can't do both."""
        response = self._schedule(self.other, mode=Interview.Mode.ONSITE)
        self.assertContains(response, 'already interviewing')
        self.assertEqual(self.other.interviews.count(), 0)

    def test_video_still_clashes_with_an_onsite_interview(self):
        Interview.objects.filter(pk=self.existing.pk).update(mode=Interview.Mode.ONSITE)
        response = self._schedule(self.other, mode=Interview.Mode.VIDEO)
        self.assertContains(response, 'already interviewing')
        self.assertEqual(self.other.interviews.count(), 0)

    def test_onsite_rule_in_the_model_check_used_by_slot_picks_and_approvals(self):
        Interview.objects.filter(pk=self.existing.pk).update(mode=Interview.Mode.ONSITE)
        when = self.existing.scheduled_date
        self.assertFalse(Interview.conflicts_for(self.interviewer, when, mode=Interview.Mode.ONSITE).exists())
        self.assertTrue(Interview.conflicts_for(self.interviewer, when, mode=Interview.Mode.VIDEO).exists())
        self.assertTrue(Interview.conflicts_for(self.interviewer, when).exists())

    def test_onsite_slot_proposals_may_overlap_another_onsite_interview(self):
        from .forms import InterviewSlotProposalForm
        Interview.objects.filter(pk=self.existing.pk).update(mode=Interview.Mode.ONSITE)
        future = timezone.localtime(timezone.now() + timezone.timedelta(days=3)).replace(
            hour=10, minute=0, second=0, microsecond=0)
        Interview.objects.filter(pk=self.existing.pk).update(scheduled_date=future)
        data = {'slot_1_0': future.strftime('%Y-%m-%d'), 'slot_1_1': '10:00',
                'slot_2_0': future.strftime('%Y-%m-%d'), 'slot_2_1': '12:00'}
        onsite = InterviewSlotProposalForm(data, interviewer=self.interviewer, mode=Interview.Mode.ONSITE)
        self.assertTrue(onsite.is_valid(), onsite.errors)
        video = InterviewSlotProposalForm(data, interviewer=self.interviewer, mode=Interview.Mode.VIDEO)
        self.assertFalse(video.is_valid())

    def test_rescheduling_the_same_interview_does_not_conflict_with_itself(self):
        response = self.client.post(
            reverse('interview_reschedule', args=[self.existing.pk]),
            {'round_type': Interview.RoundType.ROUND1, 'interviewer': self.interviewer.pk,
             'scheduled_date': '2026-09-01T10:30', 'mode': Interview.Mode.VIDEO, 'meeting_link': ''})
        self.assertRedirects(
            response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.existing.refresh_from_db()
        self.assertEqual(
            timezone.localtime(self.existing.scheduled_date).strftime('%Y-%m-%d %H:%M'),
            '2026-09-01 10:30')


@override_settings(
    GRAPH_TENANT_ID='tenant-id', GRAPH_CLIENT_ID='client-id',
    GRAPH_CLIENT_SECRET='client-secret', GRAPH_ORGANIZER_EMAIL='careers@turnb.com')
class GraphSchedulingIntegrationTests(TestCase):
    """How InterviewForm/the schedule views react to what graph_client
    reports, with graph_client's own functions mocked directly - the HTTP
    mechanics themselves are GraphClientTests' job."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.candidate = Candidate.objects.create(status=Candidate.Status.ROUND1, 
            full_name='Rose E G', email='rose@example.com', job=self.job)

    def _schedule(self, **overrides):
        data = {
            'round_type': Interview.RoundType.ROUND1,
            'interviewer': self.interviewer.pk,
            'scheduled_date': '2026-09-01T10:00',
            'mode': Interview.Mode.VIDEO,
            'meeting_link': '',
        }
        data.update(overrides)
        return self.client.post(reverse('interview_schedule', args=[self.candidate.pk]), data)

    def test_busy_outlook_calendar_blocks_scheduling(self):
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=True):
            response = self._schedule()
        self.assertEqual(response.status_code, 200)  # redisplayed with the error
        self.assertContains(response, 'Outlook calendar')
        self.assertEqual(self.candidate.interviews.count(), 0)

    def test_free_outlook_calendar_allows_scheduling(self):
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=False), \
             mock.patch('interviews.views.graph_client.create_online_meeting',
                        return_value='https://teams.microsoft.com/l/meetup/xyz'):
            self._schedule()
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_a_graph_outage_does_not_block_scheduling(self):
        """A Graph failure must fail open - HR can still schedule using just
        the Phase 1 same-app check, not be stuck because Graph is down."""
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy',
                        side_effect=GraphError('timed out')), \
             mock.patch('interviews.views.graph_client.create_online_meeting',
                        side_effect=GraphError('timed out')):
            self._schedule()
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_teams_link_is_auto_created_for_a_video_interview(self):
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=False), \
             mock.patch('interviews.views.graph_client.create_online_meeting',
                        return_value='https://teams.microsoft.com/l/meetup/xyz') as create:
            self._schedule()
        interview = self.candidate.interviews.get()
        self.assertEqual(interview.meeting_link, 'https://teams.microsoft.com/l/meetup/xyz')
        create.assert_called_once()

    def test_a_manually_entered_link_is_not_overwritten(self):
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=False), \
             mock.patch('interviews.views.graph_client.create_online_meeting') as create:
            self._schedule(meeting_link='https://teams.microsoft.com/l/meetup/manual')
        interview = self.candidate.interviews.get()
        self.assertEqual(interview.meeting_link, 'https://teams.microsoft.com/l/meetup/manual')
        create.assert_not_called()

    def test_no_teams_link_is_created_for_a_phone_interview(self):
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=False), \
             mock.patch('interviews.views.graph_client.create_online_meeting') as create:
            self._schedule(mode=Interview.Mode.PHONE)
        interview = self.candidate.interviews.get()
        self.assertFalse(interview.meeting_link)
        create.assert_not_called()

    def test_a_meeting_creation_failure_leaves_the_interview_scheduled(self):
        """Best-effort: Graph failing to create the meeting must not undo the
        interview that was already saved."""
        with mock.patch('interviews.forms.graph_client.is_interviewer_busy', return_value=False), \
             mock.patch('interviews.views.graph_client.create_online_meeting',
                        side_effect=GraphError('boom')):
            self._schedule()
        interview = self.candidate.interviews.get()
        self.assertFalse(interview.meeting_link)


class RescheduleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            'hr', 'hr@example.com', 'pw', first_name='Dilshad', last_name='M N')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.interviewer = get_user_model().objects.create_user(
            'sreejith', 'sreejith@example.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job,
            status=Candidate.Status.ROUND1)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer,
            scheduled_date=(timezone.now() + timezone.timedelta(days=1))
                           .replace(second=0, microsecond=0))

    def _reschedule(self, **overrides):
        data = {
            'round_type': Interview.RoundType.ROUND1,
            'interviewer': self.interviewer.pk,
            'scheduled_date': '2026-09-05T11:30',
            'mode': Interview.Mode.VIDEO,
            'meeting_link': '',
        }
        data.update(overrides)
        return self.client.post(
            reverse('interview_reschedule', args=[self.interview.pk]), data)

    def test_rescheduling_rewrites_the_interview_row(self):
        """One interview, one row: the date is overwritten, not duplicated."""
        response = self._reschedule()
        self.assertRedirects(
            response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.RESCHEDULED)
        self.assertEqual(
            timezone.localtime(self.interview.scheduled_date).strftime('%Y-%m-%d %H:%M'),
            '2026-09-05 11:30')
        self.assertEqual(self.candidate.interviews.count(), 1)

    def test_the_move_is_recorded_for_the_activity_history(self):
        before = self.interview.scheduled_date
        self._reschedule()
        log = InterviewReschedule.objects.get(interview=self.interview)
        self.assertEqual(log.previous_date, before)
        self.assertEqual(log.changed_by, self.user)
        self.assertIn('Date moved from', log.summary)

    def test_changing_only_the_interviewer_is_recorded_too(self):
        when = timezone.localtime(self.interview.scheduled_date).strftime('%Y-%m-%dT%H:%M')
        self._reschedule(scheduled_date=when, interviewer='')
        log = InterviewReschedule.objects.get(interview=self.interview)
        self.assertEqual(log.summary,
                         'Interviewer changed from Sreejith K R to Unassigned.')
        # The date did not move, so it is not a reschedule.
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.SCHEDULED)

    def test_saving_without_changes_records_nothing(self):
        when = timezone.localtime(self.interview.scheduled_date).strftime('%Y-%m-%dT%H:%M')
        self._reschedule(scheduled_date=when)
        self.assertFalse(InterviewReschedule.objects.exists())

    def test_the_reschedule_shows_up_in_the_activity_history(self):
        self._reschedule()
        response = self.client.get(
            reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Round 1 interview rescheduled')
        self.assertContains(response, 'Date moved from')

    def test_timeline_offers_reschedule_instead_of_schedule(self):
        response = self.client.get(
            reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(
            response, reverse('interview_reschedule', args=[self.interview.pk]))
        self.assertNotContains(
            response, reverse('interview_schedule', args=[self.candidate.pk]))

    def test_timeline_offers_schedule_once_no_interview_is_open(self):
        self.interview.status = Interview.Status.COMPLETED
        self.interview.result = Interview.Result.PASS_
        self.interview.save()
        response = self.client.get(
            reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(
            response, reverse('interview_allocate', args=[self.candidate.pk]))
        self.assertNotContains(
            response, reverse('interview_reschedule', args=[self.interview.pk]))

    def test_reschedule_link_is_offered_on_the_interviews_page(self):
        response = self.client.get(reverse('interview_scheduler'))
        self.assertContains(
            response, reverse('interview_reschedule', args=[self.interview.pk]))


class InterviewerRecommendationTests(TestCase):
    """An Interviewer's Pass/Fail (InterviewResultView) marks the interview
    Done but is only a recommendation - the candidate's stage only moves once
    HR/Recruiter/Hiring Manager decides, via the Hiring block's Cleared/Hold/
    Reject. HR/Recruiter/Hiring Manager submitting the same form directly
    still decides on the spot, as before."""

    def setUp(self):
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job,
            status=Candidate.Status.ROUND1)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))

    def _submit(self, user, **overrides):
        self.client.force_login(user)
        data = {'status': Interview.Status.COMPLETED, 'result': Interview.Result.PASS_,
                'score': '8', 'feedback': 'Strong candidate.'}
        data.update(overrides)
        return self.client.post(reverse('interview_result', args=[self.interview.pk]), data)

    def test_interviewer_pass_does_not_advance_the_candidate(self):
        interviewer = get_user_model().objects.create_user('panel', 'panel@turnb.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interview.interviewer = interviewer
        self.interview.save(update_fields=['interviewer'])
        self._submit(interviewer)
        self.interview.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)

    def test_interviewer_fail_does_not_reject_the_candidate(self):
        interviewer = get_user_model().objects.create_user('panel2', 'panel2@turnb.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interview.interviewer = interviewer
        self.interview.save(update_fields=['interviewer'])
        self._submit(interviewer, result=Interview.Result.FAIL)
        self.interview.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.assertEqual(self.interview.feedback, 'Recommended: Reject. Strong candidate.')
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)

    def test_interviewer_feedback_is_prefilled_on_the_candidate_page(self):
        interviewer = get_user_model().objects.create_user('panel3', 'panel3@turnb.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interview.interviewer = interviewer
        self.interview.save(update_fields=['interviewer'])
        self._submit(interviewer, feedback='Great communication skills.')
        # _submit force_logs-in as the interviewer, who can't reach
        # candidate_timeline (ANY_STAFF only) - switch to an HR viewer, who
        # is the one actually meant to see this pre-fill.
        hr = get_user_model().objects.create_user('hr4', 'hr4@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(hr)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Recommended: Move to Next Round. Great communication skills.')

    def test_hr_admin_pass_still_advances_the_candidate_immediately(self):
        hr = get_user_model().objects.create_user('hr3', 'hr3@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self._submit(hr)
        self.interview.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.PASS_)
        self.assertEqual(self.candidate.status, Candidate.Status.INTERVIEW)

    def test_interviewer_cannot_record_a_result_on_another_interviewers_interview(self):
        """IDOR fix: InterviewResultView.get_queryset() must scope a plain
        Interviewer to interviews actually assigned to them - otherwise
        changing the pk in the URL let one interviewer read and overwrite
        another's feedback/result."""
        owner = get_user_model().objects.create_user('owner', 'owner@turnb.com', 'pw')
        owner.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interview.interviewer = owner
        self.interview.save(update_fields=['interviewer'])

        outsider = get_user_model().objects.create_user('outsider', 'outsider@turnb.com', 'pw')
        outsider.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])

        get_response = self._get_as(outsider)
        self.assertEqual(get_response.status_code, 404)

        response = self._submit(outsider, result=Interview.Result.FAIL, feedback='Sabotage.')
        self.assertEqual(response.status_code, 404)
        self.interview.refresh_from_db()
        self.assertIsNone(self.interview.feedback)
        self.assertEqual(self.interview.result, Interview.Result.PENDING)

    def _get_as(self, user):
        self.client.force_login(user)
        return self.client.get(reverse('interview_result', args=[self.interview.pk]))

    def test_recruiter_can_now_reach_this_view_and_decide(self):
        """Pre-existing gap: InterviewSchedulerListView (ANY_STAFF, includes
        Recruiter) links every row to this same "Update Status" URL, but
        InterviewResultView only allowed HR_ADMIN/INTERVIEWER - a Recruiter
        clicking that link got a 403. Now included, and decides on the spot
        same as HR."""
        recruiter = get_user_model().objects.create_user('rec2', 'rec2@turnb.com', 'pw')
        recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        response = self._submit(recruiter, result=Interview.Result.FAIL)
        self.assertEqual(response.status_code, 302)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.REJECTED)

    def test_interviewer_hold_is_a_recommendation_only(self):
        interviewer = get_user_model().objects.create_user('panel3', 'panel3@turnb.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interview.interviewer = interviewer
        self.interview.save(update_fields=['interviewer'])
        self._submit(interviewer, result=Interview.Result.HOLD, feedback='Notice period too long.')
        self.interview.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.assertEqual(self.interview.feedback, 'Recommended: Hold. Notice period too long.')
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)

    def test_hr_admin_hold_pauses_the_candidate_and_leaves_the_interview_pending(self):
        hr = get_user_model().objects.create_user('hr4', 'hr4@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self._submit(hr, result=Interview.Result.HOLD)
        self.interview.refresh_from_db()
        self.candidate.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        # Hold pauses the candidate, it doesn't decide the interview - stays
        # Pending so the round's decision phase is still there on resume.
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.assertEqual(self.candidate.status, Candidate.Status.SCREENING_HOLD)
        self.assertEqual(self.candidate.hold_from_status, Candidate.Status.ROUND1)

    def test_result_is_required(self):
        hr = get_user_model().objects.create_user('hr5', 'hr5@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        response = self._submit(hr, result='')
        self.assertEqual(response.status_code, 200)  # re-rendered with an error, not saved
        self.assertFormError(response.context['form'], 'result', 'This field is required.')
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.SCHEDULED)

    def test_pending_is_not_an_offered_result_choice(self):
        hr = get_user_model().objects.create_user('hr6', 'hr6@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(hr)
        response = self.client.get(reverse('interview_result', args=[self.interview.pk]))
        self.assertNotContains(response, '"PENDING"')

    def test_feedback_is_required(self):
        hr = get_user_model().objects.create_user('hr7', 'hr7@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        response = self._submit(hr, feedback='')
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context['form'], 'feedback', 'This field is required.')
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.SCHEDULED)


class InterviewDoneCancelTests(TestCase):
    """Marking an interview "Done" only completes it - it doesn't decide
    pass/fail. That happens separately, when the Hiring block's Round 1/
    Round 2 decision card (Cleared/Hold/Reject) is used - see
    candidates.views.CandidateStatusActionView._settle_round_interview."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job,
            status=Candidate.Status.ROUND1)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=(timezone.now() + timezone.timedelta(days=1))
                           .replace(second=0, microsecond=0))

    def test_done_completes_without_deciding(self):
        self.client.post(reverse('interview_mark_done', args=[self.interview.pk]))
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.ROUND1)  # unchanged

    def test_timeline_shows_the_decision_card_once_done(self):
        self.client.post(reverse('interview_mark_done', args=[self.interview.pk]))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Update Round 1 Status')
        self.assertContains(response, 'Cleared')

    def test_cleared_settles_the_interview_as_passed(self):
        self.client.post(reverse('interview_mark_done', args=[self.interview.pk]))
        self.client.post(reverse('candidate_interview_stage', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.PASS_)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.INTERVIEW)

    def test_reject_settles_the_interview_as_failed(self):
        self.client.post(reverse('interview_mark_done', args=[self.interview.pk]))
        self.client.post(reverse('candidate_reject', args=[self.candidate.pk]),
                         {'reason': 'Test remarks.', 'reject_reason': 'ROLE_FIT'})
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.FAIL)

    def test_hold_leaves_the_interview_pending(self):
        self.client.post(reverse('interview_mark_done', args=[self.interview.pk]))
        self.client.post(reverse('candidate_screening_hold', args=[self.candidate.pk]), {'reason': 'Test remarks.'})
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.result, Interview.Result.PENDING)

    def test_reject_settles_a_still_scheduled_interview_without_mark_done_first(self):
        """HR deciding straight off the Hiring block, without ever clicking
        Done/Cancelled on the interview itself, must not leave it dangling
        Scheduled forever (see the interviewer portal's Result Pending tab)."""
        self.client.post(reverse('candidate_reject', args=[self.candidate.pk]),
                         {'reason': 'Test remarks.', 'reject_reason': 'ROLE_FIT'})
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        self.assertEqual(self.interview.result, Interview.Result.FAIL)

    def test_cancelling_prompts_reject_or_hold(self):
        self.client.post(reverse('interview_cancel', args=[self.interview.pk]))
        self.interview.refresh_from_db()
        self.assertEqual(self.interview.status, Interview.Status.CANCELLED)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertContains(response, 'Interview cancelled')
        # Still in the Schedule phase - a fresh interviewer can be allocated instead.
        self.assertContains(response, reverse('interview_allocate', args=[self.candidate.pk]))

    def test_scheduling_a_new_interview_clears_the_cancelled_prompt(self):
        self.client.post(reverse('interview_cancel', args=[self.interview.pk]))
        Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=(timezone.now() + timezone.timedelta(days=2))
                           .replace(second=0, microsecond=0))
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertNotContains(response, 'Interview cancelled')


class InterviewerPortalTests(TestCase):
    """The restricted Interviewer portal: their own login, their own
    interviews list, a candidate view scoped to only candidates they're
    actually interviewing, and that the main HR app stays off-limits."""

    def setUp(self):
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.other_candidate = Candidate.objects.create(
            full_name='Nikhil Shaji', email='nikhil@example.com', job=self.job)
        self.interview = Interview.objects.create(
            candidate=self.candidate, interviewer=self.interviewer,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=(timezone.now() + timezone.timedelta(days=1))
                           .replace(second=0, microsecond=0))

    # ---- Interviewer login (separate from the HR sign-in) ----

    def test_interviewer_login_signs_them_in_and_lands_on_the_portal(self):
        response = self.client.post(reverse('interviewer_login'), {'username': 'panel', 'password': 'pw'})
        self.assertRedirects(response, reverse('interviewer_home'))

    def test_interviewer_login_refuses_a_non_interviewer_account(self):
        hr = get_user_model().objects.create_user('hr', 'hr@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        response = self.client.post(reverse('interviewer_login'), {'username': 'hr', 'password': 'pw'})
        self.assertEqual(response.status_code, 200)  # redisplayed with the error
        self.assertContains(response, 'for interviewers only')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_main_hr_login_still_works_for_interviewers_but_lands_on_the_portal(self):
        """Whichever door they used, an interviewer never lands on hr_dashboard
        (they have no access to it - see ANY_STAFF)."""
        response = self.client.post(reverse('login'), {'username': 'panel', 'password': 'pw'})
        self.assertRedirects(response, reverse('interviewer_home'))

    # ---- Portal home: only their own interviews ----

    def test_home_lists_only_their_own_interviews(self):
        other_interviewer = get_user_model().objects.create_user('other', 'other@turnb.com', 'pw')
        other_interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        Interview.objects.create(
            candidate=self.other_candidate, interviewer=other_interviewer,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_home'))
        self.assertContains(response, 'Rose E G')
        self.assertNotContains(response, 'Nikhil Shaji')

    def test_completed_interviews_drop_off_the_portal_home(self):
        self.interview.status = Interview.Status.COMPLETED
        self.interview.result = Interview.Result.PASS_
        self.interview.save()
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_home'))
        self.assertEqual(list(response.context['scheduled']), [])
        self.assertEqual(list(response.context['result_pending']), [])

    def test_scheduled_moves_to_result_pending_once_its_time_passes(self):
        self.interview.scheduled_date = timezone.now() - timezone.timedelta(hours=1)
        self.interview.save()
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_home'))
        self.assertEqual(list(response.context['scheduled']), [])
        self.assertEqual(list(response.context['result_pending']), [self.interview])

    # ---- Candidate view: scoped to candidates they actually interview ----

    def test_can_view_a_candidate_they_are_interviewing(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Rose E G')

    def test_cannot_view_an_unrelated_candidate(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_candidate', args=[self.other_candidate.pk]))
        self.assertEqual(response.status_code, 404)

    def test_cannot_open_the_cv_of_an_unrelated_candidate(self):
        self.other_candidate.resume_url = 'https://example.com/cv.pdf'
        self.other_candidate.save()
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('candidate_cv', args=[self.other_candidate.pk]))
        self.assertEqual(response.status_code, 404)

    def test_can_view_a_prospect_with_no_interview_yet(self):
        """A candidate allocated to this interviewer (InterviewRequest) but
        with no Interview scheduled yet - the Prospects tab's own link -
        must not 404 just because there's no Interview row."""
        InterviewRequest.objects.create(
            candidate=self.other_candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_candidate', args=[self.other_candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Nikhil Shaji')

    def test_can_open_the_cv_of_a_prospect_with_no_interview_yet(self):
        self.other_candidate.resume_url = 'https://example.com/cv.pdf'
        self.other_candidate.save()
        InterviewRequest.objects.create(
            candidate=self.other_candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)
        self.client.force_login(self.interviewer)
        with mock.patch('candidates.views.requests.get') as get:
            get.return_value = mock.Mock(status_code=200, content=b'%PDF-1.4 fake',
                                         headers={'Content-Type': 'application/pdf'})
            get.return_value.raise_for_status = mock.Mock()
            response = self.client.get(reverse('candidate_cv', args=[self.other_candidate.pk]))
        self.assertEqual(response.status_code, 200)

    def test_interviewer_cv_is_streamed_not_redirected(self):
        """An Interviewer must never be sent to the CV's own storage location
        (e.g. a SharePoint sharing link's document-library page) - the file
        is fetched and streamed back same-origin instead."""
        self.candidate.resume_url = 'https://example.com/cv.pdf'
        self.candidate.save()
        self.client.force_login(self.interviewer)
        with mock.patch('candidates.views.requests.get') as get:
            get.return_value = mock.Mock(status_code=200, content=b'%PDF-1.4 fake',
                                         headers={'Content-Type': 'application/pdf'})
            get.return_value.raise_for_status = mock.Mock()
            response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Location', response)
        self.assertEqual(response.content, b'%PDF-1.4 fake')
        get.assert_called_once_with('https://example.com/cv.pdf', timeout=(10, 30))

    def _media(self):
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        return override_settings(MEDIA_ROOT=tmp)

    def test_sharepoint_cv_with_our_own_copy_serves_the_copy(self):
        """Bulk Upload files the CV in SharePoint (resume_url) AND keeps a copy
        (resume_blob_url). The server can't sign in to SharePoint, so an
        Interviewer gets the copy - this used to 404 (Dijitha Davis)."""
        from django.core.files.base import ContentFile
        with self._media():
            self.candidate.resume_url = 'https://netorg519925.sharepoint.com/:b:/s/TeamHR/abc'
            self.candidate.resume_blob_url.save('resume.pdf', ContentFile(b'%PDF-1.4 our copy'), save=True)
            self.client.force_login(self.interviewer)
            with mock.patch('candidates.views.requests.get') as get:
                response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'%PDF-1.4 our copy')
        self.assertEqual(response['Content-Type'], 'application/pdf')
        get.assert_not_called()

    def test_downloaded_cv_is_named_after_the_candidate_with_an_extension(self):
        """It used to download as "candidate-cv" with no .pdf, which Windows
        couldn't open (Shenzy / Alan, Adwaith A S, 2026-11-30). Still shown
        inline, not forced to download."""
        from django.core.files.base import ContentFile
        with self._media():
            self.candidate.resume_url = ''
            self.candidate.resume_blob_url.save('resume.pdf', ContentFile(b'%PDF-1.4 x'), save=True)
            self.client.force_login(self.interviewer)
            response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertEqual(response['Content-Disposition'], 'inline; filename="Rose E G - CV.pdf"')
        # A streamed Word CV (our own blob, fetched) gets .docx; a name with
        # characters Windows forbids is cleaned.
        from candidates.views import _cv_disposition
        self.candidate.full_name = 'A/B: "C"'
        docx = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        self.assertEqual(_cv_disposition(self.candidate, docx), 'inline; filename="A B   C - CV.docx"')
        self.assertEqual(_cv_disposition(self.candidate, 'text/html; charset=utf-8'),
                         'inline; filename="A B   C - CV.pdf"')

    def test_uploaded_cv_only_is_read_from_storage(self):
        from django.core.files.base import ContentFile
        with self._media():
            self.candidate.resume_url = ''
            self.candidate.resume_blob_url.save('resume.pdf', ContentFile(b'%PDF-1.4 upload'), save=True)
            self.client.force_login(self.interviewer)
            response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'%PDF-1.4 upload')

    def test_sharepoint_only_cv_sends_the_interviewer_to_sharepoint(self):
        """No copy of our own: the server can't sign in to SharePoint, so the
        Interviewer's browser goes to the org-wide link and their own turnb.com
        sign-in opens it (as for HR)."""
        self.candidate.resume_url = 'https://netorg519925.sharepoint.com/:b:/s/TeamHR/abc'
        self.candidate.save()
        self.client.force_login(self.interviewer)
        with mock.patch('candidates.views.requests.get') as get:
            response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertRedirects(response, self.candidate.resume_url, fetch_redirect_response=False)
        get.assert_not_called()

    def test_still_cannot_open_an_unrelated_candidates_sharepoint_cv(self):
        self.other_candidate.resume_url = 'https://netorg519925.sharepoint.com/:b:/s/TeamHR/xyz'
        self.other_candidate.save()
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('candidate_cv', args=[self.other_candidate.pk]))
        self.assertEqual(response.status_code, 404)

    def test_hr_still_goes_straight_to_sharepoint(self):
        self.candidate.resume_url = 'https://netorg519925.sharepoint.com/:b:/s/TeamHR/abc'
        self.candidate.save()
        hr = get_user_model().objects.create_superuser('hrboss', 'hrboss@turnb.com', 'pw')
        self.client.force_login(hr)
        response = self.client.get(reverse('candidate_cv', args=[self.candidate.pk]))
        self.assertRedirects(response, self.candidate.resume_url, fetch_redirect_response=False)

    def test_a_later_round_interviewer_sees_the_earlier_rounds_feedback(self):
        self.interview.status = Interview.Status.COMPLETED
        self.interview.result = Interview.Result.PASS_
        self.interview.feedback = 'Strong on fundamentals.'
        self.interview.save()
        round2_interviewer = get_user_model().objects.create_user(
            'panel2', 'panel2@turnb.com', 'pw', first_name='Divya', last_name='S')
        round2_interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        Interview.objects.create(
            candidate=self.candidate, interviewer=round2_interviewer,
            round_type=Interview.RoundType.TECHNICAL,
            scheduled_date=timezone.now() + timezone.timedelta(days=2))

        self.client.force_login(round2_interviewer)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate.pk]))
        self.assertContains(response, 'Strong on fundamentals.')

    def test_no_earlier_round_feedback_shown_when_there_is_none(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate.pk]))
        self.assertNotContains(response, "Earlier Rounds")

    # ---- The main HR app is off-limits ----

    def test_cannot_reach_the_hr_dashboard(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('hr_dashboard'))
        self.assertEqual(response.status_code, 403)

    def test_cannot_reach_the_full_interview_scheduler(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('interview_scheduler'))
        self.assertEqual(response.status_code, 403)

    def test_cannot_reach_the_candidate_repository(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('candidate_repository'))
        self.assertEqual(response.status_code, 403)

    def test_cannot_reach_the_main_hr_candidate_timeline(self):
        self.client.force_login(self.interviewer)
        response = self.client.get(reverse('candidate_timeline', args=[self.candidate.pk]))
        self.assertEqual(response.status_code, 403)

    # ---- Recording a result routes back into the portal, not the HR app ----

    def test_recording_a_result_redirects_to_the_portal(self):
        self.client.force_login(self.interviewer)
        response = self.client.post(reverse('interview_result', args=[self.interview.pk]), {
            'status': Interview.Status.COMPLETED, 'result': Interview.Result.PASS_,
            'score': '8', 'feedback': 'Strong candidate.',
        })
        self.assertRedirects(response, reverse('interviewer_home'))
        self.interview.refresh_from_db()
        # An Interviewer's Pass/Fail is a recommendation, not the final call
        # (see InterviewResultView._can_decide_pipeline) - the interview is
        # marked Done, but its result stays Pending until HR/Recruiter
        # decides via the Hiring block; their pick and feedback are folded
        # together so HR sees both in one place.
        self.assertEqual(self.interview.status, Interview.Status.COMPLETED)
        self.assertEqual(self.interview.result, Interview.Result.PENDING)
        self.assertEqual(self.interview.feedback, 'Recommended: Move to Next Round. Strong candidate.')
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, Candidate.Status.OPEN)


class ProposeSlotsSplitDateTimeTests(TestCase):
    """Each proposed slot is now a separate date input + time input
    (SplitDateTimeField/SplitDateTimeWidget) rather than one combined
    datetime-local field - posts as slot_N_0/slot_N_1, not a single slot_N."""

    def setUp(self):
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(self.interviewer)
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.request_obj = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)

    def test_submitting_two_split_slots_creates_them_and_awaits_selection(self):
        future_date = (timezone.now() + timezone.timedelta(days=7)).strftime('%Y-%m-%d')
        response = self.client.post(
            reverse('interviewer_propose_slots', args=[self.request_obj.pk]), {
                'slot_1_0': future_date, 'slot_1_1': '10:00',
                'slot_2_0': future_date, 'slot_2_1': '14:00',
            })
        self.assertRedirects(response, reverse('interviewer_home'))
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.status, InterviewRequest.Status.AWAITING_SELECTION)
        self.assertEqual(self.request_obj.slots.count(), 2)

    def test_an_incomplete_slot_is_rejected(self):
        future_date = (timezone.now() + timezone.timedelta(days=7)).strftime('%Y-%m-%d')
        response = self.client.post(
            reverse('interviewer_propose_slots', args=[self.request_obj.pk]), {
                'slot_1_0': future_date, 'slot_1_1': '',
                'slot_2_0': future_date, 'slot_2_1': '14:00',
            })
        self.assertEqual(response.status_code, 400)  # redisplayed with the error
        self.assertEqual(self.request_obj.slots.count(), 0)

    def test_the_date_and_time_inputs_render_as_two_separate_fields(self):
        """Regression guard: BoundField.subwidgets (the `.0`/`.1` template
        lookup) doesn't actually decompose a MultiWidget - MultiWidget never
        overrides Widget.subwidgets(), so it silently yields the whole
        SplitDateTimeWidget as one item. portal_propose_slots.html used to
        rely on that and got both inputs concatenated into the Date column
        (Time empty), neither carrying its flatpickr class - Flatpickr had
        nothing to attach to, so no calendar/time picker ever opened for the
        interviewer. Fixed via SplitDateTimeSlotWidget's own template
        (interviews/widgets/split_datetime_slot.html) - this checks the
        actual rendered HTML, which none of the POST-only tests above would
        ever catch."""
        response = self.client.get(reverse('interviewer_propose_slots', args=[self.request_obj.pk]))
        content = response.content.decode()
        self.assertEqual(content.count('name="slot_1_0"'), 1)
        self.assertEqual(content.count('name="slot_1_1"'), 1)
        self.assertIn('flatpickr-date', content)
        self.assertIn('flatpickr-time', content)
        # Each is its own separate <input>, not both landing in one tag.
        self.assertRegex(content, r'<input[^>]*name="slot_1_0"[^>]*class="form-control flatpickr-date"')
        self.assertRegex(content, r'<input[^>]*name="slot_1_1"[^>]*class="form-control flatpickr-time"')


class InterviewRequestRescheduleTests(TestCase):
    """The Round 1/2 stage card's "Reschedule" button, offered once the
    candidate has already picked a slot - a popup (mirroring Allocate
    Interviewer) that lets HR change the interviewer/mode instead of being
    stuck re-asking the same one, or set a date/time directly ("Manual Slot
    Allocate") without going through the interviewer at all."""

    def setUp(self):
        self.hr = get_user_model().objects.create_user('hr1', 'hr1@turnb.com', 'pw')
        self.hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.hr)
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.other_interviewer = get_user_model().objects.create_user(
            'panel2', 'panel2@turnb.com', 'pw', first_name='Divya', last_name='S')
        self.other_interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.request_obj = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer, status=InterviewRequest.Status.AWAITING_HR_APPROVAL)
        self.slot = self.request_obj.slots.create(
            start_datetime=timezone.now() + timezone.timedelta(days=1))
        self.request_obj.candidate_selected_slot = self.slot
        self.request_obj.candidate_selected_at = timezone.now()
        self.request_obj.save(update_fields=['candidate_selected_slot', 'candidate_selected_at'])

    def test_get_prefills_the_current_interviewer(self):
        response = self.client.get(
            reverse('interview_request_reschedule', args=[self.request_obj.pk]),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Manual Slot Allocate')

    def test_changing_the_interviewer_resets_to_awaiting_slots_and_clears_the_pick(self):
        response = self.client.post(
            reverse('interview_request_reschedule', args=[self.request_obj.pk]), {
                'round_type': Interview.RoundType.ROUND1,
                'interviewer': self.other_interviewer.pk,
                'mode': Interview.Mode.VIDEO,
            })
        self.assertRedirects(response, reverse('candidate_timeline', args=[self.candidate.pk]))
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.interviewer, self.other_interviewer)
        self.assertEqual(self.request_obj.status, InterviewRequest.Status.AWAITING_SLOTS)
        self.assertIsNone(self.request_obj.candidate_selected_slot)
        self.assertIsNone(self.request_obj.candidate_token)
        self.assertEqual(self.request_obj.slots.count(), 0)

    def test_reschedule_no_longer_holds_the_old_interviewer_slot(self):
        """Once rescheduled away, the interviewer isn't blocked at that time
        anymore - see InterviewSlot.held_conflicts_for."""
        self.client.post(
            reverse('interview_request_reschedule', args=[self.request_obj.pk]), {
                'round_type': Interview.RoundType.ROUND1,
                'interviewer': self.other_interviewer.pk,
                'mode': Interview.Mode.VIDEO,
            })
        clash = InterviewSlot.held_conflicts_for(self.interviewer, self.slot.start_datetime).first()
        self.assertIsNone(clash)

    def test_manual_slot_allocate_resolves_the_request_directly(self):
        response = self.client.post(
            reverse('interview_request_manual_allocate', args=[self.candidate.pk, self.request_obj.pk]), {
                'round_type': Interview.RoundType.ROUND1, 'interviewer': self.other_interviewer.pk,
                'scheduled_date': '2026-09-25T11:00', 'mode': Interview.Mode.VIDEO, 'meeting_link': '',
            })
        self.assertEqual(self.candidate.interviews.count(), 1)
        interview = self.candidate.interviews.first()
        self.assertEqual(interview.interviewer, self.other_interviewer)
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.status, InterviewRequest.Status.SCHEDULED)
        self.assertEqual(self.request_obj.interview, interview)


class InterviewerPortalAdminTests(TestCase):
    """Admin sees every interview/candidate in the portal, not just their
    own - unlike a plain Interviewer or a Hiring Manager, who stay scoped to
    themselves. Admin is never assigned as an interviewer (interviews/forms.py
    doesn't offer HR Admin as a choice), so there's no "own" to scope to -
    this is purely the oversight/browsing role."""

    def setUp(self):
        self.admin = get_user_model().objects.create_user('admin', 'admin@turnb.com', 'pw')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.interviewer_a = get_user_model().objects.create_user(
            'panel_a', 'panel_a@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer_a.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.interviewer_b = get_user_model().objects.create_user(
            'panel_b', 'panel_b@turnb.com', 'pw', first_name='Amrita', last_name='S')
        self.interviewer_b.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate_a = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.candidate_b = Candidate.objects.create(
            full_name='Nikhil Shaji', email='nikhil@example.com', job=self.job)
        self.interview_a = Interview.objects.create(
            candidate=self.candidate_a, interviewer=self.interviewer_a,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        self.interview_b = Interview.objects.create(
            candidate=self.candidate_b, interviewer=self.interviewer_b,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=2))

    def test_admin_can_sign_in_through_the_interviewer_login(self):
        response = self.client.post(reverse('interviewer_login'), {'username': 'admin', 'password': 'pw'})
        self.assertRedirects(response, reverse('interviewer_home'))

    def test_admin_sees_every_interviewers_interviews(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('interviewer_home'))
        self.assertContains(response, 'Rose E G')
        self.assertContains(response, 'Nikhil Shaji')

    def test_plain_interviewer_still_only_sees_their_own(self):
        self.client.force_login(self.interviewer_a)
        response = self.client.get(reverse('interviewer_home'))
        self.assertContains(response, 'Rose E G')
        self.assertNotContains(response, 'Nikhil Shaji')

    def test_admin_can_view_any_candidate_with_an_interview(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate_b.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Nikhil Shaji')

    def test_a_recruiter_still_cannot_reach_the_portal(self):
        recruiter = get_user_model().objects.create_user('rec', 'rec@turnb.com', 'pw')
        recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        self.client.force_login(recruiter)
        response = self.client.get(reverse('interviewer_home'))
        self.assertEqual(response.status_code, 403)


class InterviewerPortalHiringManagerTests(TestCase):
    """Hiring Manager can sign into the Interviewer portal (they're now
    assignable as an interviewer - see interviews/forms.py) and, like a
    plain Interviewer, stays scoped to their own interviews/candidates only
    - unlike Admin, who sees everyone's (InterviewerPortalAdminTests)."""

    def setUp(self):
        self.manager = get_user_model().objects.create_user('mgr', 'mgr@turnb.com', 'pw')
        self.manager.groups.add(Group.objects.get_or_create(name=HIRING_MANAGER)[0])
        self.other_manager = get_user_model().objects.create_user(
            'mgr2', 'mgr2@turnb.com', 'pw', first_name='Amrita', last_name='S')
        self.other_manager.groups.add(Group.objects.get_or_create(name=HIRING_MANAGER)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate_mine = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.candidate_theirs = Candidate.objects.create(
            full_name='Nikhil Shaji', email='nikhil@example.com', job=self.job)
        Interview.objects.create(
            candidate=self.candidate_mine, interviewer=self.manager,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))
        Interview.objects.create(
            candidate=self.candidate_theirs, interviewer=self.other_manager,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=2))

    def test_hiring_manager_can_sign_in_through_the_interviewer_login(self):
        response = self.client.post(reverse('interviewer_login'), {'username': 'mgr', 'password': 'pw'})
        self.assertRedirects(response, reverse('interviewer_home'))

    def test_hiring_manager_only_sees_their_own_interviews(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('interviewer_home'))
        self.assertContains(response, 'Rose E G')
        self.assertNotContains(response, 'Nikhil Shaji')

    def test_hiring_manager_cannot_view_a_candidate_they_have_no_interview_with(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate_theirs.pk]))
        self.assertEqual(response.status_code, 404)

    def test_hiring_manager_can_view_their_own_candidate(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('interviewer_candidate', args=[self.candidate_mine.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Rose E G')


class LogoutRedirectTests(TestCase):
    """Logging out used to land on the public careers page
    (LOGOUT_REDIRECT_URL='vacancy_list') - now it's a sign-in page instead,
    the right one for whichever role just logged out."""

    def test_hr_user_lands_on_the_main_login(self):
        hr = get_user_model().objects.create_user('hr', 'hr@turnb.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(hr)
        response = self.client.post(reverse('logout'))
        self.assertRedirects(response, reverse('login'))

    def test_interviewer_lands_on_the_interviewer_login(self):
        interviewer = get_user_model().objects.create_user('panel', 'panel@turnb.com', 'pw')
        interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.client.force_login(interviewer)
        response = self.client.post(reverse('logout'))
        self.assertRedirects(response, reverse('interviewer_login'))


class AdminPortalSessionModeTests(TestCase):
    """An Admin who signs in via the Interviewer login gets the same
    restricted nav/back-links/breadcrumbs/logout-target an Interviewer does,
    for as long as that session lasts - "which door you came in through"
    (candidates.permissions.in_interviewer_portal), not just role. Logging
    in via force_login() bypasses InterviewerLoginView.form_valid() entirely,
    so every test here signs in for real via a POST to reach it."""

    def setUp(self):
        self.admin = get_user_model().objects.create_user('admin2', 'admin2@turnb.com', 'pw')
        self.admin.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.interview = Interview.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))

    def _login_via_portal(self):
        self.client.post(reverse('interviewer_login'), {'username': 'admin2', 'password': 'pw'})

    def test_nav_is_restricted_after_portal_login(self):
        self._login_via_portal()
        response = self.client.get(reverse('interviewer_home'))
        self.assertContains(response, 'My Interviews')
        self.assertNotContains(response, 'Vacancies')

    def test_record_result_cancel_points_back_into_the_portal_not_hr(self):
        self._login_via_portal()
        response = self.client.get(reverse('interview_result', args=[self.interview.pk]))
        self.assertContains(response, reverse('interviewer_candidate', args=[self.candidate.pk]))
        self.assertNotContains(response, reverse('candidate_timeline', args=[self.candidate.pk]))

    def test_recording_a_result_redirects_back_to_the_portal(self):
        self._login_via_portal()
        response = self.client.post(reverse('interview_result', args=[self.interview.pk]), {
            'status': Interview.Status.COMPLETED, 'result': Interview.Result.PASS_,
            'score': '8', 'feedback': 'Good.',
        })
        self.assertRedirects(response, reverse('interviewer_home'))

    def test_logout_returns_to_the_interviewer_login(self):
        self._login_via_portal()
        response = self.client.post(reverse('logout'))
        self.assertRedirects(response, reverse('interviewer_login'))

    def test_logging_in_via_the_main_hr_login_clears_portal_mode(self):
        self._login_via_portal()
        self.client.post(reverse('logout'))
        self.client.post(reverse('login'), {'username': 'admin2', 'password': 'pw'})
        response = self.client.get(reverse('hr_dashboard'))
        self.assertContains(response, 'Vacancies')
        self.assertNotContains(response, 'My Interviews')

    def test_normal_hr_login_never_enters_portal_mode(self):
        self.client.post(reverse('login'), {'username': 'admin2', 'password': 'pw'})
        response = self.client.get(reverse('interview_result', args=[self.interview.pk]))
        self.assertContains(response, reverse('candidate_timeline', args=[self.candidate.pk]))


@override_settings(LOGIC_APP_EMAIL_SENDER_URL='https://logic.example/send-email')
class InviteAndSlotEmailTests(TestCase):
    """interviews/invites.py and interviews/slot_emails.py both send through
    the Send-Email-Notifier Logic App (candidates/logic_app_mail.py), not
    Django's own mail backend - same as candidates/rejection_emails.py."""

    def setUp(self):
        self.job = Job.objects.create(job_code='J1', title='Program Manager')
        self.interviewer = get_user_model().objects.create_user(
            'panel', 'panel@turnb.com', 'pw', first_name='Sreejith', last_name='K R')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])
        self.candidate = Candidate.objects.create(
            full_name='Rose E G', email='rose@example.com', job=self.job)
        self.interview = Interview.objects.create(
            candidate=self.candidate, interviewer=self.interviewer,
            round_type=Interview.RoundType.ROUND1,
            scheduled_date=timezone.now() + timezone.timedelta(days=1))

    def _ok_response(self):
        return mock.Mock(status_code=200, text='')

    def test_send_invite_posts_an_ics_attachment(self):
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._ok_response()) as post:
            invites.send_invite(
                self.interview, to_email='rose@example.com', cc_emails=['careers@turnb.com'],
                subject='Interview Invite', body='See you then.', sender=self.interviewer)
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['to'], 'rose@example.com')
        self.assertEqual(payload['subject'], 'Interview Invite')
        self.assertEqual(len(payload['attachments']), 1)
        self.assertEqual(payload['attachments'][0]['Name'], 'interview-invite.ics')

    def test_notify_interviewer_new_request(self):
        request_obj = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._ok_response()) as post:
            slot_emails.notify_interviewer_new_request(request_obj)
        payload = post.call_args.kwargs['json']
        self.assertEqual(payload['to'], self.interviewer.email)
        self.assertIn(self.candidate.full_name, payload['body'])

    def test_notify_interviewer_new_request_includes_login_link_when_given(self):
        request_obj = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._ok_response()) as post:
            slot_emails.notify_interviewer_new_request(
                request_obj, login_url='https://ats.example/interviewer/login/')
        payload = post.call_args.kwargs['json']
        self.assertIn('https://ats.example/interviewer/login/', payload['body'])

    def test_notify_interviewer_new_slots_needed_includes_login_link_when_given(self):
        request_obj = InterviewRequest.objects.create(
            candidate=self.candidate, round_type=Interview.RoundType.ROUND1,
            interviewer=self.interviewer)
        with mock.patch('candidates.logic_app_mail.requests.post',
                        return_value=self._ok_response()) as post:
            slot_emails.notify_interviewer_new_slots_needed(
                request_obj, login_url='https://ats.example/interviewer/login/')
        payload = post.call_args.kwargs['json']
        self.assertIn('https://ats.example/interviewer/login/', payload['body'])


@override_settings(
    AZURE_AD_TENANT_ID='test-tenant', AZURE_AD_CLIENT_ID='test-client', AZURE_AD_CLIENT_SECRET='test-secret')
class AzureSignInTests(TestCase):
    """"Sign in with Microsoft" (HR_management/azure_auth.py,
    HR_management/auth_views.py) - verifies identity only. Authorization
    stays exactly what a password sign-in already gives an account (its
    Group membership), so a matched account lands wherever it always would:
    an Interviewer-only account on the portal, everyone else on hr_dashboard
    (mirrors InterviewerLoginTests above, one door at a time)."""

    def setUp(self):
        self.recruiter = get_user_model().objects.create_user('hr1', 'Person@Turnb.com', 'pw')
        self.recruiter.groups.add(Group.objects.get_or_create(name=RECRUITER)[0])
        self.interviewer = get_user_model().objects.create_user('int1', 'panel@turnb.com', 'pw')
        self.interviewer.groups.add(Group.objects.get_or_create(name=INTERVIEWER)[0])

    def _sign_in(self, email, portal=False, next_url=''):
        """Drives both legs of the flow: azure_login stashes state/next (and
        the portal flag) in the session exactly like a real Microsoft
        redirect round trip would, then azure_callback is hit with the token
        exchange mocked to return the given email - the only part that
        actually talks to Microsoft."""
        login_url = reverse('azure_login')
        if portal:
            login_url += '?portal=interviewer'
        self.client.get(login_url)
        with mock.patch('HR_management.azure_auth.acquire_user_email',
                         return_value=(email, next_url)):
            return self.client.get(reverse('azure_callback'), {'code': 'abc', 'state': 'ignored'})

    # ---- Button visibility ----

    def test_button_hidden_when_azure_ad_not_configured(self):
        with override_settings(AZURE_AD_TENANT_ID='', AZURE_AD_CLIENT_ID='', AZURE_AD_CLIENT_SECRET=''):
            response = self.client.get(reverse('login'))
        self.assertNotContains(response, 'Sign in with Microsoft')

    def test_button_shown_on_both_doors_when_configured(self):
        self.assertContains(self.client.get(reverse('login')), 'Sign in with Microsoft')
        self.assertContains(self.client.get(reverse('interviewer_login')), 'Sign in with Microsoft')

    # ---- HR door ----

    def test_matching_active_user_is_signed_in_case_insensitively(self):
        response = self._sign_in('person@turnb.com')
        self.assertRedirects(response, reverse('hr_dashboard'))
        self.assertIn('_auth_user_id', self.client.session)

    def test_unknown_email_is_denied_not_provisioned(self):
        response = self._sign_in('nobody@turnb.com', next_url='')
        self.assertRedirects(response, reverse('login'))
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(get_user_model().objects.filter(email__iexact='nobody@turnb.com').count(), 0)

    def test_inactive_matching_user_is_denied(self):
        self.recruiter.is_active = False
        self.recruiter.save(update_fields=['is_active'])
        response = self._sign_in('Person@Turnb.com')
        self.assertRedirects(response, reverse('login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_more_than_one_matching_user_is_denied(self):
        get_user_model().objects.create_user('hr2', 'person@turnb.com', 'pw')
        response = self._sign_in('Person@Turnb.com')
        self.assertRedirects(response, reverse('login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_safe_next_url_is_honored(self):
        response = self._sign_in('person@turnb.com', next_url='/some/allowed/path/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/some/allowed/path/')

    # ---- Interviewer door ----

    def test_interviewer_door_denies_a_non_interviewer_account(self):
        response = self._sign_in('person@turnb.com', portal=True)
        self.assertRedirects(response, reverse('interviewer_login'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_interviewer_door_signs_in_an_interviewer_and_marks_portal_mode(self):
        response = self._sign_in('panel@turnb.com', portal=True)
        self.assertRedirects(response, reverse('interviewer_home'))
        self.assertTrue(self.client.session.get('in_interviewer_portal'))

    # ---- CSRF-style protection ----

    def test_mismatched_state_is_denied_without_calling_microsoft(self):
        self.client.get(reverse('azure_login'))
        with mock.patch('HR_management.azure_auth.requests.post') as post:
            response = self.client.get(
                reverse('azure_callback'), {'code': 'abc', 'state': 'not-the-real-state'})
        post.assert_not_called()
        self.assertRedirects(response, reverse('login'))
        self.assertNotIn('_auth_user_id', self.client.session)


class InterviewKpiTests(TestCase):
    """Summary-tab Interview strip / Interviews by Role (interviews.kpis) and
    the interview list each number drills into must agree."""

    def setUp(self):
        from datetime import timedelta
        self.user = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        self.user.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(self.user)
        now = timezone.now()
        job_a = Job.objects.create(job_code='A1', title='Analyst')
        job_b = Job.objects.create(job_code='B1', title='Analyst')   # same role, 2nd vacancy
        S, R = Candidate.Status, Interview.RoundType

        def make(name, job, cand_status, round_type, when, **iv):
            c = Candidate.objects.create(full_name=name, email=f'{name}@example.com', job=job, status=cand_status)
            return Interview.objects.create(candidate=c, round_type=round_type, scheduled_date=when, **iv)

        make('up', job_a, S.ROUND1, R.ROUND1, now + timedelta(days=3))
        make('late', job_b, S.ROUND1, R.ROUND1, now - timedelta(days=2))
        make('done', job_a, S.INTERVIEW, R.ROUND2, now - timedelta(days=1),
             status=Interview.Status.COMPLETED, result=Interview.Result.PENDING)
        # Rejected straight from the Hiring block - their open interview is
        # dangling and must not count anywhere.
        make('gone', job_a, S.REJECTED, R.ROUND1, now + timedelta(days=1))

    def test_strip_counts_only_interviews_at_the_candidates_current_round(self):
        from . import kpis
        strip = {t['key']: t for t in kpis.strip(kpis.active_interviews())}
        self.assertEqual(strip['upcoming']['total'], 1)
        self.assertEqual(strip['overdue']['total'], 1)
        self.assertEqual(strip['result_pending']['total'], 1)
        self.assertEqual(strip['result_pending']['r2'], 1)

    def test_by_role_nests_each_vacancy_under_its_role(self):
        from . import kpis
        roles = kpis.by_role(kpis.active_interviews())
        self.assertEqual(len(roles), 1)
        self.assertEqual((roles[0]['upcoming'], roles[0]['overdue'], roles[0]['result_pending']), (1, 1, 1))
        self.assertEqual(sorted(v['code'] for v in roles[0]['vacancies']), ['A1', 'B1'])

    def test_drilldown_list_matches_each_bucket_count(self):
        for bucket, expected in (('upcoming', 1), ('overdue', 1), ('result_pending', 1)):
            resp = self.client.get(reverse('interview_scheduler'), {'bucket': bucket, 'role': 'Analyst'})
            self.assertEqual(len(resp.context['interviews']), expected, bucket)

    def test_default_list_matches_the_tiles_and_leaves_out_stale_ones(self):
        resp = self.client.get(reverse('interview_scheduler'))
        tiles = {t['key']: t['total'] for t in resp.context['iv_strip']}
        # 'up' (upcoming) + 'late' (overdue) + 'done' (result pending); never 'gone'.
        self.assertEqual(len(resp.context['interviews']),
                         tiles['upcoming'] + tiles['overdue'] + tiles['result_pending'])
        self.assertEqual(len(resp.context['interviews']), 3)
        self.assertNotIn('gone', [i.candidate.full_name for i in resp.context['interviews']])


class ManualAllocatePrefillTests(TestCase):
    """Allocate Interviewer -> Manual Slot Allocate carries the interviewer(s)
    and mode already picked over to the schedule form (?interviewer=&mode=)."""

    def setUp(self):
        hr = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(hr)
        group = Group.objects.get_or_create(name=INTERVIEWER)[0]
        self.interviewer = get_user_model().objects.create_user('panel', 'panel@example.com', 'pw', first_name='Ashly')
        self.interviewer.groups.add(group)
        self.co = get_user_model().objects.create_user('panel2', 'panel2@example.com', 'pw', first_name='Amrita')
        self.co.groups.add(group)
        job = Job.objects.create(job_code='M1', title='Marketing Associate')
        self.candidate = Candidate.objects.create(status=Candidate.Status.ROUND1, full_name='Nafcy Moosa',
                                                  email='nafcy@example.com', job=job)
        self.url = reverse('interview_schedule', args=[self.candidate.pk])

    def _form(self, query=''):
        response = self.client.get(self.url + query, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        return response.context['form']

    def test_picked_interviewers_and_onsite_mode_are_preselected(self):
        form = self._form(f'?interviewer={self.interviewer.pk}&co_interviewer={self.co.pk}&mode=ONSITE')
        self.assertEqual(form['interviewer'].value(), self.interviewer.pk)
        self.assertEqual(form['co_interviewer'].value(), self.co.pk)
        self.assertEqual(form['mode'].value(), Interview.Mode.ONSITE)

    def test_without_choices_the_form_keeps_its_defaults(self):
        form = self._form()
        self.assertIsNone(form['interviewer'].value())
        self.assertEqual(form['mode'].value(), Interview._meta.get_field('mode').default)

    def test_junk_values_are_ignored(self):
        form = self._form('?interviewer=abc&mode=TELEPORT')
        self.assertIsNone(form['interviewer'].value())
        self.assertEqual(form['mode'].value(), Interview._meta.get_field('mode').default)


class SharedOnsiteSlotNoticeTests(TestCase):
    """Booking an onsite interview into a slot where the interviewer already
    has another onsite candidate is allowed, with a yellow notice."""

    def setUp(self):
        hr = get_user_model().objects.create_user('hr', 'hr@example.com', 'pw')
        hr.groups.add(Group.objects.get_or_create(name=HR_ADMIN)[0])
        self.client.force_login(hr)
        group = Group.objects.get_or_create(name=INTERVIEWER)[0]
        self.ashly = get_user_model().objects.create_user('ashly', 'ashly@example.com', 'pw',
                                                          first_name='Ashly', last_name='Antony')
        self.ashly.groups.add(group)
        job = Job.objects.create(job_code='M1', title='Marketing Associate')
        nafcy = Candidate.objects.create(status=Candidate.Status.ROUND1, full_name='Nafcy Moosa',
                                         email='nafcy@example.com', job=job)
        self.existing = Interview.objects.create(
            candidate=nafcy, interviewer=self.ashly, round_type=Interview.RoundType.ROUND1,
            mode=Interview.Mode.ONSITE, scheduled_date=timezone.make_aware(datetime(2026, 12, 7, 10, 30)))
        self.other = Candidate.objects.create(status=Candidate.Status.ROUND1, full_name='Rose E G',
                                              email='rose@example.com', job=job)

    def _schedule(self, mode, when='2026-12-07T10:30'):
        return self.client.post(reverse('interview_schedule', args=[self.other.pk]), {
            'round_type': Interview.RoundType.ROUND1, 'interviewer': self.ashly.pk,
            'scheduled_date': when, 'mode': mode, 'meeting_link': '',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_onsite_into_a_shared_onsite_slot_books_with_a_notice(self):
        response = self._schedule(Interview.Mode.ONSITE)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ashly Antony already has Nafcy Moosa onsite at 10:30 AM. Booking anyway.')
        self.assertContains(response, 'alert-warning')
        self.assertTrue(Interview.objects.filter(candidate=self.other).exists())

    def test_no_notice_when_the_slot_is_free(self):
        response = self._schedule(Interview.Mode.ONSITE, when='2026-12-07T14:00')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Booking anyway')

    def test_video_into_an_onsite_slot_is_still_blocked(self):
        response = self._schedule(Interview.Mode.VIDEO)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Interview.objects.filter(candidate=self.other).exists())

    def test_notice_covers_the_co_interviewer_and_ignores_the_interview_itself(self):
        when = self.existing.scheduled_date
        self.assertEqual(Interview.shared_onsite_notices([self.ashly], when, Interview.Mode.ONSITE,
                                                         exclude_pk=self.existing.pk), [])
        self.assertEqual(Interview.shared_onsite_notices([self.ashly], when, Interview.Mode.VIDEO), [])
        Interview.objects.filter(pk=self.existing.pk).update(interviewer=None, co_interviewer=self.ashly)
        self.assertEqual(len(Interview.shared_onsite_notices([self.ashly], when, Interview.Mode.ONSITE)), 1)

    def test_approve_confirmation_shows_the_notice_before_approving(self):
        request_obj = InterviewRequest.objects.create(
            candidate=self.other, round_type=Interview.RoundType.ROUND1, interviewer=self.ashly,
            mode=Interview.Mode.ONSITE, status=InterviewRequest.Status.AWAITING_HR_APPROVAL)
        slot = request_obj.slots.create(start_datetime=self.existing.scheduled_date)
        request_obj.candidate_selected_slot = slot
        request_obj.save(update_fields=['candidate_selected_slot'])
        response = self.client.get(reverse('interview_request_approve', args=[request_obj.pk]),
                                   HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertContains(response, 'Ashly Antony already has Nafcy Moosa onsite at 10:30 AM. Booking anyway.')
