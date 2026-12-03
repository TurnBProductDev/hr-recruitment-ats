# CV score cut-off auto-reject + bulk move Rejected to Open — design

Date: 2026-12-03. Status: awaiting approval.

## Why

Two items still open on HR's ATS Suggestions tracker:

1. **Bulk move rejected candidates to Open Applications.** HR can reopen a
   rejected candidate one at a time from the candidate page, but there is no
   bulk version. The Rejected tab's bulk bar only offers Delete.
2. **Auto-reject CVs below a CV score cut-off.** HR wants weak CVs out of
   Open Applications without screening each one by hand. The cut-off is
   per role, editable by HR, and defaults to 40 (the floor of HR's
   "Consider" band; below 40 is "Unfit").

## Goals

- Rejected tab: tick several candidates and move them to Open Applications
  in one action, with a required remark.
- Each role has a CV score cut-off, default 40, shown and editable on the
  Scoring Criteria page.
- An Open Applications candidate whose CV Score is below their role's
  cut-off is rejected automatically:
  - when they are scored (auto-score on arrival, Score button, Rescore This
    Role, the profile page's Re-score);
  - when HR saves a new cut-off for the role (immediately, for everyone in
    Open Applications on that role already scored below it);
  - once at go-live, for today's Open Applications below 40 (one-off
    command, see Rollout).

## Non-goals

- No email to the candidate on an auto-reject (same as the duplicate rule).
- Lowering a cut-off does not bring anyone back. HR uses the new bulk move.
- No change to scoring itself, the score bands or the AI prompt.

## Anti-goals (would make this a failure even if it works)

- Rejecting anyone HR has already moved past Open Applications (Qualified,
  rounds, holds, Final Selection). Only status Open is ever touched.
- Re-rejecting a candidate HR deliberately moved back to Open after an
  auto-reject.
- Rejecting an unscored or failed-to-score candidate (no score, no reject).
- Touching live data at go-live without HR seeing who is affected first.

## Approaches considered (go-live sweep)

- **(a) One-off management command, run after deploy — chosen.** Dry run
  lists who would be rejected per role; the real run happens only after the
  owner has seen the list. Preview before changing live data.
- (b) Data migration that rejects on deploy. Nothing to remember, but no
  preview, and mistakes are found only afterwards.
- (c) No sweep; HR presses Save on each role. HR in control, but tedious
  and easy to leave half-done.

The rest has one sensible shape: the cut-off lives with the role's existing
Scoring Criteria row, and one shared "apply cut-off" function is called
from scoring and from the save.

## Design

### Bulk move Rejected → Open

- Rejected tab bulk bar gets a **Move to Open Applications** action (same
  remark-required popup as the other bulk actions).
- New bulk view (the existing `CandidateBulkStatusActionView` deliberately
  skips Rejected, so it is not reused as-is): takes only candidates whose
  status is Rejected, moves them to Open via `services.change_status`, one
  history entry each, remark required.
- Blacklist-locked candidates (`services.locked_by_blacklist`) are skipped
  and counted in the result message, matching the single Reopen.
- Same access as other bulk actions: HR Admin, Recruiter, Hiring Manager.

### Cut-off

- New field `ScoringCriteria.reject_below` (small positive integer,
  default 40, 0–100). 0 means "off" for that role.
- Scoring Criteria page: a "Auto-reject below CV Score" number box next to
  the criteria, saved with the same Save button. If the number changes, the
  page first shows how many Open candidates on that role would be rejected
  ("This will reject 12 open candidates scored below 50") and asks to
  confirm.
- One function, `apply_cutoff(candidate)` / `apply_cutoff_for_job(job)`,
  rejects a candidate when all hold:
  - status is Open;
  - has a CV Score, and it is below the role's `reject_below`;
  - role is not General Application;
  - not previously auto-rejected by the cut-off and then moved back by HR
    (checked from status history: an earlier rejection done by
    "Score Check").
- The rejection: status Rejected, reject reason **CV Score Below Cut-off**
  (new system reason, like Duplicate Application), done by "Score Check",
  remark "Auto-rejected: CV Score 32 is below the 40 cut-off for this role."
  No email.
- Called from `scoring.score_one` after a successful score, and from the
  Scoring Criteria save when the number changes.
- Reports' Rejections view and the Rejected tab's Reject Reason filter pick
  up the new reason automatically (it is in the reason list).

### Rollout

1. Deploy (migration adds the field with default 40 for every role).
2. Owner runs the command in dry-run mode: lists, per role, every Open
   candidate below 40 with name, code and score. Nothing changes.
3. Owner reviews the list; on their OK the command runs for real.

The command runs SQL inside `hr_recruitment` only (no Azure resource is
created). It is run against live data, so step 3 waits for the owner.

## Left to the builder

- Exact wording and placement on the page and bulk bar, following the
  existing styles.
- Tests on SQLite (`DB_ENGINE=sqlite python manage.py test`), covering the
  anti-goals above.
