import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0037_promote_assigned_received_leads'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='can_use_lead_link',
            field=models.BooleanField(default=True, help_text='When off, this member cannot use a personal lead link; leads from a link they already shared go to the auto-assign rotation instead.', verbose_name='Lead Link'),
        ),
        migrations.CreateModel(
            name='LeadLink',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('code', models.SlugField(max_length=40, unique=True)),
                ('visits', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('agent', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='lead_link', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddField(
            model_name='lead',
            name='lead_link',
            field=models.ForeignKey(blank=True, help_text="The agent's personal lead link this lead came through, kept even if the lead is reassigned.", null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='leads', to='accounts.leadlink'),
        ),
        migrations.AddField(
            model_name='lead',
            name='link_platform',
            field=models.CharField(blank=True, choices=[('tiktok', 'TikTok'), ('instagram', 'Instagram'), ('facebook', 'Facebook'), ('youtube', 'YouTube'), ('whatsapp', 'WhatsApp'), ('other', 'Other')], max_length=20),
        ),
        migrations.AlterField(
            model_name='lead',
            name='source',
            field=models.CharField(choices=[('website', 'Website'), ('whatsapp', 'WhatsApp'), ('referral', 'Referral'), ('property_listing', 'Property Portals'), ('walk_in', 'Walk-in'), ('phone_call', 'Phone Call'), ('social_media', 'Social Media'), ('chatbot', 'Chatbot'), ('agent_link', 'Agent Lead Link'), ('other', 'Other')], default='website', max_length=30),
        ),
    ]
