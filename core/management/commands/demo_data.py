"""
Demo team + sales for showing the DSM -> ASM -> ASE -> invoice drill-down and
the Pending -> Confirmed -> Packed -> Delivered flow.

Everything it creates is marked so it can be removed without touching real
data:
  * employees  — id_no "DEMO-…", email "@demo.amc", name "Demo …"
  * products   — sku "DEMO-…"        * dealers — code "DEMO-…"
  * invoices   — id "DEMO-…" (and their ledger rows, ref "DEMO-…")

Orders are placed and moved through the real API (same code the app runs),
so stock reservation/deduction and the role checks behave exactly as live.
No sale is ever attributed to a real employee.

    python manage.py demo_data --load     # add the demo (refuses if present)
    python manage.py demo_data --remove   # take every DEMO row back out

Demo logins (password: demo12345):
    demo.manager@demo.amc    Manager (approves orders)
    demo.warehouse@demo.amc  Warehouse (packs / delivers)
    demo.dsm@demo.amc        DSM  · demo.asm@demo.amc ASM · demo.ase1@demo.amc ASE
"""
from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import CashbackTxn, Dealer, Employee, LedgerEntry, Payment, Product, SalesOrder

PASSWORD = "demo12345"
DOMAIN = "@demo.amc"

# id_no, name, email-local, designation, reports_to (id_no — may be a REAL one)
PEOPLE = [
    ("DEMO-E01", "Demo Manager", "demo.manager", "Sales Manager", None),
    ("DEMO-E02", "Demo Warehouse", "demo.warehouse", "Warehouse", None),
    # Under the real DSM -> real ASM chain.
    ("DEMO-E10", "Demo ASE Mirpur", "demo.ase1", "ASE", "AMC-003"),
    ("DEMO-E11", "Demo ASE Uttara", "demo.ase2", "ASE", "AMC-003"),
    ("DEMO-E12", "Demo FSE Pallabi", "demo.fse1", "FSE", "DEMO-E10"),
    # A second, fully demo branch.
    ("DEMO-E20", "Demo DSM Chattogram", "demo.dsm", "DSM", None),
    ("DEMO-E21", "Demo ASM Agrabad", "demo.asm", "ASM", "DEMO-E20"),
    ("DEMO-E22", "Demo ASE Halishahar", "demo.ase3", "ASE", "DEMO-E21"),
]

PRODUCTS = [
    # sku, name, pcs/carton, carton price, cartons on hand
    ("DEMO-P1", "Demo Mango Juice 250ml", 24, Decimal("720"), 400),
    ("DEMO-P2", "Demo Potato Chips 40g", 48, Decimal("960"), 400),
]

DEALERS = [
    # code, name, assigned employee id_no, region, area, territory
    ("DEMO-D1", "Demo Dealer Mirpur", "DEMO-E10", "Central-1", "Dhaka North", "Chawkbazar"),
    ("DEMO-D2", "Demo Dealer Uttara", "DEMO-E11", "Central-1", "Dhaka North", "Gulistan"),
    ("DEMO-D3", "Demo Dealer Pallabi", "DEMO-E12", "Central-1", "Dhaka North", "Hemayetpur"),
    ("DEMO-D4", "Demo Dealer Agrabad", "DEMO-E22", "Central-2", "Dhaka South", "Jatrabari"),
]

# invoice, days ago, seller, dealer, [(sku, cartons)], final stage
ORDERS = [
    ("DEMO-0001", 20, "DEMO-E10", "DEMO-D1", [("DEMO-P1", 10), ("DEMO-P2", 5)], "Delivered"),
    ("DEMO-0002", 15, "DEMO-E10", "DEMO-D1", [("DEMO-P1", 6)], "Delivered"),
    ("DEMO-0003", 9, "DEMO-E11", "DEMO-D2", [("DEMO-P2", 8)], "Packed"),
    ("DEMO-0004", 4, "DEMO-E12", "DEMO-D3", [("DEMO-P1", 3), ("DEMO-P2", 2)], "Confirmed"),
    ("DEMO-0005", 0, "DEMO-E11", "DEMO-D2", [("DEMO-P1", 4)], "Pending"),
    ("DEMO-0006", 18, "DEMO-E22", "DEMO-D4", [("DEMO-P2", 12)], "Delivered"),
    ("DEMO-0007", 7, "DEMO-E22", "DEMO-D4", [("DEMO-P1", 9)], "Confirmed"),
    ("DEMO-0008", 2, "DEMO-E21", "DEMO-D4", [("DEMO-P2", 3)], "Pending"),
    ("DEMO-0009", 11, "DEMO-E10", "DEMO-D1", [("DEMO-P1", 2)], "Cancelled"),
]

PATH = {
    "Pending": [],
    "Confirmed": ["Confirmed"],
    "Packed": ["Confirmed", "Packed"],
    "Delivered": ["Confirmed", "Packed", "Delivered"],
    "Cancelled": ["Cancelled"],
}


class Command(BaseCommand):
    help = "Load or remove the demo team + sales (all rows marked DEMO)."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--load", action="store_true")
        group.add_argument("--remove", action="store_true")

    def handle(self, *args, **opts):
        if opts["remove"]:
            self.remove()
        else:
            self.load()

    # ------------------------------------------------------------------
    def load(self):
        if Employee.objects.filter(id_no__startswith="DEMO-").exists() or SalesOrder.objects.filter(
            id__startswith="DEMO-"
        ).exists():
            raise CommandError("Demo data is already loaded. Run --remove first.")
        missing = {p[4] for p in PEOPLE if p[4] and not p[4].startswith("DEMO-")} - set(
            Employee.objects.values_list("id_no", flat=True)
        )
        if missing:
            raise CommandError(f"Real employee(s) {sorted(missing)} not found — demo team hangs under them.")

        # One transaction for everything: any failure leaves no demo rows behind.
        with transaction.atomic():
            self._load()
        self.stdout.write(self.style.SUCCESS(
            f"Demo loaded: {len(PEOPLE)} employees, {len(PRODUCTS)} products, {len(DEALERS)} dealers, "
            f"{len(ORDERS)} invoices. Logins use password '{PASSWORD}'."
        ))

    def _load(self):
        today = timezone.localdate()
        people = {}
        for id_no, name, local, role, boss in PEOPLE:
            people[id_no] = Employee.objects.create_user(
                email=f"{local}{DOMAIN}", password=PASSWORD, id_no=id_no, name=name,
                designation=role, status="Active", joining_date=today,
                reports_to=people.get(boss) or (Employee.objects.get(id_no=boss) if boss else None),
            )
        for sku, name, per, cprice, ctns in PRODUCTS:
            Product.objects.create(
                sku=sku, name=name, category="Economic", brand="AMC Foods", unit="Carton",
                unit_type="Carton", price=cprice, cartonPrice=cprice, piecePrice=cprice / per,
                pcs_per_carton=per, cartons=ctns, stock=ctns,
            )
        for code, name, emp, region, area, territory in DEALERS:
            e = people[emp]
            Dealer.objects.create(
                code=code, name=name, region=region, area=area, territory=territory, ase=e,
                srEmail=e.email, owner="Demo Owner", contact_number="01700000000", address=f"{name}, Dhaka",
            )

        manager, warehouse = people["DEMO-E01"], people["DEMO-E02"]
        prices = {p[0]: (p[1], p[3]) for p in PRODUCTS}
        dealers = {d[0]: d[1] for d in DEALERS}
        with override_settings(ALLOWED_HOSTS=["testserver"]):
            client = APIClient()
            for inv, ago, seller_id, dealer_code, items, stage in ORDERS:
                seller = people[seller_id]
                shop = dealers[dealer_code]
                lines = [
                    {"sku": sku, "name": prices[sku][0], "qty": q, "price": float(prices[sku][1]), "unit_type": "Carton"}
                    for sku, q in items
                ]
                amount = sum(Decimal(str(l["price"])) * l["qty"] for l in lines)
                date = (today - timedelta(days=ago)).isoformat()
                client.force_authenticate(manager)
                res = client.post("/api/sales/", {
                    "id": inv, "date": date, "shop": shop, "sr": seller.name, "srEmail": seller.email,
                    "items": sum(q for _, q in items), "amount": amount, "gross": amount, "discount": 0,
                    "vatPercent": 0, "vat": 0, "paid": 0, "due": amount, "payment": "Credit", "status": "Due",
                    "bkashTxn": "", "offer": "", "extraDiscountType": "", "extraDiscountValue": 0, "lines": lines,
                }, format="json")
                if res.status_code != 201:
                    raise CommandError(f"{inv}: create failed {res.status_code} {res.data}")
                # Same side effects the Sales page posts after a create.
                LedgerEntry.objects.create(date=date, account="Sales Revenue", debit=0, credit=amount, type="Income", ref=inv)
                LedgerEntry.objects.create(date=date, account="Accounts Receivable", debit=amount, credit=0, type="Asset", ref=inv)
                Dealer.objects.filter(code=dealer_code).update(
                    sales30d=Dealer.objects.get(code=dealer_code).sales30d + amount,
                    due=Dealer.objects.get(code=dealer_code).due + amount,
                )
                for step in PATH[stage]:
                    client.force_authenticate(warehouse if step in ("Packed", "Delivered") else manager)
                    r = client.post(f"/api/sales/{inv}/transition/", {"to": step}, format="json")
                    if r.status_code != 200:
                        raise CommandError(f"{inv}: {step} failed {r.status_code} {r.data}")
                # Plain "Tk": the Windows console can't print the taka sign.
                self.stdout.write(f"  {inv} {date} {seller.name:22} {shop:20} Tk {amount:>9} -> {stage}")

    # ------------------------------------------------------------------
    def remove(self):
        with transaction.atomic():
            counts = {
                "invoices": SalesOrder.objects.filter(id__startswith="DEMO-").delete()[0],
                "ledger": LedgerEntry.objects.filter(ref__startswith="DEMO-").delete()[0],
                "payments": Payment.objects.filter(invoiceId__startswith="DEMO-").delete()[0],
                "cashback": CashbackTxn.objects.filter(invoiceId__startswith="DEMO-").delete()[0],
                "dealers": Dealer.objects.filter(code__startswith="DEMO-").delete()[0],
                "products": Product.objects.filter(sku__startswith="DEMO-").delete()[0],
                "employees": Employee.objects.filter(id_no__startswith="DEMO-", email__endswith=DOMAIN).delete()[0],
            }
        self.stdout.write(self.style.SUCCESS("Demo removed: " + ", ".join(f"{k} {v}" for k, v in counts.items())))
