import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0118_passport_topup_config'),
    ]

    operations = [
        migrations.CreateModel(
            name='TimeWatchPunch',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('device_serial', models.CharField(db_index=True, max_length=100)),
                ('tw_user_id', models.CharField(db_index=True, help_text='UserID as reported by the device.', max_length=64)),
                ('punch_time', models.DateTimeField(db_index=True)),
                ('in_out_mode', models.CharField(blank=True, default='', max_length=16)),
                ('verify_mode', models.CharField(blank=True, default='', help_text='Face / Card / etc.', max_length=32)),
                ('dedupe_key', models.CharField(max_length=64, unique=True)),
                ('direction', models.CharField(choices=[('ENTRY', 'Entry'), ('EXIT', 'Exit'), ('UNKNOWN', 'Unknown')], default='UNKNOWN', max_length=10)),
                ('is_matched', models.BooleanField(db_index=True, default=False)),
                ('raw', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('access_event', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='timewatch_punches', to='tenant_core.accessevent')),
                ('branch', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='timewatch_punches', to='tenant_core.branch')),
                ('device', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='timewatch_punches', to='tenant_core.turnstiledevice')),
                ('user_profile', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='timewatch_punches', to='tenant_core.userprofile')),
            ],
            options={
                'db_table': 'timewatch_punches',
                'ordering': ['-punch_time'],
            },
        ),
        migrations.AddIndex(
            model_name='timewatchpunch',
            index=models.Index(fields=['device_serial', 'punch_time'], name='tw_punch_serial_time_idx'),
        ),
        migrations.AddIndex(
            model_name='timewatchpunch',
            index=models.Index(fields=['is_matched', 'punch_time'], name='tw_punch_matched_time_idx'),
        ),
        migrations.AddIndex(
            model_name='timewatchpunch',
            index=models.Index(fields=['tw_user_id', 'punch_time'], name='tw_punch_user_time_idx'),
        ),
    ]
