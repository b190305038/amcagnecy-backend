from django.db import migrations


def forwards(apps, schema_editor):
    SalesOrder = apps.get_model("core", "SalesOrder")
    # Under the old flow every order had its stock taken out the moment it
    # was placed — mark them all as already deducted so the new Confirm step
    # never deducts the same goods a second time.
    SalesOrder.objects.all().update(stockDeducted=True)
    # Old "Confirmed" meant delivered (payment captured on delivery).
    SalesOrder.objects.exclude(stage="Pending").update(stage="Delivered")


def backwards(apps, schema_editor):
    SalesOrder = apps.get_model("core", "SalesOrder")
    SalesOrder.objects.exclude(stage="Pending").update(stage="Confirmed")


class Migration(migrations.Migration):
    dependencies = [("core", "0020_workflow_signatures_region_code")]
    operations = [migrations.RunPython(forwards, backwards)]
