import jwt
from django.core.exceptions import ValidationError
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from .models import GuestSession


class GuestSessionExpired(AuthenticationFailed):
    """A guest's session is over. Guests have no refresh token, so the app must start a new guest."""

    default_detail = "The guest session has ended. Start a new one."
    default_code = "guest_session_expired"


class GuestPrincipal:
    """Stands in for a user when the caller is a guest."""

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_guest = True
    is_staff = False
    is_superuser = False

    def __init__(self, session):
        self.session = session

    @property
    def id(self):
        return self.session.id

    pk = id


def _is_guest_token(raw_token):
    """Read the token's kind without checking it. Only used to choose the error code
    for a token that has already been refused, never to let anyone in."""
    try:
        payload = jwt.decode(raw_token, options={"verify_signature": False, "verify_exp": False})
    except jwt.PyJWTError:
        return False
    return payload.get("kind") == "guest"


class PlayerAuthentication(JWTAuthentication):
    """Accepts account tokens and guest tokens, and tells them apart."""

    def get_validated_token(self, raw_token):
        try:
            return super().get_validated_token(raw_token)
        except InvalidToken:
            if _is_guest_token(raw_token):
                # Usually an expired guest token. A forged one is refused just the same.
                raise GuestSessionExpired()
            raise

    def get_user(self, validated_token):
        if validated_token.get("kind") == "guest":
            try:
                session = GuestSession.objects.get(id=validated_token["guest_id"])
            except (GuestSession.DoesNotExist, ValidationError, KeyError):
                raise InvalidToken("Guest session not found")
            if session.is_expired():
                raise GuestSessionExpired()
            return GuestPrincipal(session)
        return super().get_user(validated_token)
