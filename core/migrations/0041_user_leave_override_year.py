from django.db import migrations, models


def clear_stored_leave_days(apps, schema_editor):
    # 기존 값은 직원 저장 시 함께 들어간 자동 계산값이므로, 직접 입력 칸으로 쓰기 전에 비운다.
    User = apps.get_model("core", "User")
    User.objects.update(annual_leave_days=None, monthly_leave_days=None)


class Migration(migrations.Migration):
    dependencies = [("core", "0040_boardattachmentupload")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="annual_leave_year",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="user",
            name="monthly_leave_year",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(clear_stored_leave_days, migrations.RunPython.noop),
    ]
