"""Taking a test: start, answer, submit.

None of these endpoints authenticates a person. They authenticate an *attempt*,
via the token issued at the start, which is the only thing a test taker ever
holds. The three rules that follow from that:

* The attempt token is the sole way to reach an attempt, so a taker can never
  read anybody else's.
* Questions go out through the taker serializer, never the author's, so no
  answer key crosses the wire.
* The time limit is checked server-side on submit. A client clock is a
  suggestion, not a constraint.
"""
import random

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response as ApiResponse
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.quizzes.auth import manages_test
from apps.quizzes.grading import State, grade, score_attempt
from apps.quizzes.models import Question, Test

from .models import Attempt, Response
from .serializers import (
    AnswerSerializer,
    AttemptStateSerializer,
    StartAttemptSerializer,
)


def deliver_questions(test, attempt):
    """The questions for this attempt, in this attempt's frozen order.

    On the first call the order is decided (shuffled if the test says so) and
    written to the attempt; afterwards it is replayed. Freezing it is what makes
    a reload — or a browser crash — resumable rather than a reshuffle.
    """
    questions = list(test.questions.prefetch_related('options'))

    # Free tests deliver only the first N questions rather than refusing to run,
    # so a test that grew past the cap still works. TestWarningsView tells the
    # author this is happening.
    limit = test.question_limit
    if limit is not None:
        questions = questions[:limit]

    if attempt.question_order:
        position = {qid: i for i, qid in enumerate(attempt.question_order)}
        # Questions added after this attempt started sort to the end; they are
        # recorded NOT_SEEN rather than sprung on the taker mid-test.
        known = [q for q in questions if q.id in position]
        known.sort(key=lambda q: position[q.id])
        return known

    if test.shuffle_questions:
        random.shuffle(questions)

    attempt.question_order = [q.id for q in questions]
    attempt.save(update_fields=['question_order'])
    return questions


def seed_responses(attempt, questions):
    """Create the blank response rows, freezing each question's option order."""
    rows = []
    for question in questions:
        option_ids = [o.id for o in question.options.all()]
        if attempt.test.shuffle_options and option_ids:
            random.shuffle(option_ids)
        rows.append(Response(
            attempt=attempt,
            question=question,
            answer={},
            state=State.BLANK,
            option_order=option_ids,
        ))
    Response.objects.bulk_create(rows, ignore_conflicts=True)


def get_attempt_or_403(request):
    """The attempt named by the X-Attempt-Token header."""
    token = request.META.get('HTTP_X_ATTEMPT_TOKEN', '')
    if not token:
        return None
    return (
        Attempt.objects
        .select_related('test')
        .filter(token=token, deleted_at__isnull=True)
        .first()
    )


def candidate_cap_refusal(test, identifier, name):
    """Why this person may not start, under the candidate cap, or None.

    Someone who already holds a place is never refused here: the cap limits how
    many people sit the exam, not how often each of them does, which is
    max_attempts' job. Only a newcomer to a full exam is turned away.
    """
    if not test.max_candidates:
        return None

    seen = test.candidates_seen()
    newcomer = Test.candidate_key(identifier, name)
    # An anonymous key carries no attempt id yet, so it can never match a seen
    # one — correctly, since an unidentified person is always a newcomer.
    if newcomer in seen:
        return None

    if len(seen) >= test.max_candidates:
        return (
            f'This exam is full: it is limited to {test.max_candidates} '
            f'candidate{"s" if test.max_candidates != 1 else ""}, and every place '
            f'has been taken. If you think you should have a place, contact '
            f'whoever sent you the link.'
        )
    return None


class StartAttemptView(APIView):
    """Begin a test. Returns an attempt token plus the first delivery."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'attempt_start'

    @transaction.atomic
    def post(self, request, public_id):
        # Locked for the length of this transaction. Two candidates arriving at
        # the last free place would otherwise both count the same room, both
        # see one place left, and both get in. Starts on one exam queue behind
        # each other for a few milliseconds; starts on other exams are not
        # affected. (SQLite ignores the lock; it serialises writes anyway.)
        test = get_object_or_404(Test.objects.select_for_update(), public_id=public_id)

        if manages_test(request, test):
            return ApiResponse(
                {'detail': 'You manage this exam, so you cannot take it. '
                           'Use Preview to see it as a candidate would.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        is_open, reason = test.availability()
        if not is_open:
            return ApiResponse({'detail': reason}, status=status.HTTP_403_FORBIDDEN)

        serializer = StartAttemptSerializer(data=request.data, context={'test': test})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        name = (data.get('name') or '').strip()
        identifier = (data.get('identifier') or '').strip()

        # Attempt limits are per identity, and the only identity a taker has is
        # what they typed. An id is the stronger of the two when the author asks
        # for one, so prefer it; with neither, the limit cannot be enforced at
        # all and the response cap is the only backstop.
        if test.max_attempts:
            previous = test.attempts.filter(
                status=Attempt.Status.SUBMITTED, is_archived=False, deleted_at__isnull=True
            )
            if identifier:
                previous = previous.filter(taker_identifier__iexact=identifier)
            elif name:
                previous = previous.filter(taker_name__iexact=name)
            else:
                previous = previous.none()

            if previous.count() >= test.max_attempts:
                return ApiResponse(
                    {'detail': f'You have already taken this test {test.max_attempts} '
                               f'time{"s" if test.max_attempts > 1 else ""}.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        refusal = candidate_cap_refusal(test, identifier, name)
        if refusal:
            return ApiResponse({'detail': refusal}, status=status.HTTP_403_FORBIDDEN)

        attempt = Attempt.objects.create(
            test=test, taker_name=name, taker_identifier=identifier
        )
        questions = deliver_questions(test, attempt)
        seed_responses(attempt, questions)

        attempt.refresh_from_db()
        payload = AttemptStateSerializer(attempt, context={'questions': questions}).data
        payload['attempt_token'] = attempt.token
        return ApiResponse(payload, status=status.HTTP_201_CREATED)


class AttemptStateView(APIView):
    """Resume an attempt. This is what makes a browser crash survivable."""

    permission_classes = [AllowAny]

    def get(self, request):
        attempt = get_attempt_or_403(request)
        if attempt is None:
            return ApiResponse(
                {'detail': 'No attempt token.'}, status=status.HTTP_401_UNAUTHORIZED
            )

        if attempt.status == Attempt.Status.SUBMITTED:
            return ApiResponse(
                {'detail': 'This attempt has already been submitted.',
                 'status': attempt.status},
                status=status.HTTP_409_CONFLICT,
            )

        questions = deliver_questions(attempt.test, attempt)
        return ApiResponse(
            AttemptStateSerializer(attempt, context={'questions': questions}).data
        )


class ReportViolationView(APIView):
    """Record basic browser-integrity violations for an attempt."""

    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request):
        attempt = get_attempt_or_403(request)
        if attempt is None:
            return ApiResponse(
                {'detail': 'No attempt token.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if attempt.status in (Attempt.Status.SUBMITTED, Attempt.Status.BLOCKED):
            return ApiResponse({
                'blocked': attempt.status == Attempt.Status.BLOCKED,
                'tab_switch_count': attempt.tab_switch_count,
                'status': attempt.status,
            })

        kind = request.data.get('kind')
        if kind == 'tab_switch':
            attempt.tab_switch_count += 1
            if attempt.tab_switch_count >= 3:
                attempt.status = Attempt.Status.BLOCKED
            attempt.save(update_fields=['tab_switch_count', 'status'])
        elif kind == 'fullscreen_exit':
            attempt.was_fullscreen_exit = True
            attempt.save(update_fields=['was_fullscreen_exit'])
        else:
            return ApiResponse(
                {'detail': 'Unknown violation type.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return ApiResponse({
            'blocked': attempt.status == Attempt.Status.BLOCKED,
            'tab_switch_count': attempt.tab_switch_count,
            'status': attempt.status,
        })


class SaveAnswerView(APIView):
    """Autosave one answer. Called as the taker works.

    Answers are stored raw and graded on submit, not here: grading on every
    keystroke would be wasted work, and it would let a taker infer the key by
    watching for a state change.
    """

    permission_classes = [AllowAny]

    def post(self, request):
        attempt = get_attempt_or_403(request)
        if attempt is None:
            return ApiResponse(
                {'detail': 'No attempt token.'}, status=status.HTTP_401_UNAUTHORIZED
            )
        if attempt.status == Attempt.Status.SUBMITTED:
            return ApiResponse(
                {'detail': 'This attempt has already been submitted.'},
                status=status.HTTP_409_CONFLICT,
            )
        if attempt.status == Attempt.Status.BLOCKED:
            return ApiResponse(
                {'detail': 'This attempt was blocked after too many exam violations.'},
                status=status.HTTP_423_LOCKED,
            )
        if attempt.is_expired:
            return ApiResponse(
                {'detail': 'Your time has run out.', 'expired': True},
                status=status.HTTP_409_CONFLICT,
            )

        serializer = AnswerSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        question = get_object_or_404(
            Question, pk=serializer.validated_data['question'], test=attempt.test
        )
        response, _ = Response.objects.get_or_create(
            attempt=attempt, question=question, defaults={'state': State.BLANK}
        )
        response.answer = serializer.validated_data['answer']
        response.save(update_fields=['answer', 'updated_at'])

        return ApiResponse({'saved': True, 'question': question.id})


class SubmitAttemptView(APIView):
    """Grade and finish. Returns exactly what the test's settings permit."""

    permission_classes = [AllowAny]

    @transaction.atomic
    def post(self, request):
        attempt = get_attempt_or_403(request)
        if attempt is None:
            return ApiResponse(
                {'detail': 'No attempt token.'}, status=status.HTTP_401_UNAUTHORIZED
            )
        if attempt.status == Attempt.Status.SUBMITTED:
            return ApiResponse(build_result_payload(attempt))
        if attempt.status == Attempt.Status.BLOCKED:
            return ApiResponse(
                {'detail': 'This attempt was blocked after too many exam violations.'},
                status=status.HTTP_423_LOCKED,
            )

        test = attempt.test
        responses = list(attempt.responses.select_related('question').prefetch_related(
            'question__options'
        ))

        for response in responses:
            points, state = grade(
                response.question, response.answer, partial_credit=test.partial_credit
            )
            response.points_awarded = points
            response.state = state
        Response.objects.bulk_update(responses, ['points_awarded', 'state'])

        attempt.status = Attempt.Status.SUBMITTED
        attempt.finished_at = timezone.now()
        attempt.save(update_fields=['status', 'finished_at'])
        score_attempt(attempt)

        return ApiResponse(build_result_payload(attempt))


def build_result_payload(attempt):
    """The results screen, filtered by what the author chose to reveal.

    Every branch here is a setting on the Settings tab. The default is to
    reveal little: a score and nothing else.
    """
    test = attempt.test
    payload = {
        'status': attempt.status,
        'test_name': test.name,
        'taker_name': attempt.taker_name,
        'conclusion_text': test.conclusion_text,
        'submitted_at': attempt.finished_at,
        'show_score': test.show_score,
        'show_responses': test.show_responses,
        'needs_manual_grading': attempt.needs_manual_grading,
    }

    if test.show_score:
        payload.update({
            'points_earned': attempt.points_earned,
            'points_possible': attempt.points_possible,
            'percent': attempt.percent,
        })
        passed = attempt.passed
        if passed is not None:
            payload['passed'] = passed
            payload['result_message'] = test.pass_message if passed else test.fail_message

    if test.show_responses:
        items = []
        responses = attempt.responses.select_related('question').prefetch_related(
            'question__options'
        )
        for response in responses:
            question = response.question
            item = {
                'question': question.id,
                'prompt': question.prompt,
                'type': question.type,
                'points': question.points,
                'answer': response.answer,
                'options': [{'id': o.id, 'text': o.text} for o in question.options.all()],
            }
            if test.show_correctness:
                item['state'] = response.state
                item['points_awarded'] = response.points_awarded
            if test.show_correct_answer:
                if question.type in Question.CHOICE_TYPES:
                    item['correct_options'] = [
                        o.id for o in question.options.all() if o.is_correct
                    ]
                elif question.type == Question.Type.FILL_BLANK:
                    item['accepted_answers'] = question.accepted_answers
            if test.show_explanation and question.explanation:
                item['explanation'] = question.explanation
            if response.comment:
                item['comment'] = response.comment
            items.append(item)
        payload['responses'] = items

    return payload
