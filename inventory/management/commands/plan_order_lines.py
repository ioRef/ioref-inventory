from django.core.management.base import BaseCommand

from inventory import ordering
from inventory.models import OrderLine, StockReport


class Command(BaseCommand):
    help = (
        "For each open stock report, show what the ordering rules would do. "
        "Writes nothing. Run against a database copy to check the rules on real data."
    )

    def handle(self, *args, **options):
        reports = (
            StockReport.objects.filter(resolved_at__isnull=True)
            .select_related("part")
            .order_by("part__part_number", "reported_at")
        )
        if not reports:
            self.stdout.write("No open stock reports.")
            return
        self.stdout.write("part\treport\tbackstock\tfloor\tverdict")
        for report in reports:
            part = report.part
            target = ordering.refill_target(part)
            if target is not None and (part.on_floor or 0) >= target:
                verdict = "floor already at target: report may be stale (no order)"
            elif ordering.backstock_covers_refill(part):
                verdict = "refill from backstock (no order)"
            elif part.order_lines.filter(
                status__in=(OrderLine.Status.NEEDED, OrderLine.Status.ORDERED)
            ).exists():
                verdict = "already has an open order line"
            else:
                verdict = f"order {ordering.suggested_quantity(part)} {part.unit or 'each'}"
            self.stdout.write(
                f"{part.part_number}\t{report.kind}\t{part.in_backstock}\t{part.on_floor}\t{verdict}"
            )
