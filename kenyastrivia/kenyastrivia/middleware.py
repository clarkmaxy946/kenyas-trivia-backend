import math

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.urls import NoReverseMatch, reverse

from users.login_guard import TRUSTED_FOR_SECONDS, LoginGuard

# The admin's trusted-device token (users/login_guard.py): a cookie scripts cannot read, sent only
# to the admin's own path.
ADMIN_DEVICE_COOKIE = "admin_device"


class AdminLoginGuardMiddleware:
    """Puts the API's failed-sign-in limits (users/login_guard.py) on the admin login page,
    plus a limit per address across all accounts.

    The admin is a plain Django view, so DRF's throttles never see it. The attempt is
    reserved before the admin checks the password. Whether it failed or succeeded is learnt
    from Django's own user_login_failed and user_logged_in signals (users/signals.py), not
    from the page the admin returns. An attempt that checked no password (an empty form)
    gives its reservation back.

    A good sign-in leaves a device cookie, so the owner's browser is not slowed down when the
    account is under attack from elsewhere, even from the same address (v5 analysis, issue 6).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method != "POST" or request.path != self._login_path():
            return self.get_response(request)

        guard = LoginGuard(
            request.POST.get("username"),
            request,
            scope="admin",
            address_rate=settings.ADMIN_LOGIN_ADDRESS_FAILURE_RATE,
            device_token=request.COOKIES.get(ADMIN_DEVICE_COOKIE),
        )
        wait = guard.reserve()
        if wait:
            response = HttpResponse("Too many failed sign-ins. Try again later.", status=429, content_type="text/plain")
            response["Retry-After"] = str(math.ceil(wait))
            return response

        request.login_guard = guard  # the signal receivers settle it
        try:
            response = self.get_response(request)
        finally:
            guard.release_if_unsettled()
        if guard.issued_token:
            response.set_cookie(
                ADMIN_DEVICE_COOKIE,
                guard.issued_token,
                max_age=TRUSTED_FOR_SECONDS,
                path=reverse("admin:index"),
                secure=settings.SESSION_COOKIE_SECURE,
                httponly=True,
                samesite="Strict",
            )
        return response

    @staticmethod
    def _login_path():
        try:
            return reverse("admin:login")
        except NoReverseMatch:
            return None


class RequestSizeLimitMiddleware:
    """Refuses API request bodies over MAX_REQUEST_BODY_BYTES before anything reads them.

    DRF reads the raw request stream, so Django's DATA_UPLOAD_MAX_MEMORY_SIZE does not
    protect the API. A reverse proxy in front should enforce a limit as well.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        limit = getattr(settings, "MAX_REQUEST_BODY_BYTES", None)
        if limit and request.path.startswith("/api/"):
            try:
                length = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                length = 0
            if length > limit:
                return JsonResponse({"code": "request_too_large", "message": "The request is too large."}, status=413)
        return self.get_response(request)
