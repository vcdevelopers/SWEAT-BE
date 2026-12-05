from django.db import migrations, models


def backfill_counts(apps, schema_editor):
    alias = schema_editor.connection.alias
    Membership = apps.get_model('tenant_core', 'Membership')
    MembershipExtension = apps.get_model('tenant_core', 'MembershipExtension')
    from django.db.models import Count
    rows = (
        MembershipExtension.objects.using(alias)
        .filter(kind='REACTIVATION')
        .values('membership_id')
        .annotate(c=Count('id'))
    )
    for row in rows:
        Membership.objects.using(alias).filter(id=row['membership_id']).update(
            reactivation_count=row['c']
        )


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('tenant_core', '0114_reactivation'),
    ]

    operations = [
        migrations.AddField(
            model_name='membership',
            name='reactivation_count',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.RunPython(backfill_counts, noop),
    ]
