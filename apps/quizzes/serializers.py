"""Serializers for building a test and for delivering it.

There are deliberately two views of a question:

``QuestionSerializer``
    The author's view. Includes ``is_correct`` on every option and the
    fill-in-the-blank answer list.

``TakerQuestionSerializer``
    The taker's view. Strips every one of those fields. This split is the only
    thing standing between a test taker and the answer key, so the taker
    serializer never reuses the author's option serializer — it has its own,
    with no ``is_correct`` field to accidentally re-expose.
"""
from rest_framework import serializers

from .auth import Role, admin_role
from .models import BankOption, BankQuestion, Chapter, Question, QuestionOption, Subject, Test


# --------------------------------------------------------------------------
# Author's view of questions
# --------------------------------------------------------------------------

class QuestionOptionSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = QuestionOption
        fields = ['id', 'order', 'text', 'is_correct']


class QuestionSerializer(serializers.ModelSerializer):
    options = QuestionOptionSerializer(many=True, required=False)

    #: The option model and the context key naming the parent row. The bank
    #: serializer below overrides both and inherits every validation rule.
    option_model = QuestionOption
    parent_field = 'test'
    type_label = serializers.CharField(source='get_type_display', read_only=True)

    class Meta:
        model = Question
        fields = [
            'id', 'order', 'type', 'type_label', 'prompt', 'points', 'is_graded',
            'explanation', 'accepted_answers', 'case_sensitive', 'options', 'source',
        ]
        read_only_fields = ['source']

    def validate_points(self, value):
        if value < 0:
            raise serializers.ValidationError('Points cannot be negative.')
        return value

    def validate_accepted_answers(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Accepted answers must be a list of strings.')
        cleaned = [str(v).strip() for v in value if str(v).strip()]
        return cleaned

    def validate(self, attrs):
        # On a PATCH the type may not be in the payload, so fall back to the
        # instance's own type — otherwise editing just the prompt of a
        # multiple-choice question would be validated as though it had no type.
        qtype = attrs.get('type') or getattr(self.instance, 'type', None)
        options = attrs.get('options')
        if options is None and self.instance is not None:
            options = [
                {'text': o.text, 'is_correct': o.is_correct}
                for o in self.instance.options.all()
            ]
        options = options or []

        accepted = attrs.get('accepted_answers')
        if accepted is None and self.instance is not None:
            accepted = self.instance.accepted_answers
        accepted = accepted or []

        is_graded = attrs.get('is_graded')
        if is_graded is None:
            is_graded = getattr(self.instance, 'is_graded', True)

        if qtype in Question.CHOICE_TYPES:
            if len(options) < 2:
                raise serializers.ValidationError(
                    {'options': 'Give at least two answer choices.'}
                )
            if qtype == Question.Type.TRUE_FALSE and len(options) != 2:
                raise serializers.ValidationError(
                    {'options': 'A True/False question has exactly two choices.'}
                )
            # An ungraded (survey) question has no right answer by definition,
            # so only insist on a key when the question actually scores.
            if is_graded:
                correct = [o for o in options if o.get('is_correct')]
                if not correct:
                    raise serializers.ValidationError(
                        {'options': 'Mark at least one choice as correct.'}
                    )
                if qtype in (Question.Type.MC_ONE, Question.Type.TRUE_FALSE) and len(correct) > 1:
                    raise serializers.ValidationError(
                        {'options': 'This question type allows only one correct choice.'}
                    )

        if qtype == Question.Type.FILL_BLANK and is_graded and not accepted:
            raise serializers.ValidationError(
                {'accepted_answers': 'Give at least one accepted answer.'}
            )

        return attrs

    def _write_options(self, question, options_data):
        """Replace the option set wholesale.

        The builder always sends the full list, so reconciling by id would be
        more code for no gain — and leaving stale options behind would corrupt
        the answer key. Responses reference options by id, but only for
        attempts already taken, which are graded and stored by then.
        """
        question.options.all().delete()
        self.option_model.objects.bulk_create([
            self.option_model(
                question=question,
                order=item.get('order', index),
                text=item['text'],
                is_correct=item.get('is_correct', False),
            )
            for index, item in enumerate(options_data)
        ])

    def create(self, validated_data):
        options_data = validated_data.pop('options', [])
        parent = validated_data.pop(self.parent_field, None) or self.context[self.parent_field]

        if 'order' not in validated_data:
            last = parent.questions.order_by('-order').values_list('order', flat=True).first()
            validated_data['order'] = 0 if last is None else last + 1

        question = self.Meta.model.objects.create(
            **{self.parent_field: parent}, **validated_data
        )
        if validated_data['type'] in Question.CHOICE_TYPES:
            self._write_options(question, options_data)
        return question

    def update(self, instance, validated_data):
        options_data = validated_data.pop('options', None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()

        new_type = validated_data.get('type', instance.type)
        if options_data is not None and new_type in Question.CHOICE_TYPES:
            self._write_options(instance, options_data)
        elif new_type not in Question.CHOICE_TYPES:
            # Switching to fill-in-the-blank or essay: the old choices are now
            # meaningless and would otherwise be delivered to takers.
            instance.options.all().delete()
        return instance


# --------------------------------------------------------------------------
# Taker's view of questions — no answer key, ever
# --------------------------------------------------------------------------

class TakerOptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = QuestionOption
        fields = ['id', 'text']


class TakerQuestionSerializer(serializers.ModelSerializer):
    options = serializers.SerializerMethodField()

    class Meta:
        model = Question
        fields = ['id', 'type', 'prompt', 'points', 'is_graded', 'options']

    def get_options(self, question):
        """Options in the order this attempt froze, so a reload is stable."""
        options = list(question.options.all())
        order = (self.context.get('option_order') or {}).get(question.id)
        if order:
            position = {option_id: index for index, option_id in enumerate(order)}
            options.sort(key=lambda o: position.get(o.id, len(position)))
        return TakerOptionSerializer(options, many=True).data


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class TestCreateSerializer(serializers.Serializer):
    """Starting an exam asks for nothing.

    The examiner is signed in, so the exam has an owner; it starts as
    "Untitled exam" and is named, given its candidate password and roster on
    the Publish tab. Both fields stay accepted for API callers that send them.
    """

    DEFAULT_NAME = 'Untitled exam'

    name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    password = serializers.CharField(
        min_length=4, write_only=True, required=False, allow_blank=True,
    )

    def validate_name(self, value):
        return value.strip()

    def create(self, validated_data):
        # The view behind this serializer requires authentication, so there is
        # always a user to own the exam. Asserted rather than defaulted to None:
        # an ownerless exam is unreachable from any dashboard, and silently
        # creating one would strand it.
        request = self.context.get('request')
        if request is None or not request.user.is_authenticated:
            raise serializers.ValidationError('Sign in to build an exam.')

        test = Test(
            name=validated_data.get('name') or self.DEFAULT_NAME, owner=request.user,
        )
        # No password means an unusable hash: the exam is then reachable only
        # through the owner's (or a co-administrator's) account.
        test.set_admin_password(validated_data.get('password') or None)
        test.save()
        return test


class TestSettingsSerializer(serializers.ModelSerializer):
    """Everything on the Settings tab."""

    question_count = serializers.IntegerField(read_only=True)
    total_points = serializers.DecimalField(max_digits=8, decimal_places=2, read_only=True)
    question_limit = serializers.IntegerField(read_only=True)
    response_limit = serializers.IntegerField(read_only=True)
    response_count = serializers.SerializerMethodField()
    is_open = serializers.BooleanField(read_only=True)
    url_path = serializers.SerializerMethodField()
    candidate_count = serializers.IntegerField(read_only=True)
    viewer_role = serializers.SerializerMethodField()

    class Meta:
        model = Test
        fields = [
            'public_id', 'name', 'status', 'url_path',
            'passcode', 'allowed_candidates', 'require_name', 'require_identifier',
            'time_limit_minutes', 'max_attempts', 'max_candidates', 'candidate_count',
            'shuffle_questions', 'shuffle_options', 'pacing',
            'partial_credit', 'passing_percent',
            'show_score', 'show_responses', 'show_correctness',
            'show_correct_answer', 'show_explanation',
            'intro_text', 'conclusion_text', 'pass_message', 'fail_message',
            'opens_at', 'closes_at',
            'question_count', 'total_points', 'question_limit', 'response_limit',
            'response_count', 'is_open', 'created_at', 'updated_at', 'published_at',
            'viewer_role',
        ]
        read_only_fields = ['public_id', 'status', 'created_at', 'updated_at', 'published_at']

    def get_response_count(self, test):
        return test.attempts.filter(is_archived=False, deleted_at__isnull=True).count()

    def get_viewer_role(self, test):
        """owner, co_admin or token — so the UI can show only what this
        person may do. None when the serializer has no request to judge by."""
        request = self.context.get('request')
        return admin_role(request, test) if request is not None else None

    def get_url_path(self, test):
        return f'/{test.public_id}'

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Give the exam a name.')
        return value

    def validate_passcode(self, value):
        return value.strip()

    def validate_allowed_candidates(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError('Send the attender names as a list.')
        names, seen = [], set()
        for raw in value:
            name = ' '.join(str(raw).split())
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                names.append(name[:255])
        return names

    def validate(self, attrs):
        opens = attrs.get('opens_at', getattr(self.instance, 'opens_at', None))
        closes = attrs.get('closes_at', getattr(self.instance, 'closes_at', None))
        if opens and closes and closes <= opens:
            raise serializers.ValidationError(
                {'closes_at': 'The closing time must be after the opening time.'}
            )
        return attrs


class TestSummarySerializer(serializers.ModelSerializer):
    """A row in an author's dashboard.

    Both counts prefer the annotations MyTestsView attaches, and fall back to
    querying so the serializer is still correct if used on a bare instance.
    """

    question_count = serializers.SerializerMethodField()
    response_count = serializers.SerializerMethodField()
    url_path = serializers.SerializerMethodField()
    role = serializers.SerializerMethodField()

    class Meta:
        model = Test
        fields = [
            'public_id', 'name', 'status', 'url_path', 'question_count',
            'response_count', 'created_at', 'updated_at', 'role',
        ]

    def get_role(self, test):
        """Whether the dashboard's viewer owns this exam or was given it."""
        user = self.context.get('user')
        if user is None:
            return None
        return Role.OWNER if test.owner_id == user.id else Role.CO_ADMIN

    def get_question_count(self, test):
        annotated = getattr(test, 'num_questions', None)
        return annotated if annotated is not None else test.questions.count()

    def get_response_count(self, test):
        annotated = getattr(test, 'num_responses', None)
        if annotated is not None:
            return annotated
        return test.attempts.filter(is_archived=False, deleted_at__isnull=True).count()

    def get_url_path(self, test):
        return f'/{test.public_id}'


class PublicTestSerializer(serializers.ModelSerializer):
    """What a test taker may know before they start.

    Everything here is visible to anyone holding the link, so it must contain
    nothing about the questions beyond how many there are.
    """

    requires_passcode = serializers.SerializerMethodField()
    require_name = serializers.SerializerMethodField()
    question_count = serializers.IntegerField(read_only=True)
    total_points = serializers.DecimalField(max_digits=8, decimal_places=2, read_only=True)
    is_open = serializers.SerializerMethodField()
    closed_reason = serializers.SerializerMethodField()
    candidate_limit = serializers.IntegerField(source='max_candidates', read_only=True)
    places_left = serializers.IntegerField(read_only=True)

    class Meta:
        model = Test
        fields = [
            'public_id', 'name', 'intro_text', 'requires_passcode',
            'require_name', 'require_identifier', 'time_limit_minutes',
            'question_count', 'total_points', 'is_open', 'closed_reason',
            # A full exam is still "open": a candidate who has already sat it
            # may come back for a permitted retake, and this page cannot tell
            # who is looking. The start endpoint makes that call; this only
            # lets the page warn newcomers before they fill in the form.
            'candidate_limit', 'places_left',
        ]

    def get_requires_passcode(self, test):
        return bool(test.passcode)

    def get_require_name(self, test):
        # A roster can only be checked against a name.
        return test.require_name or bool(test.allowed_candidates)

    def get_is_open(self, test):
        return test.availability()[0]

    def get_closed_reason(self, test):
        return test.availability()[1]


class AddAdministratorSerializer(serializers.Serializer):
    """The one field the owner fills in to share an exam."""

    email = serializers.EmailField()

    def validate_email(self, value):
        return value.strip().lower()


class AdminLoginSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True)


# --------------------------------------------------------------------------
# Question bank
# --------------------------------------------------------------------------

class BankOptionSerializer(serializers.ModelSerializer):
    id = serializers.IntegerField(required=False)

    class Meta:
        model = BankOption
        fields = ['id', 'order', 'text', 'is_correct']


class BankQuestionSerializer(QuestionSerializer):
    """A bank question: the builder's rules, kept under a chapter."""

    options = BankOptionSerializer(many=True, required=False)
    option_model = BankOption
    parent_field = 'chapter'

    class Meta:
        model = BankQuestion
        fields = [
            'id', 'order', 'type', 'type_label', 'prompt', 'points', 'is_graded',
            'explanation', 'accepted_answers', 'case_sensitive', 'options', 'chapter',
        ]
        read_only_fields = ['chapter']


class ChapterSerializer(serializers.ModelSerializer):
    question_count = serializers.SerializerMethodField()

    class Meta:
        model = Chapter
        fields = ['id', 'subject', 'name', 'order', 'question_count']
        read_only_fields = ['subject']

    def get_question_count(self, chapter):
        annotated = getattr(chapter, 'num_questions', None)
        return annotated if annotated is not None else chapter.questions.count()

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Give the chapter a name.')
        subject = self.context.get('subject') or getattr(self.instance, 'subject', None)
        clash = subject.chapters.filter(name__iexact=value) if subject else Chapter.objects.none()
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError('This subject already has a chapter by that name.')
        return value


class SubjectSerializer(serializers.ModelSerializer):
    chapters = serializers.SerializerMethodField()

    class Meta:
        model = Subject
        fields = ['id', 'name', 'chapters', 'created_at']

    def get_chapters(self, subject):
        from django.db.models import Count
        chapters = subject.chapters.annotate(num_questions=Count('questions'))
        return ChapterSerializer(chapters, many=True).data

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Give the subject a name.')
        owner = self.context['request'].user
        clash = Subject.objects.filter(owner=owner, name__iexact=value)
        if self.instance is not None:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError('You already have a subject by that name.')
        return value
