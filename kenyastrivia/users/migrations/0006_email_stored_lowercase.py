# Emails are stored in lower case, so the unique index on lower(email) only duplicated the email
# column's own unique index (v5 analysis, issue 13). This makes the database hold every write to
# lower case, then drops the duplicate. Order matters: the new rule is in place before the old
# index goes, so there is no moment when "Ann@" and "ann@" could both be saved.
import django.db.models.functions.text
from django.db import migrations, models
from django.db.models.functions import Lower


def no_capitals_stored(apps, schema_editor):
    User = apps.get_model("users", "User")
    mixed = User.objects.exclude(email=Lower("email")).count()
    if mixed:
        raise RuntimeError(
            f"{mixed} account(s) have capital letters in their stored email. Lower-case them first "
            "(check that no two then clash), then run this migration again."
        )


class Migration(migrations.Migration):

    dependencies = [
        ('auth', '0012_alter_user_first_name_max_length'),
        ('users', '0005_failurecounter'),
    ]

    operations = [
        migrations.RunPython(no_capitals_stored, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.CheckConstraint(condition=models.Q(('email', django.db.models.functions.text.Lower('email'))), name='email_stored_lowercase'),
        ),
        migrations.RemoveConstraint(
            model_name='user',
            name='unique_email_ci',
        ),
    ]
