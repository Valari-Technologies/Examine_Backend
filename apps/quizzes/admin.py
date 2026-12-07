"""Django admin for tests and questions."""
from django.contrib import admin

from .models import Question, QuestionOption, Test


class QuestionOptionInline(admin.TabularInline):
    model = QuestionOption
    extra = 0


class QuestionInline(admin.TabularInline):
    model = Question
    extra = 0
    fields = ['order', 'type', 'prompt', 'points', 'is_graded']
    show_change_link = True


@admin.register(Test)
class TestAdmin(admin.ModelAdmin):
    list_display = ['public_id', 'name', 'status', 'owner', 'question_count', 'updated_at']
    list_filter = ['status', 'created_at']
    search_fields = ['public_id', 'name', 'owner__email']
    readonly_fields = ['public_id', 'admin_password', 'created_at', 'updated_at', 'published_at']
    inlines = [QuestionInline]

    @admin.display(description='Questions')
    def question_count(self, test):
        return test.questions.count()


@admin.register(Question)
class QuestionAdmin(admin.ModelAdmin):
    list_display = ['__str__', 'test', 'type', 'points', 'is_graded', 'order']
    list_filter = ['type', 'is_graded']
    search_fields = ['prompt', 'test__public_id', 'test__name']
    inlines = [QuestionOptionInline]
