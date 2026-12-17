"""Future Prospects get their own hold_kind ('FUTURE').

Until now every hold taken at CV screening (hold_from_status OPEN) was listed
on Future Prospects and counted as Rejected. Now only candidates shelved on
purpose are Future Prospects; a plain Hold at CV screening goes to the
Repository's Hold tab. For candidates already on such a hold:

- moved with "Move to Future Prospects" or by closing their vacancy (a
  Hold -> Hold history row), or given a suggested role -> FUTURE;
- their vacancy is closed or archived -> FUTURE (they stay on Future
  Prospects, like candidates moved there when a vacancy closes);
- otherwise (a plain Hold on a vacancy still open) -> left as a Screening
  Hold, now on the Hold tab.
"""
from django.db import migrations, models
from django.db.models import Q


def mark_future_prospects(apps, schema_editor):
    Candidate = apps.get_model('candidates', 'Candidate')
    History = apps.get_model('candidates', 'CandidateStatusHistory')
    moved_rows = History.objects.filter(old_status='SCREENING_HOLD', new_status='SCREENING_HOLD',
                                        is_undone=False)
    held_at_screening = Candidate.objects.filter(status='SCREENING_HOLD', hold_from_status='OPEN')
    future = held_at_screening.filter(
        Q(pk__in=moved_rows.values('candidate_id'))
        | Q(suggested_role__isnull=False) | ~Q(suggested_role_text='')
        | ~Q(job__status='OPEN') | Q(job__is_archived=True))
    future.update(hold_kind='FUTURE')
    # Label the move rows themselves too, so Undo and the history read the
    # same as moves made from now on.
    moved_rows.filter(candidate__hold_kind='FUTURE').update(hold_kind='FUTURE')


def unmark(apps, schema_editor):
    Candidate = apps.get_model('candidates', 'Candidate')
    History = apps.get_model('candidates', 'CandidateStatusHistory')
    Candidate.objects.filter(hold_kind='FUTURE').update(hold_kind=None)
    History.objects.filter(hold_kind='FUTURE').update(hold_kind=None)


class Migration(migrations.Migration):

    dependencies = [
        ('candidates', '0031_scoringcriteria_reject_below'),
    ]

    operations = [
        migrations.AlterField(
            model_name='candidate',
            name='hold_kind',
            field=models.CharField(blank=True, choices=[('INTERVIEW', 'Interview Hold'), ('RESULT', 'Interview Result Hold'), ('FUTURE', 'Future Prospect')], max_length=20, null=True),
        ),
        migrations.RunPython(mark_future_prospects, unmark),
    ]
