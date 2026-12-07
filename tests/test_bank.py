"""Question bank, one-click exam creation, and the publish-time access rules."""
from django.urls import reverse
from rest_framework import status

from apps.quizzes.models import BankQuestion, Chapter, Question, Test

from .test_flow import FlowTestCase


def mc(prompt, correct='4'):
    return {
        'type': Question.Type.MC_ONE,
        'prompt': prompt,
        'points': '1.00',
        'options': [
            {'order': 0, 'text': '3', 'is_correct': correct == '3'},
            {'order': 1, 'text': '4', 'is_correct': correct == '4'},
        ],
    }


class OneClickCreateTests(FlowTestCase):
    def test_an_exam_can_be_started_with_no_name_or_password(self):
        self.client.force_authenticate(user=self.author())
        response = self.client.post(reverse('test-create'), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        test = Test.objects.get(public_id=response.data['test']['public_id'])
        self.assertEqual(test.name, 'Untitled exam')
        self.assertFalse(test.check_admin_password(''))
        # The owner reaches it through their account, with no token at all.
        settings = self.client.get(reverse('test-settings', args=[test.public_id]))
        self.assertEqual(settings.status_code, status.HTTP_200_OK)


class BankTests(FlowTestCase):
    def setUp(self):
        self.client.force_authenticate(user=self.author())

    def subject(self, name):
        response = self.client.post(reverse('bank-subjects'), {'name': name}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data['id']

    def chapter(self, subject_id, name):
        response = self.client.post(
            reverse('bank-chapters', args=[subject_id]), {'name': name}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data['id']

    def bank_question(self, chapter_id, prompt):
        response = self.client.post(
            reverse('bank-questions', args=[chapter_id]), mc(prompt), format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data['id']

    def new_exam(self):
        response = self.client.post(reverse('test-create'), {}, format='json')
        return response.data['test']['public_id']

    def test_subjects_list_their_chapters_with_counts(self):
        maths = self.subject('Maths')
        algebra = self.chapter(maths, 'Algebra')
        self.bank_question(algebra, 'Q1')
        self.subject('Physics')
        data = self.client.get(reverse('bank-subjects')).data
        self.assertEqual([s['name'] for s in data], ['Maths', 'Physics'])
        self.assertEqual(data[0]['chapters'][0]['question_count'], 1)

    def test_bank_questions_follow_the_builders_rules(self):
        chapter = self.chapter(self.subject('Maths'), 'Algebra')
        bad = mc('No key')
        for option in bad['options']:
            option['is_correct'] = False
        response = self.client.post(reverse('bank-questions', args=[chapter]), bad, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_pick_single_questions_and_whole_chapters_across_subjects(self):
        algebra = self.chapter(self.subject('Maths'), 'Algebra')
        a1 = self.bank_question(algebra, 'Algebra 1')
        self.bank_question(algebra, 'Algebra 2')
        optics = self.chapter(self.subject('Physics'), 'Optics')
        self.bank_question(optics, 'Optics 1')
        self.bank_question(optics, 'Optics 2')

        public_id = self.new_exam()
        url = reverse('question-from-bank', args=[public_id])
        first = self.client.post(url, {'question_ids': [a1], 'chapter_ids': [optics]}, format='json')
        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        self.assertEqual(first.data['added'], 3)

        # The whole Algebra chapter now: the question already copied is skipped.
        second = self.client.post(url, {'chapter_ids': [algebra]}, format='json')
        self.assertEqual(second.data['added'], 1)
        self.assertEqual(second.data['skipped'], 1)
        prompts = [q['prompt'] for q in second.data['questions']]
        self.assertEqual(sorted(prompts), ['Algebra 1', 'Algebra 2', 'Optics 1', 'Optics 2'])

        # The copy carries the answer key, and editing the bank leaves it alone.
        copy = Question.objects.get(test__public_id=public_id, source_id=a1)
        self.assertEqual([o.text for o in copy.options.filter(is_correct=True)], ['4'])
        self.client.patch(reverse('bank-question', args=[a1]), {'prompt': 'Changed'}, format='json')
        copy.refresh_from_db()
        self.assertEqual(copy.prompt, 'Algebra 1')

    def test_another_authors_bank_is_out_of_reach(self):
        chapter = self.chapter(self.subject('Maths'), 'Algebra')
        theirs = self.bank_question(chapter, 'Private')
        self.client.force_authenticate(user=self.author('other@example.com'))
        public_id = self.new_exam()
        response = self.client.post(
            reverse('question-from-bank', args=[public_id]),
            {'question_ids': [theirs]}, format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.get(reverse('bank-question', args=[theirs])).status_code,
            status.HTTP_404_NOT_FOUND,
        )
        self.assertTrue(BankQuestion.objects.filter(pk=theirs).exists())


class PublishAccessTests(FlowTestCase):
    def setUp(self):
        self.public_id, self.token = self.build_test()
        self.add_question(self.public_id, self.token)

    def test_publishing_needs_an_exam_password(self):
        response = self.client.post(
            reverse('test-publish', args=[self.public_id]),
            {'action': 'publish'}, format='json', **self.admin_headers(self.token),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('passcode', response.data)
        self.assertEqual(Test.objects.get(public_id=self.public_id).status, Test.Status.DRAFT)

    def test_attender_needs_the_password_and_a_listed_name(self):
        self.publish(self.public_id, self.token,
                     allowed_candidates=['Asha Rao', ' asha  rao ', 'Ben Lee'], max_candidates=2)
        test = Test.objects.get(public_id=self.public_id)
        self.assertEqual(test.allowed_candidates, ['Asha Rao', 'Ben Lee'])

        no_password = self.start_attempt(self.public_id, name='Asha Rao', passcode='')
        self.assertIn('passcode', no_password.data)
        stranger = self.start_attempt(self.public_id, name='Mallory')
        self.assertEqual(stranger.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('name', stranger.data)
        listed = self.start_attempt(self.public_id, name='  ASHA rao')
        self.assertEqual(listed.status_code, status.HTTP_201_CREATED, listed.data)

    def test_candidate_cap_set_at_publish_limits_attendance(self):
        self.publish(self.public_id, self.token, max_candidates=1)
        self.assertEqual(self.start_attempt(self.public_id, name='First').status_code, 201)
        full = self.start_attempt(self.public_id, name='Second')
        self.assertEqual(full.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('full', full.data['detail'])


class BankImportTests(BankTests):
    CSV = (
        'chapter,type,question,points,ungraded,choice_a,choice_b,choice_c,choice_d,choice_e,correct\n'
        'Algebra,mc_one,What is 2+2?,1,no,3,4,,,,b\n'
        'Geometry,true_false,A square has four sides.,1,no,,,,,,true\n'
        'algebra ,fill_blank,x + 1 = 3; x = __,1,no,,,,,,2\n'
        '# a comment line,,,,,,,,,,\n'
    )

    def upload(self, url, text, name='bank.csv', **extra):
        from django.core.files.uploadedfile import SimpleUploadedFile
        data = {'file': SimpleUploadedFile(name, text.encode('utf-8'), content_type='text/csv')}
        data.update(extra)
        return self.client.post(url, data, format='multipart')

    def test_template_downloads_with_a_chapter_column(self):
        response = self.client.get(reverse('bank-template'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.decode().startswith('chapter,type,question'))

    def test_template_imports_as_is(self):
        subject = self.subject('Science')
        template = self.client.get(reverse('bank-template')).content.decode()
        response = self.upload(reverse('bank-subject-import', args=[subject]), template)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['created'], 5)

    def test_rows_are_split_into_chapters_and_can_go_on_an_exam(self):
        subject = self.subject('Maths')
        existing = self.chapter(subject, 'Algebra')
        response = self.upload(reverse('bank-subject-import', args=[subject]), self.CSV)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['created'], 3)
        self.assertEqual(response.data['chapters_created'], ['Geometry'])
        self.assertEqual(response.data['by_chapter'], {'Algebra': 2, 'Geometry': 1})
        self.assertEqual(BankQuestion.objects.filter(chapter_id=existing).count(), 2)

        # The imported chapter goes onto an exam like any other.
        public_id = self.new_exam()
        added = self.client.post(
            reverse('question-from-bank', args=[public_id]),
            {'chapter_ids': [existing]}, format='json',
        )
        self.assertEqual(added.data['added'], 2)

    def test_a_bad_row_imports_nothing(self):
        subject = self.subject('Maths')
        bad = self.CSV + 'Algebra,mc_one,Broken,1,no,a,b,,,,z\n'
        response = self.upload(reverse('bank-subject-import', args=[subject]), bad)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(BankQuestion.objects.count(), 0)
        self.assertFalse(Chapter.objects.filter(name='Geometry').exists())

    def test_blank_chapter_uses_the_default_or_is_refused(self):
        subject = self.subject('Maths')
        text = 'type,question,correct,choice_a,choice_b\nmc_one,Q?,a,yes,no\n'
        url = reverse('bank-subject-import', args=[subject])
        self.assertEqual(self.upload(url, text).status_code, status.HTTP_400_BAD_REQUEST)
        response = self.upload(url, text, chapter='Misc')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['chapters_created'], ['Misc'])

    def test_chapter_import_ignores_the_chapter_column(self):
        chapter = self.chapter(self.subject('Maths'), 'Mixed')
        response = self.upload(reverse('bank-chapter-import', args=[chapter]), self.CSV)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(BankQuestion.objects.filter(chapter_id=chapter).count(), 3)

    def test_another_authors_subject_is_out_of_reach(self):
        subject = self.subject('Maths')
        self.client.force_authenticate(user=self.author('other@example.com'))
        response = self.upload(reverse('bank-subject-import', args=[subject]), self.CSV)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_workbooks_are_refused(self):
        subject = self.subject('Maths')
        response = self.upload(reverse('bank-subject-import', args=[subject]), 'PK\x03\x04', name='q.xlsx')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_bank_screens_option_numbered_template_imports(self):
        subject = self.subject('Physics')
        text = (
            'chapter,type,question,option_1,option_2,option_3,option_4,option_5,option_6,correct,points,explanation\n'
            'Kinematics,mc_one,SI unit of velocity?,m/s,m/s²,km,N,,,1,1,Distance over time.\n'
            'Kinematics,mc_many,Which are vectors?,Velocity,Speed,Displacement,Mass,,,1;3,2,\n'
            'Dynamics,true_false,F = ma.,,,,,,,True,1,\n'
            'Dynamics,fill_blank,The unit of force is the ____.,,,,,,,newton|N,1,\n'
            'Dynamics,essay,Explain Newton’s third law.,,,,,,,,5,\n'
        )
        response = self.upload(reverse('bank-subject-import', args=[subject]), text)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data['by_chapter'], {'Kinematics': 2, 'Dynamics': 3})
        vectors = BankQuestion.objects.get(prompt='Which are vectors?')
        self.assertEqual(
            [o.text for o in vectors.options.filter(is_correct=True)], ['Velocity', 'Displacement'],
        )
