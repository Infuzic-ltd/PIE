from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0038_lead_links'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='can_use_lead_link',
            field=models.BooleanField(default=True, help_text='When off, this member cannot use a personal lead link; leads from a link they already shared go to the auto-assign rotation instead.', verbose_name='Lead Link'),
        ),
    ]
