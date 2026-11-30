import logging
from decimal import Decimal
from urllib.parse import urlparse

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from unfold.admin import ModelAdmin, TabularInline
from unfold.contrib.filters.admin import RangeDateFilter
from unfold.decorators import action
from unfold.widgets import UnfoldAdminSelect2Widget

from . import grid, ordering, quick
from .export import csv_response
from .ordering import days_since_change, estimate, order_rows, supplier_of
from .models import (
    Category,
    Group,
    Location,
    OrderLine,
    Part,
    PriceObservation,
    StockEvent,
    StockReport,
    Tag,
    local_time_text,
    person_name,
)

logger = logging.getLogger(__name__)


class PartCountColumn:
    """A parts count that opens the part list already filtered to that row.

    Counting the reverse relation per row costs one query per row, because
    list_display calls the display method once per object. The count is
    annotated instead, under the `_ann_` prefix the rest of this module uses.

    The lookup each subclass names has to be one PartAdmin will accept: the
    changelist rejects a filter that is not in its list_filter, so `group`,
    `tags` and `location` work and anything else would 400.
    """

    #: Query parameter on the part changelist that filters to one of these.
    parts_lookup = None

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_ann_parts=Count("parts"))

    @admin.display(description="Parts", ordering="_ann_parts")
    def part_count(self, obj):
        count = obj._ann_parts
        if not count:
            # An empty group is a real state worth seeing, but a link to an
            # empty list is a dead end, so it stays plain text.
            return count
        url = reverse("admin:inventory_part_changelist")
        query = urlencode({self.parts_lookup: obj.pk})
        return format_html('<a href="{}?{}">{}</a>', url, query, count)


class StockStateFilter(admin.SimpleListFilter):
    """The three states the stock column marks, as a filter.

    Defined against the `_ann_` annotations PartAdmin already adds rather than
    the model properties, because a filter has to be SQL: `needs_restock` and
    `total_on_hand` are Python and cannot reach the database.

    The definitions match the column exactly, which matters because the
    dashboard counts link here. Never counted means neither kind has an event,
    not that the total is zero.
    """

    title = "stock state"
    parameter_name = "stock"

    def lookups(self, request, model_admin):
        return (
            ("low", "Below minimum"),
            ("zero", "Out of stock"),
            ("uncounted", "Never counted"),
        )

    def queryset(self, request, queryset):
        return {
            "low": queryset.below_minimum,
            "zero": queryset.out_of_stock,
            "uncounted": queryset.uncounted,
        }.get(self.value(), lambda: queryset)()


class StockEventInline(TabularInline):
    model = StockEvent
    extra = 0
    fields = ("kind", "quantity", "observed_at", "recorded_by", "note")
    readonly_fields = ("recorded_by",)
    ordering = ("-observed_at",)
    # History is append-only: corrections are made by adding a newer count, so
    # the record of what was believed and when survives.
    can_delete = False

    def has_change_permission(self, request, obj=None):
        return False


class PriceObservationInline(TabularInline):
    model = PriceObservation
    extra = 0
    show_title = False
    fields = (
        "price",
        "currency",
        "supplier",
        "purchase_link",
        "purchase",
        "observed_at",
        "note",
    )
    readonly_fields = ("purchase",)
    ordering = ("-observed_at",)
    can_delete = False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description="Open link")
    def purchase(self, obj):
        """The supplier's page, opened in a new tab.

        A readonly URLField renders as plain text, so this was previously an
        un-clickable string. New tab because the link leaves for a supplier
        site and whoever followed it is part-way through counting something.
        """
        if not obj.purchase_link:
            return ""
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
            obj.purchase_link,
            urlparse(obj.purchase_link).netloc or "link",
        )


class PartAdminForm(forms.ModelForm):
    status = forms.CharField(
        widget=UnfoldAdminSelect2Widget(
            attrs={
                "data-placeholder": "Select or enter a status",
                "data-tags": "true",
            }
        )
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        statuses = {
            value.casefold(): (value, label) for value, label in Part.Status.choices
        }
        for value in (
            Part.objects.exclude(status="").values_list("status", flat=True).distinct()
        ):
            statuses.setdefault(value.casefold(), (value, value))

        current = getattr(self.instance, "status", "")
        if current:
            statuses.setdefault(current.casefold(), (current, current))

        self.fields["status"].widget.choices = sorted(
            statuses.values(), key=lambda choice: choice[1].casefold()
        )

    class Meta:
        model = Part
        fields = "__all__"


@admin.register(Part)
class PartAdmin(ModelAdmin):
    form = PartAdminForm

    # Rendered at the top of the change form. The inlines below are newest
    # first and unbounded, so the "add another" link at the foot of a
    # well-counted part is a long way down a page nobody wants to scroll
    # while holding a barcode scanner.
    actions_detail = ["record_count", "record_price"]
    actions_list = ["export_csv"]

    list_display = (
        "part_number",
        "short_name",
        "group",
        "status",
        "location",
        "on_floor",
        "in_backstock",
        "stock_state",
    )
    list_filter = (
        StockStateFilter,
        "status",
        "group",
        "category",
        "tags",
        "location",
    )
    search_fields = (
        "part_number",
        "short_name",
        "description",
        "supplier_part_num",
        "manufacturer",
        "manufacturer_part_num",
    )
    autocomplete_fields = ("group", "category", "tags")
    inlines = (StockEventInline, PriceObservationInline)
    list_select_related = ("location", "group", "category")

    @action(description="Record count", icon="add", url_path="record-count")
    def record_count(self, request, object_id):
        return self._add_for_part(StockEvent, object_id)

    @action(description="Record price", icon="payments", url_path="record-price")
    def record_price(self, request, object_id):
        return self._add_for_part(PriceObservation, object_id)

    @action(description="Export CSV", icon="download", url_path="export-csv")
    def export_csv(self, request):
        logger.info("Inventory CSV exported by %s", request.user)
        return csv_response()

    def _add_for_part(self, model, object_id):
        """Open the child's add form with the part already chosen.

        Django's add view fills a field from a query parameter of the same
        name, so this needs no custom form. `_part` carries the same value
        back out again, which is what tells response_add where to return to.
        """
        meta = model._meta
        url = reverse(f"admin:{meta.app_label}_{meta.model_name}_add")
        return redirect(f"{url}?part={object_id}&_part={object_id}")

    def get_urls(self):
        return [
            path("grid/", self.admin_site.admin_view(self.grid_page), name="inventory_part_grid"),
            path("grid/data/", self.admin_site.admin_view(grid.data), name="inventory_part_grid_data"),
            path("grid/preview/", self.admin_site.admin_view(grid.preview), name="inventory_part_grid_preview"),
            path("grid/apply/", self.admin_site.admin_view(grid.apply_edit), name="inventory_part_grid_apply"),
            path("grid/labels/", self.admin_site.admin_view(grid.label_csv), name="inventory_part_grid_labels"),
            path("grid/undo/", self.admin_site.admin_view(self.grid_undo), name="inventory_part_grid_undo"),
            path("grid/cell/", self.admin_site.admin_view(grid.cell), name="inventory_part_grid_cell"),
            path("grid/history/", self.admin_site.admin_view(grid.history), name="inventory_part_grid_history"),
            path("quick-inventory/", self.admin_site.admin_view(self.quick_page), name="inventory_part_quick"),
            path("quick-inventory/lookup/", self.admin_site.admin_view(quick.lookup), name="inventory_part_quick_lookup"),
            path("quick-inventory/record/", self.admin_site.admin_view(quick.record), name="inventory_part_quick_record"),
            path("quick-inventory/undo/", self.admin_site.admin_view(quick.undo), name="inventory_part_quick_undo"),
        ] + super().get_urls()

    def grid_undo(self, request):
        if request.method == "POST":
            return grid.undo(request)
        return grid.undo_status(request)

    def quick_page(self, request):
        return render(
            request,
            "admin/inventory/part/quick.html",
            {
                **self.admin_site.each_context(request),
                "title": "Quick inventory",
                "opts": self.model._meta,
            },
        )

    def grid_page(self, request):
        return render(
            request,
            "admin/inventory/part/grid.html",
            {
                **self.admin_site.each_context(request),
                "title": "Bulk edit parts",
                "opts": self.model._meta,
            },
        )

    def has_delete_permission(self, request, obj=None):
        """A part is never deleted, by anyone.

        StockEvent and PriceObservation cascade from Part, so deleting one row
        here silently takes every count and price ever recorded against it. The
        append-only history exists precisely so that a correction never
        destroys what it corrects, and a delete button undoes that in a click.

        Retiring a part is a status change: TO_DISCONTINUE, then DISCONTINUED.
        The bin keeps its label and the history stays answerable.

        Returning False also withdraws the bulk "delete selected" action, which
        is the more dangerous of the two.
        """
        return False

    def get_queryset(self, request):
        # Without these annotations the on_floor/in_backstock/stock_state
        # columns each hit the database per row, so a 100-row page costs ~200
        # extra queries. The properties read the annotations back when present.
        return super().get_queryset(request).with_stock()

    @admin.display(description="Stock", ordering="_ann_on_floor")
    def stock_state(self, part):
        """Total on hand, flagged only when it needs attention.

        A healthy row is just a number. Marking every row, including the ~90%
        that are fine, makes the list harder to scan rather than easier, and
        buries the handful that actually need restocking.
        """
        total = part.total_on_hand

        if total is None:
            return format_html(
                '<span class="stock-flag stock-flag--unknown" data-flag="uncounted"'
                ' title="No count has ever been recorded">—</span>'
            )

        if part.needs_restock:
            return format_html(
                '<span class="stock-flag stock-flag--restock" data-flag="low"'
                ' title="Below the minimum of {}">{}</span>',
                part.min_quantity,
                total,
            )

        return format_html('<span class="stock-value">{}</span>', total)

    class Media:
        css = {"all": ("inventory/admin.css",)}
        # Widens the object link's hit area to the whole row.
        js = ("inventory/admin.js",)

    def save_formset(self, request, form, formset, change):
        # Attribute counts entered through the admin to whoever typed them.
        instances = formset.save(commit=False)
        for instance in instances:
            if isinstance(instance, (StockEvent, PriceObservation)) and not instance.pk:
                instance.recorded_by = request.user
            instance.save()
        formset.save_m2m()


@admin.register(Location)
class LocationAdmin(PartCountColumn, ModelAdmin):
    parts_lookup = "location__id__exact"
    list_display = ("code", "name", "is_active", "part_count")
    list_filter = ("is_active",)
    search_fields = ("code", "name")


class AttributesToRecorder:
    """Default recorded_by to whoever is filling the form in.

    PartAdmin.save_formset already attributes rows added through the inlines.
    These are the same records reached through their own add form, which is
    where the "Record count" button sends people, so without this the history
    loses who counted.

    Offered as an initial value rather than forced in save_model, so someone
    entering a backlog of counts taken on paper can still say whose they were.
    """

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("recorded_by", request.user.pk)
        return initial


class ReturnsToPart:
    """Send the user back to the part they came from after adding a record.

    The add form posts to its own URL, so the `_part` parameter that
    PartAdmin._add_for_part put there survives the round trip. Without this a
    count recorded from a part page lands on the stock event changelist, which
    is not where anybody was looking.
    """

    def response_add(self, request, obj, post_url_continue=None):
        part_id = request.GET.get("_part")
        if part_id and "_addanother" not in request.POST:
            return redirect(reverse("admin:inventory_part_change", args=[part_id]))
        return super().response_add(request, obj, post_url_continue)


@admin.register(StockEvent)
class StockEventAdmin(AttributesToRecorder, ReturnsToPart, ModelAdmin):
    list_display = ("part", "kind", "quantity", "observed_at", "recorded_by")
    list_filter = ("kind", ("observed_at", RangeDateFilter))
    search_fields = ("part__part_number", "part__short_name")
    date_hierarchy = "observed_at"
    list_select_related = ("part", "recorded_by")


@admin.register(PriceObservation)
class PriceObservationAdmin(AttributesToRecorder, ReturnsToPart, ModelAdmin):
    list_display = ("part", "price", "currency", "supplier", "observed_at")
    list_filter = ("currency", "supplier")
    search_fields = ("part__part_number", "part__short_name", "supplier")
    date_hierarchy = "observed_at"
    list_select_related = ("part",)


@admin.register(Category)
class CategoryAdmin(ModelAdmin):
    """The macro taxonomy. ioref-web decides which of these it shows."""

    list_display = ("name", "slug", "group_count")
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_ann_groups=Count("groups"))

    @admin.display(description="Groups", ordering="_ann_groups")
    def group_count(self, obj):
        if not obj._ann_groups:
            return obj._ann_groups
        url = reverse("admin:inventory_group_changelist")
        query = urlencode({"category__id__exact": obj.pk})
        return format_html('<a href="{}?{}">{}</a>', url, query, obj._ann_groups)


@admin.register(Group)
class GroupAdmin(PartCountColumn, ModelAdmin):
    parts_lookup = "group__id__exact"
    list_display = ("name", "slug", "category", "part_count")
    list_filter = ("category",)
    list_select_related = ("category",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Tag)
class TagAdmin(PartCountColumn, ModelAdmin):
    parts_lookup = "tags__id__exact"
    list_display = ("name", "slug", "part_count")
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(StockReport)
class StockReportAdmin(ModelAdmin):
    list_display = (
        "part",
        "kind",
        "status",
        "reported_by",
        "reported_at",
        "resolved_at",
        "last_updated_by",
        "history",
        "short_notes",
    )
    search_fields = ("part__part_number", "part__short_name", "reported_by", "notes")
    readonly_fields = (
        "part",
        "kind",
        "reported_by",
        "reported_at",
        "resolved_at",
        "last_updated_by",
        "history",
    )
    # Status and notes are the only fields anyone with access may change.
    fields = (
        "part",
        "kind",
        "reported_by",
        "reported_at",
        "resolved_at",
        "last_updated_by",
        "history",
        "status",
        "notes",
    )
    actions = ["mark_resolved"]
    def get_urls(self):
        return [
            path("data/", self.admin_site.admin_view(self.data_view), name="inventory_stockreport_data"),
            path("orders/bulk/", self.admin_site.admin_view(self.order_bulk_view), name="inventory_stockreport_orders_bulk"),
            path("orders/queue/", self.admin_site.admin_view(self.order_queue_view), name="inventory_stockreport_orders_queue"),
            *super().get_urls(),
        ]

    def changelist_view(self, request, extra_context=None):
        # The list is a sortable, filterable grid, like the bulk editor. Its
        # actions still post here, and those go to the standard changelist.
        if request.method == "POST":
            return super().changelist_view(request, extra_context)
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        can_order = request.user.has_perm("inventory.manage_orders")
        show_all = request.GET.get("all") == "1"
        supplier = request.GET.get("supplier", "").strip()
        # The supplier filter only narrows the rows already on screen; it never adds parts.
        parts_rows = order_rows(show_all=show_all)
        supplier_choices = sorted({row["supplier"] or "No supplier" for row in parts_rows})
        if supplier:
            parts_rows = [row for row in parts_rows if (row["supplier"] or "No supplier") == supplier]
        queue_lines = list(
            OrderLine.objects.filter(status__in=ordering.OPEN_STATUSES)
            .select_related("part", "created_by")
            .order_by("created_at", "id")
        )
        if supplier:
            # A supplier's page shows everything open with that supplier, ordered or not, to see what is out.
            queue_lines = [line for line in queue_lines if (supplier_of(line.part) or "No supplier") == supplier]
        else:
            queue_lines = [line for line in queue_lines if line.status == OrderLine.Status.NEEDED]
        return render(
            request,
            "admin/inventory/stockreport/change_list.html",
            {
                **self.admin_site.each_context(request),
                "title": "Parts ordering",
                "opts": self.model._meta,
                "data_url": reverse("admin:inventory_stockreport_data"),
                "action_url": request.path,
                "order_bulk_url": reverse("admin:inventory_stockreport_orders_bulk"),
                "can_order": can_order,
                "show_all": show_all,
                "order_rows": parts_rows,
                "supplier_choices": supplier_choices,
                "vendor_rows": vendor_summary(),
                "add_order_url": reverse("admin:inventory_orderline_add"),
                "queue_url": reverse("admin:inventory_stockreport_orders_queue"),
                "queue_lines": queue_lines,
                "supplier": supplier,
            },
        )

    def order_queue_view(self, request):
        """Add the quantities typed on the stock page to the to-order list. Blank or zero rows are skipped."""
        if request.method != "POST":
            return redirect("admin:inventory_stockreport_changelist")
        if not request.user.has_perm("inventory.manage_orders"):
            raise PermissionDenied
        wanted = {}
        bad = []
        for key, raw in request.POST.items():
            if not key.startswith("qty_") or not key[4:].isdigit():
                continue
            raw = raw.strip()
            if raw in ("", "0"):
                continue
            if not raw.isdigit():
                bad.append(key[4:])
                continue
            wanted[int(key[4:])] = int(raw)
        parts = {part.pk: part for part in Part.objects.filter(pk__in=wanted)}
        if bad or len(parts) != len(wanted):
            messages.error(request, "Nothing was queued. Quantities must be whole numbers, and each part must exist.")
        elif not wanted:
            messages.error(request, "Type a quantity in at least one row first.")
        else:
            with transaction.atomic():
                for pk, quantity in wanted.items():
                    ordering.queue_order(parts[pk], quantity, request.user)
            messages.success(request, f"Queued {len(wanted)} part(s) to order.")
        return redirect(_stock_page_url(request))

    def order_bulk_view(self, request):
        """Mark selected order lines ordered or cancelled. Receiving has its own page, since it needs a quantity."""
        if request.method != "POST":
            return redirect("admin:inventory_stockreport_changelist")
        if not request.user.has_perm("inventory.manage_orders"):
            raise PermissionDenied
        action = request.POST.get("action")
        ids = [int(pk) for pk in request.POST.getlist("line") if pk.isdigit()]
        lines = list(OrderLine.objects.filter(pk__in=ids).select_related("part"))
        if action not in ("mark_ordered", "cancel") or not lines:
            messages.error(request, "Select at least one order line and an action.")
        else:
            change = ordering.mark_ordered if action == "mark_ordered" else ordering.cancel
            done = skipped = 0
            for line in lines:
                try:
                    change(line, request.user)
                    done += 1
                except ValueError:
                    skipped += 1
            verb = "marked ordered" if action == "mark_ordered" else "cancelled"
            text = f"{done} {verb}."
            if skipped:
                text += f" {skipped} skipped: not in a state that allows this."
            messages.success(request, text)
        return redirect(_stock_page_url(request))

    def data_view(self, request):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        labels = dict(StockReport.Status.choices)
        reports = StockReport.objects.select_related("part", "last_updated_by").order_by("-reported_at", "-id")
        rows = [
            {
                "id": report.pk,
                "change_url": reverse("admin:inventory_stockreport_change", args=[report.pk]),
                "part_number": report.part.part_number,
                "part_name": report.part.short_name,
                "kind": report.get_kind_display(),
                "status": labels.get(report.status, "No status"),
                "reported_by": report.reported_by,
                "reported_at": local_time_text(report.reported_at),
                "reported_at_sort": report.reported_at.isoformat(),
                "resolved_at": local_time_text(report.resolved_at) if report.resolved_at else "",
                "resolved_at_sort": report.resolved_at.isoformat() if report.resolved_at else "",
                "last_updated_by": person_name(report.last_updated_by),
                "history": "\n".join(report.history_lines()),
                "notes": report.notes,
                "is_resolved": report.status == StockReport.Status.RESOLVED,
            }
            for report in reports
        ]
        return JsonResponse({"rows": rows})

    @admin.display(description="History")
    def history(self, obj):
        return format_html_join("", "{}<br>", ((line,) for line in obj.history_lines()))

    @admin.display(description="Notes", ordering="notes")
    def short_notes(self, obj):
        return obj.notes if len(obj.notes) <= 60 else f"{obj.notes[:57]}..."

    def save_model(self, request, obj, form, change):
        if change and form.changed_data:
            obj.last_updated_by = request.user
        if change and "status" in form.changed_data:
            obj.record_status_change(form.initial["status"], request.user)
        super().save_model(request, obj, form, change)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Mark selected reports resolved")
    def mark_resolved(self, request, queryset):
        for report in queryset.exclude(status=StockReport.Status.RESOLVED):
            old_status = report.status
            report.status = StockReport.Status.RESOLVED
            report.record_status_change(old_status, request.user)
            report.save()


class SupplierFilter(admin.SimpleListFilter):
    """Filters by the supplier on each part's latest price, as entered there."""

    title = "supplier"
    parameter_name = "supplier"

    def lookups(self, request, model_admin):
        names = {supplier_of(line.part) for line in OrderLine.objects.select_related("part")}
        return [(name, name) for name in sorted(n for n in names if n)]

    def queryset(self, request, queryset):
        if not self.value():
            return queryset
        keep = [line.pk for line in queryset.select_related("part") if supplier_of(line.part) == self.value()]
        return queryset.filter(pk__in=keep)



class ReceiveForm(forms.Form):
    quantity_received = forms.IntegerField(
        min_value=1,
        label="Quantity received",
        help_text="In this line's unit, the same unit as the quantity ordered, so the two compare directly. Recorded only; it does not change stock.",
    )


@admin.register(OrderLine)
class OrderLineAdmin(ModelAdmin):
    """Order lines are for people who place orders. Students see nothing here."""

    list_display = (
        "part",
        "quantity",
        "unit",
        "status",
        "source",
        "supplier_name",
        "buy_link",
        "estimate_display",
        "ordered_at",
        "days_since_change",
        "receive_link",
    )
    list_filter = ("status", "source", SupplierFilter)
    search_fields = ("part__part_number", "part__short_name", "notes", "purchase_link")
    readonly_fields = (
        "status",
        "source",
        "report",
        "created_at",
        "created_by",
        "ordered_at",
        "received_at",
        "quantity_received",
    )
    actions = ("mark_ordered", "cancel_lines")
    change_list_template = "admin/inventory/orderline/change_list.html"

    def _may(self, request):
        return request.user.has_perm("inventory.manage_orders")

    def has_module_permission(self, request):
        return self._may(request)

    def has_view_permission(self, request, obj=None):
        return self._may(request)

    def has_change_permission(self, request, obj=None):
        return self._may(request)

    def has_add_permission(self, request):
        return self._may(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            fields.append("part")
        return fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.source = OrderLine.Source.MANUAL
            obj.status = OrderLine.Status.NEEDED
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Supplier")
    def supplier_name(self, obj):
        return supplier_of(obj.part) or "-"

    @admin.display(description="Buy")
    def buy_link(self, obj):
        if not obj.purchase_link:
            return "-"
        return format_html('<a href="{}" target="_blank" rel="noopener">Open link</a>', obj.purchase_link)

    @admin.display(description="Estimate")
    def estimate_display(self, obj):
        value = estimate(obj)
        return "-" if value is None else f"${value}"

    @admin.display(description="Days since last change")
    def days_since_change(self, obj):
        return days_since_change(obj)

    @admin.display(description="")
    def receive_link(self, obj):
        if not obj.is_open:
            return ""
        url = reverse("admin:inventory_orderline_receive", args=[obj.pk])
        return format_html('<a href="{}">Receive</a>', url)

    def get_urls(self):
        return [
            path(
                "<int:pk>/receive/",
                self.admin_site.admin_view(self.receive_view),
                name="inventory_orderline_receive",
            ),
            *super().get_urls(),
        ]

    def receive_view(self, request, pk):
        if not self._may(request):
            raise PermissionDenied
        line = get_object_or_404(OrderLine.objects.select_related("part"), pk=pk)
        if request.method == "POST":
            form = ReceiveForm(request.POST)
            if form.is_valid():
                try:
                    ordering.receive(line, request.user, form.cleaned_data["quantity_received"])
                except ValueError as exc:
                    messages.error(request, str(exc))
                else:
                    messages.success(
                        request,
                        f"Recorded {form.cleaned_data['quantity_received']} of {line.quantity} received for "
                        f"{line.part.part_number}. Stock counts were not changed; count the part to update backstock.",
                    )
                    return redirect("admin:inventory_stockreport_changelist")
        else:
            form = ReceiveForm(initial={"quantity_received": line.quantity})
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Receive {line.part.part_number}",
            "line": line,
            "form": form,
        }
        return render(request, "admin/inventory/orderline/receive.html", context)

    @admin.action(description="Mark selected lines ordered")
    def mark_ordered(self, request, queryset):
        if not self._may(request):
            raise PermissionDenied
        done = skipped = 0
        for line in queryset:
            try:
                ordering.mark_ordered(line, request.user)
                done += 1
            except ValueError:
                skipped += 1
        messages.success(request, f"{done} marked ordered; {skipped} skipped (not needed).")

    @admin.action(description="Cancel selected open lines")
    def cancel_lines(self, request, queryset):
        if not self._may(request):
            raise PermissionDenied
        done = skipped = 0
        for line in queryset:
            try:
                ordering.cancel(line, request.user)
                done += 1
            except ValueError:
                skipped += 1
        messages.success(request, f"{done} cancelled; {skipped} skipped (already closed).")

    def changelist_view(self, request, extra_context=None):
        # Order lines are managed on the stock page now.
        return redirect("admin:inventory_stockreport_changelist")

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        for key in ("part", "quantity", "unit", "purchase_link"):
            if key in request.GET:
                initial[key] = request.GET[key]
        return initial


def _stock_page_url(request):
    """Back to the stock page, keeping the view the user was on (every part, and which supplier)."""
    params = {}
    if request.POST.get("show_all") == "1":
        params["all"] = "1"
    if request.POST.get("supplier"):
        params["supplier"] = request.POST["supplier"]
    url = reverse("admin:inventory_stockreport_changelist")
    return f"{url}?{urlencode(params)}" if params else url


def vendor_summary():
    """Open lines grouped by supplier, with the estimate for each."""
    open_lines = list(
        OrderLine.objects.filter(status__in=(OrderLine.Status.NEEDED, OrderLine.Status.ORDERED))
        .select_related("part")
        .order_by("id")
    )
    groups = {}
    for line in open_lines:
        groups.setdefault(supplier_of(line.part) or "No supplier", []).append(line)
    rows = []
    for supplier, lines in sorted(groups.items()):
        totals = [value for value in (estimate(line) for line in lines) if value is not None]
        rows.append(
            {
                "vendor": supplier,
                "open": len(lines),
                "estimate": sum(totals, Decimal("0")) if totals else None,
            }
        )
    return rows
