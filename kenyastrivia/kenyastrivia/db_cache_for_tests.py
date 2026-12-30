"""For tests that put the cache in the database table cards_cache with override_settings.

Django creates that table for the test database only when settings.CACHES already uses it, and
with REDIS_URL set it does not, so those tests failed with "relation cards_cache does not exist"
(v6 analysis, issue 11). Named so that test discovery does not import it as a test module.
"""

from django.core.management import call_command


class CacheTableInDatabase:
    """Creates the class's database cache table once its settings are in force. createcachetable
    skips a table that exists and does nothing for a cache that is not in the database. In a
    TestCase the table is made inside the class's transaction, so it goes away with it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("createcachetable", verbosity=0)
