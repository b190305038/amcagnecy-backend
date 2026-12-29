from django.db import migrations, models


def forwards(apps, schema_editor):
    SalesOrder = apps.get_model("core", "SalesOrder")
    # "Dispatched" is replaced by "Packed" (Warehouse: Packing Completed).
    SalesOrder.objects.filter(stage="Dispatched").update(stage="Packed")


def backwards(apps, schema_editor):
    SalesOrder = apps.get_model("core", "SalesOrder")
    SalesOrder.objects.filter(stage="Packed").update(stage="Dispatched")


class Migration(migrations.Migration):
    dependencies = [("core", "0021_migrate_order_stages")]
    operations = [
        migrations.RenameField("salesorder", "dispatchedDate", "packedDate"),
        migrations.RenameField("salesorder", "dispatchedBy", "packedBy"),
        migrations.AddField(
            model_name="salesorder",
            name="deliveredBy",
            field=models.CharField(blank=True, default="", max_length=200),
        ),
        migrations.RunPython(forwards, backwards),
    ]
