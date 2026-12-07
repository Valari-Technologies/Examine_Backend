"""Author account URLs."""
from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from .views import HealthView, LoginView, MeView, RegisterView

urlpatterns = [
    path('register/', RegisterView.as_view(), name='author-register'),
    path('login/', LoginView.as_view(), name='author-login'),
    path('refresh/', TokenRefreshView.as_view(), name='token-refresh'),
    path('me/', MeView.as_view(), name='author-me'),
    path('health/', HealthView.as_view(), name='health'),
]
