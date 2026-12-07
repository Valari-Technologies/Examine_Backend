"""Two ways to prove you may touch a test, neither of which needs an account.

A test is administered by knowing its URL and its
password. That cannot be expressed as "a logged-in user owns this row", so there
are two bearer credentials here:

``admin token``
    Issued when someone types the test's password (or when they create it).
    Signed, scoped to one test id, and carried in ``X-Test-Token``. It grants
    the builder and the results page for that one test and nothing else.

``attempt token``
    Issued when a taker starts the test. Stored on the Attempt row and carried
    in ``X-Attempt-Token``. It grants only that attempt.

Both are signed or random rather than guessable, and neither is a session: an
author holding an owner JWT gets the same access without a password, which is
what makes the optional-account layer work.
"""
from django.core import signing
from rest_framework import permissions

#: Admin tokens outlive a long building session but not forever; an author who
#: leaves the builder open overnight re-enters the password rather than keeping
#: a credential that never expires.
ADMIN_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 12

ADMIN_TOKEN_SALT = 'quizzes.admin-token'
ADMIN_TOKEN_HEADER = 'HTTP_X_TEST_TOKEN'
ATTEMPT_TOKEN_HEADER = 'HTTP_X_ATTEMPT_TOKEN'


def make_admin_token(test):
    """A signed token granting admin access to exactly this test."""
    return signing.dumps({'test': test.public_id}, salt=ADMIN_TOKEN_SALT)


def read_admin_token(token):
    """The public_id a token grants, or None if it is invalid or stale."""
    try:
        payload = signing.loads(
            token, salt=ADMIN_TOKEN_SALT, max_age=ADMIN_TOKEN_MAX_AGE_SECONDS
        )
    except signing.BadSignature:
        return None
    return payload.get('test')


class Role:
    """How a request came to be allowed in. Strongest first."""

    OWNER = 'owner'
    CO_ADMIN = 'co_admin'
    TOKEN = 'token'


def admin_role(request, test):
    """Which kind of administrator this request is, or None.

    The account roles are checked before the token, so an owner who also holds
    a password token is still treated as the owner — the stronger grant is
    the one that decides what they may do.
    """
    user = getattr(request, 'user', None)
    if user is not None and user.is_authenticated:
        if test.owner_id == user.id:
            return Role.OWNER
        if test.administrators.filter(user_id=user.id).exists():
            return Role.CO_ADMIN

    token = request.META.get(ADMIN_TOKEN_HEADER, '')
    if token and read_admin_token(token) == test.public_id:
        return Role.TOKEN

    return None


def has_admin_access(request, test):
    """Whether this request may administer this test at all.

    Any of three things is enough: the owner's account, a co-administrator's
    account, or a signed admin token for this test.
    """
    return admin_role(request, test) is not None


def manages_test(request, test):
    """Whether the signed-in account owns or co-administers this exam.

    Such an account may not sit the exam: its own results would mix with the
    candidates', and it can already see every answer. A bare admin token does
    not count, so a candidate who once had the password is not locked out.
    """
    return admin_role(request, test) in (Role.OWNER, Role.CO_ADMIN)


class IsTestOwner(permissions.BasePermission):
    """The two things only the owner decides: deletion and who administers."""

    message = 'Only the owner of this exam can do that.'

    def has_permission(self, request, view):
        return admin_role(request, view.get_test()) == Role.OWNER


class IsTestAdmin(permissions.BasePermission):
    """Guards the builder and results endpoints.

    Views using this must expose ``get_test()``.

    A refused request comes back as 401, not 404: DRF answers 401 whenever no
    authenticator succeeded, which is the honest signal here — the caller needs
    to present the test's password. The frontend relies on it to decide when to
    show the password prompt. Nothing is hidden by the choice, since the test's
    existence is already public to anyone holding its URL.
    """

    message = 'A valid test password is required to administer this test.'

    def has_permission(self, request, view):
        test = view.get_test()
        return has_admin_access(request, test)
