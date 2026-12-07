import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0119_timewatchpunch'),
    ]

    operations = [
        migrations.CreateModel(
            name='TimeWatchRegistration',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('tw_user_id', models.CharField(db_index=True, help_text='Device UserID we assigned this member.', max_length=64)),
                ('card', models.CharField(blank=True, default='', help_text='QR token registered as the device Card.', max_length=128)),
                ('access_from', models.DateTimeField(blank=True, null=True)),
                ('access_to', models.DateTimeField(blank=True, null=True)),
                ('status', models.CharField(choices=[('PENDING', 'Pending'), ('PUSHED', 'Pushed'), ('REMOVED', 'Removed'), ('FAILED', 'Failed')], db_index=True, default='PENDING', max_length=12)),
                ('last_error', models.TextField(blank=True, default='')),
                ('pushed_at', models.DateTimeField(blank=True, null=True)),
                ('removed_at', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('booking', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='timewatch_registrations', to='tenant_core.booking')),
                ('branch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='timewatch_registrations', to='tenant_core.branch')),
                ('device', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='timewatch_registrations', to='tenant_core.turnstiledevice')),
                ('trial_booking', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='timewatch_registrations', to='tenant_core.trialbooking')),
                ('user_profile', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='timewatch_registrations', to='tenant_core.userprofile')),
            ],
            options={
                'db_table': 'timewatch_registrations',
                'ordering': ['-created_at'],
            },
        ),
        migrations.AddIndex(
            model_name='timewatchregistration',
            index=models.Index(fields=['status', 'access_to'], name='tw_reg_status_to_idx'),
        ),
        migrations.AddIndex(
            model_name='timewatchregistration',
            index=models.Index(fields=['user_profile', 'status'], name='tw_reg_user_status_idx'),
        ),
        migrations.AddConstraint(
            model_name='timewatchregistration',
            constraint=models.UniqueConstraint(fields=['booking', 'device'], name='uniq_twreg_booking_device'),
        ),
        migrations.AddConstraint(
            model_name='timewatchregistration',
            constraint=models.UniqueConstraint(fields=['trial_booking', 'device'], name='uniq_twreg_trial_device'),
        ),
    ]
