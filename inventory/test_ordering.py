from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey
from inventory import ordering
from inventory.models import (
    OrderLine,
    OrderLineChange,
    Part,
    PriceObservation,
    StockEvent,
    StockReport,
)

User = get_user_model()


def stock(part, kind, quantity):
    return StockEvent.objects.create(part=part, kind=kind, quantity=quantity)


class RefillRuleTests(TestCase):
    def setUp(self):
        self.part = Part.objects.create(part_number="2000", short_name="Resistor", min_quantity=5, max_quantity=20)

    def test_backstock_that_covers_the_shortfall_needs_no_order(self):
        stock(self.part, StockEvent.Kind.INVENTORY, 0)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 1000)
        self.assertTrue(ordering.backstock_covers_refill(self.part))

    def test_backstock_too_small_for_the_shortfall_needs_an_order(self):
        stock(self.part, StockEvent.Kind.INVENTORY, 0)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 5)
        self.assertFalse(ordering.backstock_covers_refill(self.part))

    def test_no_backstock_needs_an_order(self):
        stock(self.part, StockEvent.Kind.INVENTORY, 0)
        self.assertFalse(ordering.backstock_covers_refill(self.part))

    def test_max_is_the_refill_target_when_set(self):
        stock(self.part, StockEvent.Kind.INVENTORY, 10)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 10)
        self.assertEqual(ordering.refill_target(self.part), 20)
        self.assertTrue(ordering.backstock_covers_refill(self.part))

    def test_min_is_the_refill_target_when_max_is_not_set(self):
        self.part.max_quantity = None
        self.part.save()
        stock(self.part, StockEvent.Kind.INVENTORY, 0)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 4)
        self.assertEqual(ordering.refill_target(self.part), 5)
        self.assertFalse(ordering.backstock_covers_refill(self.part))

    def test_part_with_no_target_is_never_covered(self):
        self.part.min_quantity = None
        self.part.max_quantity = None
        self.part.save()
        stock(self.part, StockEvent.Kind.BACKSTOCK, 1000)
        self.assertFalse(ordering.backstock_covers_refill(self.part))


class ReportToOrderTests(TestCase):
    def setUp(self):
        self.part = Part.objects.create(part_number="2001", short_name="Wire", min_quantity=5, max_quantity=20)
        stock(self.part, StockEvent.Kind.INVENTORY, 0)

    def report(self, kind="low"):
        return StockReport.objects.create(part=self.part, kind=kind, reported_by="x@andrew.cmu.edu")

    def test_low_report_with_thin_backstock_creates_a_needed_line(self):
        stock(self.part, StockEvent.Kind.BACKSTOCK, 5)
        line = ordering.on_report_filed(self.report("low"))
        self.assertIsNotNone(line)
        self.assertEqual(line.status, OrderLine.Status.NEEDED)
        self.assertEqual(line.source, OrderLine.Source.REPORT)
        self.assertEqual(line.quantity, 15)  # target 20, nothing on the floor, 5 in backstock: 20 - 5
        self.assertEqual(line.unit, "each")

    def test_report_with_enough_backstock_creates_no_line(self):
        stock(self.part, StockEvent.Kind.BACKSTOCK, 1000)
        self.assertIsNone(ordering.on_report_filed(self.report("low")))
        self.assertFalse(OrderLine.objects.exists())

    def test_out_report_with_no_backstock_creates_a_line(self):
        line = ordering.on_report_filed(self.report("out"))
        self.assertIsNotNone(line)

    def test_second_report_does_not_duplicate_an_open_line(self):
        ordering.on_report_filed(self.report("low"))
        self.assertIsNone(ordering.on_report_filed(self.report("out")))
        self.assertEqual(OrderLine.objects.count(), 1)

    def test_a_new_line_is_allowed_once_the_old_one_is_cancelled(self):
        first = ordering.on_report_filed(self.report("low"))
        ordering.cancel(first, None)
        self.assertIsNotNone(ordering.on_report_filed(self.report("low")))

    def test_suggested_quantity_is_at_least_one(self):
        stock(self.part, StockEvent.Kind.BACKSTOCK, 500)
        self.assertEqual(ordering.suggested_quantity(self.part), 1)


@override_settings(STOCK_REPORT_EMAIL=[])
class ReportEndpointOrderTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.part = Part.objects.create(part_number="2002", short_name="Clip", min_quantity=2, max_quantity=10)
        _, token = ApiKey.generate("ioref-web", scope=ApiKey.Scope.READ)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.url = "/api/v1/parts/2002/stock-reports/"

    def test_filing_a_report_with_no_backstock_creates_an_order_line(self):
        response = self.client.post(self.url, {"kind": "out", "reported_by": "y"}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(OrderLine.objects.count(), 1)

    def test_a_repeat_report_creates_no_second_line(self):
        self.client.post(self.url, {"kind": "out", "reported_by": "y"}, format="json")
        self.client.post(self.url, {"kind": "out", "reported_by": "y"}, format="json")
        self.assertEqual(OrderLine.objects.count(), 1)


class LifecycleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("staff@andrew.cmu.edu")
        self.part = Part.objects.create(part_number="2003", short_name="Pin", min_quantity=2, max_quantity=10)
        stock(self.part, StockEvent.Kind.INVENTORY, 0)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 3)
        self.line = OrderLine.objects.create(
            part=self.part, quantity=2, unit="pack of 10", source=OrderLine.Source.MANUAL
        )

    def test_ordering_records_a_change_and_the_date(self):
        ordering.mark_ordered(self.line, self.user)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.ORDERED)
        self.assertIsNotNone(self.line.ordered_at)
        self.assertEqual(OrderLineChange.objects.get().new_status, "ordered")

    def test_receiving_records_the_quantity_and_changes_no_stock(self):
        ordering.mark_ordered(self.line, self.user)
        events_before = StockEvent.objects.count()
        ordering.receive(self.line, self.user, 8)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.RECEIVED)
        self.assertEqual(self.line.quantity_received, 8)
        self.assertIsNotNone(self.line.received_at)
        self.assertEqual(self.part.in_backstock, 3)  # unchanged: only a count changes stock
        self.assertEqual(StockEvent.objects.count(), events_before)

    def test_receiving_needs_a_positive_quantity(self):
        with self.assertRaises(ValueError):
            ordering.receive(self.line, self.user, 0)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.NEEDED)

    def test_a_closed_line_cannot_be_received_again(self):
        ordering.receive(self.line, self.user, 1)
        with self.assertRaises(ValueError):
            ordering.receive(self.line, self.user, 1)

    def test_cancel_closes_an_open_line(self):
        ordering.cancel(self.line, self.user)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.CANCELLED)

    def test_cancelled_line_cannot_be_ordered(self):
        ordering.cancel(self.line, self.user)
        with self.assertRaises(ValueError):
            ordering.mark_ordered(self.line, self.user)


class DefaultLinkTests(TestCase):
    def test_a_report_line_takes_the_latest_price_link(self):
        part = Part.objects.create(part_number="2010", short_name="Link", min_quantity=5, max_quantity=10)
        PriceObservation.objects.create(part=part, price=Decimal("1.00"), purchase_link="https://www.digikey.com/x")
        report = StockReport.objects.create(part=part, kind="out", reported_by="x")
        line = ordering.on_report_filed(report)
        self.assertEqual(line.purchase_link, "https://www.digikey.com/x")


class EstimateAndVendorTests(TestCase):
    def setUp(self):
        self.part = Part.objects.create(part_number="2004", short_name="Tape")
        PriceObservation.objects.create(part=self.part, price=Decimal("0.01087"), purchase_link="https://www.adafruit.com/x")

    def test_estimate_is_latest_price_times_quantity(self):
        line = OrderLine.objects.create(part=self.part, quantity=100, unit="each", source="manual")
        self.assertEqual(ordering.estimate(line), Decimal("1.09"))

    def test_estimate_is_none_without_a_price(self):
        bare = Part.objects.create(part_number="2005", short_name="Bare")
        line = OrderLine.objects.create(part=bare, quantity=1, unit="each", source="manual")
        self.assertIsNone(ordering.estimate(line))

    def test_supplier_is_the_latest_price_supplier(self):
        PriceObservation.objects.create(part=self.part, price=Decimal("2.00"), supplier="Digi-Key")
        self.assertEqual(ordering.supplier_of(self.part), "Digi-Key")
        bare = Part.objects.create(part_number="2099", short_name="Nothing")
        self.assertEqual(ordering.supplier_of(bare), "")

    def test_days_since_change_counts_from_the_last_status_change(self):
        line = OrderLine.objects.create(part=self.part, quantity=1, unit="each", source="manual")
        line.created_at = timezone.now() - timedelta(days=10)
        line.save(update_fields=["created_at"])
        self.assertEqual(ordering.days_since_change(line), 10)
        ordering.mark_ordered(line, None)
        self.assertEqual(ordering.days_since_change(line), 0)

    def test_quantity_and_note_edits_do_not_count_as_changes(self):
        line = OrderLine.objects.create(part=self.part, quantity=1, unit="each", source="manual")
        line.created_at = timezone.now() - timedelta(days=5)
        line.save(update_fields=["created_at"])
        line.quantity = 9
        line.notes = "pack of 10 instead"
        line.save()
        self.assertEqual(ordering.days_since_change(line), 5)

class OrderAdminAccessTests(TestCase):
    def setUp(self):
        self.part = Part.objects.create(part_number="2006", short_name="Screw")
        self.line = OrderLine.objects.create(part=self.part, quantity=3, unit="each", source="manual")
        self.student = User.objects.create_user("student@andrew.cmu.edu", is_staff=True)
        self.admin_user = User.objects.create_user("admin@andrew.cmu.edu", is_staff=True)
        from django.contrib.auth.models import Permission

        perm = Permission.objects.get(codename="manage_orders")
        self.admin_user.user_permissions.add(perm, Permission.objects.get(codename="view_stockreport"))

    def test_order_list_now_redirects_to_the_stock_page(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:inventory_orderline_changelist"))
        self.assertRedirects(response, reverse("admin:inventory_stockreport_changelist"), fetch_redirect_response=False)

    def test_order_manager_sees_the_supplier_summary_on_the_stock_page(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:inventory_stockreport_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Orders by supplier")

    def test_student_cannot_receive_a_line(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse("admin:inventory_orderline_receive", args=[self.line.pk]), {"quantity_received": 8})
        self.assertEqual(response.status_code, 403)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.NEEDED)

    def test_order_manager_can_receive_a_line(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(reverse("admin:inventory_orderline_receive", args=[self.line.pk]), {"quantity_received": 8})
        self.assertRedirects(response, reverse("admin:inventory_stockreport_changelist"), fetch_redirect_response=False)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.RECEIVED)
        self.line.refresh_from_db()
        self.assertEqual(self.line.quantity_received, 8)
        self.assertFalse(StockEvent.objects.filter(kind="backstock", recorded_by=self.admin_user).exists())


class SupplierFilterTests(TestCase):
    def test_filter_keeps_only_lines_whose_part_has_that_supplier(self):
        from django.test import RequestFactory
        from inventory.admin import SupplierFilter, OrderLineAdmin
        from django.contrib.admin.sites import site

        amazon = Part.objects.create(part_number="4100", short_name="Amazon part")
        PriceObservation.objects.create(part=amazon, price=Decimal("1"), supplier="Amazon")
        digikey = Part.objects.create(part_number="4101", short_name="Digi part")
        PriceObservation.objects.create(part=digikey, price=Decimal("1"), supplier="Digi-Key")
        a = OrderLine.objects.create(part=amazon, quantity=1, unit="each", source="manual")
        OrderLine.objects.create(part=digikey, quantity=1, unit="each", source="manual")
        request = RequestFactory().get("/")
        from django.http import QueryDict

        params = QueryDict("", mutable=True)
        params["supplier"] = "Amazon"
        flt = SupplierFilter(request, params, OrderLine, OrderLineAdmin(OrderLine, site))
        self.assertEqual(list(flt.queryset(request, OrderLine.objects.all())), [a])


class PlanOrderLinesCommandTests(TestCase):
    def test_lists_open_reports_and_writes_nothing(self):
        from io import StringIO
        from django.core.management import call_command

        covered = Part.objects.create(part_number="3001", short_name="Covered", min_quantity=5)
        stock(covered, StockEvent.Kind.BACKSTOCK, 100)
        short = Part.objects.create(part_number="3002", short_name="Short", min_quantity=5)
        StockReport.objects.create(part=covered, kind="low", reported_by="x")
        StockReport.objects.create(part=short, kind="out", reported_by="x")
        out = StringIO()
        call_command("plan_order_lines", stdout=out)
        text = out.getvalue()
        self.assertIn("refill from backstock", text)
        self.assertIn("order 5 each", text)
        self.assertEqual(OrderLine.objects.count(), 0)


class MergedStockPageTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import Permission

        self.part = Part.objects.create(part_number="5001", short_name="Merged", min_quantity=2, max_quantity=10)
        stock(self.part, StockEvent.Kind.INVENTORY, 1)
        stock(self.part, StockEvent.Kind.BACKSTOCK, 0)
        self.report = StockReport.objects.create(part=self.part, kind="out", reported_by="x@andrew.cmu.edu")
        self.quiet = Part.objects.create(part_number="5002", short_name="Quiet", min_quantity=2)
        stock(self.quiet, StockEvent.Kind.INVENTORY, 9)
        self.line = OrderLine.objects.create(part=self.part, quantity=9, unit="each", source="report", report=self.report)
        self.admin_user = User.objects.create_user("buyer@andrew.cmu.edu", is_staff=True)
        self.admin_user.user_permissions.add(Permission.objects.get(codename="manage_orders"))
        self.student = User.objects.create_user("student@andrew.cmu.edu", is_staff=True)
        view_reports = Permission.objects.get(codename="view_stockreport")
        self.admin_user.user_permissions.add(view_reports)
        self.student.user_permissions.add(view_reports)
        self.url = reverse("admin:inventory_stockreport_changelist")

    def test_default_rows_are_only_parts_that_need_something(self):
        numbers = [row["part"].part_number for row in ordering.order_rows()]
        self.assertEqual(numbers, ["5001"])

    def test_show_all_includes_every_active_part(self):
        numbers = [row["part"].part_number for row in ordering.order_rows(show_all=True)]
        self.assertEqual(numbers, ["5001", "5002"])

    def test_row_shows_floor_backstock_and_total(self):
        row = ordering.order_rows()[0]
        self.assertEqual((row["on_floor"], row["backstock"], row["total"]), (1, 0, 1))

    def test_all_parameter_switches_the_page_to_every_part(self):
        self.client.force_login(self.admin_user)
        self.assertContains(self.client.get(self.url), "5001")
        self.assertNotContains(self.client.get(self.url), "5002")
        self.assertContains(self.client.get(self.url + "?all=1"), "5002")

    def test_student_sees_the_page_without_order_controls(self):
        self.client.force_login(self.student)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="line"')
        self.assertNotContains(response, "Add order")

    def test_bulk_mark_ordered_changes_the_selected_lines(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("admin:inventory_stockreport_orders_bulk"),
            {"action": "mark_ordered", "line": [self.line.pk]},
        )
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.ORDERED)

    def test_bulk_cancel_changes_the_selected_lines(self):
        self.client.force_login(self.admin_user)
        self.client.post(
            reverse("admin:inventory_stockreport_orders_bulk"),
            {"action": "cancel", "line": [self.line.pk]},
        )
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.CANCELLED)

    def test_student_cannot_bulk_change_lines(self):
        self.client.force_login(self.student)
        response = self.client.post(
            reverse("admin:inventory_stockreport_orders_bulk"),
            {"action": "mark_ordered", "line": [self.line.pk]},
        )
        self.assertEqual(response.status_code, 403)
        self.line.refresh_from_db()
        self.assertEqual(self.line.status, OrderLine.Status.NEEDED)

    def test_add_order_link_prefills_the_part_and_quantity(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("admin:inventory_orderline_add") + "?part=%d&quantity=7&unit=each" % self.part.pk
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["adminform"].form.initial["quantity"], "7")
        self.assertEqual(response.context["adminform"].form.initial["part"], str(self.part.pk))


class QueueTests(TestCase):
    URL = "/admin/inventory/stockreport/orders/queue/"

    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin@andrew.cmu.edu", password="x")
        self.client.force_login(self.user)
        self.a = Part.objects.create(part_number="0001", short_name="10Ω resistor", unit="pack of 10")
        self.b = Part.objects.create(part_number="0002", short_name="22Ω resistor", unit="each")

    def test_entered_quantities_become_needed_lines(self):
        self.client.post(self.URL, {f"qty_{self.a.pk}": "10", f"qty_{self.b.pk}": ""})

        line = OrderLine.objects.get()
        self.assertEqual(line.part, self.a)
        self.assertEqual(line.quantity, 10)
        self.assertEqual(line.unit, "pack of 10")
        self.assertEqual(line.status, OrderLine.Status.NEEDED)
        self.assertEqual(line.source, OrderLine.Source.MANUAL)
        self.assertEqual(line.created_by, self.user)

    def test_blank_and_zero_rows_are_skipped(self):
        response = self.client.post(self.URL, {f"qty_{self.a.pk}": "0", f"qty_{self.b.pk}": "  "}, follow=True)

        self.assertFalse(OrderLine.objects.exists())
        self.assertContains(response, "Type a quantity in at least one row first.")

    def test_a_bad_quantity_queues_nothing(self):
        response = self.client.post(self.URL, {f"qty_{self.a.pk}": "10", f"qty_{self.b.pk}": "ten"}, follow=True)

        self.assertFalse(OrderLine.objects.exists())
        self.assertContains(response, "Quantities must be whole numbers")

    def test_queue_is_listed_above_the_parts_table(self):
        self.client.post(self.URL, {f"qty_{self.a.pk}": "4"})

        response = self.client.get("/admin/inventory/stockreport/")
        self.assertEqual(len(response.context["queue_lines"]), 1)
        self.assertContains(response, "To order (1)")
        self.assertLess(response.content.index(b"To order (1)"), response.content.index(b'class="orders-table"'))

    def test_queueing_needs_manage_orders(self):
        staff = get_user_model().objects.create_user(username="student@andrew.cmu.edu", password="x", is_staff=True)
        self.client.force_login(staff)

        response = self.client.post(self.URL, {f"qty_{self.a.pk}": "4"})

        self.assertEqual(response.status_code, 403)
        self.assertFalse(OrderLine.objects.exists())


class QueueMergeAndSupplierViewTests(TestCase):
    URL = "/admin/inventory/stockreport/orders/queue/"

    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin@andrew.cmu.edu", password="x")
        self.client.force_login(self.user)
        self.a = Part.objects.create(part_number="0001", short_name="10Ω resistor", unit="each")
        self.b = Part.objects.create(part_number="0002", short_name="22Ω resistor", unit="each")
        PriceObservation.objects.create(part=self.a, price=Decimal("1.00"), supplier="Amazon")
        PriceObservation.objects.create(part=self.b, price=Decimal("1.00"), supplier="Digi-Key")

    def test_queueing_again_adds_to_the_needed_line(self):
        self.client.post(self.URL, {f"qty_{self.a.pk}": "4"})
        self.client.post(self.URL, {f"qty_{self.a.pk}": "10"})

        line = OrderLine.objects.get()
        self.assertEqual(line.quantity, 14)
        self.assertEqual(line.status, OrderLine.Status.NEEDED)

    def test_an_ordered_line_is_not_grown(self):
        ordered = OrderLine.objects.create(part=self.a, quantity=4, unit="each", status=OrderLine.Status.ORDERED)
        self.client.post(self.URL, {f"qty_{self.a.pk}": "10"})

        ordered.refresh_from_db()
        self.assertEqual(ordered.quantity, 4)
        self.assertEqual(OrderLine.objects.filter(part=self.a, status=OrderLine.Status.NEEDED).get().quantity, 10)

    def test_supplier_view_lists_open_lines_for_that_supplier_only(self):
        OrderLine.objects.create(part=self.a, quantity=4, unit="each", status=OrderLine.Status.NEEDED)
        OrderLine.objects.create(part=self.a, quantity=2, unit="each", status=OrderLine.Status.ORDERED)
        OrderLine.objects.create(part=self.b, quantity=9, unit="each", status=OrderLine.Status.NEEDED)

        amazon = self.client.get("/admin/inventory/stockreport/?supplier=Amazon")
        self.assertEqual(sorted(line.quantity for line in amazon.context["queue_lines"]), [2, 4])
        self.assertContains(amazon, "Amazon: open lines (2)")

    def test_front_page_lists_only_lines_still_to_order(self):
        OrderLine.objects.create(part=self.a, quantity=2, unit="each", status=OrderLine.Status.ORDERED)
        OrderLine.objects.create(part=self.b, quantity=9, unit="each", status=OrderLine.Status.NEEDED)

        page = self.client.get("/admin/inventory/stockreport/")
        self.assertEqual([line.quantity for line in page.context["queue_lines"]], [9])

    def test_vendor_names_link_to_their_supplier_view(self):
        OrderLine.objects.create(part=self.a, quantity=4, unit="each", status=OrderLine.Status.NEEDED)

        page = self.client.get("/admin/inventory/stockreport/")
        self.assertContains(page, 'href="?supplier=Amazon"')


class StockPageLayoutTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin@andrew.cmu.edu", password="x")
        self.client.force_login(self.user)
        self.part = Part.objects.create(part_number="0001", short_name="10Ω resistor", unit="pack of 10")
        self.line = OrderLine.objects.create(part=self.part, quantity=4, unit="pack of 10", status=OrderLine.Status.NEEDED)
        StockReport.objects.create(part=self.part, kind="out", reported_by="x")

    def test_each_order_line_links_to_its_notes(self):
        page = self.client.get("/admin/inventory/stockreport/")
        self.assertContains(page, f'href="/admin/inventory/orderline/{self.line.pk}/change/"')

    def test_order_box_shows_the_unit_it_counts_in(self):
        page = self.client.get("/admin/inventory/stockreport/?all=1")
        self.assertContains(page, '<span class="qty-unit">pack of 10</span>')

    def test_on_floor_and_backstock_columns_are_gone_and_min_max_start_hidden(self):
        page = self.client.get("/admin/inventory/stockreport/")
        self.assertNotContains(page, "On floor")
        self.assertNotContains(page, "Backstock")
        self.assertContains(page, 'class="num col-min"')
        self.assertContains(page, 'id="show-min"')


class SupplierPartsFilterTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="admin@andrew.cmu.edu", password="x")
        self.client.force_login(self.user)
        self.quiet = Part.objects.create(part_number="0001", short_name="10Ω resistor", unit="each")
        self.other = Part.objects.create(part_number="0002", short_name="22Ω resistor", unit="each")
        PriceObservation.objects.create(part=self.quiet, price=Decimal("1.00"), supplier="Amazon")
        PriceObservation.objects.create(part=self.other, price=Decimal("1.00"), supplier="Digi-Key")
        StockReport.objects.create(part=self.other, kind="out", reported_by="x")

    def test_supplier_filter_only_narrows_the_current_view(self):
        page = self.client.get("/admin/inventory/stockreport/?supplier=Amazon")

        self.assertEqual(page.context["order_rows"], [])

    def test_supplier_filter_applies_within_show_every_part(self):
        page = self.client.get("/admin/inventory/stockreport/?all=1&supplier=Amazon")

        self.assertEqual([row["part"].part_number for row in page.context["order_rows"]], ["0001"])
        self.assertContains(page, "Parts from Amazon")

    def test_dropdown_offers_only_suppliers_in_the_current_view(self):
        quiet = self.client.get("/admin/inventory/stockreport/")
        everything = self.client.get("/admin/inventory/stockreport/?all=1")

        self.assertEqual(quiet.context["supplier_choices"], ["Digi-Key"])
        self.assertEqual(everything.context["supplier_choices"], ["Amazon", "Digi-Key"])
