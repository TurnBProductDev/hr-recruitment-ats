"""The "other applications" note at the top of the candidate page.

    DB_ENGINE=sqlite python manage.py test candidates.test_other_applications
"""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from jobs.models import Job

from . import services
from .models import Candidate

S = Candidate.Status


class OtherApplicationsNoteTests(TestCase):
    def setUp(self):
        self.sales = Job.objects.create(title='Sales Associate', job_code='S1', status=Job.Status.OPEN)
        self.marketing = Job.objects.create(title='Marketing Associate', job_code='M1', status=Job.Status.OPEN)
        self.marketing_app = self._apply(self.marketing, 'nafcy@example.com')
        self.client.force_login(get_user_model().objects.create_superuser('hr', 'hr@example.com', 'pw'))

    def _apply(self, job, email):
        c = Candidate.objects.create(full_name='Nafcy Moosa', email=email, job=job)
        services.record_creation(c)
        return c

    def _link(self, candidate):
        return 'href="%s"' % reverse('candidate_timeline', args=[candidate.pk])

    def _page(self, candidate):
        return self.client.get(reverse('candidate_timeline', args=[candidate.pk]))

    def test_no_note_without_other_applications(self):
        self.assertNotContains(self._page(self.marketing_app), 'for another role')
        self.assertNotContains(self._page(self.marketing_app), 'Also applied for other roles')

    def test_each_side_sees_the_other_active_application(self):
        sales_app = self._apply(self.sales, 'Nafcy@Example.com')  # letter case must not matter
        services.change_status(self.marketing_app, S.SHORTLISTED)
        services.change_status(self.marketing_app, S.ROUND1)

        page = self._page(sales_app)
        self.assertContains(page, 'Also in process for another role')
        self.assertContains(page, 'Marketing Associate')
        self.assertContains(page, 'Round 1')
        self.assertContains(page, reverse('candidate_timeline', args=[self.marketing_app.pk]))

        page = self._page(self.marketing_app)
        self.assertContains(page, 'Also in process for another role')
        self.assertContains(page, 'Sales Associate')

    def test_duplicate_copies_rejected_as_duplicate_are_not_listed(self):
        """Sharon Dany: the older copy was auto-rejected by the Duplicate
        Check - it must not read as 'rejected before'."""
        from . import duplicate_rule, reject_reasons
        other_job_app = self._apply(self.sales, 'nafcy@example.com')
        services.change_status(self.marketing_app, S.REJECTED, performed_by=duplicate_rule.PERFORMED_BY,
                               reject_reason=reject_reasons.DUPLICATE)
        page = self._page(other_job_app)
        self.assertNotContains(page, 'Also applied for other roles')
        self.assertNotContains(page, self._link(self.marketing_app))

    def test_blacklist_auto_rejected_copies_are_not_listed(self):
        from . import reject_reasons
        other_job_app = self._apply(self.sales, 'nafcy@example.com')
        services.change_status(self.marketing_app, S.REJECTED,
                               reject_reason=reject_reasons.BLACKLISTED_EARLIER)
        page = self._page(other_job_app)
        self.assertNotContains(page, 'Also applied for other roles')
        self.assertNotContains(page, self._link(self.marketing_app))

    def test_a_genuine_rejection_is_still_listed(self):
        from . import reject_reasons
        other_job_app = self._apply(self.sales, 'nafcy@example.com')
        services.change_status(self.marketing_app, S.SHORTLISTED)
        services.change_status(self.marketing_app, S.REJECTED, reject_reason='ROLE_FIT')
        page = self._page(other_job_app)
        self.assertContains(page, 'Also applied for other roles')
        self.assertContains(page, self._link(self.marketing_app))

    def test_closed_applications_are_shown_without_the_warning(self):
        sales_app = self._apply(self.sales, 'nafcy@example.com')
        services.change_status(self.marketing_app, S.REJECTED)
        page = self._page(sales_app)
        self.assertContains(page, 'Also applied for other roles')
        self.assertNotContains(page, 'Also in process for another role')
        self.assertContains(page, 'Rejected')
