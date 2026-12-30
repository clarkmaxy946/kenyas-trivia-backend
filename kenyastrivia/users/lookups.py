"""Case-insensitive account lookups that PostgreSQL can answer from an index.

`__iexact` becomes UPPER(column) = UPPER(value), which the LOWER() unique indexes
(unique_email_ci, unique_username_ci in users/models.py) cannot serve, so every login
read the whole users table. Every lookup by email or username goes through here.
"""

from django.db.models.functions import Lower

from .models import User


def users_with_email(email):
    # Emails are stored in lower case (UserManager.normalize_email): an exact match on the
    # lower-cased input uses the email column's unique index.
    return User.objects.filter(email=User.objects.normalize_email(email))


def users_with_username(username):
    # Usernames keep the case people typed, so compare LOWER(username), which is exactly the
    # expression of the unique_username_ci index.
    return User.objects.annotate(username_lower=Lower("username")).filter(
        username_lower=(username or "").strip().lower()
    )


def user_with_email(email):
    return users_with_email(email).first()


def email_is_registered(email):
    return users_with_email(email).exists()


def username_is_taken(username):
    return users_with_username(username).exists()
