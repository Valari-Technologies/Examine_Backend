"""Serializers for taking a test and for reading the results."""
from rest_framework import serializers

from apps.quizzes.grading import State
from apps.quizzes.models import Question
from apps.quizzes.serializers import TakerQuestionSerializer

from .models import Attempt, Response


class StartAttemptSerializer(serializers.Serializer):
    """What the taker types before the first question."""

    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    identifier = serializers.CharField(max_length=255, required=False, allow_blank=True)
    passcode = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        test = self.context['test']
        errors = {}

        if (test.require_name or test.allowed_candidates) and not (attrs.get('name') or '').strip():
            errors['name'] = 'Enter your name.'
        if test.allowed_candidates and (attrs.get('name') or '').strip():
            if not test.roster_allows(attrs['name']):
                errors['name'] = (
                    'That name is not on the list for this exam. Type it exactly '
                    'as your examiner registered it.'
                )
        if test.require_identifier and not (attrs.get('identifier') or '').strip():
            errors['identifier'] = 'Enter your id.'

        if test.passcode:
            given = (attrs.get('passcode') or '').strip()
            # Compared as plain text because the author needs to read it back
            # off the Settings tab to tell a class what to type. It gates entry
            # to a test, not an account, and the test's own URL is the real
            # secret either way.
            if given != test.passcode:
                errors['passcode'] = 'That exam password is not correct.'

        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class AnswerSerializer(serializers.Serializer):
    """One autosaved answer."""

    question = serializers.IntegerField()
    answer = serializers.JSONField()

    def validate_answer(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('An answer must be an object.')
        return value


class TakerResponseSerializer(serializers.ModelSerializer):
    """An answer played back to the taker so a reload restores their work."""

    class Meta:
        model = Response
        fields = ['question', 'answer']


class AttemptStateSerializer(serializers.Serializer):
    """The whole in-progress attempt: questions, saved answers, time left."""

    attempt_id = serializers.IntegerField(source='id')
    status = serializers.CharField()
    tab_switch_count = serializers.IntegerField(read_only=True)
    taker_name = serializers.CharField()
    started_at = serializers.DateTimeField()
    seconds_remaining = serializers.SerializerMethodField()
    pacing = serializers.SerializerMethodField()
    questions = serializers.SerializerMethodField()
    answers = serializers.SerializerMethodField()

    def get_seconds_remaining(self, attempt):
        return attempt.seconds_remaining()

    def get_pacing(self, attempt):
        return attempt.test.pacing

    def get_questions(self, attempt):
        questions = self.context['questions']
        option_order = {
            r.question_id: r.option_order
            for r in attempt.responses.all() if r.option_order
        }
        return TakerQuestionSerializer(
            questions, many=True, context={'option_order': option_order}
        ).data

    def get_answers(self, attempt):
        return TakerResponseSerializer(attempt.responses.all(), many=True).data


# --------------------------------------------------------------------------
# Results, for the author
# --------------------------------------------------------------------------

class ResultRowSerializer(serializers.ModelSerializer):
    """One row of the results table."""

    duration_seconds = serializers.IntegerField(read_only=True)
    question_states = serializers.SerializerMethodField()
    needs_grading = serializers.SerializerMethodField()
    passed = serializers.BooleanField(read_only=True)

    class Meta:
        model = Attempt
        fields = [
            'id', 'taker_name', 'taker_identifier', 'status',
            'points_earned', 'points_possible', 'percent', 'passed',
            'started_at', 'finished_at', 'duration_seconds',
            'tags', 'is_archived', 'question_states', 'needs_grading',
        ]

    def get_question_states(self, attempt):
        """The per-question icon row, in the test's own question order.

        Keyed by question id so the frontend can line every row up against the
        same column headers even when takers were dealt different orders.
        """
        by_question = {r.question_id: r for r in attempt.responses.all()}
        rows = []
        for question in self.context['questions']:
            response = by_question.get(question.id)
            rows.append({
                'question': question.id,
                'state': response.state if response else State.NOT_SEEN,
                'points': response.points_awarded if response else None,
            })
        return rows

    def get_needs_grading(self, attempt):
        return any(r.state == State.PENDING for r in attempt.responses.all())


class ResponseDetailSerializer(serializers.ModelSerializer):
    """One answer, with its key, for the author's detail view."""

    question_prompt = serializers.CharField(source='question.prompt', read_only=True)
    question_type = serializers.CharField(source='question.type', read_only=True)
    question_order = serializers.IntegerField(source='question.order', read_only=True)
    question_points = serializers.DecimalField(
        source='question.points', max_digits=6, decimal_places=2, read_only=True
    )
    explanation = serializers.CharField(source='question.explanation', read_only=True)
    options = serializers.SerializerMethodField()
    accepted_answers = serializers.JSONField(
        source='question.accepted_answers', read_only=True
    )

    class Meta:
        model = Response
        fields = [
            'id', 'question', 'question_prompt', 'question_type', 'question_order',
            'question_points', 'answer', 'points_awarded', 'state',
            'comment', 'manually_scored', 'explanation', 'options', 'accepted_answers',
        ]
        read_only_fields = ['state', 'manually_scored']

    def get_options(self, response):
        if response.question.type not in Question.CHOICE_TYPES:
            return []
        return [
            {'id': o.id, 'text': o.text, 'is_correct': o.is_correct}
            for o in response.question.options.all()
        ]


class ScoreOverrideSerializer(serializers.Serializer):
    """A manual score change from the author's detail view."""

    response = serializers.IntegerField()
    points_awarded = serializers.DecimalField(
        max_digits=6, decimal_places=2, required=False, allow_null=True
    )
    comment = serializers.CharField(required=False, allow_blank=True)
