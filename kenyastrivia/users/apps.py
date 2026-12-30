from django.apps import AppConfig


class UsersConfig(AppConfig):
    name = 'users'

    def ready(self):
        from . import signals  # noqa: F401  (connects the login guard's receivers)
