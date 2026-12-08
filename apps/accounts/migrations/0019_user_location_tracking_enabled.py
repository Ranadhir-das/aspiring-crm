from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0018_user_desktop_tracking_enabled'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='location_tracking_enabled',
            field=models.BooleanField(
                db_index=True,
                default=False,
                help_text='Approved by administrator for continuous GPS location tracking via the Vaani mobile app.',
            ),
        ),
    ]
