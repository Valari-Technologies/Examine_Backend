"""Question bank URLs, all under /api/v1/bank/."""
from django.urls import path

from .bank import (
    BankQuestionDetailView,
    BankQuestionListView,
    ChapterDetailView,
    ChapterListView,
    SubjectDetailView,
    SubjectListView,
)

urlpatterns = [
    path('subjects/', SubjectListView.as_view(), name='bank-subjects'),
    path('subjects/<int:pk>/', SubjectDetailView.as_view(), name='bank-subject'),
    path('subjects/<int:pk>/chapters/', ChapterListView.as_view(), name='bank-chapters'),
    path('chapters/<int:pk>/', ChapterDetailView.as_view(), name='bank-chapter'),
    path('chapters/<int:pk>/questions/', BankQuestionListView.as_view(), name='bank-questions'),
    path('questions/<int:pk>/', BankQuestionDetailView.as_view(), name='bank-question'),
]
