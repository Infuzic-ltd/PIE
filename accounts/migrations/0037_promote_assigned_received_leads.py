from django.db import migrations


def promote(apps, schema_editor):
    """Leads that already have an agent but were left in "Lead Received" become "Lead Assigned"."""
    Lead = apps.get_model('accounts', 'Lead')
    Lead.objects.filter(status='received', assigned_to__isnull=False).update(status='assigned')


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0036_customer_feedback_and_socials'),
    ]

    operations = [
        migrations.RunPython(promote, migrations.RunPython.noop),
    ]
