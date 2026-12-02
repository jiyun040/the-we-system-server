from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0032_user_retired_at_user_retirement_reason")]

    operations = [
        migrations.AddField(
            model_name="boardpost",
            name="user_ids",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
