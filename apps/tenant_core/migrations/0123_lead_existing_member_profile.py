import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0122_timewatchregistration_trial_guest'),
    ]

    operations = [
        migrations.AddField(
            model_name='lead',
            name='existing_member_profile',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='existing_member_leads', to='tenant_core.userprofile'),
        ),
    ]
