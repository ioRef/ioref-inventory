"""Refresh this database's parts, latest counts, latest price and open reports from a running inventory.

Read-only against the source: it only issues GET requests. Writes go to the
local database only. Earlier history is not copied: each part gets one event
per kind, dated now, which is all the ordering rules read.

    INVENTORY_API_KEY=... uv run python manage.py sync_latest
    INVENTORY_API_URL=https://inventory.ioref.org   (default)
"""

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from inventory.models import Location, Part, PriceObservation, StockEvent, StockReport

USER_AGENT = "ioref-inventory-sync"


class Command(BaseCommand):
    help = "Copy each part's latest counts, price and open reports from a running inventory into this database."

    def handle(self, *args, **options):
        base = os.environ.get("INVENTORY_API_URL", "https://inventory.ioref.org").rstrip("/")
        key = os.environ.get("INVENTORY_API_KEY", "")
        if not key:
            raise CommandError("Set INVENTORY_API_KEY in the environment for this command.")
        parts = list(self._all_parts(base, key))
        self.stdout.write(f"Fetched {len(parts)} parts from {base}.")
        counts = {"parts": 0, "reports": 0}
        for row in parts:
            with transaction.atomic():
                part = self._upsert_part(row)
                self._replace_stock(part, row)
                self._replace_price(part, row)
                counts["reports"] += self._replace_reports(part, base, key, row["part_number"])
            counts["parts"] += 1
        self.stdout.write(
            f"Wrote {counts['parts']} parts and {counts['reports']} open reports into {self._target()}."
        )

    def _target(self):
        from django.conf import settings

        return settings.DATABASES["default"]["NAME"]

    def _get(self, url, key, attempts=8):
        request = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": USER_AGENT},
        )
        for attempt in range(1, attempts + 1):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                raise CommandError(f"{exc.code} from {url}: {exc.reason}") from exc
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError) as exc:
                # A dropped or truncated response is retried; a wrong URL or key is not.
                if attempt == attempts:
                    raise CommandError(f"Could not read {url} after {attempts} tries: {exc}") from exc
                time.sleep(attempt)

    def _all_parts(self, base, key):
        # Small pages: larger responses were cut short in transit (IncompleteRead).
        url = f"{base}/api/v1/parts/?limit=25"
        while url:
            page = self._get(url, key)
            yield from page["results"]
            url = page.get("next")

    def _upsert_part(self, row):
        location = None
        if row.get("location"):
            location, _ = Location.objects.get_or_create(code=row["location"])
        fields = {
            "short_name": row["short_name"],
            "description": row.get("description") or "",
            "label_text": row.get("label_text") or "",
            "status": row.get("status") or Part.Status.ACTIVE,
            "unit": row.get("unit") or "each",
            "min_quantity": row.get("min_quantity"),
            "max_quantity": row.get("max_quantity"),
            "supplier_part_num": row.get("supplier_part_num") or "",
            "manufacturer": row.get("manufacturer") or "",
            "manufacturer_part_num": row.get("manufacturer_part_num") or "",
            "location": location,
        }
        part, _ = Part.objects.update_or_create(part_number=row["part_number"], defaults=fields)
        return part

    def _replace_stock(self, part, row):
        now = timezone.now()
        # Only the latest count of each kind is kept. A count the source never
        # took is left absent rather than written as zero.
        StockEvent.objects.filter(part=part).delete()
        for kind, value in (
            (StockEvent.Kind.INVENTORY, row.get("on_floor")),
            (StockEvent.Kind.BACKSTOCK, row.get("in_backstock")),
        ):
            if value is not None:
                StockEvent.objects.create(part=part, kind=kind, quantity=value, observed_at=now, note="Synced from the inventory API")

    def _replace_price(self, part, row):
        latest = row.get("latest_price")
        PriceObservation.objects.filter(part=part).delete()
        if not latest:
            return
        PriceObservation.objects.create(
            part=part,
            price=Decimal(latest["price"]),
            currency=latest.get("currency") or "USD",
            supplier=latest.get("supplier") or "",
            purchase_link=latest.get("purchase_link") or "",
            observed_at=parse_datetime(latest["observed_at"]) or timezone.now(),
            note="Synced from the inventory API",
        )

    def _replace_reports(self, part, base, key, part_number):
        reports = self._get(f"{base}/api/v1/parts/{part_number}/stock-reports/", key)
        StockReport.objects.filter(part=part, resolved_at__isnull=True).delete()
        for report in reports:
            StockReport.objects.create(
                part=part,
                kind=report["kind"],
                reported_by=report["reported_by"],
                reported_at=parse_datetime(report["reported_at"]) or timezone.now(),
            )
        return len(reports)
