from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0120_timewatchregistration'),
    ]

    operations = [
        migrations.AlterField(
            model_name='pulsecubeevent',
            name='status',
            field=models.CharField(choices=[('OPEN', 'Open'), ('RESOLVED', 'Resolved'), ('IGNORED', 'Ignored'), ('AUTO_FIXED', 'Fixed by system')], db_index=True, default='OPEN', max_length=20),
        ),
    ]
