from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0117_pulsecubeevent'),
    ]

    operations = [
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='passport_enabled',
            field=models.BooleanField(
                default=True,
                help_text='Allow members to purchase additional passport (cross-branch) sessions',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='passport_per_session_fee',
            field=models.DecimalField(
                default=Decimal('99.00'), max_digits=12, decimal_places=2,
                help_text='Per-session fee for a passport (cross-branch) top-up. A package may override '
                          'this via its cross-branch entitlement extra_unit_price.',
            ),
        ),
        migrations.AlterField(
            model_name='membershippolicyconfig',
            name='freeze_per_day_fee',
            field=models.DecimalField(
                default=Decimal('50.00'), max_digits=12, decimal_places=2,
                help_text='Per-day freeze fee charged during membership lockout',
            ),
        ),
    ]
