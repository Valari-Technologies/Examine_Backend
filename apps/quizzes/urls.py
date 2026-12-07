"""Builder and admin URLs, all under /api/v1/tests/."""
from django.urls import path

from apps.taking.results import (
    ResultDetailView,
    ResultsBulkView,
    ResultsExportView,
    ResultsListView,
)

from .bank import AddFromBankView
from .views import (
    AdministratorDetailView,
    AdministratorsView,
    CreateTestView,
    MyTestsView,
    QuestionImportView,
    QuestionTemplateView,
    QuestionDetailView,
    QuestionListView,
    QuestionReorderView,
    TestAdminLoginView,
    TestPublishView,
    TestSettingsView,
    TestWarningsView,
)

urlpatterns = [
    path('', CreateTestView.as_view(), name='test-create'),
    # Before the <public_id> routes, so "mine" is never read as a test id.
    path('mine/', MyTestsView.as_view(), name='test-mine'),

    path('<str:public_id>/admin/', TestAdminLoginView.as_view(), name='test-admin-login'),
    path('<str:public_id>/', TestSettingsView.as_view(), name='test-settings'),
    path('<str:public_id>/publish/', TestPublishView.as_view(), name='test-publish'),
    path('<str:public_id>/warnings/', TestWarningsView.as_view(), name='test-warnings'),
    path('<str:public_id>/administrators/', AdministratorsView.as_view(), name='test-administrators'),
    path(
        '<str:public_id>/administrators/<int:user_id>/',
        AdministratorDetailView.as_view(),
        name='test-administrator-detail',
    ),

    path('<str:public_id>/questions/', QuestionListView.as_view(), name='question-list'),
    path('<str:public_id>/questions/reorder/', QuestionReorderView.as_view(), name='question-reorder'),
    # Before <int:pk>, so "template" and "import" are never read as an id.
    path('<str:public_id>/questions/template/', QuestionTemplateView.as_view(), name='question-template'),
    path('<str:public_id>/questions/import/', QuestionImportView.as_view(), name='question-import'),
    path('<str:public_id>/questions/from-bank/', AddFromBankView.as_view(), name='question-from-bank'),
    path('<str:public_id>/questions/<int:pk>/', QuestionDetailView.as_view(), name='question-detail'),

    path('<str:public_id>/results/', ResultsListView.as_view(), name='results-list'),
    path('<str:public_id>/results/bulk/', ResultsBulkView.as_view(), name='results-bulk'),
    path('<str:public_id>/results/export/', ResultsExportView.as_view(), name='results-export'),
    path('<str:public_id>/results/<int:pk>/', ResultDetailView.as_view(), name='results-detail'),
]
