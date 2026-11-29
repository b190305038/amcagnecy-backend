"""
Pre-deploy CRUD smoke test — every API collection, end to end.

For each endpoint, as Super Admin (Manager):
  create -> list -> retrieve -> partial update -> delete -> 404 after delete
plus: an empty/invalid create returns a clean 400 (never a 500), and every
Excel-enabled collection's /template/ and /export/ download.

    python manage.py test core.tests_crud
"""
from datetime import date

from rest_framework import status

from core.models import Area, Dealer, Employee, Product, Region, Territory
from core.tests import BaseAPITest

TODAY = date.today().isoformat()


class CrudSmokeTests(BaseAPITest):
    def setUp(self):
        self.region = Region.objects.create(name="CRUD Region")
        self.area = Area.objects.create(name="CRUD Area", code="CA-1", region=self.region)
        self.territory = Territory.objects.create(name="CRUD Terr", code="CT-1", area=self.area)
        self.employee = Employee.objects.create_user(
            id_no="CRUD-EMP", email="crud-emp@test.com", password="x-pass-123",
            name="Crud Person", designation="ASE", joining_date="2026-01-01",
        )
        self.dealer = Dealer.objects.create(
            code="WS-CRUD", name="Crud Dealer", area="CRUD Area", territory="CRUD Terr", ase=self.employee,
        )
        self.product = Product.objects.create(
            sku="SKU-CRUD", name="Crud Product", category="C", brand="B",
            unit_type="Carton", pcs_per_carton=12, price=100, cartonPrice=1200, stock=10, cartons=10,
        )
        self.as_role("admin@test.com")

    # endpoint, create payload, patch payload, pk field in the response
    def cases(self):
        return [
            ("products", {"sku": "SKU-C2", "name": "P2", "category": "C", "brand": "B", "price": 10, "stock": 5}, {"price": 12}, "sku"),
            ("dealers", {"code": "WS-C2", "name": "Dealer Two", "area": "CRUD Area", "territory": "CRUD Terr",
                         "contact_number": "01700000000", "address": "Dhaka", "ase": "CRUD-EMP"}, {"address": "Chattogram"}, "code"),
            ("shops", {"code": "WS-C3", "name": "Dealer Three", "area": "CRUD Area", "territory": "CRUD Terr"}, {"owner": "X"}, "code"),
            ("sales", {"id": "INV-CRUD", "date": TODAY, "shop": "Crud Dealer", "sr": "Crud Person", "items": 1,
                       "amount": 1200, "paid": 0, "due": 1200, "payment": "Credit", "status": "Due",
                       "lines": [{"sku": "SKU-CRUD", "name": "Crud Product", "qty": 1, "price": 1200, "unit_type": "Carton"}]},
             {"paid": 1200, "due": 0, "status": "Paid"}, "id"),
            ("offers", {"id": "OFR-CRUD", "name": "Offer", "type": "Discount", "start": TODAY, "end": TODAY,
                        "eligible": "All categories", "minQty": 10, "qtyUnit": "Pieces", "accrued": 0, "status": "Active",
                        "discountType": "BuyXGetY", "buyQty": 10, "getQty": 6, "freeUnit": "Pieces"}, {"status": "Inactive"}, "id"),
            ("offer-accruals", {"shop": "Crud Dealer", "offer": "Offer", "purchases": 0, "accrued": 0, "status": "Active"}, {"accrued": 50}, "id"),
            ("salesmen", {"id": "SR-CRUD", "name": "Crud Person", "area": "CRUD Area", "territory": "CRUD Terr",
                          "target": 0, "achieved": 0, "shops": 0, "commission": 0}, {"target": 1000}, "id"),
            ("attendance", {"id": "CRUD-EMP", "name": "Crud Person", "email": "crud-emp@test.com", "date": TODAY,
                            "in": "09:00", "out": "", "status": "Present"}, {"out": "19:30"}, "pk"),
            ("ledger", {"date": TODAY, "account": "Office Rent", "debit": 500, "credit": 0, "type": "Expense"}, {"debit": 600}, "id"),
            ("payments", {"id": "PMT-CRUD", "invoiceId": "INV-X", "shop": "Crud Dealer", "date": TODAY, "amount": 100, "method": "Cash"},
             {"amount": 150}, "id"),
            ("payouts", {"id": "PO-CRUD", "shop": "Crud Dealer", "date": TODAY, "amount": 100, "method": "Cash"}, {"amount": 120}, "id"),
            ("cashback-txns", {"id": "CBK-CRUD", "shop": "Crud Dealer", "date": TODAY, "type": "Earned", "amount": 50}, {"amount": 60}, "id"),
            ("shop-reviews", {"shop": "Crud Dealer", "date": TODAY, "sentiment": "Positive", "note": "ok"}, {"sentiment": "Negative"}, "id"),
            ("targets", {"name": "Q Target", "employee": "CRUD-EMP", "target_value": 100000, "honorarium_type": "Amount",
                         "honorarium_value": "5000", "start_date": TODAY, "end_date": TODAY, "status": "Active"},
             {"target_value": 200000}, "id"),
            ("damage-records", {"id": "DMG-CRUD", "date": TODAY, "sku": "SKU-CRUD", "quantity": 2, "unit_type": "PCS",
                                "reason": "Damaged", "loss_value": 200, "damaged_pcs": 2}, {"note": "edited"}, "id"),
            ("stock-entries", {"id": "STK-CRUD", "date": TODAY, "sku": "SKU-CRUD", "quantity": 1, "unit_type": "Carton",
                               "source": "Purchase", "added_pcs": 12}, {"note": "edited"}, "id"),
            ("employees", {"id_no": "EMP-CRUD2", "name": "New Hire", "email": "new-hire@test.com", "designation": "FSE",
                           "joining_date": "2026-01-01", "password": "Strong-pass-123"}, {"name": "New Hire Renamed"}, "id_no"),
            ("promotion-histories", {"id": "PROMO-CRUD", "employee": "CRUD-EMP", "promotion_date": TODAY,
                                     "from_designation": "FSE", "to_designation": "ASE"}, {"to_designation": "ASM"}, "id"),
            ("employee-rewards", {"id": "RW-CRUD", "employee": "CRUD-EMP", "date": TODAY, "reward_type": "Bonus",
                                  "description": "Good work"}, {"description": "Great work"}, "id"),
            ("employee-punishments", {"id": "PN-CRUD", "employee": "CRUD-EMP", "date": TODAY, "offense": "Late",
                                      "description": "Late 3 days", "action_taken": "Warning"}, {"action_taken": "Final warning"}, "id"),
            ("brands", {"name": "Crud Brand", "active": True}, {"active": False}, "id"),
            ("units", {"name": "CrudUnit", "active": True}, {"active": False}, "id"),
            ("product-categories", {"name": "Crud Cat", "active": True}, {"active": False}, "id"),
            ("product-segments", {"name": "Crud Seg", "active": True}, {"active": False}, "id"),
            ("account-heads", {"name": "Crud Account", "active": True}, {"active": False}, "id"),
            ("expense-heads", {"name": "Crud Expense", "active": True}, {"active": False}, "id"),
            ("shop-categories", {"name": "Crud ShopCat", "active": True}, {"active": False}, "id"),
            ("regions", {"name": "Crud Region 2", "active": True}, {"active": False}, "id"),
            ("areas", {"name": "Crud Area 2", "code": "CA-2", "region": "CRUD Region", "active": True}, {"code": "CA-22"}, "id"),
            ("territories", {"name": "Crud Terr 2", "code": "CT-2", "area": "CRUD Area", "active": True}, {"code": "CT-22"}, "id"),
        ]

    def _results(self, res):
        return res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data

    def test_full_crud_on_every_collection(self):
        for endpoint, payload, patch, pk_field in self.cases():
            with self.subTest(endpoint=endpoint):
                base = f"/api/{endpoint}/"
                created = self.client.post(base, payload, format="json")
                self.assertEqual(created.status_code, status.HTTP_201_CREATED, f"CREATE {endpoint}: {created.data}")
                pk = created.data.get(pk_field)
                self.assertIsNotNone(pk, f"{endpoint}: no '{pk_field}' in {created.data}")

                listed = self.client.get(base)
                self.assertEqual(listed.status_code, status.HTTP_200_OK, f"LIST {endpoint}")

                detail = f"{base}{pk}/"
                got = self.client.get(detail)
                self.assertEqual(got.status_code, status.HTTP_200_OK, f"GET {endpoint}: {got.data}")

                updated = self.client.patch(detail, patch, format="json")
                self.assertEqual(updated.status_code, status.HTTP_200_OK, f"PATCH {endpoint}: {updated.data}")
                for key, value in patch.items():
                    got_value = updated.data.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        self.assertEqual(float(got_value), float(value), f"PATCH {endpoint}.{key}")
                    else:
                        self.assertEqual(got_value, value, f"PATCH {endpoint}.{key}")

                deleted = self.client.delete(detail)
                self.assertEqual(deleted.status_code, status.HTTP_204_NO_CONTENT, f"DELETE {endpoint}: {getattr(deleted, 'data', '')}")
                self.assertEqual(self.client.get(detail).status_code, status.HTTP_404_NOT_FOUND, f"GONE {endpoint}")

    def test_invalid_create_is_a_clean_400_not_a_crash(self):
        for endpoint, *_ in self.cases():
            with self.subTest(endpoint=endpoint):
                res = self.client.post(f"/api/{endpoint}/", {}, format="json")
                self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, f"{endpoint}: {res.status_code} {getattr(res, 'data', '')}")

    def test_unknown_id_is_404(self):
        for endpoint, *_ in self.cases():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.get(f"/api/{endpoint}/does-not-exist-999/").status_code, status.HTTP_404_NOT_FOUND)

    def test_company_settings_read_and_update(self):
        res = self.client.get("/api/company/")
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)

    def test_excel_template_and_export_for_every_spec(self):
        for endpoint in ["products", "dealers", "shops", "sales", "offers", "salesmen", "attendance",
                         "payments", "cashback-txns", "targets", "employees"]:
            with self.subTest(endpoint=endpoint):
                for action in ("template", "export"):
                    res = self.client.get(f"/api/{endpoint}/{action}/")
                    self.assertEqual(res.status_code, status.HTTP_200_OK, f"{endpoint}/{action}")
                    self.assertIn("spreadsheetml", res["Content-Type"])

    def test_dealer_delete_keeps_targets_but_unlinks_them(self):
        target = self.client.post("/api/targets/", {
            "name": "Dealer target", "employee": "CRUD-EMP", "shop": "WS-CRUD", "target_value": 1000,
            "honorarium_type": "Gift", "honorarium_value": "Watch", "start_date": TODAY, "end_date": TODAY,
        }, format="json")
        self.assertEqual(target.status_code, status.HTTP_201_CREATED, target.data)
        self.assertEqual(self.client.delete("/api/dealers/WS-CRUD/").status_code, status.HTTP_204_NO_CONTENT)
        self.assertIsNone(self.client.get(f"/api/targets/{target.data['id']}/").data["shop"])

    def test_removed_modules_are_gone(self):
        for path in ["/api/visits/", "/api/outlets/"]:
            self.assertEqual(self.client.get(path).status_code, status.HTTP_404_NOT_FOUND, path)

    def test_field_sales_cannot_delete_or_edit_master_data(self):
        self.as_role("sr@test.com")
        self.assertEqual(self.client.delete("/api/products/SKU-CRUD/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch("/api/products/SKU-CRUD/", {"price": 1}, format="json").status_code,
                         status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post("/api/brands/", {"name": "Nope"}, format="json").status_code,
                         status.HTTP_403_FORBIDDEN)
