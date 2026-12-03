"""Go-live sweep for the CV score cut-off (candidates/score_cutoff.py):
reject every Open Applications candidate already scored below their role's
cut-off (default 40).

Dry run by default - lists who would be rejected, per role, and changes
nothing. Run again with --apply to reject them (no email).

    python manage.py apply_score_cutoff              # preview
    python manage.py apply_score_cutoff --apply      # reject
    python manage.py apply_score_cutoff --job 12     # one role only
"""
from django.core.management.base import BaseCommand

from jobs.models import Job

from candidates import score_cutoff
from candidates.views import GENERAL_APPLICATION


class Command(BaseCommand):
    help = 'Reject Open Applications scored below their role\'s CV score cut-off (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Actually reject them (default: preview only).')
        parser.add_argument('--job', type=int, help='Only this vacancy (Job id).')

    def handle(self, *args, apply=False, job=None, **options):
        jobs = Job.objects.exclude(title__iexact=GENERAL_APPLICATION).order_by('title')
        if job:
            jobs = jobs.filter(pk=job)
        total = 0
        for vacancy in jobs:
            cutoff = score_cutoff.cutoff_for(vacancy)
            below = list(score_cutoff.below_cutoff(vacancy, cutoff))
            if not below:
                continue
            self.stdout.write(f'{vacancy.title} (cut-off {cutoff}): {len(below)}')
            for candidate in below:
                self.stdout.write(f'  {candidate.candidate_code} {candidate.full_name} - score {candidate.match_score}')
                if apply:
                    total += score_cutoff.apply_cutoff(candidate)
            if not apply:
                total += len(below)
        if apply:
            self.stdout.write(self.style.SUCCESS(f'{total} candidate(s) rejected.'))
        else:
            self.stdout.write(f'{total} candidate(s) would be rejected. Run with --apply to reject them.')
