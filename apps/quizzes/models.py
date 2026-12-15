"""The test, its settings, and its questions.

Shape of the domain, and why it looks like this:

A ``Test`` is the whole unit of work. It carries its own settings as plain
fields rather than a separate settings row, because every one of them is read
on the same screen and written by the same form — a one-to-one table would buy
nothing but a join. It also carries its own password hash: a test built with no
account is administered by knowing its URL and its password, so the password
cannot live on a user row that does not exist.

``public_id`` is the id in the URL (``/python-quiz-k7m2``). It is deliberately not the
primary key: a sequential pk in the URL would let anyone walk every test on the
site by counting upward.
"""
import secrets
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify


# No 0/o, 1/l/i: the code is read aloud and copied by hand.
_CODE_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'


def generate_public_id(name=''):
    """A readable id for the test URL: the exam's name plus a short code.

    ``Python Quiz 1`` becomes ``python-quiz-1-k7m2``. The name makes the link
    recognisable; the four random characters keep it unique and stop links
    being guessed from a name. It always ends in ``-xxxx``, so it can never
    equal a fixed route such as ``login`` or ``mine``. Older tests keep their
    six-digit ids. Collisions are resolved by the caller.
    """
    stem = slugify(name)[:40].strip('-') or 'exam'
    code = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    return f'{stem}-{code}'


class Test(models.Model):
    """One test: its settings, its questions, and how it is administered."""

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Draft'
        PUBLISHED = 'published', 'Published'
        CLOSED = 'closed', 'Closed'

    class Pacing(models.TextChoices):
        ALL_ON_ONE_PAGE = 'all', 'All questions on one page'
        ONE_PER_PAGE = 'one', 'One question per page'

    # Free-tier caps, as stated on the build page.
    # An owner with is_member=True is not subject to them.
    MAX_FREE_QUESTIONS = 50
    MAX_FREE_RESPONSES = 100

    public_id = models.CharField(max_length=60, unique=True, db_index=True, editable=False)
    name = models.CharField(max_length=255)

    # Null for a test built without an account — the common case. The password
    # below is then the only thing protecting the admin area.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.CASCADE,
        related_name='tests',
    )
    admin_password = models.CharField(max_length=128, editable=False)

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)

    # --- Access ---------------------------------------------------------
    # Blank means anyone with the link may take the test.
    passcode = models.CharField(max_length=128, blank=True)
    # The attender roster, set at publish. When non-empty, only these names may
    # sit the exam, and each one is matched case- and space-insensitively.
    allowed_candidates = models.JSONField(default=list, blank=True)
    require_name = models.BooleanField(default=True)
    require_identifier = models.BooleanField(
        default=False,
        help_text='Also ask the taker for an id (student number, employee id).',
    )

    # --- Delivery -------------------------------------------------------
    time_limit_minutes = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)],
        help_text='Blank for no time limit.',
    )
    max_attempts = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)],
        help_text='Blank for unlimited attempts.',
    )
    # How many different people may sit the exam. Distinct from max_attempts,
    # which is how many times each of them may: a class of 30 sitting a paper
    # twice each is max_candidates=30, max_attempts=2.
    max_candidates = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)],
        help_text='Blank for no limit on the number of candidates.',
    )
    shuffle_questions = models.BooleanField(default=False)
    shuffle_options = models.BooleanField(default=False)
    pacing = models.CharField(max_length=4, choices=Pacing.choices, default=Pacing.ALL_ON_ONE_PAGE)

    # --- Scoring --------------------------------------------------------
    partial_credit = models.BooleanField(
        default=False,
        help_text='Award a fraction of the points on choose-many questions.',
    )
    passing_percent = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text='Blank to not mark results pass/fail.',
    )

    # --- What the taker sees afterwards ---------------------------------
    show_score = models.BooleanField(default=True)
    show_responses = models.BooleanField(default=True)
    show_correctness = models.BooleanField(default=True)
    show_correct_answer = models.BooleanField(default=False)
    show_explanation = models.BooleanField(default=False)

    intro_text = models.TextField(blank=True)
    conclusion_text = models.TextField(blank=True)
    pass_message = models.TextField(blank=True)
    fail_message = models.TextField(blank=True)

    # --- Availability window --------------------------------------------
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'tests'
        ordering = ['-updated_at']
        indexes = [models.Index(fields=['owner', '-updated_at'])]

    def __str__(self):
        return f'{self.name} ({self.public_id})'

    def save(self, *args, **kwargs):
        if not self.public_id:
            # Retry against the unique constraint rather than pre-checking: a
            # SELECT followed by an INSERT can still collide under concurrency.
            for _ in range(10):
                candidate = generate_public_id(self.name)
                if not Test.objects.filter(public_id=candidate).exists():
                    self.public_id = candidate
                    break
            else:
                raise RuntimeError('Could not allocate a free public_id')
        super().save(*args, **kwargs)

    # --- Admin password --------------------------------------------------

    def set_admin_password(self, raw_password):
        self.admin_password = make_password(raw_password)

    def check_admin_password(self, raw_password):
        # An exam built without its own password has an unusable hash, which
        # check_password refuses for every input.
        return check_password(raw_password, self.admin_password)

    # --- Attender roster ---------------------------------------------------

    @staticmethod
    def normalise_name(name):
        return ' '.join((name or '').split()).casefold()

    def roster_allows(self, name):
        """Whether this name may sit the exam. True when there is no roster."""
        if not self.allowed_candidates:
            return True
        wanted = self.normalise_name(name)
        return any(self.normalise_name(n) == wanted for n in self.allowed_candidates)

    # --- Derived state ---------------------------------------------------

    @property
    def total_points(self):
        return sum((q.points for q in self.questions.filter(is_graded=True)), start=Decimal('0'))

    @property
    def question_count(self):
        return self.questions.count()

    @property
    def response_limit(self):
        """None when unlimited, else the free-tier response cap."""
        if self.owner and self.owner.is_member:
            return None
        return self.MAX_FREE_RESPONSES

    @property
    def question_limit(self):
        """None when unlimited, else the free-tier question cap."""
        if self.owner and self.owner.is_member:
            return None
        return self.MAX_FREE_QUESTIONS

    @staticmethod
    def candidate_key(identifier, name, attempt_id=None):
        """Who an attempt belongs to, as far as the exam can tell.

        The same rule max_attempts uses: an id when there is one, since it is
        the stronger claim, otherwise the name. Someone who typed neither is
        unidentifiable, so each of their attempts is its own candidate —
        counting them as one would let an anonymous exam fill up on its first
        taker, and counting none would make the cap unenforceable.
        """
        identifier = (identifier or '').strip().casefold()
        if identifier:
            return ('id', identifier)
        name = (name or '').strip().casefold()
        if name:
            return ('name', name)
        return ('attempt', attempt_id)

    def candidates_seen(self):
        """The set of candidates holding a place.

        Trashed attempts give their place back — the author threw the
        attempt away — but archived ones keep it: archiving tidies the
        results page, it does not mean the person never sat the paper.
        """
        rows = self.attempts.filter(deleted_at__isnull=True).values_list(
            'id', 'taker_identifier', 'taker_name'
        )
        return {self.candidate_key(identifier, name, pk) for pk, identifier, name in rows}

    @property
    def candidate_count(self):
        return len(self.candidates_seen())

    @property
    def places_left(self):
        """None when there is no cap, else how many new candidates may start."""
        if not self.max_candidates:
            return None
        return max(0, self.max_candidates - self.candidate_count)

    def availability(self):
        """Why the test can or cannot be taken right now.

        Returns ``(is_open, reason)``. ``reason`` is None when open, and
        otherwise a message written to be shown to the test taker.
        """
        if self.status == self.Status.DRAFT:
            return False, 'This test has not been published yet.'
        if self.status == self.Status.CLOSED:
            return False, 'This test is closed.'
        now = timezone.now()
        if self.opens_at and now < self.opens_at:
            return False, 'This test is not open yet.'
        if self.closes_at and now > self.closes_at:
            return False, 'This test is no longer open.'
        if not self.questions.exists():
            return False, 'This test has no questions.'
        limit = self.response_limit
        if limit is not None:
            # Archived results do not count: archiving is how
            # an author frees capacity on a free test.
            taken = self.attempts.filter(is_archived=False, deleted_at__isnull=True).count()
            if taken >= limit:
                return False, 'This test has reached its limit of responses.'
        return True, None

    @property
    def is_open(self):
        return self.availability()[0]


class TestAdministrator(models.Model):
    """Another author the owner has let run this exam.

    A co-administrator can do everything the exam's password grants —
    settings, questions, publishing, results — from their own account and
    dashboard, without being told the password. Two things stay with the
    owner: deleting the exam, and deciding who else administers it. Letting a
    co-administrator add people would make every grant transitive, and the
    owner could no longer say who has access.
    """

    test = models.ForeignKey(Test, on_delete=models.CASCADE, related_name='administrators')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='administered_tests',
    )
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'test_administrators'
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(fields=['test', 'user'], name='unique_test_administrator'),
        ]

    def __str__(self):
        return f'{self.user} administers {self.test}'


class Question(models.Model):
    """One question on one test.

    All five types share this row. The type-specific parts are the options
    (choose-one, choose-many, true/false) and ``accepted_answers``
    (fill-in-the-blank); an essay needs neither, since it is graded by hand.
    """

    class Type(models.TextChoices):
        MC_ONE = 'mc_one', 'Multiple choice (choose one)'
        MC_MANY = 'mc_many', 'Multiple choice (choose many)'
        TRUE_FALSE = 'true_false', 'True/False'
        FILL_BLANK = 'fill_blank', 'Fill in the blank'
        ESSAY = 'essay', 'Essay'

    #: Types whose answer is picked from ``options``.
    CHOICE_TYPES = frozenset({Type.MC_ONE, Type.MC_MANY, Type.TRUE_FALSE})

    test = models.ForeignKey(Test, on_delete=models.CASCADE, related_name='questions')
    # The bank question this was copied from, if any. A copy rather than a
    # reference, so editing the bank never changes a paper already sat.
    source = models.ForeignKey(
        'BankQuestion', null=True, blank=True, on_delete=models.SET_NULL, related_name='copies',
    )
    order = models.PositiveIntegerField(default=0)
    type = models.CharField(max_length=16, choices=Type.choices)
    prompt = models.TextField()
    points = models.DecimalField(max_digits=6, decimal_places=2, default=1)

    is_graded = models.BooleanField(
        default=True,
        help_text='Ungraded questions are recorded but score nothing (survey questions).',
    )
    explanation = models.TextField(
        blank=True,
        help_text='Shown after submission when the test is set to reveal explanations.',
    )

    # Fill-in-the-blank: any one of these strings counts as correct.
    accepted_answers = models.JSONField(default=list, blank=True)
    case_sensitive = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'questions'
        ordering = ['order', 'id']
        indexes = [models.Index(fields=['test', 'order'])]

    def __str__(self):
        return f'Q{self.order + 1}: {self.prompt[:50]}'

    @property
    def is_manually_graded(self):
        """True when no amount of answer-key matching can score this."""
        return self.type == self.Type.ESSAY and self.is_graded


class QuestionOption(models.Model):
    """A selectable answer. True/False questions get exactly two of these."""

    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name='options')
    order = models.PositiveIntegerField(default=0)
    text = models.CharField(max_length=1000)
    is_correct = models.BooleanField(default=False)

    class Meta:
        db_table = 'question_options'
        ordering = ['order', 'id']

    def __str__(self):
        mark = '[x]' if self.is_correct else '[ ]'
        return f'{mark} {self.text[:40]}'


# --------------------------------------------------------------------------
# Question bank: an examiner's subjects, their chapters, and the questions in
# each. Exams draw from it by copying, one question or a whole chapter at a time.
# --------------------------------------------------------------------------

class Subject(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='subjects',
    )
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'bank_subjects'
        ordering = ['name', 'id']
        constraints = [
            models.UniqueConstraint(fields=['owner', 'name'], name='unique_subject_per_owner'),
        ]

    def __str__(self):
        return self.name


class Chapter(models.Model):
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name='chapters')
    name = models.CharField(max_length=255)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'bank_chapters'
        ordering = ['order', 'id']
        constraints = [
            models.UniqueConstraint(fields=['subject', 'name'], name='unique_chapter_per_subject'),
        ]

    def __str__(self):
        return f'{self.subject.name} / {self.name}'


class BankQuestion(models.Model):
    """A question kept in the bank. Same shape as ``Question``."""

    Type = Question.Type
    CHOICE_TYPES = Question.CHOICE_TYPES

    chapter = models.ForeignKey(Chapter, on_delete=models.CASCADE, related_name='questions')
    order = models.PositiveIntegerField(default=0)
    type = models.CharField(max_length=16, choices=Question.Type.choices)
    prompt = models.TextField()
    points = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    is_graded = models.BooleanField(default=True)
    explanation = models.TextField(blank=True)
    accepted_answers = models.JSONField(default=list, blank=True)
    case_sensitive = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'bank_questions'
        ordering = ['order', 'id']

    def __str__(self):
        return self.prompt[:50]


class BankOption(models.Model):
    question = models.ForeignKey(BankQuestion, on_delete=models.CASCADE, related_name='options')
    order = models.PositiveIntegerField(default=0)
    text = models.CharField(max_length=1000)
    is_correct = models.BooleanField(default=False)

    class Meta:
        db_table = 'bank_options'
        ordering = ['order', 'id']
