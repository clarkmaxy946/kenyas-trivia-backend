"""One match waiting for team names per player, enforced by the database, and the index cleanup
needs. Not atomic, so the index is built CONCURRENTLY and a live table is not locked meanwhile."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('matches', '0002_last_seen_finish_reason'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='match',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'setting_up')), fields=('user',), name='one_setup_match_per_user'),
        ),
        migrations.AddConstraint(
            model_name='match',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'setting_up')), fields=('guest',), name='one_setup_match_per_guest'),
        ),
        AddIndexConcurrently(
            model_name='match',
            index=models.Index(fields=['status', 'last_seen'], name='match_status_last_seen'),
        ),
    ]
