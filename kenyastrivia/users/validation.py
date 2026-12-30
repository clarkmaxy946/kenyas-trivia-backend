from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email

from kenyastrivia.errors import ApiError

from .models import User


def body_of(request):
    """The request body, which must be a JSON object."""
    if not isinstance(request.data, dict):
        raise ApiError("invalid_request", "Send a JSON object.", 400)
    return request.data


def text_field(data, name):
    """A text field of the body; missing means empty. Anything other than text is refused."""
    value = data.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError("invalid_request", f"{name} must be text.", 400)
    return value


def clean_email(value):
    value = (value if isinstance(value, str) else "").strip().lower()
    try:
        validate_email(value)
    except DjangoValidationError:
        raise ApiError("invalid_email", "Enter a valid email address.", 400)
    return value


def clean_username(value):
    value = (value if isinstance(value, str) else "").strip()
    if not value:
        raise ApiError("username_missing", "Choose a username.", 400)
    try:
        User._meta.get_field("username").run_validators(value)
    except DjangoValidationError:
        raise ApiError("invalid_username", "Use 3 to 20 letters, numbers or underscores.", 400)
    return value


def profile_data(user):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "date_joined": user.date_joined,
    }
