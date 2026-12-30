import uuid
from datetime import timedelta

from django.contrib.auth.models import AbstractUser
from django.contrib.auth.models import UserManager as DjangoUserManager
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class UserManager(DjangoUserManager):
    @classmethod
    def normalize_email(cls, email):
        """Store the whole address in lower case, so 'Ann@X.com' and 'ann@x.com' are one account."""
        return (email or "").strip().lower()

    def get_by_natural_key(self, username):
        # The admin login looks accounts up by email: match the stored lower-case form exactly.
        return self.get(email=self.normalize_email(username))


class User(AbstractUser):
    email = models.EmailField(unique=True)
    username = models.CharField(
        max_length=20,
        null=True,
        blank=True,
        validators=[
            RegexValidator(
                regex=r"^[A-Za-z0-9_]{3,20}$",
                message="Use 3 to 20 letters, numbers or underscores.",
            )
        ],
    )
    google_id = models.CharField(max_length=255, unique=True, null=True, blank=True)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["username"]

    objects = UserManager()

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(Lower("username"), name="unique_username_ci"),
            # Emails are stored in lower case, and the database holds every write to that, so
            # the email column's own unique index is enough to make "Ann@" and "ann@" one
            # account. It replaces a second unique index on lower(email) (v5 analysis, issue 13).
            models.CheckConstraint(condition=Q(email=Lower("email")), name="email_stored_lowercase"),
        ]

    def save(self, *args, **kwargs):
        # set_password() marks a new password in self._password until it is saved. A changed
        # password revokes every device trusted for the account (users/login_guard.py; v6
        # analysis, issue 10). That covers the admin's form, `manage.py changepassword` and the
        # shell; a bulk User.objects.update(password=...) would skip it, and nothing does that.
        password_changed = self._password is not None and not self._state.adding
        super().save(*args, **kwargs)
        if password_changed:
            from .login_guard import revoke_trusted_devices  # the guard imports this module

            revoke_trusted_devices(self.email)

    def __str__(self):
        return self.username or self.email


class FailureCounter(models.Model):
    """Atomic counters, one row per key and time window (users/counters.py): failed sign-ins
    (users/login_guard.py) and the limits on guest, signup, match_create and match_retry
    (users.throttles.AtomicScopedThrottle).

    They live in a table, not the cache, because PostgreSQL can add one and return the new
    value in a single statement, so requests that arrive together can never read the same
    count. The keys are SHA-256 digests: no email or address is stored.
    """

    key = models.CharField(max_length=120, primary_key=True)
    count = models.IntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)  # cleanup deletes rows past this

    def __str__(self):
        return f"{self.key}: {self.count}"


def guest_expiry():
    return timezone.now() + timedelta(hours=24)


class GuestSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=guest_expiry)

    def is_expired(self):
        return timezone.now() >= self.expires_at

    def __str__(self):
        return f"Guest {self.id}"
