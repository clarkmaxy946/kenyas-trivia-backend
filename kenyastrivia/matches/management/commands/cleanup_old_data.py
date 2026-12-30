from django.core.management.base import BaseCommand

from matches.cleanup import run_cleanup


class Command(BaseCommand):
    help = (
        "Deletes old guest matches, stale matches, expired guest sessions, old generation jobs, "
        "expired login tokens and expired rate-limit counters. The generation worker runs this "
        "every 10 minutes by itself; run it by hand, or on a schedule if no worker is running."
    )

    def handle(self, *args, **options):
        for name, number in run_cleanup().items():
            self.stdout.write(f"{name}: {number}")
