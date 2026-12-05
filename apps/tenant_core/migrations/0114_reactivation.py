from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0113_universal_package_expiry_config'),
    ]

    operations = [
        migrations.AddField(
            model_name='membershipextension',
            name='kind',
            field=models.CharField(
                choices=[('EXTENSION', 'Per-day Validity Extension'), ('REACTIVATION', 'Post-expiry Reactivation')],
                db_index=True, default='EXTENSION', max_length=20,
                help_text='EXTENSION = ₹/day validity extension; REACTIVATION = flat-fee post-expiry reactivation',
            ),
        ),
        migrations.AlterField(
            model_name='order',
            name='order_type',
            field=models.CharField(
                choices=[
                    ('NEW_MEMBERSHIP', 'New Membership'),
                    ('RENEWAL', 'Membership Renewal'),
                    ('EXTENSION', 'Membership Extension'),
                    ('REACTIVATION', 'Post-expiry Reactivation'),
                    ('UPGRADE', 'Membership Upgrade'),
                    ('DOWNGRADE', 'Membership Downgrade'),
                    ('REJOIN', 'Rejoin Membership'),
                    ('CLASS_PURCHASE', 'Class Session Purchase'),
                    ('APPOINTMENT_PURCHASE', 'Appointment Service Purchase'),
                    ('RETAIL_PURCHASE', 'Retail Product Purchase'),
                    ('OTHER', 'Other Commercial Purchase'),
                ],
                default='NEW_MEMBERSHIP', max_length=40,
            ),
        ),
        migrations.AlterField(
            model_name='membershippackagehistory',
            name='change_type',
            field=models.CharField(
                choices=[
                    ('UPGRADE', 'Package Upgrade'),
                    ('DOWNGRADE', 'Package Downgrade'),
                    ('CANCELLATION', 'Membership Cancellation'),
                    ('EXTENSION', 'Validity Extension'),
                    ('REACTIVATION', 'Post-expiry Reactivation'),
                    ('RENEWAL', 'Membership Renewal'),
                    ('FREEZE', 'Membership Freeze'),
                    ('REJOIN', 'Member Rejoin'),
                    ('TRANSFER', 'Branch Transfer'),
                    ('PLAN_CHANGE', 'General Plan Change'),
                ],
                max_length=30,
            ),
        ),
    ]
