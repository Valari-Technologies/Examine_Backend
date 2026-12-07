"""Root URL configuration."""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def root_view(request):
    return JsonResponse({
        'status': 'running',
        'service': 'Examine — backend API',
        'api': '/api/v1/',
        'health': '/api/v1/auth/health/',
        'admin': '/admin/',
    })


urlpatterns = [
    path('', root_view),
    path('admin/', admin.site.urls),

    # Author accounts (optional: a test needs none)
    path('api/v1/auth/', include('apps.authentication.urls')),

    # Building and administering tests
    path('api/v1/tests/', include('apps.quizzes.urls')),
    path('api/v1/bank/', include('apps.quizzes.bank_urls')),

    # Taking a test
    path('api/v1/', include('apps.taking.urls')),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
