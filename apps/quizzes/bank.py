"""The question bank: an examiner's subjects, chapters and stored questions.

Everything here belongs to one account and is reached only through it — the
bank is not shared through an exam's password, so every view filters by
``request.user`` and a stranger's id is simply a 404.

Exams draw from the bank by *copying* (``AddFromBankView``). A copied question
is an ordinary ``Question`` on the exam, so grading, results and frozen
shuffles are untouched, and editing the bank later never changes a paper
somebody has already sat.
"""
from django.db import transaction
from django.db.models import Max, Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import BankQuestion, Chapter, Question, QuestionOption, Subject
from .serializers import (
    BankQuestionSerializer,
    ChapterSerializer,
    QuestionSerializer,
    SubjectSerializer,
)
from .views import TestScopedView


def _subjects(user):
    return Subject.objects.filter(owner=user).prefetch_related('chapters')


class SubjectListView(APIView):
    """Every subject with its chapters (and their question counts)."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(SubjectSerializer(_subjects(request.user), many=True).data)

    def post(self, request):
        serializer = SubjectSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save(owner=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SubjectDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get_subject(self):
        return get_object_or_404(Subject, pk=self.kwargs['pk'], owner=self.request.user)

    def patch(self, request, pk):
        serializer = SubjectSerializer(
            self.get_subject(), data=request.data, partial=True, context={'request': request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, pk):
        self.get_subject().delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ChapterListView(APIView):
    """Add a chapter to a subject."""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        subject = get_object_or_404(Subject, pk=pk, owner=request.user)
        serializer = ChapterSerializer(data=request.data, context={'subject': subject})
        serializer.is_valid(raise_exception=True)
        last = subject.chapters.aggregate(m=Max('order'))['m']
        serializer.save(subject=subject, order=0 if last is None else last + 1)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class ChapterDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get_chapter(self):
        return get_object_or_404(
            Chapter, pk=self.kwargs['pk'], subject__owner=self.request.user,
        )

    def patch(self, request, pk):
        serializer = ChapterSerializer(self.get_chapter(), data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, pk):
        self.get_chapter().delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BankQuestionListView(APIView):
    """The questions in one chapter, and adding one."""

    permission_classes = [IsAuthenticated]

    def get_chapter(self):
        return get_object_or_404(
            Chapter, pk=self.kwargs['pk'], subject__owner=self.request.user,
        )

    def get(self, request, pk):
        questions = self.get_chapter().questions.prefetch_related('options')
        return Response(BankQuestionSerializer(questions, many=True).data)

    def post(self, request, pk):
        serializer = BankQuestionSerializer(
            data=request.data, context={'chapter': self.get_chapter()},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class BankQuestionDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get_question(self):
        return get_object_or_404(
            BankQuestion.objects.prefetch_related('options'),
            pk=self.kwargs['pk'],
            chapter__subject__owner=self.request.user,
        )

    def get(self, request, pk):
        return Response(BankQuestionSerializer(self.get_question()).data)

    def patch(self, request, pk):
        question = self.get_question()
        serializer = BankQuestionSerializer(
            question, data=request.data, partial=True, context={'chapter': question.chapter},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, pk):
        self.get_question().delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def copy_into_test(bank_question, test, order):
    """A new Question on ``test`` with the bank question's content and key."""
    question = Question.objects.create(
        test=test,
        source=bank_question,
        order=order,
        type=bank_question.type,
        prompt=bank_question.prompt,
        points=bank_question.points,
        is_graded=bank_question.is_graded,
        explanation=bank_question.explanation,
        accepted_answers=list(bank_question.accepted_answers or []),
        case_sensitive=bank_question.case_sensitive,
    )
    if bank_question.type in Question.CHOICE_TYPES:
        QuestionOption.objects.bulk_create([
            QuestionOption(question=question, order=o.order, text=o.text, is_correct=o.is_correct)
            for o in bank_question.options.all()
        ])
    return question


class AddFromBankView(TestScopedView):
    """Copy bank questions onto an exam.

    Body: ``{"question_ids": [..], "chapter_ids": [..]}`` — either or both, from
    any number of subjects. A chapter id brings every question in it. Questions
    already copied onto this exam are skipped, so ticking a whole chapter after
    picking two of its questions does not duplicate them.

    The bank is the caller's own, so this needs a signed-in account as well as
    admin access to the exam.
    """

    def post(self, request, public_id):
        test = self.get_test()
        if not request.user.is_authenticated:
            return Response(
                {'detail': 'Sign in to use your question bank.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        def ids(key):
            value = request.data.get(key) or []
            if not isinstance(value, list) or not all(isinstance(v, int) for v in value):
                return None
            return value

        question_ids, chapter_ids = ids('question_ids'), ids('chapter_ids')
        if question_ids is None or chapter_ids is None:
            return Response(
                {'detail': 'Send question_ids and chapter_ids as lists of ids.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not question_ids and not chapter_ids:
            return Response(
                {'detail': 'Pick at least one question or chapter.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        mine = BankQuestion.objects.filter(chapter__subject__owner=request.user)
        if mine.filter(pk__in=question_ids).count() != len(set(question_ids)):
            return Response(
                {'detail': 'Some of those questions are not in your bank.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        picked = list(
            mine.filter(Q(pk__in=question_ids) | Q(chapter_id__in=chapter_ids))
            .select_related('chapter__subject')
            .prefetch_related('options')
        )
        already = set(test.questions.exclude(source=None).values_list('source_id', flat=True))
        # Bank order: subject, chapter, then position in the chapter.
        picked.sort(key=lambda q: (q.chapter.subject.name.casefold(), q.chapter.subject_id,
                                   q.chapter.order, q.chapter_id, q.order, q.id))
        fresh = [q for q in picked if q.id not in already]

        limit = test.question_limit
        existing = test.questions.count()
        if limit is not None and existing + len(fresh) > limit:
            return Response(
                {'detail': f'That would make {existing + len(fresh)} questions; this exam '
                           f'has room for {max(0, limit - existing)} more (the free limit is {limit}).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        last = test.questions.aggregate(m=Max('order'))['m']
        start = 0 if last is None else last + 1
        with transaction.atomic():
            for offset, bank_question in enumerate(fresh):
                copy_into_test(bank_question, test, start + offset)

        questions = test.questions.prefetch_related('options')
        return Response(
            {
                'added': len(fresh),
                'skipped': len(picked) - len(fresh),
                'questions': QuestionSerializer(questions, many=True).data,
            },
            status=status.HTTP_201_CREATED,
        )
