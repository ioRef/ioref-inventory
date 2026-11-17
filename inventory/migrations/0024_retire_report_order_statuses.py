from django.db import migrations, models

RETIRED = ("order_placed", "order_queued", "order_received")


def move_retired_statuses(apps, schema_editor):
    """Ordering is recorded on order lines now. A report that was marked as ordered keeps its place as Other."""
    StockReport = apps.get_model("inventory", "StockReport")
    StockReport.objects.filter(status__in=RETIRED).update(status="other")


class Migration(migrations.Migration):

    dependencies = [
        ("inventory", "0023_remove_orderline_updated_at"),
    ]

    operations = [
        migrations.RunPython(move_retired_statuses, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="stockreport",
            name="status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("part_unavailable", "Part unavailable"),
                    ("not_restocked", "Part will not be restocked"),
                    ("other", "Other (see notes)"),
                    ("resolved", "Resolved: part is restocked"),
                ],
                default="",
                help_text="Where the lab is with this report. Blank until someone sets it.",
                max_length=32,
            ),
        ),
    ]
