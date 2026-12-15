"""End-to-end coverage of the build → publish → take → results flow.

These tests walk the product the way a user does, because the interesting bugs
in this codebase are not in any single view — they are in the handoffs: does the
admin token actually unlock the builder, does a shuffled attempt grade against
the right options, does the results grid line up when a question was added
after someone took the test.
"""
from decimal import Decimal

from django.utils.text import slugify
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.quizzes.grading import State
from apps.quizzes.models import Question, Test, TestAdministrator
from apps.taking.models import Attempt

User = get_user_model()


class FlowTestCase(APITestCase):
    """Helpers shared by the flow tests."""

    def author(self, email='author@example.com'):
        """An author account, created once per test and cached on the case."""
        if not hasattr(self, '_authors'):
            self._authors = {}
        if email not in self._authors:
            self._authors[email] = User.objects.create_user(
                email=email, full_name='An Author', password='a-good-long-password',
            )
        return self._authors[email]

    def build_test(self, name='Chapter 8 Test', password='hunter22', owner=None):
        """Build an exam as a signed-in author, then sign back out.

        Creation needs an account, but the rest of the flow tests are about the
        admin token and the attempt token, so the credentials are dropped again
        straight afterwards. Leaving the author signed in would let owner access
        satisfy permission checks that are meant to be proving something about
        the tokens.
        """
        self.client.force_authenticate(user=owner or self.author())
        try:
            response = self.client.post(
                reverse('test-create'), {'name': name, 'password': password}, format='json'
            )
        finally:
            self.client.force_authenticate(user=None)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data['test']['public_id'], response.data['admin_token']

    def admin_headers(self, token):
        return {'HTTP_X_TEST_TOKEN': token}

    def add_question(self, public_id, token, **overrides):
        payload = {
            'type': Question.Type.MC_ONE,
            'prompt': 'What is 2 + 2?',
            'points': '1.00',
            'options': [
                {'order': 0, 'text': '3', 'is_correct': False},
                {'order': 1, 'text': '4', 'is_correct': True},
                {'order': 2, 'text': '5', 'is_correct': False},
            ],
        }
        payload.update(overrides)
        response = self.client.post(
            reverse('question-list', args=[public_id]),
            payload, format='json', **self.admin_headers(token),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data

    #: Publishing requires an exam password; the helpers share one.
    EXAM_PASSWORD = 'exam-pass'

    def publish(self, public_id, token, **fields):
        response = self.client.post(
            reverse('test-publish', args=[public_id]),
            {'action': 'publish', 'passcode': self.EXAM_PASSWORD, **fields},
            format='json', **self.admin_headers(token),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def start_attempt(self, public_id, name='Joanne', **extra):
        payload = {'name': name, 'passcode': self.EXAM_PASSWORD}
        payload.update(extra)
        response = self.client.post(
            reverse('attempt-start', args=[public_id]), payload, format='json'
        )
        return response

    def answer(self, attempt_token, question_id, answer):
        return self.client.post(
            reverse('attempt-answer'),
            {'question': question_id, 'answer': answer},
            format='json', HTTP_X_ATTEMPT_TOKEN=attempt_token,
        )

    def submit(self, attempt_token):
        """Submit, then hand back the graded result as the author sees it.

        The candidate's own response is only a receipt, so grading is checked
        against what was stored. ``.json()`` gives that graded view;
        ``.receipt`` is what the candidate was actually sent.
        """
        response = self.client.post(
            reverse('attempt-submit'), {}, format='json', HTTP_X_ATTEMPT_TOKEN=attempt_token
        )
        return GradedSubmit(response, attempt_token)



class GradedSubmit:
    """A submit response whose ``.json()`` is the stored, graded attempt."""

    def __init__(self, response, attempt_token):
        self.status_code = response.status_code
        self.data = getattr(response, 'data', None)
        self.receipt = response
        self._token = attempt_token

    def json(self):
        attempt = Attempt.objects.get(token=self._token)
        return {
            'status': attempt.status,
            'percent': attempt.percent,
            'points_earned': attempt.points_earned,
            'points_possible': attempt.points_possible,
            'passed': attempt.passed,
            'needs_manual_grading': attempt.needs_manual_grading,
            'responses': [
                {
                    'question': r.question_id,
                    'state': r.state,
                    'points_awarded': r.points_awarded,
                    'answer': r.answer,
                }
                for r in attempt.responses.order_by('id')
            ],
        }

class BuildTests(FlowTestCase):
    def test_building_requires_an_account(self):
        response = self.client.post(
            reverse('test-create'), {'name': 'No Account', 'password': 'hunter22'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(Test.objects.exists())

    def test_a_signed_in_author_gets_a_readable_exam_link_they_own(self):
        public_id, token = self.build_test()
        name = Test.objects.get(public_id=public_id).name
        self.assertRegex(public_id, r'^[a-z0-9-]+-[a-z2-9]{4}$')
        self.assertTrue(public_id.startswith(slugify(name)[:40].strip('-')))
        test = Test.objects.get(public_id=public_id)
        self.assertEqual(test.owner, self.author())
        self.assertEqual(test.status, Test.Status.DRAFT)

    def test_test_password_is_hashed_not_stored(self):
        public_id, _ = self.build_test(password='hunter22')
        test = Test.objects.get(public_id=public_id)
        self.assertNotIn('hunter22', test.admin_password)
        self.assertTrue(test.check_admin_password('hunter22'))
        self.assertFalse(test.check_admin_password('wrong'))

    def test_admin_password_unlocks_the_builder(self):
        public_id, _ = self.build_test(password='hunter22')
        response = self.client.post(
            reverse('test-admin-login', args=[public_id]),
            {'password': 'hunter22'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('admin_token', response.data)

    def test_wrong_password_is_rejected(self):
        public_id, _ = self.build_test(password='hunter22')
        response = self.client.post(
            reverse('test-admin-login', args=[public_id]),
            {'password': 'nope'}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_builder_refuses_requests_with_no_admin_token(self):
        public_id, _ = self.build_test()
        response = self.client.get(reverse('question-list', args=[public_id]))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_admin_token_for_one_test_does_not_unlock_another(self):
        first_id, first_token = self.build_test(name='First')
        second_id, _ = self.build_test(name='Second')
        response = self.client.get(
            reverse('question-list', args=[second_id]), **self.admin_headers(first_token)
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_publishing_an_empty_test_is_refused(self):
        public_id, token = self.build_test()
        response = self.client.post(
            reverse('test-publish', args=[public_id]),
            {'action': 'publish'}, format='json', **self.admin_headers(token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class QuestionTests(FlowTestCase):
    def setUp(self):
        self.public_id, self.token = self.build_test()

    def test_choice_question_requires_a_correct_answer(self):
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {
                'type': Question.Type.MC_ONE,
                'prompt': 'Pick one',
                'options': [
                    {'text': 'a', 'is_correct': False},
                    {'text': 'b', 'is_correct': False},
                ],
            },
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('options', response.data)

    def test_ungraded_question_needs_no_answer_key(self):
        """A survey question has no right answer, so the key check must not fire."""
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {
                'type': Question.Type.MC_ONE,
                'prompt': 'How did you find this course?',
                'is_graded': False,
                'options': [
                    {'text': 'Easy', 'is_correct': False},
                    {'text': 'Hard', 'is_correct': False},
                ],
            },
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_choose_one_rejects_two_correct_answers(self):
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {
                'type': Question.Type.MC_ONE,
                'prompt': 'Pick one',
                'options': [
                    {'text': 'a', 'is_correct': True},
                    {'text': 'b', 'is_correct': True},
                ],
            },
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_fill_blank_requires_accepted_answers(self):
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {'type': Question.Type.FILL_BLANK, 'prompt': 'Powerhouse of the cell?'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_essay_needs_no_key(self):
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {'type': Question.Type.ESSAY, 'prompt': 'Discuss.', 'points': '5.00'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_editing_only_the_prompt_keeps_the_options(self):
        """A PATCH with no 'type' must still validate as the type it already is."""
        question = self.add_question(self.public_id, self.token)
        response = self.client.patch(
            reverse('question-detail', args=[self.public_id, question['id']]),
            {'prompt': 'What is two plus two?'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data['options']), 3)

    def test_switching_away_from_choice_type_clears_stale_options(self):
        question = self.add_question(self.public_id, self.token)
        response = self.client.patch(
            reverse('question-detail', args=[self.public_id, question['id']]),
            {'type': Question.Type.FILL_BLANK, 'accepted_answers': ['4', 'four']},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['options'], [])

    def test_deleting_a_question_closes_the_numbering_gap(self):
        first = self.add_question(self.public_id, self.token, prompt='One')
        second = self.add_question(self.public_id, self.token, prompt='Two')
        third = self.add_question(self.public_id, self.token, prompt='Three')
        self.assertEqual([first['order'], second['order'], third['order']], [0, 1, 2])

        self.client.delete(
            reverse('question-detail', args=[self.public_id, second['id']]),
            **self.admin_headers(self.token),
        )
        orders = list(
            Question.objects.filter(test__public_id=self.public_id)
            .order_by('order').values_list('order', flat=True)
        )
        self.assertEqual(orders, [0, 1])

    def test_reorder_rejects_a_partial_id_list(self):
        first = self.add_question(self.public_id, self.token, prompt='One')
        self.add_question(self.public_id, self.token, prompt='Two')
        response = self.client.post(
            reverse('question-reorder', args=[self.public_id]),
            {'order': [first['id']]}, format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_free_tests_cap_questions(self):
        test = Test.objects.get(public_id=self.public_id)
        Question.objects.bulk_create([
            Question(test=test, order=i, type=Question.Type.ESSAY, prompt=f'Q{i}')
            for i in range(Test.MAX_FREE_QUESTIONS)
        ])
        response = self.client.post(
            reverse('question-list', args=[self.public_id]),
            {'type': Question.Type.ESSAY, 'prompt': 'One too many'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('50', response.data['detail'])


class TakeTestTests(FlowTestCase):
    def setUp(self):
        self.public_id, self.token = self.build_test()
        self.question = self.add_question(self.public_id, self.token)
        self.publish(self.public_id, self.token)

    def test_a_draft_test_cannot_be_taken(self):
        draft_id, draft_token = self.build_test(name='Draft')
        self.add_question(draft_id, draft_token)
        response = self.start_attempt(draft_id)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_taker_never_receives_the_answer_key(self):
        response = self.start_attempt(self.public_id)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        body = response.json()
        self.assertNotIn('is_correct', str(body))
        self.assertNotIn('accepted_answers', str(body))
        for question in body['questions']:
            for option in question['options']:
                self.assertEqual(set(option), {'id', 'text'})

    def test_passcode_is_enforced(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'passcode': 'let-me-in'}, format='json', **self.admin_headers(self.token),
        )
        refused = self.start_attempt(self.public_id, passcode='wrong')
        self.assertEqual(refused.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('passcode', refused.data)

        allowed = self.start_attempt(self.public_id, passcode='let-me-in')
        self.assertEqual(allowed.status_code, status.HTTP_201_CREATED)

    def test_name_is_required_when_the_test_asks_for_one(self):
        response = self.start_attempt(self.public_id, name='')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('name', response.data)

    def test_full_run_scores_correctly(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']
        question = started['questions'][0]
        correct_option = next(o['id'] for o in question['options'] if o['text'] == '4')

        self.answer(attempt_token, question['id'], {'option': correct_option})
        result = self.submit(attempt_token).json()

        self.assertEqual(Decimal(str(result['percent'])), Decimal('100.00'))
        self.assertEqual(result['responses'][0]['state'], State.CORRECT)

    def test_wrong_answer_scores_zero(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']
        question = started['questions'][0]
        wrong_option = next(o['id'] for o in question['options'] if o['text'] == '3')

        self.answer(attempt_token, question['id'], {'option': wrong_option})
        result = self.submit(attempt_token).json()

        self.assertEqual(Decimal(str(result['percent'])), Decimal('0.00'))
        self.assertEqual(result['responses'][0]['state'], State.INCORRECT)

    def test_unanswered_question_is_blank_not_incorrect(self):
        started = self.start_attempt(self.public_id).json()
        result = self.submit(started['attempt_token']).json()
        self.assertEqual(result['responses'][0]['state'], State.BLANK)

    def test_an_attempt_can_be_resumed(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']
        question = started['questions'][0]
        chosen = question['options'][0]['id']
        self.answer(attempt_token, question['id'], {'option': chosen})

        resumed = self.client.get(
            reverse('attempt-state'), HTTP_X_ATTEMPT_TOKEN=attempt_token
        )
        self.assertEqual(resumed.status_code, status.HTTP_200_OK)
        self.assertEqual(resumed.data['answers'][0]['answer'], {'option': chosen})

    def test_an_attempt_token_cannot_read_another_attempt(self):
        first = self.start_attempt(self.public_id, name='First').json()
        second = self.start_attempt(self.public_id, name='Second').json()
        self.assertNotEqual(first['attempt_token'], second['attempt_token'])

        state = self.client.get(
            reverse('attempt-state'), HTTP_X_ATTEMPT_TOKEN=first['attempt_token']
        )
        self.assertEqual(state.data['taker_name'], 'First')

    def test_requests_with_no_attempt_token_are_refused(self):
        self.assertEqual(
            self.client.get(reverse('attempt-state')).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_resubmitting_does_not_rescore(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']
        question = started['questions'][0]
        correct = next(o['id'] for o in question['options'] if o['text'] == '4')
        self.answer(attempt_token, question['id'], {'option': correct})
        self.submit(attempt_token)

        # A second submit must return the same result, not re-grade a now-empty
        # answer set or create a second attempt.
        again = self.submit(attempt_token).json()
        self.assertEqual(Decimal(str(again['percent'])), Decimal('100.00'))
        self.assertEqual(Attempt.objects.count(), 1)

    def test_answers_cannot_be_saved_after_submitting(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']
        self.submit(attempt_token)
        late = self.answer(attempt_token, started['questions'][0]['id'], {'option': 1})
        self.assertEqual(late.status_code, status.HTTP_409_CONFLICT)

    def test_third_tab_switch_blocks_the_attempt(self):
        started = self.start_attempt(self.public_id).json()
        attempt_token = started['attempt_token']

        for _ in range(2):
            response = self.client.post(
                reverse('attempt-violation'),
                {'kind': 'tab_switch'},
                format='json',
                HTTP_X_ATTEMPT_TOKEN=attempt_token,
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertFalse(response.data['blocked'])

        response = self.client.post(
            reverse('attempt-violation'),
            {'kind': 'tab_switch'},
            format='json',
            HTTP_X_ATTEMPT_TOKEN=attempt_token,
        )
        self.assertTrue(response.data['blocked'])

        blocked_answer = self.answer(
            attempt_token,
            started['questions'][0]['id'],
            {'option': started['questions'][0]['options'][0]['id']},
        )
        self.assertEqual(blocked_answer.status_code, status.HTTP_423_LOCKED)

        blocked_submit = self.submit(attempt_token)
        self.assertEqual(blocked_submit.status_code, status.HTTP_423_LOCKED)

    def test_attempt_limit_is_enforced_per_name(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'max_attempts': 1}, format='json', **self.admin_headers(self.token),
        )
        first = self.start_attempt(self.public_id, name='Joanne').json()
        self.submit(first['attempt_token'])

        blocked = self.start_attempt(self.public_id, name='Joanne')
        self.assertEqual(blocked.status_code, status.HTTP_403_FORBIDDEN)

        # A different person is unaffected.
        other = self.start_attempt(self.public_id, name='Roger')
        self.assertEqual(other.status_code, status.HTTP_201_CREATED)

    def test_candidate_never_sees_results_even_if_settings_allow(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'show_score': True, 'show_responses': True,
             'show_correctness': True, 'show_correct_answer': True},
            format='json', **self.admin_headers(self.token),
        )
        started = self.start_attempt(self.public_id).json()
        receipt = self.submit(started['attempt_token']).receipt.json()
        self.assertEqual(receipt['status'], Attempt.Status.SUBMITTED)
        for hidden in ('percent', 'points_earned', 'points_possible', 'passed',
                       'result_message', 'responses'):
            self.assertNotIn(hidden, receipt)
        self.assertFalse(receipt['show_score'])
        self.assertFalse(receipt['show_responses'])

    def test_closed_test_refuses_new_attempts(self):
        self.client.post(
            reverse('test-publish', args=[self.public_id]),
            {'action': 'close'}, format='json', **self.admin_headers(self.token),
        )
        response = self.start_attempt(self.public_id)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class GradingTests(FlowTestCase):
    """Per-type answer-key matching."""

    def setUp(self):
        self.public_id, self.token = self.build_test()

    def _run(self, question_payload, answer):
        question = self.add_question(self.public_id, self.token, **question_payload)
        self.publish(self.public_id, self.token)
        started = self.start_attempt(self.public_id).json()
        token = started['attempt_token']
        delivered = started['questions'][0]
        self.answer(token, delivered['id'], answer(delivered))
        return self.submit(token).json(), question

    def test_fill_blank_is_case_insensitive_by_default(self):
        result, _ = self._run(
            {
                'type': Question.Type.FILL_BLANK,
                'prompt': 'Powerhouse of the cell?',
                'accepted_answers': ['mitochondria'],
                'options': [],
            },
            lambda q: {'text': '  MITOCHONDRIA  '},
        )
        self.assertEqual(result['responses'][0]['state'], State.CORRECT)

    def test_fill_blank_respects_case_sensitivity(self):
        result, _ = self._run(
            {
                'type': Question.Type.FILL_BLANK,
                'prompt': 'Spell it exactly',
                'accepted_answers': ['DNA'],
                'case_sensitive': True,
                'options': [],
            },
            lambda q: {'text': 'dna'},
        )
        self.assertEqual(result['responses'][0]['state'], State.INCORRECT)

    def test_essay_is_pending_not_scored(self):
        result, _ = self._run(
            {'type': Question.Type.ESSAY, 'prompt': 'Discuss.', 'points': '5.00', 'options': []},
            lambda q: {'text': 'A thoughtful answer.'},
        )
        self.assertEqual(result['responses'][0]['state'], State.PENDING)
        self.assertTrue(result['needs_manual_grading'])
        # Pending points count toward the denominator but not the numerator, so
        # the score reads 0 of 5 until a human grades it.
        self.assertEqual(Decimal(str(result['points_possible'])), Decimal('5.00'))
        self.assertEqual(Decimal(str(result['points_earned'])), Decimal('0.00'))

    def test_choose_many_is_all_or_nothing_by_default(self):
        result, _ = self._run(
            {
                'type': Question.Type.MC_MANY,
                'prompt': 'Pick the even numbers',
                'points': '4.00',
                'options': [
                    {'order': 0, 'text': '2', 'is_correct': True},
                    {'order': 1, 'text': '3', 'is_correct': False},
                    {'order': 2, 'text': '4', 'is_correct': True},
                ],
            },
            lambda q: {'options': [q['options'][0]['id']]},
        )
        self.assertEqual(result['responses'][0]['state'], State.INCORRECT)

    def test_choose_many_awards_partial_credit_when_enabled(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'partial_credit': True}, format='json', **self.admin_headers(self.token),
        )
        question = self.add_question(
            self.public_id, self.token,
            type=Question.Type.MC_MANY,
            prompt='Pick the even numbers',
            points='4.00',
            options=[
                {'order': 0, 'text': '2', 'is_correct': True},
                {'order': 1, 'text': '3', 'is_correct': False},
                {'order': 2, 'text': '4', 'is_correct': True},
            ],
        )
        self.publish(self.public_id, self.token)
        started = self.start_attempt(self.public_id).json()
        delivered = next(q for q in started['questions'] if q['id'] == question['id'])
        two = next(o['id'] for o in delivered['options'] if o['text'] == '2')

        self.answer(started['attempt_token'], question['id'], {'options': [two]})
        result = self.submit(started['attempt_token']).json()

        item = next(r for r in result['responses'] if r['question'] == question['id'])
        self.assertEqual(item['state'], State.PARTIAL)
        # One of two correct boxes, no wrong ones: half of 4 points.
        self.assertEqual(Decimal(str(item['points_awarded'])), Decimal('2.00'))

    def test_partial_credit_never_goes_negative(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'partial_credit': True}, format='json', **self.admin_headers(self.token),
        )
        question = self.add_question(
            self.public_id, self.token,
            type=Question.Type.MC_MANY,
            prompt='Pick the even numbers',
            points='4.00',
            options=[
                {'order': 0, 'text': '2', 'is_correct': True},
                {'order': 1, 'text': '3', 'is_correct': False},
                {'order': 2, 'text': '5', 'is_correct': False},
            ],
        )
        self.publish(self.public_id, self.token)
        started = self.start_attempt(self.public_id).json()
        delivered = next(q for q in started['questions'] if q['id'] == question['id'])
        wrong = [o['id'] for o in delivered['options'] if o['text'] in ('3', '5')]

        self.answer(started['attempt_token'], question['id'], {'options': wrong})
        result = self.submit(started['attempt_token']).json()

        item = next(r for r in result['responses'] if r['question'] == question['id'])
        self.assertEqual(Decimal(str(item['points_awarded'])), Decimal('0.00'))

    def test_ungraded_question_is_recorded_but_scores_nothing(self):
        self.add_question(
            self.public_id, self.token,
            type=Question.Type.MC_ONE, prompt='Graded', points='1.00',
        )
        survey = self.add_question(
            self.public_id, self.token,
            type=Question.Type.MC_ONE,
            prompt='How was this course?',
            is_graded=False,
            points='10.00',
            options=[
                {'order': 0, 'text': 'Good', 'is_correct': False},
                {'order': 1, 'text': 'Bad', 'is_correct': False},
            ],
        )
        self.publish(self.public_id, self.token)
        started = self.start_attempt(self.public_id).json()
        delivered = next(q for q in started['questions'] if q['id'] == survey['id'])
        self.answer(
            started['attempt_token'], survey['id'],
            {'option': delivered['options'][0]['id']},
        )
        result = self.submit(started['attempt_token']).json()

        item = next(r for r in result['responses'] if r['question'] == survey['id'])
        self.assertEqual(item['state'], State.ANSWERED)
        # The ungraded question's 10 points stay out of the total.
        self.assertEqual(Decimal(str(result['points_possible'])), Decimal('1.00'))

    def test_shuffled_options_still_grade_against_the_right_answer(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'shuffle_options': True}, format='json', **self.admin_headers(self.token),
        )
        self.add_question(self.public_id, self.token)
        self.publish(self.public_id, self.token)

        started = self.start_attempt(self.public_id).json()
        delivered = started['questions'][0]
        # Find '4' wherever the shuffle put it.
        correct = next(o['id'] for o in delivered['options'] if o['text'] == '4')
        self.answer(started['attempt_token'], delivered['id'], {'option': correct})
        result = self.submit(started['attempt_token']).json()
        self.assertEqual(result['responses'][0]['state'], State.CORRECT)


class ResultsTests(FlowTestCase):
    def setUp(self):
        self.public_id, self.token = self.build_test()
        self.question = self.add_question(self.public_id, self.token)
        self.publish(self.public_id, self.token)

    def take(self, name, correct=True):
        started = self.start_attempt(self.public_id, name=name).json()
        delivered = started['questions'][0]
        wanted = '4' if correct else '3'
        option = next(o['id'] for o in delivered['options'] if o['text'] == wanted)
        self.answer(started['attempt_token'], delivered['id'], {'option': option})
        self.submit(started['attempt_token'])
        return started

    def results(self, **params):
        return self.client.get(
            reverse('results-list', args=[self.public_id]),
            params, **self.admin_headers(self.token),
        )

    def test_results_require_admin_access(self):
        response = self.client.get(reverse('results-list', args=[self.public_id]))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_stats_and_rows(self):
        self.take('Joanne', correct=True)
        self.take('Roger', correct=False)

        response = self.results()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        stats = response.data['stats']
        self.assertEqual(stats['count'], 2)
        self.assertEqual(stats['score_max'], 100.0)
        self.assertEqual(stats['score_min'], 0.0)
        self.assertEqual(stats['score_avg'], 50.0)
        self.assertEqual(len(response.data['rows']), 2)

    def test_histogram_buckets_scores(self):
        self.take('Joanne', correct=True)
        response = self.results()
        histogram = response.data['stats']['histogram']
        self.assertEqual(len(histogram), 10)
        self.assertEqual(histogram[9]['label'], '90-100')
        self.assertEqual(histogram[9]['count'], 1)

    def test_per_question_stats(self):
        self.take('Joanne', correct=True)
        self.take('Roger', correct=False)
        response = self.results()
        per_question = response.data['stats']['per_question']
        self.assertEqual(len(per_question), 1)
        self.assertEqual(per_question[0]['percent_correct'], 50.0)

    def test_search_by_name(self):
        self.take('Joanne')
        self.take('Roger')
        self.assertEqual(len(self.results(search='joanne').data['rows']), 1)

    def test_search_wildcard(self):
        self.take('Matthew')
        self.take('Roger')
        rows = self.results(search='mat%').data['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['taker_name'], 'Matthew')

    def test_tagging_then_filtering_by_tag(self):
        started = self.take('Joanne')
        attempt_id = Attempt.objects.get(token=started['attempt_token']).id
        self.take('Roger')

        bulk = self.client.post(
            reverse('results-bulk', args=[self.public_id]),
            {'ids': [attempt_id], 'action': 'add_tags', 'tags': ['period3']},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(bulk.status_code, status.HTTP_200_OK)

        rows = self.results(search='tags:period3').data['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['taker_name'], 'Joanne')

    def test_archived_results_are_hidden_until_asked_for(self):
        started = self.take('Joanne')
        attempt_id = Attempt.objects.get(token=started['attempt_token']).id
        self.client.post(
            reverse('results-bulk', args=[self.public_id]),
            {'ids': [attempt_id], 'action': 'archive'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(len(self.results().data['rows']), 0)
        self.assertEqual(len(self.results(search='tags:archived').data['rows']), 1)

    def test_delete_is_a_soft_delete_and_restorable(self):
        started = self.take('Joanne')
        attempt_id = Attempt.objects.get(token=started['attempt_token']).id

        self.client.post(
            reverse('results-bulk', args=[self.public_id]),
            {'ids': [attempt_id], 'action': 'delete'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(len(self.results().data['rows']), 0)
        self.assertTrue(Attempt.objects.filter(pk=attempt_id).exists())
        self.assertEqual(len(self.results(search='tags:trash').data['rows']), 1)

        self.client.post(
            reverse('results-bulk', args=[self.public_id]),
            {'ids': [attempt_id], 'action': 'restore'},
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(len(self.results().data['rows']), 1)

    def test_manual_score_override_retotals_the_attempt(self):
        self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'show_score': True}, format='json', **self.admin_headers(self.token),
        )
        essay = self.add_question(
            self.public_id, self.token,
            type=Question.Type.ESSAY, prompt='Discuss.', points='4.00', options=[],
        )
        started = self.start_attempt(self.public_id, name='Joanne').json()
        self.answer(started['attempt_token'], essay['id'], {'text': 'An answer.'})
        self.submit(started['attempt_token'])

        attempt = Attempt.objects.get(token=started['attempt_token'])
        detail = self.client.get(
            reverse('results-detail', args=[self.public_id, attempt.id]),
            **self.admin_headers(self.token),
        )
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        essay_response = next(
            r for r in detail.data['responses'] if r['question'] == essay['id']
        )
        self.assertEqual(essay_response['state'], State.PENDING)

        graded = self.client.patch(
            reverse('results-detail', args=[self.public_id, attempt.id]),
            [{'response': essay_response['id'], 'points_awarded': '4.00',
              'comment': 'Well argued.'}],
            format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(graded.status_code, status.HTTP_200_OK)
        updated = next(r for r in graded.data['responses'] if r['question'] == essay['id'])
        self.assertEqual(updated['state'], State.CORRECT)
        self.assertTrue(updated['manually_scored'])

        attempt.refresh_from_db()
        self.assertEqual(attempt.points_earned, Decimal('4.00'))

    def test_question_added_later_shows_as_not_seen(self):
        """The grid must line up even when the test changed under it."""
        self.take('Joanne')
        late = self.add_question(self.public_id, self.token, prompt='Added later')

        rows = self.results().data['rows']
        states = {cell['question']: cell['state'] for cell in rows[0]['question_states']}
        self.assertEqual(states[late['id']], State.NOT_SEEN)
        self.assertEqual(states[self.question['id']], State.CORRECT)

    def test_point_grid_csv(self):
        self.take('Joanne', correct=True)
        response = self.client.get(
            reverse('results-export', args=[self.public_id]),
            {'grid': 'point'}, **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Type'], 'text/csv')
        body = response.content.decode()
        self.assertIn('Name', body)
        self.assertIn('Joanne', body)
        self.assertIn('Q1', body)

    def test_response_grid_csv_contains_the_chosen_text(self):
        self.take('Joanne', correct=True)
        response = self.client.get(
            reverse('results-export', args=[self.public_id]),
            {'grid': 'response'}, **self.admin_headers(self.token),
        )
        self.assertIn('Joanne', response.content.decode())
        # The response grid shows what they picked, not the points.
        self.assertIn('4', response.content.decode())

    def test_export_honours_the_search(self):
        self.take('Joanne')
        self.take('Roger')
        response = self.client.get(
            reverse('results-export', args=[self.public_id]),
            {'grid': 'point', 'search': 'joanne'}, **self.admin_headers(self.token),
        )
        body = response.content.decode()
        self.assertIn('Joanne', body)
        self.assertNotIn('Roger', body)


class ResponseLimitTests(FlowTestCase):
    def test_free_test_stops_accepting_responses_at_the_cap(self):
        public_id, token = self.build_test()
        self.add_question(public_id, token)
        self.publish(public_id, token)

        test = Test.objects.get(public_id=public_id)
        Attempt.objects.bulk_create([
            Attempt(test=test, taker_name=f'Taker {i}', token=f'token-{i}',
                    status=Attempt.Status.SUBMITTED)
            for i in range(Test.MAX_FREE_RESPONSES)
        ])

        blocked = self.start_attempt(public_id, name='One too many')
        self.assertEqual(blocked.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('limit', blocked.data['detail'].lower())


class QuestionImportTests(FlowTestCase):
    """The CSV template, and bringing a filled-in one back."""

    def setUp(self):
        self.public_id, self.token = self.build_test()

    def upload(self, text, name='paper.csv'):
        return self.upload_bytes(name, text.encode('utf-8'))

    def upload_bytes(self, name, raw):
        return self.client.post(
            reverse('question-import', args=[self.public_id]),
            {'file': SimpleUploadedFile(name, raw, 'text/csv')},
            format='multipart', **self.admin_headers(self.token),
        )

    def test_template_downloads_with_a_worked_example_per_type(self):
        response = self.client.get(
            reverse('question-template', args=[self.public_id]),
            **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.content.decode('utf-8')
        self.assertIn('attachment;', response['Content-Disposition'])
        for code in ('mc_one', 'mc_many', 'true_false', 'fill_blank', 'essay'):
            self.assertIn(code, body)

    def test_the_template_imports_unchanged(self):
        """The file we hand out must be a file we accept back."""
        template = self.client.get(
            reverse('question-template', args=[self.public_id]),
            **self.admin_headers(self.token),
        ).content.decode('utf-8')

        response = self.upload(template)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['created'], 5)

        types = list(Test.objects.get(public_id=self.public_id)
                     .questions.order_by('order').values_list('type', flat=True))
        self.assertEqual(types, [
            Question.Type.MC_ONE, Question.Type.MC_MANY, Question.Type.TRUE_FALSE,
            Question.Type.FILL_BLANK, Question.Type.ESSAY,
        ])

    def test_each_type_keeps_its_answer_key(self):
        self.upload(
            'type,question,points,correct,choice_a,choice_b,choice_c,case_sensitive\n'
            'mc_one,Pick B,1,b,A thing,B thing,C thing,\n'
            'mc_many,"Pick A and C",2,a c,A thing,B thing,C thing,\n'
            'true_false,The sky is blue,1,true,,,,\n'
            'fill_blank,Two plus two,1,4 | four,,,,yes\n'
        )
        questions = list(Test.objects.get(public_id=self.public_id)
                         .questions.order_by('order').prefetch_related('options'))

        self.assertEqual([o.text for o in questions[0].options.all() if o.is_correct], ['B thing'])
        self.assertEqual(
            sorted(o.text for o in questions[1].options.all() if o.is_correct),
            ['A thing', 'C thing'],
        )
        self.assertEqual([o.text for o in questions[2].options.all() if o.is_correct], ['True'])
        self.assertEqual(questions[3].accepted_answers, ['4', 'four'])
        self.assertTrue(questions[3].case_sensitive)

    def test_a_bad_row_imports_nothing_at_all(self):
        response = self.upload(
            'type,question,points,correct,choice_a,choice_b\n'
            'mc_one,Good question,1,a,Right,Wrong\n'
            'telepathy,Bad type,1,a,Right,Wrong\n'
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Row 3', ' '.join(response.data['errors']))
        # The good row is not quietly kept: all or nothing.
        self.assertEqual(Question.objects.count(), 0)

    def test_a_key_naming_a_missing_choice_is_refused(self):
        response = self.upload(
            'type,question,points,correct,choice_a,choice_b\n'
            'mc_one,Which?,1,d,Right,Wrong\n'
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('no choice with that letter', ' '.join(response.data['errors']))

    def test_a_graded_choice_row_with_no_key_is_refused_by_the_serializer(self):
        """The import must not be a way around the builder's own rules."""
        response = self.upload(
            'type,question,points,correct,choice_a,choice_b\n'
            'mc_one,Which?,1,,Right,Wrong\n'
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Question.objects.count(), 0)

    def test_comment_and_blank_lines_are_skipped(self):
        response = self.upload(
            'type,question,points,correct,choice_a,choice_b\n'
            '\n'
            '# this line explains the format,,,,,\n'
            'mc_one,Real question,1,a,Right,Wrong\n'
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['created'], 1)

    def test_an_excel_byte_order_mark_does_not_break_the_header(self):
        text = '\ufefftype,question,points,correct,choice_a,choice_b\n' \
               'mc_one,From Excel,1,a,Right,Wrong\n'
        response = self.upload(text)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_import_cannot_exceed_the_free_question_limit(self):
        rows = ''.join(
            f'mc_one,Question {n},1,a,Right,Wrong\n' for n in range(Test.MAX_FREE_QUESTIONS + 1)
        )
        response = self.upload('type,question,points,correct,choice_a,choice_b\n' + rows)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('free limit', ' '.join(response.data['errors']))
        self.assertEqual(Question.objects.count(), 0)

    def test_only_csv_files_are_accepted(self):
        response = self.client.post(
            reverse('question-import', args=[self.public_id]),
            {'file': SimpleUploadedFile(
                'paper.xlsx', b'PK\x03\x04 pretend workbook',
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )},
            format='multipart', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('CSV only', response.data['detail'])
        self.assertEqual(Question.objects.count(), 0)

    def test_a_workbook_renamed_to_csv_is_still_refused(self):
        """Save As keeps the name you typed, so the bytes get the last word."""
        response = self.upload_bytes('paper.csv', b'PK\x03\x04 pretend workbook')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Excel workbook', response.data['detail'])
        self.assertEqual(Question.objects.count(), 0)

    def test_binary_with_no_known_signature_is_refused(self):
        response = self.upload_bytes('paper.csv', b'type,question\n\x00\x00\x00binary')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not text', response.data['detail'])

    def test_a_capitalised_csv_extension_is_fine(self):
        response = self.upload(
            'type,question,points,correct,choice_a,choice_b\n'
            'mc_one,Shouty filename,1,a,Right,Wrong\n',
            name='PAPER.CSV',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_the_template_says_csv_only(self):
        body = self.client.get(
            reverse('question-template', args=[self.public_id]),
            **self.admin_headers(self.token),
        ).content.decode('utf-8')
        self.assertIn('CSV only', body)
        self.assertIn('.xlsx', body)

    def test_import_needs_the_admin_token(self):
        response = self.client.post(
            reverse('question-import', args=[self.public_id]),
            {'file': SimpleUploadedFile('p.csv', b'type,question\nessay,Hi\n', 'text/csv')},
            format='multipart',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class CandidateCapTests(FlowTestCase):
    """How many different people may sit one exam."""

    def setUp(self):
        self.public_id, self.token = self.build_test()
        self.add_question(self.public_id, self.token)
        self.publish(self.public_id, self.token)

    def set_cap(self, value, **extra):
        response = self.client.patch(
            reverse('test-settings', args=[self.public_id]),
            {'max_candidates': value, **extra}, format='json',
            **self.admin_headers(self.token),
        )
        return response

    def test_newcomers_are_refused_once_every_place_is_taken(self):
        self.assertEqual(self.set_cap(2).status_code, status.HTTP_200_OK)
        self.assertEqual(self.start_attempt(self.public_id, name='Ann').status_code, 201)
        self.assertEqual(self.start_attempt(self.public_id, name='Ben').status_code, 201)

        third = self.start_attempt(self.public_id, name='Cal')
        self.assertEqual(third.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('This exam is full', third.data['detail'])

    def test_someone_with_a_place_can_still_come_back(self):
        """The cap counts people, not attempts — that is max_attempts' job."""
        self.set_cap(1)
        first = self.start_attempt(self.public_id, name='Ann')
        self.submit(first.data['attempt_token'])

        again = self.start_attempt(self.public_id, name='ann ')  # case and spacing differ
        self.assertEqual(again.status_code, status.HTTP_201_CREATED, again.data)

    def test_an_id_identifies_a_candidate_ahead_of_their_name(self):
        self.set_cap(1, require_identifier=True)
        self.start_attempt(self.public_id, name='Ann', identifier='S-001')
        # Same person, name typed differently: still one candidate.
        back = self.start_attempt(self.public_id, name='Annie', identifier='s-001')
        self.assertEqual(back.status_code, status.HTTP_201_CREATED, back.data)
        # Different id, same name: a different person, and there is no room.
        other = self.start_attempt(self.public_id, name='Ann', identifier='S-002')
        self.assertEqual(other.status_code, status.HTTP_403_FORBIDDEN)

    def test_unidentified_candidates_each_take_a_place(self):
        self.set_cap(2, require_name=False)
        self.assertEqual(self.start_attempt(self.public_id, name='').status_code, 201)
        self.assertEqual(self.start_attempt(self.public_id, name='').status_code, 201)
        self.assertEqual(self.start_attempt(self.public_id, name='').status_code, 403)

    def test_trashing_an_attempt_gives_its_place_back(self):
        self.set_cap(1)
        self.start_attempt(self.public_id, name='Ann')
        Attempt.objects.filter(test__public_id=self.public_id).update(deleted_at=timezone.now())
        self.assertEqual(self.start_attempt(self.public_id, name='Ben').status_code, 201)

    def test_archiving_does_not_give_a_place_back(self):
        """Archiving tidies the page; the person still sat the paper."""
        self.set_cap(1)
        self.start_attempt(self.public_id, name='Ann')
        Attempt.objects.filter(test__public_id=self.public_id).update(is_archived=True)
        self.assertEqual(self.start_attempt(self.public_id, name='Ben').status_code, 403)

    def test_zero_is_not_a_cap(self):
        response = self.set_cap(0)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('max_candidates', response.data)

    def test_blank_means_no_cap(self):
        self.set_cap(1)
        self.start_attempt(self.public_id, name='Ann')
        self.assertEqual(self.set_cap(None).status_code, status.HTTP_200_OK)
        self.assertEqual(self.start_attempt(self.public_id, name='Ben').status_code, 201)

    def test_the_public_page_shows_places_left(self):
        self.set_cap(3)
        self.start_attempt(self.public_id, name='Ann')
        public = self.client.get(reverse('public-test', args=[self.public_id])).data
        self.assertEqual(public['candidate_limit'], 3)
        self.assertEqual(public['places_left'], 2)
        # Full is not closed: a returning candidate must still reach the form.
        self.assertTrue(public['is_open'])

    def test_settings_report_how_many_candidates_have_a_place(self):
        self.set_cap(5)
        self.start_attempt(self.public_id, name='Ann')
        self.start_attempt(self.public_id, name='Ann')
        self.start_attempt(self.public_id, name='Ben')
        settings_data = self.client.get(
            reverse('test-settings', args=[self.public_id]), **self.admin_headers(self.token),
        ).data
        self.assertEqual(settings_data['candidate_count'], 2)


class CoAdministratorTests(FlowTestCase):
    """Other accounts the owner lets run an exam."""

    def setUp(self):
        self.owner = self.author('owner@example.com')
        self.colleague = self.author('colleague@example.com')
        self.stranger = self.author('stranger@example.com')
        self.public_id, self.token = self.build_test(owner=self.owner)

    def as_user(self, user):
        self.client.force_authenticate(user=user)

    def add(self, email, by=None):
        self.as_user(by or self.owner)
        response = self.client.post(
            reverse('test-administrators', args=[self.public_id]),
            {'email': email}, format='json',
        )
        self.client.force_authenticate(user=None)
        return response

    def test_a_co_administrator_runs_the_exam_from_their_own_account(self):
        self.assertEqual(self.add('Colleague@Example.com').status_code, status.HTTP_201_CREATED)

        self.as_user(self.colleague)
        self.assertEqual(
            self.client.get(reverse('question-list', args=[self.public_id])).status_code, 200,
        )
        settings_data = self.client.get(reverse('test-settings', args=[self.public_id])).data
        self.assertEqual(settings_data['viewer_role'], 'co_admin')

    def test_an_account_that_was_not_added_is_refused(self):
        self.add('colleague@example.com')
        self.as_user(self.stranger)
        response = self.client.get(reverse('question-list', args=[self.public_id]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_exam_appears_on_the_co_administrators_dashboard(self):
        self.add('colleague@example.com')
        self.as_user(self.colleague)
        rows = self.client.get(reverse('test-mine')).data
        self.assertEqual([(r['public_id'], r['role']) for r in rows], [(self.public_id, 'co_admin')])

        self.as_user(self.owner)
        rows = self.client.get(reverse('test-mine')).data
        self.assertEqual([r['role'] for r in rows], ['owner'])

    def test_only_the_owner_can_add_administrators(self):
        self.add('colleague@example.com')
        response = self.add('stranger@example.com', by=self.colleague)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            TestAdministrator.objects.filter(user=self.stranger).exists()
        )

    def test_the_password_alone_cannot_add_administrators(self):
        response = self.client.post(
            reverse('test-administrators', args=[self.public_id]),
            {'email': 'colleague@example.com'}, format='json',
            **self.admin_headers(self.token),
        )
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
        self.assertFalse(TestAdministrator.objects.exists())

    def test_the_password_alone_cannot_list_administrators(self):
        """The list carries emails; the exam password must not harvest them."""
        self.add('colleague@example.com')
        response = self.client.get(
            reverse('test-administrators', args=[self.public_id]),
            **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_co_administrator_cannot_delete_the_exam(self):
        self.add('colleague@example.com')
        self.as_user(self.colleague)
        response = self.client.delete(reverse('test-settings', args=[self.public_id]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Test.objects.filter(public_id=self.public_id).exists())

        self.as_user(self.owner)
        response = self.client.delete(reverse('test-settings', args=[self.public_id]))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_an_unknown_email_is_refused_plainly(self):
        response = self.add('nobody@example.com')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('No Examine account', response.data['email'][0])

    def test_the_owner_cannot_add_themselves(self):
        response = self.add('owner@example.com')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_adding_someone_twice_keeps_one_grant(self):
        self.assertEqual(self.add('colleague@example.com').status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.add('colleague@example.com').status_code, status.HTTP_200_OK)
        self.assertEqual(TestAdministrator.objects.count(), 1)

    def test_removing_a_co_administrator_revokes_access(self):
        self.add('colleague@example.com')
        self.as_user(self.owner)
        response = self.client.delete(
            reverse('test-administrator-detail', args=[self.public_id, self.colleague.id])
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.as_user(self.colleague)
        response = self.client.get(reverse('question-list', args=[self.public_id]))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_co_administrator_can_leave_but_not_remove_others(self):
        self.add('colleague@example.com')
        self.add('stranger@example.com')
        self.as_user(self.colleague)

        others = self.client.delete(
            reverse('test-administrator-detail', args=[self.public_id, self.stranger.id])
        )
        self.assertEqual(others.status_code, status.HTTP_403_FORBIDDEN)

        leave = self.client.delete(
            reverse('test-administrator-detail', args=[self.public_id, self.colleague.id])
        )
        self.assertEqual(leave.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            list(TestAdministrator.objects.values_list('user__email', flat=True)),
            ['stranger@example.com'],
        )

    def test_the_list_names_the_owner_and_each_co_administrator(self):
        self.add('colleague@example.com')
        self.as_user(self.colleague)
        data = self.client.get(reverse('test-administrators', args=[self.public_id])).data
        self.assertEqual(data['owner']['email'], 'owner@example.com')
        self.assertEqual([a['email'] for a in data['administrators']], ['colleague@example.com'])
        self.assertEqual(data['viewer_role'], 'co_admin')


class AuthorAccountTests(APITestCase):
    def test_register_and_see_an_empty_dashboard(self):
        registered = self.client.post(
            reverse('author-register'),
            {'email': 'author@example.com', 'full_name': 'An Author',
             'password': 'a-good-long-password'},
            format='json',
        )
        self.assertEqual(registered.status_code, status.HTTP_201_CREATED, registered.data)
        access = registered.data['tokens']['access']

        dashboard = self.client.get(
            reverse('test-mine'), HTTP_AUTHORIZATION=f'Bearer {access}'
        )
        self.assertEqual(dashboard.status_code, status.HTTP_200_OK)
        self.assertEqual(dashboard.data, [])

    def test_a_signed_in_author_owns_the_tests_they_build(self):
        self.client.post(
            reverse('author-register'),
            {'email': 'author@example.com', 'full_name': 'An Author',
             'password': 'a-good-long-password'},
            format='json',
        )
        logged_in = self.client.post(
            reverse('author-login'),
            {'email': 'author@example.com', 'password': 'a-good-long-password'},
            format='json',
        )
        access = logged_in.data['tokens']['access']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')

        created = self.client.post(
            reverse('test-create'), {'name': 'Owned Test', 'password': 'pw1234'},
            format='json',
        )
        public_id = created.data['test']['public_id']
        self.assertEqual(Test.objects.get(public_id=public_id).owner.email, 'author@example.com')

        dashboard = self.client.get(reverse('test-mine'))
        self.assertEqual(len(dashboard.data), 1)
        self.assertEqual(dashboard.data[0]['name'], 'Owned Test')

    def test_an_owner_administers_their_test_without_the_password(self):
        self.client.post(
            reverse('author-register'),
            {'email': 'author@example.com', 'full_name': 'An Author',
             'password': 'a-good-long-password'},
            format='json',
        )
        logged_in = self.client.post(
            reverse('author-login'),
            {'email': 'author@example.com', 'password': 'a-good-long-password'},
            format='json',
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {logged_in.data['tokens']['access']}")
        created = self.client.post(
            reverse('test-create'), {'name': 'Owned', 'password': 'pw1234'}, format='json'
        )
        public_id = created.data['test']['public_id']

        # No X-Test-Token header: the owner's JWT alone must be enough.
        questions = self.client.get(reverse('question-list', args=[public_id]))
        self.assertEqual(questions.status_code, status.HTTP_200_OK)

    def test_one_author_cannot_administer_anothers_test(self):
        for email in ('first@example.com', 'second@example.com'):
            self.client.post(
                reverse('author-register'),
                {'email': email, 'full_name': 'Author', 'password': 'a-good-long-password'},
                format='json',
            )

        first = self.client.post(
            reverse('author-login'),
            {'email': 'first@example.com', 'password': 'a-good-long-password'}, format='json',
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {first.data['tokens']['access']}")
        created = self.client.post(
            reverse('test-create'), {'name': 'First Author Test', 'password': 'pw1234'},
            format='json',
        )
        public_id = created.data['test']['public_id']

        second = self.client.post(
            reverse('author-login'),
            {'email': 'second@example.com', 'password': 'a-good-long-password'}, format='json',
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {second.data['tokens']['access']}")
        blocked = self.client.get(reverse('question-list', args=[public_id]))
        self.assertEqual(blocked.status_code, status.HTTP_403_FORBIDDEN)

    def test_login_does_not_reveal_whether_an_email_exists(self):
        self.client.post(
            reverse('author-register'),
            {'email': 'real@example.com', 'full_name': 'Real', 'password': 'a-good-long-password'},
            format='json',
        )
        wrong_password = self.client.post(
            reverse('author-login'),
            {'email': 'real@example.com', 'password': 'not-the-password'}, format='json',
        )
        no_such_user = self.client.post(
            reverse('author-login'),
            {'email': 'ghost@example.com', 'password': 'not-the-password'}, format='json',
        )
        self.assertEqual(wrong_password.status_code, no_such_user.status_code)
        self.assertEqual(str(wrong_password.data), str(no_such_user.data))


class PublisherCannotSitTests(FlowTestCase):
    def setUp(self):
        self.owner = self.author()
        self.public_id, token = self.build_test(owner=self.owner)
        self.add_question(self.public_id, token)
        self.publish(self.public_id, token)

    def test_the_owner_is_told_and_refused(self):
        self.client.force_authenticate(user=self.owner)
        page = self.client.get(reverse('public-test', args=[self.public_id]))
        self.assertTrue(page.data['is_admin'])
        response = self.start_attempt(self.public_id)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('manage this exam', response.data['detail'])

    def test_a_co_administrator_is_refused_too(self):
        colleague = self.author('colleague@example.com')
        Test.objects.get(public_id=self.public_id).administrators.create(user=colleague)
        self.client.force_authenticate(user=colleague)
        self.assertEqual(self.start_attempt(self.public_id).status_code, status.HTTP_403_FORBIDDEN)

    def test_candidates_and_other_accounts_still_get_in(self):
        page = self.client.get(reverse('public-test', args=[self.public_id]))
        self.assertFalse(page.data['is_admin'])
        self.assertEqual(self.start_attempt(self.public_id).status_code, status.HTTP_201_CREATED)
        self.client.force_authenticate(user=self.author('stranger@example.com'))
        self.assertEqual(
            self.start_attempt(self.public_id, name='Sam').status_code, status.HTTP_201_CREATED,
        )
