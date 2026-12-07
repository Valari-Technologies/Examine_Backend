"""Writing a paper in a spreadsheet, then bringing it in.

Typing forty questions into a web form is miserable, and most people drafting
an exam already have the questions somewhere — a document, a textbook's
question bank, last year's paper. So Examine hands out a CSV template, takes it
back filled in, and turns each row into a question.

Two decisions worth stating:

**The file is all-or-nothing.** A spreadsheet of forty rows with three bad ones
should not leave an author with thirty-seven questions and a guessing game
about which are missing. Nothing is written unless every row parses, and the
response names the row numbers that need fixing.

**Validation is not reimplemented here.** Every parsed row is handed to
``QuestionSerializer``, which is the same path the builder's own form takes, so
a rule like "a graded choice question needs a key" cannot be true in one place
and false in the other. This module only translates a row into the shape that
serializer expects.
"""
import csv
import io

from .models import Question

# The columns, in the order an author meets them.
HEADER = [
    'type',
    'question',
    'points',
    'ungraded',
    'choice_a',
    'choice_b',
    'choice_c',
    'choice_d',
    'choice_e',
    'correct',
    'case_sensitive',
    'explanation',
]

CHOICE_COLUMNS = ['choice_a', 'choice_b', 'choice_c', 'choice_d', 'choice_e']
CHOICE_LETTERS = ['a', 'b', 'c', 'd', 'e']

# Accepted spellings of each type. The codes are what the template hands out,
# but an author editing in Excel will write what they think it is called, and
# refusing "multiple choice" on a row that is obviously multiple choice would
# be pedantry.
TYPE_ALIASES = {
    'mc_one': Question.Type.MC_ONE,
    'mc one': Question.Type.MC_ONE,
    'multiple choice': Question.Type.MC_ONE,
    'multiple choice (choose one)': Question.Type.MC_ONE,
    'choose one': Question.Type.MC_ONE,
    'single': Question.Type.MC_ONE,
    'mc_many': Question.Type.MC_MANY,
    'mc many': Question.Type.MC_MANY,
    'multiple choice (choose many)': Question.Type.MC_MANY,
    'choose many': Question.Type.MC_MANY,
    'multiple answer': Question.Type.MC_MANY,
    'true_false': Question.Type.TRUE_FALSE,
    'true false': Question.Type.TRUE_FALSE,
    'true/false': Question.Type.TRUE_FALSE,
    'tf': Question.Type.TRUE_FALSE,
    'fill_blank': Question.Type.FILL_BLANK,
    'fill blank': Question.Type.FILL_BLANK,
    'fill in the blank': Question.Type.FILL_BLANK,
    'short answer': Question.Type.FILL_BLANK,
    'essay': Question.Type.ESSAY,
    'long answer': Question.Type.ESSAY,
}

TRUTHY = {'yes', 'y', 'true', 't', '1'}
FALSY = {'', 'no', 'n', 'false', 'f', '0'}

# One filled row per type, so the template teaches the format by example
# rather than by a paragraph of instructions nobody reads.
SAMPLE_ROWS = [
    {
        'type': 'mc_one',
        'question': 'Which planet is closest to the Sun?',
        'points': '1',
        'ungraded': 'no',
        'choice_a': 'Venus',
        'choice_b': 'Mercury',
        'choice_c': 'Mars',
        'correct': 'b',
        'explanation': 'Mercury orbits at about 58 million km.',
    },
    {
        'type': 'mc_many',
        'question': 'Which of these are noble gases? Choose all that apply.',
        'points': '2',
        'ungraded': 'no',
        'choice_a': 'Argon',
        'choice_b': 'Nitrogen',
        'choice_c': 'Neon',
        'choice_d': 'Chlorine',
        'correct': 'a c',
        'explanation': '',
    },
    {
        'type': 'true_false',
        'question': 'Water boils at 100 °C at sea level.',
        'points': '1',
        'ungraded': 'no',
        'correct': 'true',
        'explanation': '',
    },
    {
        'type': 'fill_blank',
        'question': 'The powerhouse of the cell is the ______.',
        'points': '1',
        'ungraded': 'no',
        'correct': 'mitochondrion | mitochondria',
        'case_sensitive': 'no',
        'explanation': 'Either spelling is accepted.',
    },
    {
        'type': 'essay',
        'question': 'Explain, in your own words, why the sky appears blue.',
        'points': '5',
        'ungraded': 'no',
        'explanation': 'Marked by hand on the Reports tab.',
    },
]

GUIDE = [
    [],
    ['# HOW TO FILL THIS IN — delete these lines and the examples above before importing.'],
    ['# SAVE AS', 'CSV only. Excel: File > Save As > CSV (Comma delimited).'],
    ['# ', 'An .xlsx or .xls workbook will be refused, even if you rename it.'],
    ['# type', 'mc_one, mc_many, true_false, fill_blank or essay'],
    ['# points', 'a number; 0 is allowed on an ungraded question'],
    ['# ungraded', 'yes to record the answer without scoring it; otherwise no'],
    ['# choice_a..e', 'the answer choices; leave blank for true_false, fill_blank and essay'],
    ['# correct (mc_one)', 'one letter, e.g. b'],
    ['# correct (mc_many)', 'letters separated by spaces or commas, e.g. a c'],
    ['# correct (true_false)', 'true or false'],
    ['# correct (fill_blank)', 'accepted answers separated by | , e.g. 7 | seven'],
    ['# correct (essay)', 'leave blank — essays are marked by hand'],
    ['# case_sensitive', 'fill_blank only; yes to require exact capitalisation'],
]


# The first bytes of the formats people reach for instead of CSV. Checking the
# signature as well as the extension matters: "Save As" in Excel keeps the name
# you typed, so a workbook called paper.csv is a thing that really happens, and
# without this it would be parsed as mojibake and rejected row by row with
# nonsense about question types.
BINARY_SIGNATURES = [
    (b'PK\x03\x04', 'an Excel workbook (.xlsx) or another zipped file'),
    (b'\xd0\xcf\x11\xe0', 'an older Excel workbook (.xls)'),
    (b'%PDF', 'a PDF'),
    (b'{\\rtf', 'an RTF document'),
    (b'\x89PNG', 'a PNG image'),
    (b'\xff\xd8\xff', 'a JPEG image'),
]

# The instruction, kept separate from the diagnosis so each message can say
# what is wrong first and what to do about it second, without repeating itself.
SAVE_AS_CSV = (
    'In Excel or Google Sheets choose File → Save As (or Download) → CSV, '
    'then import that file.'
)


def reject_non_csv(filename, raw):
    """Why this upload is not a CSV, or None if it might be one.

    Two checks, because either alone lets something through: the extension
    catches a workbook sent under its own name, and the signature catches one
    renamed to .csv.
    """
    name = (filename or '').strip()
    if not name.lower().endswith('.csv'):
        suffix = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        what = f'A .{suffix} file' if suffix else 'That file'
        return f'{what} cannot be imported — CSV only. {SAVE_AS_CSV}'

    for signature, description in BINARY_SIGNATURES:
        if raw.startswith(signature):
            return (
                f'That file is named .csv but its contents are {description}. '
                f'{SAVE_AS_CSV}'
            )

    # A stray NUL is the giveaway for binary that carries no signature we know;
    # no CSV contains one.
    if b'\x00' in raw[:4096]:
        return f'That file is not text — CSV only. {SAVE_AS_CSV}'

    return None


def template_csv() -> str:
    """The blank template, with one worked example per question type."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator='\n')
    writer.writerow(HEADER)
    for sample in SAMPLE_ROWS:
        writer.writerow([sample.get(column, '') for column in HEADER])
    for line in GUIDE:
        writer.writerow(line)
    return buffer.getvalue()


def _flag(value, column, row_number, errors, default=False):
    text = (value or '').strip().lower()
    if text in TRUTHY:
        return True
    if text in FALSY:
        return False if text else default
    errors.append(f'Row {row_number}: {column} should be yes or no, not "{value}".')
    return default


def _split_letters(raw):
    """"a c", "a,c", "a;c" and "ac" all mean the same two choices."""
    cleaned = raw.replace(',', ' ').replace(';', ' ').replace('/', ' ').strip().lower()
    if ' ' in cleaned:
        return [part for part in cleaned.split() if part]
    return list(cleaned) if cleaned else []


def _choices(row, row_number, correct_raw, qtype, errors):
    """Turn choice_a..e plus the `correct` column into option payloads."""
    options = []
    for letter, column in zip(CHOICE_LETTERS, CHOICE_COLUMNS):
        text = (row.get(column) or '').strip()
        if text:
            options.append({'letter': letter, 'text': text})

    keys = _split_letters(correct_raw)
    unknown = [key for key in keys if key not in {o['letter'] for o in options}]
    if unknown:
        errors.append(
            f'Row {row_number}: correct names {", ".join(unknown)}, '
            f'but there is no choice with that letter.'
        )

    if qtype == Question.Type.MC_ONE and len(keys) > 1:
        errors.append(f'Row {row_number}: a choose-one question takes a single letter.')

    return [
        {'order': index, 'text': option['text'], 'is_correct': option['letter'] in keys}
        for index, option in enumerate(options)
    ]


def _true_false_options(correct_raw, row_number, errors):
    text = (correct_raw or '').strip().lower()
    if text not in TRUTHY | {'false', 'f', 'no', 'n', '0'}:
        errors.append(f'Row {row_number}: correct should be true or false for a true/false question.')
        is_true = True
    else:
        is_true = text in TRUTHY
    return [
        {'order': 0, 'text': 'True', 'is_correct': is_true},
        {'order': 1, 'text': 'False', 'is_correct': not is_true},
    ]


def parse_row(row, row_number, errors):
    """One CSV row to one QuestionSerializer payload, or None if unusable."""
    raw_type = (row.get('type') or '').strip().lower()
    qtype = TYPE_ALIASES.get(raw_type)
    if qtype is None:
        errors.append(
            f'Row {row_number}: "{row.get("type", "")}" is not a question type. '
            f'Use mc_one, mc_many, true_false, fill_blank or essay.'
        )
        return None

    prompt = (row.get('question') or '').strip()
    if not prompt:
        errors.append(f'Row {row_number}: the question column is empty.')
        return None

    raw_points = (row.get('points') or '').strip() or '1'
    try:
        points = round(float(raw_points), 2)
    except ValueError:
        errors.append(f'Row {row_number}: points should be a number, not "{raw_points}".')
        points = 1.0
    if points < 0:
        errors.append(f'Row {row_number}: points cannot be negative.')
        points = 0.0

    is_graded = not _flag(row.get('ungraded'), 'ungraded', row_number, errors)
    correct_raw = (row.get('correct') or '').strip()

    payload = {
        'type': qtype,
        'prompt': prompt,
        'points': f'{points:.2f}',
        'is_graded': is_graded,
        'explanation': (row.get('explanation') or '').strip(),
        'accepted_answers': [],
        'case_sensitive': False,
        'options': [],
    }

    if qtype == Question.Type.TRUE_FALSE:
        payload['options'] = _true_false_options(correct_raw, row_number, errors)
    elif qtype in (Question.Type.MC_ONE, Question.Type.MC_MANY):
        payload['options'] = _choices(row, row_number, correct_raw, qtype, errors)
    elif qtype == Question.Type.FILL_BLANK:
        payload['accepted_answers'] = [
            answer.strip() for answer in correct_raw.split('|') if answer.strip()
        ]
        payload['case_sensitive'] = _flag(
            row.get('case_sensitive'), 'case_sensitive', row_number, errors
        )

    return payload


def parse_csv(text):
    """Read a whole file. Returns ``(payloads, errors)``.

    Blank lines and lines starting with ``#`` are skipped, so an author can
    leave the template's own guidance in place and still import cleanly.
    """
    errors = []
    reader = csv.DictReader(io.StringIO(text))

    if not reader.fieldnames:
        return [], ['That file is empty.']

    # Tolerate stray spaces and capitals in the header row.
    reader.fieldnames = [(name or '').strip().lower() for name in reader.fieldnames]
    if 'type' not in reader.fieldnames or 'question' not in reader.fieldnames:
        return [], [
            'That file does not look like the template: it needs at least a '
            '"type" column and a "question" column.'
        ]

    payloads = []
    for index, row in enumerate(reader, start=2):  # row 1 is the header
        values = [(value or '').strip() for value in row.values() if value is not None]
        if not any(values):
            continue
        if (row.get('type') or '').strip().startswith('#'):
            continue

        payload = parse_row(row, index, errors)
        if payload is not None:
            payloads.append(payload)

    if not payloads and not errors:
        errors.append('No question rows found — the template had nothing but its header.')

    return payloads, errors
