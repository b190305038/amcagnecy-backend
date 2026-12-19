"""
Tests for the 2026-12 enhancement set:

  - invoice lifecycle Pending -> Confirmed -> Dispatched -> Delivered / Cancelled
  - stock reservation (pending) and one-time deduction (confirmed)
  - Warehouse visibility (approved orders only, no money fields)
  - Super Admin / Admin / Manager approval rights
  - hierarchical sales roll-up endpoint
  - Digital Signature CRUD (Super Admin only)
  - Dealer Excel import with Region/Area/Territory codes

    python manage.py test core.tests_workflow
"""
import io
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework import status
from rest_framework.test import APITestCase

from core.models import (
    Area,
    CashbackTxn,
    Dealer,
    DigitalSignature,
    LedgerEntry,
    Product,
    Region,
    SalesOrder,
    Territory,
)

User = get_user_model()
MIDDAY = timezone.make_aware(datetime(2026, 7, 18, 14, 0))


def make_user(email, role, reports_to=None, name=None):
    return User.objects.create_user(
        email=email, password="x-pass-123", name=name or email.split("@")[0], designation=role,
        reports_to=reports_to,
    )


@override_settings(ALLOWED_HOSTS=["*"])
class WorkflowBase(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superadmin = make_user("super@t.com", "Manager")
        cls.admin = make_user("admin@t.com", "Admin")
        cls.manager = make_user("mgr@t.com", "Sales Manager")
        cls.dsm = make_user("dsm@t.com", "DSM")
        cls.asm = make_user("asm@t.com", "ASM", reports_to=cls.dsm)
        cls.ase = make_user("ase@t.com", "ASE", reports_to=cls.asm)
        cls.fse = make_user("fse@t.com", "FSE", reports_to=cls.ase)
        cls.dsm2 = make_user("dsm2@t.com", "DSM")
        cls.warehouse = make_user("wh@t.com", "Warehouse")

    def setUp(self):
        # Carton product: 12 pcs/carton, 10 cartons on hand = 120 pcs.
        self.product = Product.objects.create(
            sku="CTN-1", name="Juice", category="C", brand="B", price=Decimal("0"),
            unit_type="Carton", cartons=10, pcs_per_carton=12, stock=10, cartonPrice=Decimal("1200"),
        )
        self.dealer = Dealer.objects.create(code="D-1", name="Dealer One", area="A", territory="T", due=0, sales30d=0)

    def as_(self, user):
        self.client.force_authenticate(user)

    def place(self, user, inv="INV-1", cartons=4, free_pcs=0, email=None):
        self.as_(user)
        lines = [{"sku": "CTN-1", "name": "Juice", "qty": cartons, "price": 1200, "unit_type": "Carton"}]
        if free_pcs:
            lines.append({"sku": "CTN-1", "name": "Juice (free)", "qty": free_pcs, "price": 0, "unit_type": "PCS"})
        amount = cartons * 1200
        with patch("django.utils.timezone.now", return_value=MIDDAY):
            res = self.client.post(
                "/api/sales/",
                {
                    "id": inv, "date": "2026-07-18", "shop": "Dealer One", "sr": user.name,
                    "srEmail": email if email is not None else user.email,
                    "items": cartons, "amount": amount, "paid": 0, "due": amount,
                    "payment": "Credit", "status": "Due", "lines": lines,
                    # A client can't smuggle in a later stage or a deducted flag.
                    "stage": "Delivered", "stockDeducted": True,
                },
                format="json",
            )
        return res

    def move(self, user, inv, to, **extra):
        self.as_(user)
        return self.client.post(f"/api/sales/{inv}/transition/", {"to": to, **extra}, format="json")

    def pcs(self):
        self.product.refresh_from_db()
        return self.product.cartons * self.product.pcs_per_carton + self.product.extra_pcs


class LifecycleTests(WorkflowBase):
    def test_new_order_is_pending_and_only_reserves_stock(self):
        res = self.place(self.ase)
        self.assertEqual(res.status_code, 201, res.data)
        order = SalesOrder.objects.get(pk="INV-1")
        self.assertEqual(order.stage, "Pending")
        self.assertFalse(order.stockDeducted)
        self.assertEqual(self.pcs(), 120, "pending order must not deduct stock")
        self.as_(self.ase)
        self.assertEqual(self.client.get("/api/sales/reservations/").data, {"CTN-1": 48})

    def test_reserved_stock_blocks_overselling(self):
        self.assertEqual(self.place(self.ase, "INV-1", cartons=8).status_code, 201)
        res = self.place(self.ase, "INV-2", cartons=3)  # 8 + 3 > 10 cartons
        self.assertEqual(res.status_code, 400)
        self.assertIn("Not enough stock", str(res.data))
        self.assertEqual(self.place(self.ase, "INV-3", cartons=2).status_code, 201)

    def test_full_lifecycle_deducts_exactly_once_including_free_goods(self):
        self.place(self.ase, cartons=4, free_pcs=6)
        self.assertEqual(self.move(self.manager, "INV-1", "Confirmed").status_code, 200)
        self.assertEqual(self.pcs(), 120 - 48 - 6)
        # Retrying the confirm is refused, and never deducts twice.
        self.assertEqual(self.move(self.manager, "INV-1", "Confirmed").status_code, 400)
        self.assertEqual(self.pcs(), 66)
        self.assertEqual(self.move(self.warehouse, "INV-1", "Dispatched").status_code, 200)
        res = self.move(self.admin, "INV-1", "Delivered", payment="Cash")
        self.assertEqual(res.status_code, 200, res.data)
        order = SalesOrder.objects.get(pk="INV-1")
        self.assertEqual(order.stage, "Delivered")
        self.assertTrue(order.deliveredDate and order.dispatchedDate and order.confirmedDate)
        self.assertEqual(order.payment, "Cash")
        self.assertEqual(self.pcs(), 66)

    def test_stage_cannot_be_skipped_or_patched_directly(self):
        self.place(self.ase)
        self.assertEqual(self.move(self.superadmin, "INV-1", "Delivered").status_code, 400)
        self.as_(self.superadmin)
        self.client.patch("/api/sales/INV-1/", {"stage": "Delivered", "stockDeducted": True}, format="json")
        order = SalesOrder.objects.get(pk="INV-1")
        self.assertEqual(order.stage, "Pending")
        self.assertFalse(order.stockDeducted)

    def test_only_approvers_confirm_and_cancel(self):
        self.place(self.ase)
        for user in (self.ase, self.dsm, self.warehouse):
            with self.subTest(role=user.designation):
                self.as_(user)
                self.assertIn(self.move(user, "INV-1", "Confirmed").status_code, (403, 404))
        for user in (self.superadmin, self.admin, self.manager):
            with self.subTest(role=user.designation):
                SalesOrder.objects.filter(pk="INV-1").update(stage="Pending")
                self.assertEqual(self.move(user, "INV-1", "Confirmed").status_code, 200)

    def test_cancel_after_confirm_restores_stock_and_reverses_books(self):
        self.place(self.ase, cartons=4)
        Dealer.objects.filter(pk="D-1").update(due=4800, sales30d=4800)
        CashbackTxn.objects.create(id="CBK-1", shop="Dealer One", date="2026-07-18", type="Earned", amount=10, invoiceId="INV-1")
        self.move(self.superadmin, "INV-1", "Confirmed")
        self.assertEqual(self.pcs(), 72)
        res = self.move(self.superadmin, "INV-1", "Cancelled")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.pcs(), 120)
        self.dealer.refresh_from_db()
        self.assertEqual(self.dealer.due, 0)
        self.assertEqual(self.dealer.sales30d, 0)
        self.assertEqual(LedgerEntry.objects.filter(ref="INV-1 (cancelled)").count(), 2)
        self.assertFalse(CashbackTxn.objects.filter(pk="CBK-1").exists())
        # A cancelled order no longer reserves anything and can't be revived.
        self.assertEqual(self.move(self.superadmin, "INV-1", "Confirmed").status_code, 400)

    def test_cancel_pending_releases_reservation(self):
        self.place(self.ase, cartons=10)
        self.assertEqual(self.place(self.ase, "INV-2", cartons=1).status_code, 400)
        self.move(self.manager, "INV-1", "Cancelled")
        self.assertEqual(self.pcs(), 120)
        self.assertEqual(self.place(self.ase, "INV-2", cartons=1).status_code, 201)

    def test_delivered_order_cannot_be_cancelled(self):
        self.place(self.ase)
        self.move(self.superadmin, "INV-1", "Confirmed")
        self.move(self.superadmin, "INV-1", "Dispatched")
        self.move(self.superadmin, "INV-1", "Delivered")
        self.assertEqual(self.move(self.superadmin, "INV-1", "Cancelled").status_code, 400)


class WarehouseTests(WorkflowBase):
    def test_warehouse_sees_only_approved_orders_without_money(self):
        self.place(self.ase, "INV-1")
        self.place(self.ase, "INV-2", cartons=1)
        self.move(self.superadmin, "INV-2", "Confirmed")
        self.as_(self.warehouse)
        res = self.client.get("/api/sales/?page_size=all")
        rows = res.data if isinstance(res.data, list) else res.data["results"]
        self.assertEqual([r["id"] for r in rows], ["INV-2"])
        for money in ("amount", "gross", "discount", "paid", "due", "vat"):
            self.assertNotIn(money, rows[0])
        self.assertEqual(rows[0]["lines"][0]["qty"], 1)
        self.assertEqual(self.client.get("/api/sales/INV-1/").status_code, 404)
        self.assertEqual(self.move(self.warehouse, "INV-1", "Dispatched").status_code, 404)

    def test_warehouse_cannot_read_sales_information(self):
        self.as_(self.warehouse)
        for ep in ("payments", "ledger", "cashback-txns", "payouts", "offer-accruals", "dealers", "shops"):
            with self.subTest(ep=ep):
                res = self.client.get(f"/api/{ep}/?page_size=all")
                rows = res.data if isinstance(res.data, list) else res.data.get("results", [])
                self.assertEqual(rows, [])
        self.assertEqual(self.client.get("/api/sales/hierarchy/").status_code, 403)

    def test_warehouse_cannot_create_or_edit_sales(self):
        self.as_(self.warehouse)
        self.assertEqual(self.client.post("/api/sales/", {"id": "X"}, format="json").status_code, 403)


class HierarchyTests(WorkflowBase):
    def setUp(self):
        super().setUp()
        for inv, user, amount, d in (
            ("I-1", self.ase, 1000, "2026-07-01"),
            ("I-2", self.fse, 500, "2026-07-02"),
            ("I-3", self.asm, 300, "2026-07-03"),
            ("I-4", self.fse, 9999, "2026-06-01"),  # outside the range
            ("I-5", self.fse, 7777, "2026-07-04"),  # cancelled
        ):
            SalesOrder.objects.create(id=inv, date=d, shop="Dealer One", sr=user.name, srEmail=user.email,
                                      amount=amount, payment="Credit", status="Due")
        SalesOrder.objects.filter(pk="I-5").update(stage="Cancelled")

    def get(self, user, **params):
        self.as_(user)
        q = "&".join(f"{k}={v}" for k, v in {"from": "2026-07-01", "to": "2026-07-31", **params}.items())
        return self.client.get(f"/api/sales/hierarchy/?{q}")

    def test_manager_starts_at_dsm_list_with_rollups(self):
        res = self.get(self.manager)
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.data["root"])
        dsms = {r["name"]: r for r in res.data["children"]}
        self.assertEqual(set(dsms), {"dsm", "dsm2"})
        self.assertEqual(dsms["dsm"]["team_sales"], Decimal("1800"))
        self.assertEqual(dsms["dsm"]["child_designations"], {"ASM": 1})

    def test_ase_node_shows_direct_fse_and_combined(self):
        res = self.get(self.superadmin, root=self.ase.id_no)
        root = res.data["root"]
        self.assertEqual(root["own_sales"], Decimal("1000"))
        self.assertEqual(root["team_sales"], Decimal("1500"))
        self.assertEqual([c["name"] for c in res.data["children"]], ["fse"])
        self.assertEqual([i["id"] for i in res.data["invoices"]], ["I-1"])

    def test_users_only_see_their_own_branch(self):
        res = self.get(self.asm)
        self.assertEqual(res.data["root"]["id_no"], self.asm.id_no)
        self.assertEqual(res.data["root"]["team_sales"], Decimal("1800"))
        self.assertEqual(self.get(self.asm, root=self.dsm.id_no).status_code, 403)
        self.assertEqual(self.get(self.asm, root=self.dsm2.id_no).status_code, 403)
        self.assertEqual(self.get(self.ase, root=self.fse.id_no).status_code, 200)
        self.assertEqual([p["id_no"] for p in self.get(self.asm, root=self.fse.id_no).data["path"]],
                         [self.asm.id_no, self.ase.id_no, self.fse.id_no])


class SignatureTests(WorkflowBase):
    PNG = "data:image/png;base64,iVBORw0KGgo="

    def test_only_super_admin_manages_signatures(self):
        payload = {"name": "A. Rahman", "designation": "Director", "image": self.PNG, "is_default": True}
        for user in (self.admin, self.manager, self.dsm):
            self.as_(user)
            self.assertEqual(self.client.post("/api/signatures/", payload, format="json").status_code, 403)
        self.as_(self.superadmin)
        res = self.client.post("/api/signatures/", payload, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        sid = res.data["id"]
        self.assertEqual(self.client.patch(f"/api/signatures/{sid}/", {"designation": "MD"}, format="json").status_code, 200)
        self.as_(self.ase)
        self.assertEqual(self.client.get(f"/api/signatures/{sid}/").data["designation"], "MD")
        self.as_(self.superadmin)
        self.assertEqual(self.client.delete(f"/api/signatures/{sid}/").status_code, 204)

    def test_rejects_non_image(self):
        self.as_(self.superadmin)
        res = self.client.post("/api/signatures/", {"name": "X", "image": "data:text/html;base64,AA"}, format="json")
        self.assertEqual(res.status_code, 400)

    def test_single_default_and_confirm_uses_chosen_or_default(self):
        a = DigitalSignature.objects.create(name="A", image=self.PNG, is_default=True)
        b = DigitalSignature.objects.create(name="B", image=self.PNG, is_default=True)
        a.refresh_from_db()
        self.assertFalse(a.is_default)
        self.place(self.ase, "INV-1", cartons=1)
        self.place(self.ase, "INV-2", cartons=1)
        self.move(self.superadmin, "INV-1", "Confirmed")
        res = self.move(self.superadmin, "INV-2", "Confirmed", signature=a.id)
        self.assertEqual(SalesOrder.objects.get(pk="INV-1").signature_id, b.id)
        self.assertEqual(res.data["signatureInfo"]["name"], "A")


class DealerCodeImportTests(WorkflowBase):
    def setUp(self):
        super().setUp()
        self.region = Region.objects.create(name="Dhaka", code="R-01")
        other = Region.objects.create(name="Ctg", code="R-02")
        self.area = Area.objects.create(name="Dhaka North", code="A-01", region=self.region)
        Area.objects.create(name="Ctg South", code="A-02", region=other)
        Territory.objects.create(name="Uttara", code="T-01", area=self.area)

    def upload(self, rows):
        wb = Workbook()
        ws = wb.active
        ws.append(["Dealer Code", "Dealer Name", "Region Code", "Region", "Area Code", "Area", "Territory Code", "Territory"])
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        self.as_(self.superadmin)
        f = SimpleUploadedFile("dealers.xlsx", buf.getvalue())
        return self.client.post("/api/dealers/import/", {"file": f}, format="multipart")

    def test_codes_fill_and_override_names(self):
        res = self.upload([["", "New Dealer", "R-01", "Wrong", "", "Wrong too", "T-01", ""]])
        self.assertEqual(res.data["created"], 1, res.data)
        d = Dealer.objects.get(name="New Dealer")
        self.assertEqual((d.region, d.area, d.territory), ("Dhaka", "Dhaka North", "Uttara"))

    def test_unknown_or_contradicting_codes_reject_only_that_row(self):
        res = self.upload([
            ["", "Bad Code", "", "", "A-99", "", "T-01", ""],
            ["", "Mismatch", "R-01", "", "A-02", "", "", "X"],
            ["", "Good", "", "", "A-01", "", "", "Uttara"],
        ])
        self.assertEqual(res.data["created"], 1)
        self.assertEqual(res.data["skipped"], 2)
        text = str(res.data["errors"])
        self.assertIn("Area Code 'A-99' does not exist", text)
        self.assertIn("belongs to Region", text)
        self.assertTrue(Dealer.objects.filter(name="Good").exists())

    def test_export_includes_codes(self):
        Dealer.objects.create(code="D-9", name="Exp", region="Dhaka", area="Dhaka North", territory="Uttara")
        self.as_(self.superadmin)
        res = self.client.get("/api/dealers/export/?ext=xlsx")
        ws = load_workbook(io.BytesIO(res.content)).active
        header = [c.value for c in ws[1]]
        for h in ("Region Code", "Area Code", "Territory Code"):
            self.assertTrue(any(h in str(x) for x in header), header)
        row = next(r for r in ws.iter_rows(min_row=2, values_only=True) if "Exp" in r)
        self.assertIn("R-01", row)
        self.assertIn("A-01", row)
        self.assertIn("T-01", row)
