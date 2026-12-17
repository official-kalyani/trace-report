from django.db import migrations


def verify_existing_excel_pin_mappings(apps, schema_editor):
    PinCode = apps.get_model("core", "PinCode")
    database = schema_editor.connection.alias
    PinCode.objects.using(database).filter(
        source__startswith="Excel upload:",
        verification_status="UNVERIFIED",
    ).update(verification_status="VERIFIED")


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0007_alter_districtassignment_district_and_more"),
    ]

    operations = [
        migrations.RunPython(
            verify_existing_excel_pin_mappings,
            migrations.RunPython.noop,
        ),
    ]
