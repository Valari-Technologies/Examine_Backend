"""Answer-key matching: turn one stored answer into points and a state.

This module is the only place that decides whether an answer is right. The
take-test API writes raw answers and calls in here; the results page reads the
states it produced. Keeping it in one pure function per type means a test can
be re-graded after the author fixes an answer key, by replaying stored answers
through it without re-asking anybody anything.

The answer payload stored on ``Response.answer`` is a dict whose shape depends
on the question type:

    mc_one      {"option": 12}
    mc_many     {"options": [12, 14]}
    true_false  {"option": 12}       (the chosen option row, as for mc_one)
    fill_blank  {"text": "mitochondria"}
    essay       {"text": "..."}

A missing or empty payload is a blank answer, which scores zero but is
distinguished from a wrong one, because "did not answer" and "answered
incorrectly" are different facts about a test taker.
"""
from decimal import Decimal

from .models import Question


class State:
    """What happened to one answer. These are the results-grid icons."""

    CORRECT = 'correct'
    PARTIAL = 'partial'
    INCORRECT = 'incorrect'
    PENDING = 'pending'      # essay awaiting a human
    ANSWERED = 'answered'    # ungraded question, answer recorded
    BLANK = 'blank'
    NOT_SEEN = 'not_seen'    # added to the test after this attempt, or not in its pool

    CHOICES = [
        (CORRECT, 'Correct'),
        (PARTIAL, 'Partially correct'),
        (INCORRECT, 'Incorrect'),
        (PENDING, 'Pending manual grade'),
        (ANSWERED, 'Answered'),
        (BLANK, 'Left blank'),
        (NOT_SEEN, 'Not seen'),
    ]


def is_blank(question, answer):
    """True when the taker left this question alone."""
    if not answer:
        return True
    if question.type == Question.Type.MC_MANY:
        return not answer.get('options')
    if question.type in (Question.Type.FILL_BLANK, Question.Type.ESSAY):
        return not (answer.get('text') or '').strip()
    return answer.get('option') in (None, '')


def _normalise(text, case_sensitive):
    text = (text or '').strip()
    return text if case_sensitive else text.casefold()


ZERO = Decimal('0')


def _grade_single_choice(question, answer):
    """Choose-one and True/False: right if the picked option is a key."""
    chosen = answer.get('option')
    correct_ids = {o.id for o in question.options.all() if o.is_correct}
    if chosen in correct_ids:
        return question.points, State.CORRECT
    return ZERO, State.INCORRECT


def _grade_multi_choice(question, answer, partial_credit):
    """Choose-many: exact-set match, or a proportional score if allowed."""
    chosen = {int(o) for o in answer.get('options') or []}
    options = list(question.options.all())
    correct_ids = {o.id for o in options if o.is_correct}
    wrong_ids = {o.id for o in options if not o.is_correct}

    if chosen == correct_ids:
        return question.points, State.CORRECT

    if not partial_credit or not correct_ids:
        return ZERO, State.INCORRECT

    # Credit per correct box ticked, debit per wrong one, so ticking every box
    # cannot score full marks. Floored at zero: one question should never
    # subtract from the total.
    hits = len(chosen & correct_ids)
    misses = len(chosen & wrong_ids)
    fraction = Decimal(hits - misses) / Decimal(len(correct_ids))
    if fraction <= 0:
        return ZERO, State.INCORRECT
    return (question.points * fraction).quantize(Decimal('0.01')), State.PARTIAL


def _grade_fill_blank(question, answer):
    """Fill-in-the-blank: any one accepted answer matches."""
    given = _normalise(answer.get('text'), question.case_sensitive)
    accepted = [
        _normalise(a, question.case_sensitive)
        for a in (question.accepted_answers or [])
    ]
    if given and given in accepted:
        return question.points, State.CORRECT
    return ZERO, State.INCORRECT


def grade(question, answer, partial_credit=False):
    """Score one answer.

    Returns ``(points, state)``. ``points`` is None only when the answer still
    needs a human (an essay), so that "not yet scored" is never silently
    reported as a zero in the totals.
    """
    # An ungraded question is a survey question: record that it was answered
    # and award nothing, so it cannot drag a score down.
    if not question.is_graded:
        return ZERO, State.BLANK if is_blank(question, answer) else State.ANSWERED

    if is_blank(question, answer):
        return ZERO, State.BLANK

    # An essay cannot be keyed. It is worth nothing until somebody reads it,
    # and PENDING is what puts it in front of the author on the results page.
    if question.type == Question.Type.ESSAY:
        return None, State.PENDING

    if question.type in (Question.Type.MC_ONE, Question.Type.TRUE_FALSE):
        return _grade_single_choice(question, answer)

    if question.type == Question.Type.MC_MANY:
        return _grade_multi_choice(question, answer, partial_credit)

    if question.type == Question.Type.FILL_BLANK:
        return _grade_fill_blank(question, answer)

    raise ValueError(f'Cannot grade unknown question type: {question.type}')


def score_attempt(attempt):
    """Re-total one attempt from its stored responses, and save it.

    Points possible counts only the graded questions the taker actually saw, so
    a question added to the test afterwards cannot retroactively lower a score.
    An essay still awaiting grading contributes its points to the denominator
    but nothing to the numerator, which is why ``needs_manual_grading`` matters
    when reading the percentage.
    """
    responses = list(attempt.responses.select_related('question'))

    earned = Decimal('0')
    possible = Decimal('0')
    for response in responses:
        question = response.question
        if not question.is_graded or response.state == State.NOT_SEEN:
            continue
        possible += question.points
        if response.points_awarded is not None:
            earned += response.points_awarded

    attempt.points_earned = earned
    attempt.points_possible = possible
    attempt.percent = (
        (earned / possible * 100).quantize(Decimal('0.01'))
        if possible > 0 else Decimal('0')
    )
    attempt.save(update_fields=['points_earned', 'points_possible', 'percent'])
    return attempt
