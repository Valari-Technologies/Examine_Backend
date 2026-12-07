"""Take-test URLs.

Split in two on purpose. ``/t/<public_id>/`` is the test's public face, keyed
by the id in the URL. ``/attempt/`` needs no id at all, because the attempt
token in the header already names exactly one attempt — putting the id in the
path as well would invite someone to change it.
"""
from django.urls import path

from apps.quizzes.views import PublicTestView

from .views import (
    AttemptStateView,
    ReportViolationView,
    SaveAnswerView,
    StartAttemptView,
    SubmitAttemptView,
)

urlpatterns = [
    path('t/<str:public_id>/', PublicTestView.as_view(), name='public-test'),
    path('t/<str:public_id>/start/', StartAttemptView.as_view(), name='attempt-start'),

    path('attempt/', AttemptStateView.as_view(), name='attempt-state'),
    path('attempt/answer/', SaveAnswerView.as_view(), name='attempt-answer'),
    path('attempt/submit/', SubmitAttemptView.as_view(), name='attempt-submit'),
    path('attempt/violation/', ReportViolationView.as_view(), name='attempt-violation'),
]
