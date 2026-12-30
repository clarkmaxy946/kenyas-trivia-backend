"""last_seen (the phone's activity, split from updated_at) and finish_reason.

The data step also leaves at most one match waiting for team names per player, which the
next migration's unique constraint needs: older duplicates are abandoned, the newest kept.
"""
import django.utils.timezone
from django.db import migrations, models
from django.db.models import F


def backfill_and_dedupe(apps, schema_editor):
    Match = apps.get_model("matches", "Match")
    Match.objects.update(last_seen=F("updated_at"))
    for owner in ("user_id", "guest_id"):
        seen = set()
        setups = (
            Match.objects.filter(status="setting_up", **{f"{owner}__isnull": False})
            .order_by(owner, "-created_at").values_list("id", owner)
        )
        for match_id, owner_id in setups:
            if owner_id in seen:
                Match.objects.filter(pk=match_id).update(status="abandoned")
            seen.add(owner_id)


class Migration(migrations.Migration):

    dependencies = [
        ('matches', '0001_initial'),
        ('users', '0005_failurecounter'),
    ]

    operations = [
        migrations.AddField(
            model_name='match',
            name='finish_reason',
            field=models.CharField(blank=True, choices=[('', 'Not finished'), ('decided', 'A team won'), ('draw', 'Still level after the tiebreaker'), ('tiebreaker_cards_failed', 'Level, and the tiebreaker cards could not be made')], default='', max_length=30),
        ),
        migrations.AddField(
            model_name='match',
            name='last_seen',
            field=models.DateTimeField(default=django.utils.timezone.now),
        ),
        migrations.RunPython(backfill_and_dedupe, migrations.RunPython.noop),
    ]
