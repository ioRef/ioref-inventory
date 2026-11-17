"""Turning stock needs into order lines, and moving those lines through their statuses.

A low-stock report only becomes an order when backstock cannot refill the
floor. Otherwise the report is a refill task and no purchase is needed. The
refill target is the maximum quantity when set, else the minimum.
"""

from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import OrderLine, OrderLineChange, StockEvent

def refill_target(part):
    return part.max_quantity or part.min_quantity


def backstock_covers_refill(part):
    """True when backstock is enough to bring the floor up to the refill target.

    A part with no target cannot be judged, so it is never treated as covered.
    """
    target = refill_target(part)
    if target is None:
        return False
    shortfall = max(target - (part.on_floor or 0), 0)
    return (part.in_backstock or 0) >= shortfall


def suggested_quantity(part):
    """Units to bring total stock up to the refill target. Always at least one."""
    target = refill_target(part)
    if target is None:
        return 1
    return max(target - (part.total_on_hand or 0), 1)


def on_report_filed(report):
    """Create an order line for a new report if backstock cannot cover the refill.

    Returns the new line, or None when no line is needed. A part that already
    has an open line gets no second one.
    """
    part = report.part
    if backstock_covers_refill(part):
        return None
    if OrderLine.objects.filter(part=part, status__in=(OrderLine.Status.NEEDED, OrderLine.Status.ORDERED)).exists():
        return None
    return OrderLine.objects.create(
        part=part,
        quantity=suggested_quantity(part),
        unit=part.unit or "each",
        purchase_link=default_purchase_link(part),
        source=OrderLine.Source.REPORT,
        report=report,
        status=OrderLine.Status.NEEDED,
    )


def default_purchase_link(part):
    """The link from the part's latest price, so a new line can be bought from where it was last bought."""
    observation = part.latest_price
    return observation.purchase_link if observation and observation.purchase_link else ""


def _set_status(line, user, new_status):
    now = timezone.now()
    OrderLineChange.objects.create(
        line=line, changed_at=now, changed_by=user, old_status=line.status, new_status=new_status
    )
    line.status = new_status
    return now


def mark_ordered(line, user):
    if line.status != OrderLine.Status.NEEDED:
        raise ValueError("Only a needed line can be marked ordered.")
    with transaction.atomic():
        line.ordered_at = _set_status(line, user, OrderLine.Status.ORDERED)
        line.save(update_fields=["status", "ordered_at"])


def cancel(line, user):
    if not line.is_open:
        raise ValueError("Only an open line can be cancelled.")
    with transaction.atomic():
        _set_status(line, user, OrderLine.Status.CANCELLED)
        line.save(update_fields=["status"])


def receive(line, user, quantity_received):
    """Add the received quantity to backstock and close the line.

    Stock events record counts rather than changes, so the new backstock count
    is the current count plus what arrived. `quantity_received` is in the
    part's own unit, which the buyer works out from the pack size.
    """
    if not line.is_open:
        raise ValueError("Only an open line can be received.")
    if quantity_received < 1:
        raise ValueError("Received quantity must be at least one.")
    with transaction.atomic():
        current = line.part.in_backstock or 0
        StockEvent.objects.create(
            part=line.part,
            kind=StockEvent.Kind.BACKSTOCK,
            quantity=current + quantity_received,
            recorded_by=user,
            note=f"Received against order line {line.pk}",
        )
        line.received_at = _set_status(line, user, OrderLine.Status.RECEIVED)
        line.save(update_fields=["status", "received_at"])


def supplier_of(part):
    """The supplier named on the part's latest price, as entered. Empty when there is none."""
    observation = part.latest_price
    return observation.supplier if observation else ""


def estimate(line):
    """Latest known price times quantity, or None when the part has no price.

    The price is per the part's own unit. The buyer accounts for pack size,
    so this is a guide, not a quote.
    """
    observation = line.part.latest_price
    if observation is None:
        return None
    return (Decimal(observation.price) * line.quantity).quantize(Decimal("0.01"))


def days_since_change(line, now=None):
    """Whole days since the line's last status change, or since it was created if it has none.

    Quantity and notes edits do not count: only status changes in the ordering.
    """
    last_change = line.changes.order_by("-changed_at", "-id").values_list("changed_at", flat=True).first()
    return ((now or timezone.now()) - (last_change or line.created_at)).days


def lead_time_days(lines):
    """Average days from ordered to received over the lines that have both. None if there are none."""
    spans = [
        (line.received_at - line.ordered_at).total_seconds() / 86400
        for line in lines
        if line.ordered_at and line.received_at
    ]
    return round(sum(spans) / len(spans), 1) if spans else None


OPEN_STATUSES = (OrderLine.Status.NEEDED, OrderLine.Status.ORDERED)


def order_rows(show_all=False):
    """One row per active part for the merged stock page.

    By default only parts with an unresolved report or an open order line are
    included. `show_all` includes every active part, so a buyer can plan from the
    full stock picture.
    """
    from .models import Part, StockReport

    reports_by_part = {}
    for report in StockReport.objects.filter(resolved_at__isnull=True).order_by("reported_at", "id"):
        reports_by_part.setdefault(report.part_id, []).append(report)
    lines_by_part = {}
    for line in OrderLine.objects.filter(status__in=OPEN_STATUSES).order_by("created_at", "id"):
        lines_by_part.setdefault(line.part_id, []).append(line)

    parts = (
        Part.objects.filter(status=Part.Status.ACTIVE)
        .select_related("location")
        .prefetch_related("price_observations")
        .order_by("part_number")
    )
    rows = []
    now = timezone.now()
    for part in parts:
        reports = reports_by_part.get(part.pk, [])
        lines = lines_by_part.get(part.pk, [])
        for line in lines:
            line.days_since = days_since_change(line, now)
        if not show_all and not reports and not lines:
            continue
        rows.append(
            {
                "part": part,
                "on_floor": part.on_floor,
                "backstock": part.in_backstock,
                "total": part.total_on_hand,
                "minimum": part.min_quantity,
                "maximum": part.max_quantity,
                "supplier": supplier_of(part),
                "reports": reports,
                "lines": lines,
                "suggested": suggested_quantity(part),
            }
        )
    return rows
