from django.urls import path

from . import views

urlpatterns = [
    path('hr/chatbot/ask/', views.AskView.as_view(), name='chatbot_ask'),
    path('hr/chatbot/action/', views.ConfirmActionView.as_view(), name='chatbot_confirm_action'),
    path('hr/ai/tidy-remarks/', views.TidyRemarksView.as_view(), name='tidy_remarks'),
]
