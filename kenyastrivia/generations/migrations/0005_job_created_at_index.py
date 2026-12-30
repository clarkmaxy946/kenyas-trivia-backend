"""An index for the cleanup's "jobs older than 30 days" (matches/cleanup.py), which otherwise
reads every job kept. Not atomic, so the index is built CONCURRENTLY and the job table is not
locked while it builds."""
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('generations', '0004_job_queue_index'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='generationjob',
            index=models.Index(fields=['created_at'], name='job_created_at'),
        ),
    ]
