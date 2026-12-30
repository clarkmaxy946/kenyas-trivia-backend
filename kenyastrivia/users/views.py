from django.conf import settings
from django.contrib.auth.models import update_last_login
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from rest_framework import serializers, status
from rest_framework.exceptions import AuthenticationFailed, Throttled
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from kenyastrivia.errors import ApiError

from .login_guard import LoginGuard, trust_new_device
from .lookups import email_is_registered, user_with_email, username_is_taken
from .models import User
from .permissions import IsAccount
from .throttles import AnonThrottle, AtomicLimitsLast, AtomicScopedThrottle, LoginThrottle, ScopedThrottle
from .tokens import start_guest_session, tokens_for_user
from .validation import body_of, clean_email, clean_username, profile_data, text_field


class OpenView(APIView):
    """Endpoints anyone can call. A bad or expired token must not block them."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [AnonThrottle, ScopedThrottle]  # per IP address (an IPv6 /64)


class UsernameAvailableView(OpenView):
    throttle_scope = "username_check"

    def get(self, request):
        username = clean_username(request.query_params.get("username"))
        return Response({"available": not username_is_taken(username)})


class SignUpView(AtomicLimitsLast, OpenView):
    throttle_scope = "signup"
    throttle_classes = [AnonThrottle, AtomicScopedThrottle]  # creates an account: a burst must not beat it

    def post(self, request):
        data = body_of(request)
        email = clean_email(data.get("email"))
        username = clean_username(data.get("username"))
        password = text_field(data, "password")

        if email_is_registered(email):
            raise ApiError("email_already_registered", "That email already has an account.", 409)
        if username_is_taken(username):
            raise ApiError("username_taken", "That username is taken.", 409)

        try:
            validate_password(password, user=User(email=email, username=username))
        except DjangoValidationError as e:
            raise ApiError("weak_password", " ".join(e.messages), 400)

        try:
            with transaction.atomic():
                user = User.objects.create_user(username=username, email=email, password=password)
        except IntegrityError:
            # Two sign-ups at the same moment: work out which rule lost.
            if email_is_registered(email):
                raise ApiError("email_already_registered", "That email already has an account.", 409)
            raise ApiError("username_taken", "That username is taken.", 409)

        return Response(
            {"user": profile_data(user), "tokens": tokens_for_user(user), "device_token": trust_new_device(email)},
            status=status.HTTP_201_CREATED,
        )


class LoginView(OpenView):
    throttle_scope = "login"  # every attempt, per address and email: a classroom shares an address
    throttle_classes = [AnonThrottle, LoginThrottle]

    def post(self, request):
        data = body_of(request)
        email = text_field(data, "email").strip()
        password = text_field(data, "password")

        # Failed attempts, per account (see login_guard.py), so changing address does not help.
        # The attempt is reserved before the password is checked, so a burst cannot slip past.
        # device_token: what this phone was given at its last sign-in. Its owner is not slowed
        # down by other people's failures (see login_guard.py).
        guard = LoginGuard(
            email,
            request,
            address_rate=settings.LOGIN_ADDRESS_FAILURE_RATE,
            device_token=data.get("device_token"),
        )
        wait = guard.reserve()
        if wait:
            raise Throttled(wait=wait)

        user = user_with_email(email)
        if user is None:
            # Hash the password anyway, so the reply takes as long as for a real account
            # and its timing does not reveal which emails are registered.
            User().set_password(password)
        if user is None or not user.check_password(password) or not user.is_active:
            guard.failed()
            raise ApiError("invalid_credentials", "Email or password is wrong.", 401)

        device_token = guard.succeeded()
        update_last_login(None, user)
        return Response({"user": profile_data(user), "tokens": tokens_for_user(user), "device_token": device_token})


class RefreshView(OpenView):
    throttle_scope = "token_refresh"

    def post(self, request):
        refresh = text_field(body_of(request), "refresh")
        serializer = TokenRefreshSerializer(data={"refresh": refresh})
        try:
            serializer.is_valid(raise_exception=True)
        except (
            TokenError,
            InvalidToken,
            serializers.ValidationError,
            AuthenticationFailed,
            ObjectDoesNotExist,
        ):
            # The token is bad, or its account was deactivated (AuthenticationFailed)
            # or deleted (ObjectDoesNotExist) since it was issued.
            raise ApiError("refresh_token_invalid", "Please sign in again.", 401)
        return Response(serializer.validated_data)


class LogoutView(OpenView):
    throttle_scope = "logout"

    def post(self, request):
        token = body_of(request).get("refresh")
        if isinstance(token, str) and token:
            try:
                RefreshToken(token).blacklist()
            except TokenError:
                pass  # already invalid, which is the result we wanted
        return Response(status=status.HTTP_204_NO_CONTENT)


class GuestView(AtomicLimitsLast, OpenView):
    throttle_scope = "guest"
    throttle_classes = [AnonThrottle, AtomicScopedThrottle]  # each guest's first match is model work

    def post(self, request):
        guest, access = start_guest_session()
        return Response(
            {
                "guest": {"id": str(guest.id), "expires_at": guest.expires_at},
                "tokens": {"access": access},
            },
            status=status.HTTP_201_CREATED,
        )


class ProfileView(APIView):
    permission_classes = [IsAccount]

    def get(self, request):
        return Response(profile_data(request.user))
