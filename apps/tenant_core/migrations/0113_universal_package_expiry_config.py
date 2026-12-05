from decimal import Decimal

from django.db import migrations, models


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    Membership = apps.get_model('tenant_core', 'Membership')
    MembershipPolicyConfig = apps.get_model('tenant_core', 'MembershipPolicyConfig')

    # Anchor the reactivation window: original_end_date = current end_date for existing rows.
    Membership.objects.using(alias).filter(original_end_date__isnull=True).update(
        original_end_date=models.F('end_date')
    )

    # Apply the Universal Package Expiry pricing to existing policy config rows:
    # ₹50/day tax-inclusive extension, no activation surcharge.
    MembershipPolicyConfig.objects.using(alias).update(
        extension_per_day_fee=Decimal('50.00'),
        extension_activation_fee=Decimal('0.00'),
        charges_tax_inclusive=True,
        reactivation_fee=Decimal('999.00'),
        reactivation_period_days=90,
        reactivation_window_days=365,
    )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0112_lead_last_inquiry_at_and_count'),
    ]

    operations = [
        migrations.AddField(
            model_name='membership',
            name='original_end_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='membershippolicyconfig',
            name='extension_per_day_fee',
            field=models.DecimalField(
                decimal_places=2, default=Decimal('50.00'), max_digits=12,
                help_text='Per-day validity extension fee (tax-inclusive when charges_tax_inclusive is set)',
            ),
        ),
        migrations.AlterField(
            model_name='membershippolicyconfig',
            name='extension_activation_fee',
            field=models.DecimalField(
                decimal_places=2, default=Decimal('0.00'), max_digits=12,
                help_text='Legacy one-time activation surcharge on expired-package extensions. Set to 0 '
                          'under the Universal Package Expiry policy (reactivation uses reactivation_fee instead).',
            ),
        ),
        migrations.AlterField(
            model_name='membershippolicyconfig',
            name='extension_max_days',
            field=models.IntegerField(
                default=90,
                help_text='Maximum allowed validity extension days in a single pre-expiry extension',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='charges_tax_inclusive',
            field=models.BooleanField(
                default=True,
                help_text='When set, extension and reactivation fees are tax-inclusive (GST is a component '
                          'inside the fee, not added on top).',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='reactivation_fee',
            field=models.DecimalField(
                decimal_places=2, default=Decimal('999.00'), max_digits=12,
                help_text='Flat fee to reactivate an EXPIRED package for one reactivation period (tax-inclusive).',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='reactivation_period_days',
            field=models.IntegerField(
                default=90,
                help_text='Validity (in days) granted by each paid reactivation.',
            ),
        ),
        migrations.AddField(
            model_name='membershippolicyconfig',
            name='reactivation_window_days',
            field=models.IntegerField(
                default=365,
                help_text='Maximum window, measured from the ORIGINAL expiry date, during which a package '
                          'may be reactivated. After this window the package is permanently expired.',
            ),
        ),
        migrations.RunPython(backfill, noop),
    ]
