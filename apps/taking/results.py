"""The results page: statistics, the icon grid, search, and exports.

This is the screen the whole product exists to produce, so it is the one with
the most behaviour behind it. Three things are worth knowing before reading on.

**The icon grid is keyed by question, not by position.** Takers may be dealt
different question orders, so a row's cells are matched to the column headers
by question id. Position would line the wrong cells up under the wrong headers.

**Archived and trashed results are hidden by default.** Archiving is how an
author frees capacity on a free test; trashing is a soft delete with a 30-day
window. Both are reachable through the search box, as ``tags:archived``
and ``tags:trash``.

**Search is a small query language, not a substring match.** ``tags:period3``
partitions by tag, ``mat%`` wildcards a name, and a bare word matches a name.
The grammar is deliberately tiny: it covers what the help page documents and
refuses the rest rather than half-supporting boolean nesting.
"""
import csv
import re
from decimal import Decimal

from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response as ApiResponse

from apps.quizzes.grading import State, score_attempt
from apps.quizzes.views import TestScopedView

from .models import Attempt, Response
from .serializers import (
    ResponseDetailSerializer,
    ResultRowSerializer,
    ScoreOverrideSerializer,
)

#: How long a trashed result is recoverable.
TRASH_RETENTION_DAYS = 30

SORT_FIELDS = {
    'name': 'taker_name',
    'score': 'percent',
    'points': 'points_earned',
    'started': 'started_at',
    'finished': 'finished_at',
}


def parse_search(query):
    """Turn a search string into filters.

    Returns ``(name_terms, tags, scope)`` where scope is 'live', 'archived' or
    'trash'. Unparseable input degrades to a name search rather than an error,
    because a search box that rejects input is worse than one that guesses.
    """
    name_terms, tags, scope = [], [], 'live'

    for token in (query or '').split():
        match = re.match(r'^tags?:(.+)$', token, re.IGNORECASE)
        if match:
            value = match.group(1).strip().lower()
            if value == 'archived':
                scope = 'archived'
            elif value == 'trash':
                scope = 'trash'
            elif value:
                tags.append(value)
            continue
        name_terms.append(token)

    return name_terms, tags, scope


def apply_search(queryset, query):
    """Filter results by the search string.

    Returns a list, not a queryset. Scope and name go to the database; tags are
    matched in Python because JSON containment lookups are PostgreSQL-only and
    this keeps the same search working on SQLite, which is what local runs and
    the test suite use. The set is bounded — a page is 500 rows and a free test
    caps at 100 responses — so the filtering is not worth a join table.
    """
    name_terms, tags, scope = parse_search(query)

    if scope == 'trash':
        queryset = queryset.filter(deleted_at__isnull=False)
    elif scope == 'archived':
        queryset = queryset.filter(is_archived=True, deleted_at__isnull=True)
    else:
        queryset = queryset.filter(is_archived=False, deleted_at__isnull=True)

    for term in name_terms:
        if '%' in term:
            # '%' is the documented wildcard. Translated to a regex rather than
            # passed to LIKE so the rest of the term stays literal.
            pattern = '^' + '.*'.join(re.escape(part) for part in term.split('%')) + '$'
            queryset = queryset.filter(
                Q(taker_name__iregex=pattern) | Q(taker_identifier__iregex=pattern)
            )
        else:
            queryset = queryset.filter(
                Q(taker_name__icontains=term) | Q(taker_identifier__icontains=term)
            )

    if not tags:
        return list(queryset)

    wanted = set(tags)
    return [
        attempt for attempt in queryset
        if wanted.issubset({str(t).lower() for t in (attempt.tags or [])})
    ]


def build_stats(attempts, questions):
    """The stats bar: score and time aggregates, plus a score histogram."""
    submitted = [a for a in attempts if a.status == Attempt.Status.SUBMITTED]
    percents = [float(a.percent) for a in submitted if a.percent is not None]
    durations = [a.duration_seconds for a in submitted if a.duration_seconds is not None]

    # Ten fixed buckets, so the shape of a class's results is comparable
    # between tests rather than rescaling with each one.
    histogram = [{'label': f'{i * 10}-{i * 10 + 9}', 'count': 0} for i in range(10)]
    if histogram:
        histogram[9]['label'] = '90-100'
    for percent in percents:
        index = min(int(percent // 10), 9)
        histogram[index]['count'] += 1

    def stat(values, func):
        return round(func(values), 2) if values else None

    per_question = []
    for question in questions:
        states = [
            r.state
            for a in submitted
            for r in a.responses.all()
            if r.question_id == question.id
        ]
        scored = [s for s in states if s != State.NOT_SEEN]
        correct = sum(1 for s in scored if s == State.CORRECT)
        per_question.append({
            'question': question.id,
            'order': question.order,
            'prompt': question.prompt,
            'type': question.type,
            'points': question.points,
            'answered': len(scored),
            'percent_correct': round(correct / len(scored) * 100, 1) if scored else None,
        })

    return {
        'count': len(submitted),
        'in_progress': len(attempts) - len(submitted),
        'score_avg': stat(percents, lambda v: sum(v) / len(v)),
        'score_min': stat(percents, min),
        'score_max': stat(percents, max),
        'time_avg': stat(durations, lambda v: sum(v) / len(v)),
        'time_min': stat(durations, min),
        'time_max': stat(durations, max),
        'histogram': histogram,
        'per_question': per_question,
    }


class ResultsListView(TestScopedView):
    """The Results tab."""

    def get(self, request, public_id):
        test = self.get_test()
        questions = list(test.questions.prefetch_related('options'))

        # Ordered before searching, because apply_search materialises the
        # queryset and preserves whatever order it arrives in.
        sort = request.query_params.get('sort', 'started')
        field = SORT_FIELDS.get(sort.lstrip('-'), 'started_at')
        if sort.startswith('-') or sort == 'started':
            field = f'-{field}'

        attempts = apply_search(
            test.attempts.prefetch_related('responses').order_by(field),
            request.query_params.get('search', ''),
        )
        stats = build_stats(attempts, questions)

        # 500 per page, as the help page documents.
        page_size = min(int(request.query_params.get('page_size', 500)), 500)
        page = max(int(request.query_params.get('page', 1)), 1)
        start = (page - 1) * page_size
        page_rows = attempts[start:start + page_size]

        rows = ResultRowSerializer(
            page_rows, many=True, context={'questions': questions}
        ).data

        return ApiResponse({
            'stats': stats,
            'rows': rows,
            'questions': [
                {'id': q.id, 'order': q.order, 'prompt': q.prompt,
                 'type': q.type, 'points': q.points}
                for q in questions
            ],
            'total': len(attempts),
            'page': page,
            'page_size': page_size,
            'all_tags': sorted({tag for a in attempts for tag in (a.tags or [])}),
        })


class ResultDetailView(TestScopedView):
    """One taker's paper, with the key, and editable points."""

    def get_attempt(self):
        return get_object_or_404(Attempt, pk=self.kwargs['pk'], test=self.get_test())

    def get(self, request, public_id, pk):
        attempt = self.get_attempt()
        responses = (
            attempt.responses
            .select_related('question')
            .prefetch_related('question__options')
            .order_by('question__order')
        )
        return ApiResponse({
            'attempt': ResultRowSerializer(
                attempt,
                context={'questions': list(self.get_test().questions.all())},
            ).data,
            'responses': ResponseDetailSerializer(responses, many=True).data,
        })

    def patch(self, request, public_id, pk):
        """Override points and leave comments, then re-total the attempt."""
        attempt = self.get_attempt()
        serializer = ScoreOverrideSerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)

        by_id = {r.id: r for r in attempt.responses.select_related('question')}
        touched = []
        for item in serializer.validated_data:
            response = by_id.get(item['response'])
            if response is None:
                continue
            if 'points_awarded' in item:
                response.points_awarded = item['points_awarded']
                response.manually_scored = True
                # A graded essay stops being "pending" the moment a human puts
                # a number on it; that is what clears it off the to-grade list.
                if response.points_awarded is not None:
                    question = response.question
                    full = question.points
                    if response.points_awarded >= full:
                        response.state = State.CORRECT
                    elif response.points_awarded <= Decimal('0'):
                        response.state = (
                            State.BLANK
                            if response.state == State.BLANK else State.INCORRECT
                        )
                    else:
                        response.state = State.PARTIAL
            if 'comment' in item:
                response.comment = item['comment']
            touched.append(response)

        if touched:
            Response.objects.bulk_update(
                touched, ['points_awarded', 'state', 'comment', 'manually_scored']
            )
            score_attempt(attempt)

        return self.get(request, public_id, pk)


def _clean_tags(raw):
    return [str(t).strip().lower() for t in (raw or []) if str(t).strip()]


def _apply_add_tags(attempts, tags):
    for attempt in attempts:
        merged = list(attempt.tags or [])
        for tag in tags:
            if tag not in merged:
                merged.append(tag)
        attempt.tags = merged
    Attempt.objects.bulk_update(attempts, ['tags'])


def _apply_remove_tags(attempts, tags):
    unwanted = set(tags)
    for attempt in attempts:
        attempt.tags = [t for t in (attempt.tags or []) if t not in unwanted]
    Attempt.objects.bulk_update(attempts, ['tags'])


def _set_field(attempts, field, value):
    for attempt in attempts:
        setattr(attempt, field, value)
    Attempt.objects.bulk_update(attempts, [field])


class ResultsBulkView(TestScopedView):
    """Tag, archive, restore, or trash many results at once.

    Every branch but ``delete_forever`` is reversible, which is the point:
    ``delete`` sets a timestamp rather than removing rows, so a mis-click costs
    nothing for TRASH_RETENTION_DAYS.
    """

    def post(self, request, public_id):
        test = self.get_test()
        ids = request.data.get('ids') or []
        action = request.data.get('action')

        if not isinstance(ids, list) or not ids:
            return ApiResponse(
                {'detail': 'Select at least one result.'}, status=status.HTTP_400_BAD_REQUEST
            )

        attempts = list(test.attempts.filter(pk__in=ids))
        if not attempts:
            return ApiResponse(
                {'detail': 'No matching results.'}, status=status.HTTP_404_NOT_FOUND
            )

        if action in ('add_tags', 'remove_tags'):
            tags = _clean_tags(request.data.get('tags'))
            if not tags:
                return ApiResponse(
                    {'detail': 'Give at least one tag.'}, status=status.HTTP_400_BAD_REQUEST
                )
            if action == 'add_tags':
                _apply_add_tags(attempts, tags)
            else:
                _apply_remove_tags(attempts, tags)

        elif action == 'archive':
            _set_field(attempts, 'is_archived', True)

        elif action == 'unarchive':
            _set_field(attempts, 'is_archived', False)

        elif action == 'delete':
            _set_field(attempts, 'deleted_at', timezone.now())

        elif action == 'restore':
            _set_field(attempts, 'deleted_at', None)

        elif action == 'delete_forever':
            count = len(attempts)
            test.attempts.filter(pk__in=[a.pk for a in attempts]).delete()
            return ApiResponse({'action': action, 'affected': count})

        else:
            return ApiResponse(
                {'detail': 'Unknown action.'}, status=status.HTTP_400_BAD_REQUEST
            )

        return ApiResponse({'action': action, 'affected': len(attempts)})


class ResultsExportView(TestScopedView):
    """CSV export, in two shapes.

    ``point`` gives points per question, for pasting into a gradebook.
    ``response`` gives what each taker actually wrote, for reading.
    Both honour the current search, so an export matches what is on screen.
    """

    def get(self, request, public_id):
        test = self.get_test()
        grid = request.query_params.get('grid', 'point')
        if grid not in ('point', 'response'):
            return ApiResponse(
                {'detail': 'grid must be "point" or "response".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        questions = list(test.questions.prefetch_related('options'))
        attempts = apply_search(
            test.attempts
            .prefetch_related('responses__question')
            .order_by('taker_name', 'started_at'),
            request.query_params.get('search', ''),
        )

        response = HttpResponse(content_type='text/csv')
        filename = f'{test.public_id}-{grid}-grid.csv'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)
        header = ['Name', 'Identifier', 'Tags', 'Score', 'Percent', 'Started', 'Finished', 'Duration (s)']
        header += [f'Q{q.order + 1}' for q in questions]
        writer.writerow(header)

        for attempt in attempts:
            by_question = {r.question_id: r for r in attempt.responses.all()}
            row = [
                attempt.taker_name,
                attempt.taker_identifier,
                ' '.join(attempt.tags or []),
                attempt.points_earned if attempt.points_earned is not None else '',
                attempt.percent if attempt.percent is not None else '',
                attempt.started_at.isoformat() if attempt.started_at else '',
                attempt.finished_at.isoformat() if attempt.finished_at else '',
                attempt.duration_seconds if attempt.duration_seconds is not None else '',
            ]
            for question in questions:
                answer = by_question.get(question.id)
                if answer is None:
                    row.append('')
                elif grid == 'point':
                    row.append(answer.points_awarded if answer.points_awarded is not None else '')
                else:
                    row.append(format_answer(question, answer))
            writer.writerow(row)

        return response


def format_answer(question, response):
    """One answer as plain text, for the response-grid CSV."""
    answer = response.answer or {}
    qtype = question.type

    if qtype in ('mc_one', 'true_false'):
        chosen = answer.get('option')
        option = next((o for o in question.options.all() if o.id == chosen), None)
        return option.text if option else ''

    if qtype == 'mc_many':
        chosen = set(answer.get('options') or [])
        return '; '.join(o.text for o in question.options.all() if o.id in chosen)

    return (answer.get('text') or '').strip()
