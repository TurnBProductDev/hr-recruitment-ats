from django.urls import path

from . import views
from .models import Candidate

STATUS = Candidate.Status

urlpatterns = [
    # Public
    path('careers/<str:job_code>/apply/', views.ApplicationCreateView.as_view(), name='application_create'),
    path('careers/thank-you/<str:candidate_code>/', views.ApplicationThankYouView.as_view(), name='application_thank_you'),

    # HR admin: Candidate Repository
    path('hr/candidates/', views.CandidateRepositoryListView.as_view(), name='candidate_repository'),
    path('hr/candidates/export/', views.CandidateRepositoryExportView.as_view(), name='candidate_repository_export'),
    path('hr/candidates/all/', views.AllCandidatesListView.as_view(), name='candidate_all'),
    path('hr/candidates/all/export/', views.AllCandidatesExportView.as_view(), name='candidate_all_export'),
    path('hr/candidates/general-applications/', views.GeneralApplicationsListView.as_view(),
         name='candidate_general_applications'),
    path('hr/candidates/general-applications/export/', views.GeneralApplicationsExportView.as_view(),
         name='candidate_general_applications_export'),
    path('hr/candidates/general-applications/bulk-map/', views.CandidateBulkMapView.as_view(),
         name='candidate_bulk_map'),
    path('hr/candidates/future-prospects/', views.FutureProspectsListView.as_view(),
         name='candidate_future_prospects'),
    path('hr/candidates/future-prospects/export/', views.FutureProspectsExportView.as_view(),
         name='candidate_future_prospects_export'),
    path('hr/candidates/delete-selected/', views.CandidateBulkDeleteView.as_view(),
         name='candidate_bulk_delete'),
    path('hr/candidates/reject-selected/', views.CandidateBulkRejectView.as_view(),
         name='candidate_bulk_reject'),
    path('hr/candidates/shortlist-selected/', views.CandidateBulkStatusActionView.as_view(
        target_status=STATUS.SHORTLISTED), name='candidate_bulk_shortlist'),
    path('hr/candidates/reopen-selected/', views.CandidateBulkStatusActionView.as_view(
        target_status=STATUS.OPEN), name='candidate_bulk_reopen'),
    path('hr/candidates/reopen-rejected/', views.CandidateBulkReopenRejectedView.as_view(),
         name='candidate_bulk_reopen_rejected'),
    path('hr/candidates/hold-selected/', views.CandidateBulkStatusActionView.as_view(
        target_status=STATUS.SCREENING_HOLD), name='candidate_bulk_hold'),
    path('hr/candidates/blacklist-selected/', views.CandidateBulkBlacklistView.as_view(),
         name='candidate_bulk_blacklist'),
    path('hr/candidates/<int:pk>/', views.CandidateTimelineView.as_view(), name='candidate_timeline'),
    path('hr/candidates/<int:pk>/edit/', views.CandidateUpdateView.as_view(), name='candidate_edit'),
    path('hr/candidates/<int:pk>/cv/', views.CandidateCvView.as_view(), name='candidate_cv'),
    path('hr/candidates/<int:pk>/attachments/<int:attachment_pk>/', views.CandidateAttachmentView.as_view(),
         name='candidate_attachment'),
    path('hr/candidates/<int:pk>/change-job/', views.CandidateChangeJobView.as_view(), name='candidate_change_job'),
    path('hr/candidates/<int:pk>/change-source/', views.CandidateChangeSourceView.as_view(), name='candidate_change_source'),
    path('hr/candidates/<int:pk>/set-status/', views.CandidateSetStatusView.as_view(), name='candidate_set_status'),
    path('hr/candidates/<int:pk>/rescore/', views.CandidateRescoreView.as_view(), name='candidate_rescore'),
    path('hr/candidates/<int:pk>/rescore/status/', views.CandidateScoreStatusView.as_view(),
         name='candidate_rescore_status'),
    path('hr/candidates/<int:pk>/note/', views.AddNoteView.as_view(), name='candidate_add_note'),
    path('hr/candidates/<int:pk>/log/', views.AddCommunicationLogView.as_view(), name='candidate_add_log'),
    path('hr/candidates/<int:pk>/screening-questions/', views.CandidateScreeningQuestionsView.as_view(),
         name='candidate_screening_questions'),

    path('hr/candidates/<int:pk>/reopen/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.OPEN), name='candidate_reopen'),
    path('hr/candidates/<int:pk>/shortlist/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.SHORTLISTED), name='candidate_shortlist'),
    path('hr/candidates/<int:pk>/round1/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.ROUND1), name='candidate_round1'),
    path('hr/candidates/<int:pk>/interview/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.INTERVIEW), name='candidate_interview_stage'),
    path('hr/candidates/<int:pk>/final-selection/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.FINAL_SELECTION), name='candidate_final_selection'),
    path('hr/candidates/<int:pk>/hire/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.HIRED), name='candidate_hire'),
    path('hr/candidates/<int:pk>/reject/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.REJECTED), name='candidate_reject'),
    path('hr/candidates/<int:pk>/reject/draft/', views.CandidateRejectionDraftView.as_view(),
         name='candidate_rejection_draft'),
    path('hr/candidates/<int:pk>/reject/send/', views.CandidateSendRejectionView.as_view(),
         name='candidate_send_rejection'),
    path('hr/candidates/<int:pk>/rejection-email/', views.CandidateSendRejectionEmailView.as_view(),
         name='candidate_rejection_email'),
    path('hr/candidates/<int:pk>/blacklist/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.BLACKLISTED), name='candidate_blacklist'),
    path('hr/candidates/<int:pk>/screening-hold/', views.CandidateStatusActionView.as_view(
        target_status=STATUS.SCREENING_HOLD), name='candidate_screening_hold'),
    path('hr/candidates/<int:pk>/move-to-future/', views.CandidateMoveToFutureView.as_view(),
         name='candidate_move_to_future'),

    path('hr/candidates/<int:pk>/revert/', views.CandidateRevertLastActionView.as_view(), name='candidate_revert'),
    path('hr/candidates/<int:pk>/delete/', views.CandidateDeleteView.as_view(), name='candidate_delete'),

    path('hr/candidates/bulk-upload/', views.BulkUploadCVView.as_view(), name='candidate_bulk_upload'),
    path('hr/candidates/bulk-upload/<int:pk>/', views.BulkUploadProgressView.as_view(),
         name='candidate_bulk_progress'),
    path('hr/candidates/bulk-upload/<int:pk>/status/', views.BulkUploadStatusView.as_view(),
         name='candidate_bulk_status'),
    path('hr/candidates/bulk-upload/<int:pk>/retry/', views.BulkUploadRetryView.as_view(),
         name='candidate_bulk_retry'),

    path('hr/candidates/score/', views.ScoreCandidatesView.as_view(), name='candidate_score'),
    path('hr/candidates/score/<int:job_id>/run/', views.ScoreCandidatesRunView.as_view(),
         name='candidate_score_run'),
    path('hr/candidates/score/<int:job_id>/progress/', views.ScoreCandidatesProgressView.as_view(),
         name='candidate_score_progress'),
    path('hr/candidates/score/<int:job_id>/status/', views.ScoreCandidatesStatusView.as_view(),
         name='candidate_score_status'),

    path('hr/candidates/scoring-criteria/', views.ScoringCriteriaView.as_view(), name='scoring_criteria'),
    path('hr/candidates/scoring-criteria/<int:job_id>/rescore/', views.ScoringCriteriaRescoreView.as_view(),
         name='scoring_criteria_rescore'),

    # Machine-to-machine: called by a Logic App (X-Api-Key auth, not a
    # session) - see CVExtractAPIView and logic_apps/README.md.
    path('api/cv/extract/', views.CVExtractAPIView.as_view(), name='cv_extract_api'),
]
