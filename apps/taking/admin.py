"""Django admin for attempts and responses."""
from django.contrib import admin

from .models import Attempt, Response


class ResponseInline(admin.TabularInline):
    model = Response
    extra = 0
    fields = ['question', 'answer', 'points_awarded', 'state', 'comment']
    readonly_fields = ['question', 'answer']


@admin.register(Attempt)
class AttemptAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'test', 'taker_name', 'status', 'percent',
        'started_at', 'finished_at', 'is_archived',
    ]
    list_filter = ['status', 'is_archived', 'started_at']
    search_fields = ['taker_name', 'taker_identifier', 'test__public_id', 'test__name']
    readonly_fields = ['token', 'question_order', 'started_at', 'finished_at']
    inlines = [ResponseInline]


@admin.register(Response)
class ResponseAdmin(admin.ModelAdmin):
    list_display = ['id', 'attempt', 'question', 'state', 'points_awarded', 'manually_scored']
    list_filter = ['state', 'manually_scored']
    search_fields = ['attempt__taker_name', 'question__prompt']
