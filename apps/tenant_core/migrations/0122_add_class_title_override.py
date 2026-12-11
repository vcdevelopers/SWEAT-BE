from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0121_rename_tw_punch_serial_time_idx_timewatch_p_device__7fd037_idx_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='classoccurrence',
            name='title_override',
            field=models.CharField(blank=True, max_length=200, null=True),
        ),
        migrations.AddField(
            model_name='classschedulerule',
            name='title_override',
            field=models.CharField(blank=True, max_length=200, null=True),
        ),
    ]
