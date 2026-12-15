from django.db import migrations


class Migration(migrations.Migration):
    """Merge the two migration leaves that diverged off 0120:
    0123_lead_existing_member_profile (Lead.existing_member_profile) and
    0124_userprofile_renewal_assigned_to_and_more (renewal fields). No schema changes.
    """

    dependencies = [
        ('tenant_core', '0123_lead_existing_member_profile'),
        ('tenant_core', '0124_userprofile_renewal_assigned_to_and_more'),
    ]

    operations = []
