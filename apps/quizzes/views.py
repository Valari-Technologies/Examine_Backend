"""Building and administering a test."""
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from django.contrib.auth import get_user_model

from .auth import IsTestAdmin, IsTestOwner, Role, admin_role, make_admin_token
from .importing import SAVE_AS_CSV, parse_csv, reject_non_csv, template_csv
from .models import Question, Test, TestAdministrator
from .serializers import (
    AddAdministratorSerializer,
    AdminLoginSerializer,
    PublicTestSerializer,
    QuestionSerializer,
    TestCreateSerializer,
    TestSettingsSerializer,
    TestSummarySerializer,
)


class TestScopedView(APIView):
    """Base for views addressed by ``public_id`` and guarded by IsTestAdmin."""

    permission_classes = [IsTestAdmin]

    def get_test(self):
        # Cached because IsTestAdmin calls this during permission checking and
        # the handler calls it again; without this every request costs two
        # identical queries.
        if not hasattr(self, '_test'):
            self._test = get_object_or_404(Test, public_id=self.kwargs['public_id'])
        return self._test


class CreateTestView(APIView):
    """Build an exam: a name and a password, and you get an address.

    Signing in is required, so every exam has an owner and appears on that
    author's dashboard. The exam's own password still matters afterwards: it is
    what lets the author hand administration to a colleague, or reach the exam
    from a machine they are not signed in on.

    Candidates are unaffected — taking an exam still needs no account at all.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'test_create'

    def post(self, request):
        serializer = TestCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        test = serializer.save()
        return Response(
            {
                'test': TestSettingsSerializer(test, context={'request': request}).data,
                'admin_token': make_admin_token(test),
            },
            status=status.HTTP_201_CREATED,
        )


class TestAdminLoginView(APIView):
    """Exchange a test's password for an admin token."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'test_admin_login'

    def post(self, request, public_id):
        test = get_object_or_404(Test, public_id=public_id)
        serializer = AdminLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if not test.check_admin_password(serializer.validated_data['password']):
            return Response(
                {'detail': 'That password does not match this test.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        data = TestSettingsSerializer(test, context={'request': request}).data
        # This request carried no token yet — it is the one that issues it — so
        # unless an account outranks it, what the caller now holds is a token.
        data['viewer_role'] = data['viewer_role'] or Role.TOKEN
        return Response({'admin_token': make_admin_token(test), 'test': data})


class TestSettingsView(TestScopedView):
    """The Settings tab: read and write every setting on the test."""

    def get(self, request, public_id):
        return Response(
            TestSettingsSerializer(self.get_test(), context={'request': request}).data
        )

    def patch(self, request, public_id):
        serializer = TestSettingsSerializer(
            self.get_test(), data=request.data, partial=True, context={'request': request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, public_id):
        test = self.get_test()
        # A co-administrator runs the exam; they do not get to end it. The
        # password still can, as it always could — whoever holds it was handed
        # the keys by the owner.
        if admin_role(request, test) == Role.CO_ADMIN:
            return Response(
                {'detail': 'Only the owner can delete this exam.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        test.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class TestPublishView(TestScopedView):
    """Publish, close, or reopen.

    Publishing is refused on an empty test: the publish page warns about
    problems before it hands out a URL, and a test with no questions is the one
    problem that makes the URL useless.
    """

    def post(self, request, public_id):
        test = self.get_test()
        action = request.data.get('action', 'publish')

        if action == 'publish':
            if not test.questions.exists():
                return Response(
                    {'detail': 'Add at least one question before publishing.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # Publishing is where the exam gets its name, its candidate
            # password and its attender list, so they may ride along with
            # the action and are saved through the Settings tab's rules.
            fields = {
                key: request.data[key]
                for key in ('name', 'passcode', 'allowed_candidates', 'max_candidates')
                if key in request.data
            }
            if fields:
                settings_form = TestSettingsSerializer(
                    test, data=fields, partial=True, context={'request': request},
                )
                settings_form.is_valid(raise_exception=True)
                test = settings_form.save()
            if not test.passcode:
                return Response(
                    {'passcode': ['Set an exam password. Attenders need it to open the paper.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if test.allowed_candidates and not test.require_name:
                test.require_name = True
                test.save(update_fields=['require_name'])
            test.status = Test.Status.PUBLISHED
            if test.published_at is None:
                test.published_at = timezone.now()
            test.save(update_fields=['status', 'published_at', 'updated_at'])

        elif action == 'close':
            test.status = Test.Status.CLOSED
            test.save(update_fields=['status', 'updated_at'])

        elif action == 'reopen':
            test.status = Test.Status.PUBLISHED
            test.save(update_fields=['status', 'updated_at'])

        elif action == 'unpublish':
            test.status = Test.Status.DRAFT
            test.save(update_fields=['status', 'updated_at'])

        else:
            return Response(
                {'detail': 'action must be publish, close, reopen or unpublish.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(TestSettingsSerializer(test, context={'request': request}).data)


def question_warnings(question, index):
    """Problems with one question, phrased for the author."""
    found = []
    if not question.prompt.strip():
        found.append(f'Question {index} has no text.')
    if question.is_graded and question.points == 0:
        found.append(f'Question {index} is graded but worth 0 points.')
    if question.is_graded and question.type in Question.CHOICE_TYPES:
        if not any(o.is_correct for o in question.options.all()):
            found.append(f'Question {index} has no correct answer marked.')
    if question.is_graded and question.type == Question.Type.FILL_BLANK:
        if not question.accepted_answers:
            found.append(f'Question {index} has no accepted answers.')
    return found


def test_warnings(test, questions):
    """Problems with the test as a whole, plus every question's."""
    found = []

    if not questions:
        found.append('This test has no questions.')

    limit = test.question_limit
    if limit is not None and len(questions) > limit:
        found.append(
            f'This test has {len(questions)} questions, over the free limit of {limit}. '
            f'Only the first {limit} will be delivered.'
        )

    for index, question in enumerate(questions, start=1):
        found.extend(question_warnings(question, index))

    if test.passing_percent is not None and test.total_points == 0:
        found.append('A pass mark is set but the test is worth 0 points.')

    if any(q.is_manually_graded for q in questions) and test.show_score:
        found.append(
            'This test has essay questions, which you grade by hand. '
            'Scores shown to takers will be incomplete until you do.'
        )

    return found


class TestWarningsView(TestScopedView):
    """Problems worth fixing before publishing.

    These appear on the Publish tab. They are warnings, not errors —
    none of them blocks publishing except the empty test, which is enforced in
    TestPublishView.
    """

    def get(self, request, public_id):
        test = self.get_test()
        questions = list(test.questions.prefetch_related('options'))
        found = test_warnings(test, questions)
        if not test.passcode:
            found.insert(0, 'No exam password yet. Set one below — attenders must enter it.')
        return Response({
            'warnings': found,
            'can_publish': bool(questions),
        })


class QuestionListView(TestScopedView):
    """The Questions tab: list and add."""

    def get(self, request, public_id):
        questions = self.get_test().questions.prefetch_related('options')
        return Response(QuestionSerializer(questions, many=True).data)

    def post(self, request, public_id):
        test = self.get_test()

        limit = test.question_limit
        if limit is not None and test.questions.count() >= limit:
            return Response(
                {'detail': f'Free tests are limited to {limit} questions.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = QuestionSerializer(data=request.data, context={'test': test})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class QuestionDetailView(TestScopedView):
    """Edit or remove one question."""

    def get_question(self):
        return get_object_or_404(
            Question.objects.prefetch_related('options'),
            pk=self.kwargs['pk'],
            test=self.get_test(),
        )

    def get(self, request, public_id, pk):
        return Response(QuestionSerializer(self.get_question()).data)

    def patch(self, request, public_id, pk):
        question = self.get_question()
        serializer = QuestionSerializer(
            question, data=request.data, partial=True, context={'test': self.get_test()}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, public_id, pk):
        question = self.get_question()
        question.delete()
        # Close the gap the deletion left, so order stays 0..n-1 and the
        # numbering a taker sees has no holes in it.
        for index, remaining in enumerate(self.get_test().questions.order_by('order', 'id')):
            if remaining.order != index:
                remaining.order = index
                remaining.save(update_fields=['order'])
        return Response(status=status.HTTP_204_NO_CONTENT)


class QuestionReorderView(TestScopedView):
    """Rearrange questions. Body: ``{"order": [id, id, ...]}``."""

    def post(self, request, public_id):
        test = self.get_test()
        ids = request.data.get('order')
        if not isinstance(ids, list) or not ids:
            return Response(
                {'detail': 'Send "order" as a list of question ids.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        owned = {q.id: q for q in test.questions.all()}
        if set(ids) != set(owned):
            return Response(
                {'detail': 'The id list must name every question on this test exactly once.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        for index, question_id in enumerate(ids):
            question = owned[question_id]
            if question.order != index:
                question.order = index
                question.save(update_fields=['order'])

        questions = test.questions.prefetch_related('options')
        return Response(QuestionSerializer(questions, many=True).data)


class MyTestsView(APIView):
    """An author's dashboard. The one thing an account buys you."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        shared = TestAdministrator.objects.filter(user=request.user).values('test_id')
        tests = (
            Test.objects
            # A subquery rather than a join on administrators: joining would
            # multiply each row by its administrator count and skew the
            # question and response counts annotated below.
            .filter(Q(owner=request.user) | Q(pk__in=shared))
            # Annotated rather than counted per row: a dashboard listing every
            # test would otherwise fire two extra queries per test.
            .annotate(
                num_questions=Count('questions', distinct=True),
                num_responses=Count(
                    'attempts',
                    filter=Q(attempts__is_archived=False, attempts__deleted_at__isnull=True),
                    distinct=True,
                ),
            )
            .order_by('-updated_at')
        )

        query = request.query_params.get('q', '').strip()
        if query:
            tests = tests.filter(name__icontains=query)

        status_filter = request.query_params.get('status', '').strip()
        if status_filter in Test.Status.values:
            tests = tests.filter(status=status_filter)

        return Response(
            TestSummarySerializer(tests, many=True, context={'user': request.user}).data
        )


class QuestionTemplateView(TestScopedView):
    """Download the CSV an author fills in to write a paper offline."""

    def get(self, request, public_id):
        response = HttpResponse(template_csv(), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = (
            'attachment; filename="examine-question-template.csv"'
        )
        return response


class QuestionImportView(TestScopedView):
    """Take a filled-in template and add every row as a question.

    All-or-nothing, inside a transaction: a file with three bad rows out of
    forty imports nothing and names the three, rather than leaving the author
    to work out which of their questions made it.
    """

    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, public_id):
        test = self.get_test()

        upload = request.FILES.get('file')
        if upload is None:
            return Response(
                {'detail': 'Attach the filled-in template as "file".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if upload.size > 2 * 1024 * 1024:
            return Response(
                {'detail': 'That file is larger than 2 MB. A question template is a few kB.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw = upload.read()

        # CSV only, and said plainly: a workbook parsed as text produces a wall
        # of row errors about question types, which tells an author nothing
        # about what they actually did wrong.
        wrong_format = reject_non_csv(upload.name, raw)
        if wrong_format:
            return Response(
                {'detail': wrong_format},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # utf-8-sig: Excel writes a byte-order mark, and without this the
            # first header reads as "﻿type" and nothing matches.
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            try:
                text = raw.decode('latin-1')
            except UnicodeDecodeError:
                return Response(
                    {'detail': f'Could not read that file as text — CSV only. {SAVE_AS_CSV}'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        payloads, errors = parse_csv(text)

        limit = test.question_limit
        if limit is not None and test.questions.count() + len(payloads) > limit:
            room = max(0, limit - test.questions.count())
            errors.append(
                f'That file holds {len(payloads)} questions and this exam has room for '
                f'{room} more (the free limit is {limit}).'
            )

        # Validate every row through the builder's own serializer before
        # writing any of them, so the two paths cannot disagree.
        serializers_to_save = []
        for index, payload in enumerate(payloads, start=1):
            serializer = QuestionSerializer(data=payload, context={'test': test})
            if serializer.is_valid():
                serializers_to_save.append(serializer)
            else:
                errors.append(f'Question {index} ({payload["prompt"][:40]}…): '
                              f'{_first_error(serializer.errors)}')

        if errors:
            return Response(
                {'detail': 'Nothing was imported.', 'errors': errors[:25],
                 'error_count': len(errors)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            created = [serializer.save() for serializer in serializers_to_save]

        questions = test.questions.prefetch_related('options')
        return Response(
            {'created': len(created), 'questions': QuestionSerializer(questions, many=True).data},
            status=status.HTTP_201_CREATED,
        )


def _first_error(errors):
    """DRF's error dicts nest; an author wants one readable sentence."""
    if isinstance(errors, dict):
        for value in errors.values():
            return _first_error(value)
        return 'is not valid.'
    if isinstance(errors, (list, tuple)):
        return _first_error(errors[0]) if errors else 'is not valid.'
    return str(errors)


class AdministratorsView(TestScopedView):
    """Who runs this exam, and adding someone to that list.

    Reading the list needs an account (owner or co-administrator): it carries
    email addresses, and the exam's password should not be a way to harvest
    them. Adding needs the owner.
    """

    throttle_scope = 'admin_invite'

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsTestOwner()]
        return super().get_permissions()

    def get_throttles(self):
        # Only adding is throttled: it answers whether an email has an
        # account, so it must not be a fast way to test a list of addresses.
        if self.request.method == 'POST':
            return [ScopedRateThrottle()]
        return []

    def get(self, request, public_id):
        test = self.get_test()
        if admin_role(request, test) not in (Role.OWNER, Role.CO_ADMIN):
            return Response(
                {'detail': 'Sign in to see who administers this exam.'},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(administrators_payload(request, test))

    def post(self, request, public_id):
        test = self.get_test()
        serializer = AddAdministratorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']

        user = get_user_model().objects.filter(email__iexact=email, is_active=True).first()
        if user is None:
            return Response(
                {'email': ['No Examine account uses that email. Ask them to open one, '
                           'then add them again.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if user.id == test.owner_id:
            return Response(
                {'email': ['That is you — you already own this exam.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        _, created = TestAdministrator.objects.get_or_create(
            test=test, user=user, defaults={'added_by': request.user},
        )
        # Adding someone twice is not an error: the end state is what was asked for.
        return Response(
            administrators_payload(request, test),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class AdministratorDetailView(TestScopedView):
    """Remove a co-administrator. The owner can remove anyone; a
    co-administrator can remove themselves, and nobody else."""

    def delete(self, request, public_id, user_id):
        test = self.get_test()
        role = admin_role(request, test)
        leaving = request.user.is_authenticated and request.user.id == user_id

        if role != Role.OWNER and not (role == Role.CO_ADMIN and leaving):
            return Response(
                {'detail': 'Only the owner can remove an administrator.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        grant = get_object_or_404(TestAdministrator, test=test, user_id=user_id)
        grant.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _person(user):
    return {'id': user.id, 'name': user.full_name or '', 'email': user.email}


def administrators_payload(request, test):
    grants = test.administrators.select_related('user')
    return {
        'owner': _person(test.owner) if test.owner else None,
        'administrators': [
            {**_person(grant.user), 'added_at': grant.created_at} for grant in grants
        ],
        'viewer_role': admin_role(request, test),
    }


class PublicTestView(APIView):
    """What the test's own URL shows before anyone starts it."""

    permission_classes = [AllowAny]

    def get(self, request, public_id):
        test = get_object_or_404(Test, public_id=public_id)
        return Response(PublicTestSerializer(test).data)
