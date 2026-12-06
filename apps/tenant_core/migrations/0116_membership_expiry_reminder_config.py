from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0115_membership_reactivation_count'),
    ]

    operations = [
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='expiry_reminder_enabled',
            field=models.BooleanField(
                default=True,
                help_text='Send automated pre-expiry reminders (in-app + best-effort WhatsApp) to members.',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='expiry_reminder_days_before',
            field=models.CharField(
                default='7,3,1', max_length=50,
                help_text="Comma-separated days-before-expiry on which to remind members, e.g. '7,3,1'.",
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='expiry_reminder_wa_template',
            field=models.CharField(
                default='', max_length=120, blank=True,
                help_text='WhatsApp template reference for the pre-expiry reminder (must be approved with the '
                          'provider). Blank (default) = send the in-app reminder only; set the approved template '
                          'name to also send WhatsApp.',
            ),
        ),
    ]
