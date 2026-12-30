"""A small index for the worker's "oldest pending job", and no duplicate index on match_id
(the one_job_per_round constraint starts with it). Not atomic, so the index is built
CONCURRENTLY and the job table is not locked while it builds."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('generations', '0003_generationjob_queued_at'),
    ]

    operations = [
        migrations.AlterField(
            model_name='generationjob',
            name='match_id',
            field=models.UUIDField(),
        ),
        AddIndexConcurrently(
            model_name='generationjob',
            index=models.Index(condition=models.Q(('status', 'pending')), fields=['created_at'], name='job_pending_oldest_first'),
        ),
    ]
