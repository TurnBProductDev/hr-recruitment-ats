# CV Score Cut-off + Bulk Reopen Rejected — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Per-role CV score cut-off (default 40) that auto-rejects Open Applications scored below it, plus a bulk "Move to Open Applications" on the Rejected tab.

**Architecture:** A new `candidates/score_cutoff.py` owns the rule (who qualifies, the rejection itself, per-job sweep). It is called from `scoring.score_one`, the Scoring Criteria save, and a one-off `apply_score_cutoff` command. The bulk reopen is a new view beside the existing bulk views.

**Tech Stack:** Django, existing `services.change_status`, Bootstrap/jQuery templates.

**Spec:** `docs/superpowers/specs/2026-12-03-score-cutoff-and-bulk-reopen-design.md`

## Global Constraints

- Tests run on SQLite only: `DB_ENGINE=sqlite python manage.py test ...`. Never run `manage.py test` without it (AZURE_COST_RULES.md).
- Default cut-off: **40**. Range 0–100. **0 = off** for that role.
- Auto-reject touches status **Open** only; never General Application; never unscored.
- Reject reason code `SCORE_CUTOFF`, label **"CV Score Below Cut-off"** (system-only, not HR-selectable).
- Done by: **"Score Check"**. Remark: `Auto-rejected: CV Score {score} is below the {cutoff} cut-off for this role.`
- No email to the candidate.
- A candidate with any earlier Rejected history row done by "Score Check" is never auto-rejected again.

## Review Focus

1. Score exactly equal to the cut-off (40 with cut-off 40) → **not** rejected (strictly below).
2. HR moves an auto-rejected candidate back to Open, then Rescore This Role → stays Open.
3. Cut-off saved with an invalid value (blank, "abc", 150, -5) → error message, nothing saved, nobody rejected.
4. Bulk reopen with a mix of Rejected, blacklist-locked and non-Rejected ids → only plain Rejected move; message counts skipped.
5. Score fails (match_state ERROR, score None) → no rejection.

---

### Task 1: Cut-off field, reject reason, and the rule module

**Files:**
- Modify: `candidates/models.py` (`ScoringCriteria`: add `reject_below`)
- Create: `candidates/migrations/0031_scoringcriteria_reject_below.py` (via makemigrations)
- Modify: `candidates/reject_reasons.py` (add `SCORE_CUTOFF` to `SYSTEM_CHOICES`)
- Create: `candidates/score_cutoff.py`
- Test: `candidates/test_score_cutoff.py`

**Interfaces — Produces:**
- `ScoringCriteria.reject_below: PositiveSmallIntegerField(default=40)`; `DEFAULT_REJECT_BELOW = 40` in models.
- `reject_reasons.SCORE_CUTOFF = 'SCORE_CUTOFF'`
- `score_cutoff.PERFORMED_BY = 'Score Check'`
- `score_cutoff.cutoff_for(job) -> int` — the role's `reject_below` (40 if no criteria row; does not create one).
- `score_cutoff.qualifies(candidate, cutoff: int) -> bool`
- `score_cutoff.apply_cutoff(candidate) -> bool` — rejects if qualifies; True if rejected.
- `score_cutoff.below_cutoff(job, cutoff: int) -> QuerySet[Candidate]` — Open, scored < cutoff, not previously cut-off-rejected, on `job`. Empty when cutoff is 0 or job is General Application.
- `score_cutoff.apply_cutoff_for_job(job, cutoff: int | None = None) -> int` — rejects every `below_cutoff`; returns count.

- [ ] **Step 1: Write failing tests** in `candidates/test_score_cutoff.py` (`ScoreCutoffTests(TestCase)`), building a Job + Open candidates with `match_score` set:
  - `test_open_below_cutoff_is_rejected`: score 39, default → `apply_cutoff` True; status REJECTED; last history `performed_by == 'Score Check'`, `reject_reason == 'SCORE_CUTOFF'`, remarks contains `"CV Score 39 is below the 40 cut-off"`.
  - `test_equal_to_cutoff_is_kept`: score 40 → False, still OPEN.
  - `test_unscored_is_kept`: score None → False.
  - `test_not_open_is_kept`: status SHORTLISTED, score 10 → False.
  - `test_general_application_is_kept`.
  - `test_zero_cutoff_is_off`: criteria `reject_below=0`, score 5 → False.
  - `test_per_role_cutoff`: criteria `reject_below=60`, score 55 → True.
  - `test_reopened_after_cutoff_not_rejected_again`: apply → rejected; `change_status(c, OPEN)`; apply again → False, OPEN.
  - `test_apply_for_job_counts`: scores 20, 45, 70 with cutoff 50 → returns 2.
  - `test_label`: `reject_reasons.label('SCORE_CUTOFF') == 'CV Score Below Cut-off'` and `'SCORE_CUTOFF' not in reject_reasons.SELECTABLE`.
- [ ] **Step 2: Run** `DB_ENGINE=sqlite python manage.py test candidates.test_score_cutoff` → FAIL (module missing).
- [ ] **Step 3: Implement** field + `makemigrations candidates -n scoringcriteria_reject_below`, reason, and `score_cutoff.py`. The rejection goes through `services.change_status(candidate, STATUS.REJECTED, remarks=..., performed_by=PERFORMED_BY, reject_reason=SCORE_CUTOFF)`. "Previously cut-off-rejected" = `candidate.status_history.filter(new_status=REJECTED, performed_by=PERFORMED_BY).exists()` (use the actual related name/field names on `CandidateStatusHistory`).
- [ ] **Step 4: Run** the same command → PASS.
- [ ] **Step 5: Commit** `feat: per-role CV score cut-off rule (default 40)`.

### Task 2: Apply the cut-off whenever an Open candidate is scored

**Files:** Modify `candidates/scoring.py` (`score_one`); Test: `candidates/test_score_cutoff.py`

**Consumes:** `score_cutoff.apply_cutoff(candidate) -> bool`.

- [ ] **Step 1: Write failing tests** (`ScoreOneCutoffTests`), patching `match_scoring.score_candidate` to return `{'score': N, ...}` and `profile_extraction.apply_missing_fields` to no-op:
  - `test_score_one_rejects_low_open`: N=30 → candidate REJECTED, `match_score == 30`.
  - `test_score_one_keeps_high_open`: N=80 → OPEN.
  - `test_score_one_error_does_not_reject`: `score_candidate` raises `ScoreError` → OPEN, match_state ERROR.
  - `test_score_one_never_rejects_active_pool`: SHORTLISTED, N=10 → SHORTLISTED.
- [ ] **Step 2: Run** → FAIL on the first test.
- [ ] **Step 3: Implement**: after the save in `score_one`, when `match_state == DONE`, call `apply_cutoff(candidate)` inside try/except (log, never raise — scoring must never break).
- [ ] **Step 4: Run** `DB_ENGINE=sqlite python manage.py test candidates` → PASS (whole app, catches regressions in existing scoring tests).
- [ ] **Step 5: Commit** `feat: auto-reject Open candidates scored below the role cut-off`.

### Task 3: Cut-off on the Scoring Criteria page

**Files:** Modify `candidates/views.py` (`ScoringCriteriaView`), `candidates/templates/candidates/scoring_criteria.html`, `chatbot/help.py` (one line in the guide); Test: `candidates/test_score_cutoff.py`

**Consumes:** `score_cutoff.below_cutoff`, `score_cutoff.apply_cutoff_for_job`, `ScoringCriteria.reject_below`.

**Behaviour:** The criteria form gets a number input `reject_below` (min 0, max 100, step 1) labelled "Auto-reject below CV Score", help text "Open Applications scored below this are rejected automatically (no email). 0 turns it off." Save posts both fields.
- GET with `?job=X&preview=N` returns JSON `{"count": n}` = `below_cutoff(job, N).count()` (for the confirm). On submit, if the number changed, JS fetches the preview and, when count > 0, `confirm("This will reject {n} open candidate(s) scored below {N} for {job}. Continue?")`; cancel aborts.
- POST: invalid number (not an int 0–100) → `messages.error("Cut-off must be a whole number from 0 to 100.")`, nothing saved. If valid and changed, save, then `apply_cutoff_for_job(job)`; success message appends `" {n} open candidate(s) below {N} were rejected."` when n > 0.

- [ ] **Step 1: Write failing tests** (`ScoringCriteriaCutoffViewTests`, HR Admin user logged in, following `ScoringCriteriaViewTests` in `candidates/tests.py` for setup):
  - `test_page_shows_default_40`: GET `?job=` → response contains `name="reject_below"` and `value="40"`.
  - `test_save_new_cutoff_rejects_open_below`: Open scores 45, 55; POST `reject_below=50` → criteria 50; the 45 REJECTED, 55 OPEN.
  - `test_save_unchanged_cutoff_rejects_nobody`: score 30 Open with cutoff already 40 (candidate created after), POST `reject_below=40` → still OPEN (only a change triggers the sweep).
  - `test_invalid_cutoff_rejected`: for each of `''`, `'abc'`, `'150'`, `'-5'` → criteria stays 40, nobody rejected.
  - `test_preview_count`: GET `?job=X&preview=50` → JSON `{"count": 1}`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** view, template, JS confirm, and the help line in `chatbot/help.py` near the Scoring Criteria entry.
- [ ] **Step 4: Run** `DB_ENGINE=sqlite python manage.py test candidates chatbot` → PASS.
- [ ] **Step 5: Commit** `feat: edit the CV score cut-off per role on Scoring Criteria`.

### Task 4: Bulk move Rejected → Open Applications

**Files:** Modify `candidates/views.py` (new `CandidateBulkReopenRejectedView`), `candidates/urls.py` (`hr/candidates/reopen-rejected/`, name `candidate_bulk_reopen_rejected`), `candidates/templates/candidates/repository.html` (bulk bar); Test: `candidates/test_score_cutoff.py`

**Behaviour:** POST `ids`, `reason` (required → `REMARKS_REQUIRED` error, nothing moved). Moves only status REJECTED and not `services.locked_by_blacklist`; each via `services.change_status(c, STATUS.OPEN, user=..., remarks=reason, performed_by=_performed_by(request))`. Message: `"{n} candidate(s) moved to Open Applications."` plus `" {k} left unchanged (not Rejected, or locked by a blacklisted email)."` when k > 0. Redirect like the other bulk views. Access: HR Admin, Recruiter, Hiring Manager. Template: on `tab == 'rejected'`, a `bulk-act` button "Move to Open Applications" (`data-require="1"`, `data-title="Move the selected candidates to Open Applications"`) in the bulk bar, visible (not hidden in More).

- [ ] **Step 1: Write failing tests** (`BulkReopenRejectedTests`):
  - `test_moves_rejected_to_open`: two Rejected → both OPEN; history remark = reason.
  - `test_requires_remarks`: empty reason → both stay REJECTED.
  - `test_skips_locked_and_non_rejected`: one Rejected, one blacklist-locked (email blacklisted on another record), one SHORTLISTED → only the first moves; message contains `"2 left unchanged"`.
  - `test_interviewer_forbidden`: Interviewer user → 403/redirect, nothing moved (match how other bulk views deny).
  - `test_button_on_rejected_tab_only`: repository `?tab=rejected` contains `candidate_bulk_reopen_rejected` URL; `?tab=open` does not.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `DB_ENGINE=sqlite python manage.py test candidates` → PASS.
- [ ] **Step 5: Commit** `feat: bulk move Rejected candidates back to Open Applications`.

### Task 5: One-off go-live command

**Files:** Create `candidates/management/commands/apply_score_cutoff.py`; Test: `candidates/test_score_cutoff.py`

**Consumes:** `score_cutoff.below_cutoff`, `score_cutoff.cutoff_for`, `score_cutoff.apply_cutoff`.

**Behaviour:** Default is a **dry run**: for every Job except General Application, list `below_cutoff(job, cutoff_for(job))` as `"{job.title} (cut-off {N}): {code} {name} - score {s}"`, then a total line `"{t} candidate(s) would be rejected. Run with --apply to reject them."`. `--apply` rejects them via `apply_cutoff` and prints `"{t} candidate(s) rejected."`. Optional `--job <id>` to limit to one role.

- [ ] **Step 1: Write failing tests** (`ApplyScoreCutoffCommandTests`, `call_command` with `stdout=StringIO()`):
  - `test_dry_run_changes_nothing`: score 30 Open → output contains `"1 candidate(s) would be rejected"`; still OPEN.
  - `test_apply_rejects`: `--apply` → REJECTED, output `"1 candidate(s) rejected."`.
  - `test_respects_per_role_cutoff_and_skips_shortlisted`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** full suite `DB_ENGINE=sqlite python manage.py test` → PASS.
- [ ] **Step 5: Commit** `feat: apply_score_cutoff command for the go-live sweep`.

### After the plan (owner-gated, not part of the build)

Deploy (push to main triggers deploy.yml) only when the owner asks. Then run `apply_score_cutoff` (dry run) against live, show the owner the list, and run `--apply` only on their OK.
