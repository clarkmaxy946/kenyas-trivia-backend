from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.http import Http404
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    NotAuthenticated,
    NotFound,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.views import set_rollback
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError


class ApiError(APIException):
    """Raise this anywhere to return one of our error codes."""

    def __init__(self, code, message, status_code=400):
        super().__init__(detail=message, code=code)
        self.error_code = code
        self.status_code = status_code


def _body(code, message, **extra):
    return {"code": code, "message": message, **extra}


def api_exception_handler(exc, context):
    """Every error leaves the API in the same shape: {"code": ..., "message": ...}."""
    # Django's own exceptions, as DRF's default handler would convert them.
    if isinstance(exc, Http404):
        exc = NotFound()
    elif isinstance(exc, DjangoPermissionDenied):
        exc = PermissionDenied()

    if not isinstance(exc, APIException):
        return None  # anything else is a real server error (500)
    set_rollback()  # as DRF's default handler does, should ATOMIC_REQUESTS ever be turned on

    if isinstance(exc, ApiError):
        return Response(_body(exc.error_code, str(exc.detail)), status=exc.status_code)

    if isinstance(exc, AuthenticationFailed) and exc.get_codes() == "guest_session_expired":
        return Response(_body("guest_session_expired", str(exc.detail)), status=401)

    if isinstance(exc, (InvalidToken, TokenError)):
        text = str(getattr(exc, "detail", exc)).lower()
        code = "access_token_expired" if "expired" in text else "not_authenticated"
        return Response(_body(code, "Authentication failed."), status=401)

    if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
        return Response(_body("not_authenticated", "Authentication required."), status=401)

    if isinstance(exc, PermissionDenied):
        code = "guest_not_allowed" if exc.get_codes() == "guest_not_allowed" else "forbidden"
        return Response(_body(code, str(exc.detail)), status=403)

    if isinstance(exc, Throttled):
        headers = {"Retry-After": str(int(exc.wait))} if exc.wait else None
        return Response(_body("rate_limited", "Too many requests. Try again shortly."), status=429, headers=headers)

    if isinstance(exc, NotFound):
        return Response(_body("not_found", "Not found."), status=404)

    if isinstance(exc, ValidationError):
        return Response(_body("invalid_request", "The request data is not valid.", details=exc.detail), status=400)

    # Bad JSON (parse_error), a wrong method (method_not_allowed), an unsupported media type, ...
    return Response(_body(exc.default_code, str(exc.detail)), status=exc.status_code)
