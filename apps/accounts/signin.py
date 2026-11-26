"""The one sign-in rule, used by the HTML login page and by the web API, so the two cannot drift apart."""
from django.contrib.auth import authenticate, get_user_model, login

from apps.accounts import throttle
from apps.accounts.access import has_no_workspace

BLOCKED, INVALID, NO_WORKSPACE, OK = "blocked", "invalid", "no_workspace", "ok"
# Deliberately one message for "no such user" and "wrong password".
# Naming which half was wrong turns the form into a probe for whether an account exists.
INVALID_MESSAGE = "Incorrect username or password."


def sign_in(request, username_or_email, password):
    """Check the details (email or username) and, when everything passes, start the session. Returns one outcome above."""
    if throttle.is_blocked(request, username_or_email):
        return BLOCKED
    User = get_user_model()
    user = (User.objects.filter(email=username_or_email).first()
            or User.objects.filter(username=username_or_email).first())
    authenticated = authenticate(request, username=user.username, password=password) if user else None
    if not authenticated:
        throttle.record_failure(request, username_or_email)
        return INVALID
    throttle.record_success(request, username_or_email)
    if has_no_workspace(authenticated):
        # Said only once the password is right, so it cannot be used to probe which accounts exist.
        return NO_WORKSPACE
    login(request, authenticated)
    return OK
