import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0121_pulsecube_auto_fixed_status'),
    ]

    operations = [
        migrations.AlterField(
            model_name='timewatchregistration',
            name='user_profile',
            field=models.ForeignKey(blank=True, help_text='Empty for trial guests without an app account.', null=True, on_delete=django.db.models.deletion.CASCADE, related_name='timewatch_registrations', to='tenant_core.userprofile'),
        ),
    ]
