"""Tell the admin's login guard how its attempt ended, from Django's own login signals."""

from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.dispatch import receiver


@receiver(user_login_failed, dispatch_uid="login_guard_failed")
def _login_failed(sender, credentials=None, request=None, **kwargs):
    guard = getattr(request, "login_guard", None)
    if guard is not None:
        guard.failed()


@receiver(user_logged_in, dispatch_uid="login_guard_succeeded")
def _logged_in(sender, request=None, user=None, **kwargs):
    guard = getattr(request, "login_guard", None)
    if guard is not None:
        guard.succeeded()
