"""One person's run at one test, and their answers.

An ``Attempt`` belongs to a test, not to a user: test takers have no accounts,
so the row carries the name and id they typed and nothing more. The ``token``
is what identifies them on subsequent requests, which is also what lets a
half-finished attempt be restored after a browser crash.

``question_order`` and ``Response.option_order`` freeze the shuffle. Without
them a reload would deal a different order and the taker would lose their place,
and the results page could not show the test as that person actually saw it.
"""
import secrets
from datetime import timedelta

from django.db import models
from django.utils import timezone

from apps.quizzes.grading import State
from apps.quizzes.models import Question, Test


def generate_attempt_token():
    return secrets.token_urlsafe(32)


class Attempt(models.Model):
    """One sitting of one test."""

    class Status(models.TextChoices):
        IN_PROGRESS = 'in_progress', 'In progress'
        SUBMITTED = 'submitted', 'Submitted'
        BLOCKED = 'blocked', 'Blocked'

    test = models.ForeignKey(Test, on_delete=models.CASCADE, related_name='attempts')

    taker_name = models.CharField(max_length=255, blank=True)
    taker_identifier = models.CharField(max_length=255, blank=True)

    # Bearer token for this attempt, held by the taker's browser. Not a
    # password: it is single-purpose, scoped to this one attempt.
    token = models.CharField(
        max_length=64, unique=True, db_index=True, default=generate_attempt_token, editable=False
    )

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.IN_PROGRESS)
    tab_switch_count = models.PositiveIntegerField(default=0)
    was_fullscreen_exit = models.BooleanField(default=False)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)

    points_earned = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    points_possible = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)

    #: Question ids in the order this taker was dealt them.
    question_order = models.JSONField(default=list, blank=True)

    #: Free-form labels, used to partition the results page.
    tags = models.JSONField(default=list, blank=True)

    is_archived = models.BooleanField(default=False)
    #: Soft delete. Trashed results are purged after 30 days.
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'attempts'
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['test', '-started_at']),
            models.Index(fields=['test', 'is_archived', 'deleted_at']),
        ]

    def __str__(self):
        return f'{self.taker_name or "anonymous"} @ {self.test.public_id}'

    @property
    def duration_seconds(self):
        if not self.finished_at:
            return None
        return int((self.finished_at - self.started_at).total_seconds())

    @property
    def needs_manual_grading(self):
        return self.responses.filter(state=State.PENDING).exists()

    @property
    def passed(self):
        """True/False against the test's pass mark, or None if it has none."""
        if self.test.passing_percent is None or self.percent is None:
            return None
        return self.percent >= self.test.passing_percent

    @property
    def expires_at(self):
        """When the time limit runs out, or None if the test is untimed."""
        if not self.test.time_limit_minutes:
            return None
        return self.started_at + timedelta(minutes=self.test.time_limit_minutes)

    @property
    def is_expired(self):
        expires = self.expires_at
        return expires is not None and timezone.now() > expires

    def seconds_remaining(self):
        expires = self.expires_at
        if expires is None:
            return None
        return max(0, int((expires - timezone.now()).total_seconds()))


class Response(models.Model):
    """One answer to one question within one attempt."""

    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name='responses')
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name='responses')

    #: Shape depends on question type — see apps.quizzes.grading.
    answer = models.JSONField(default=dict, blank=True)

    #: None means not yet scored (an essay awaiting a human).
    points_awarded = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    state = models.CharField(max_length=16, choices=State.CHOICES, default=State.NOT_SEEN)

    #: Option ids in the order this taker saw them.
    option_order = models.JSONField(default=list, blank=True)

    #: The author's note to the taker on this answer.
    comment = models.TextField(blank=True)

    #: True once a human has overridden the automatic score.
    manually_scored = models.BooleanField(default=False)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'responses'
        ordering = ['question__order', 'id']
        # One answer per question per attempt: the take-test endpoint upserts
        # on this pair every time the taker changes their mind.
        constraints = [
            models.UniqueConstraint(fields=['attempt', 'question'], name='one_response_per_question')
        ]

    def __str__(self):
        return f'{self.attempt_id}/Q{self.question_id}: {self.state}'
