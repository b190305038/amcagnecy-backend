import secrets
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import ProtectedError
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.permissions import APPROVERS, RoleModulePermission

from . import visibility
from .importexport import XLSX_CONTENT_TYPE, build_csv, build_xlsx, parse_upload
from .sales_report import build_report, build_report_xlsx
from .specs import (
    ATTENDANCE_SPEC,
    CASHBACK_SPEC,
    DEALER_SPEC,
    EMPLOYEE_SPEC,
    OFFER_SPEC,
    PAYMENT_SPEC,
    PRODUCT_SPEC,
    SALESMAN_SPEC,
    SALES_ORDER_SPEC,
    TARGET_SPEC,
    next_dealer_code,
    next_employee_id,
    next_salesman_id,
)

from .models import (
    AccountHead,
    Area,
    Attendance,
    Brand,
    CashbackTxn,
    CompanySettings,
    DamageRecord,
    Dealer,
    DigitalSignature,
    Employee,
    EmployeePunishment,
    EmployeeReward,
    ExpenseHead,
    LedgerEntry,
    Offer,
    OfferAccrual,
    Payment,
    Payout,
    Product,
    ProductCategory,
    ProductSegment,
    PromotionHistory,
    Region,
    SalesOrder,
    Salesman,
    ShopCategory,
    ShopReview,
    StockEntry,
    Target,
    Territory,
    Unit,
)
from .serializers import (
    AccountHeadSerializer,
    AreaSerializer,
    AttendanceSerializer,
    BrandSerializer,
    CashbackTxnSerializer,
    CompanySettingsSerializer,
    DamageRecordSerializer,
    DealerSerializer,
    DigitalSignatureSerializer,
    StockEntrySerializer,
    WarehouseOrderSerializer,
    EmployeePunishmentSerializer,
    EmployeeRewardSerializer,
    EmployeeSerializer,
    ExpenseHeadSerializer,
    LedgerEntrySerializer,
    OfferAccrualSerializer,
    OfferSerializer,
    PaymentSerializer,
    PayoutSerializer,
    ProductCategorySerializer,
    ProductSegmentSerializer,
    ProductSerializer,
    PromotionHistorySerializer,
    RegionSerializer,
    SalesOrderSerializer,
    SalesmanSerializer,
    ShopCategorySerializer,
    ShopReviewSerializer,
    TargetSerializer,
    TerritorySerializer,
    UnitSerializer,
)


class BaseViewSet(viewsets.ModelViewSet):
    """All collections share role-based permissions + pagination/search/order."""

    permission_classes = [RoleModulePermission]


# ---------------------------------------------------------------------------
# Bulk import / export
# ---------------------------------------------------------------------------
class ImportExportMixin:
    """Adds /template/, /export/ and /import/ to a viewset.

    Set `spec` to a Spec from core.specs. The three routes share that one column
    definition, so a file exported from /export/ imports cleanly through
    /import/ without the user editing headers.
    """

    spec = None
    #: Optional callable returning the next primary key for a row that arrived
    #: without one, so bulk-created records follow the app's own id scheme.
    generate_id = None

    def _spec(self):
        if self.spec is None:  # pragma: no cover - guarded by wiring, not input
            raise NotImplementedError("Set `spec` on the viewset to enable import/export.")
        return self.spec

    def _file_response(self, payload, filename, fmt):
        if fmt == "csv":
            response = HttpResponse(payload, content_type="text/csv; charset=utf-8")
        else:
            response = HttpResponse(payload, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        # The browser fetch() needs this to read the filename back off the response.
        response["Access-Control-Expose-Headers"] = "Content-Disposition"
        return response

    @staticmethod
    def _format(request):
        """Which file format to emit: "xlsx" (default) or "csv".

        Deliberately NOT called `format`: DRF reserves that query parameter for
        renderer selection (URL_FORMAT_OVERRIDE), so `?format=xlsx` never
        reaches the view — content negotiation fails to find an "xlsx" renderer
        and returns a bare 404 instead.
        """
        fmt = (request.query_params.get("ext") or "xlsx").lower()
        return "csv" if fmt == "csv" else "xlsx"

    @action(detail=False, methods=["get"])
    def template(self, request):
        """Blank workbook: styled headers, dropdowns, sample row, instructions."""
        spec = self._spec()
        fmt = self._format(request)
        payload = (
            build_csv(spec, [], template=True)
            if fmt == "csv"
            else build_xlsx(spec, [], template=True)
        )
        return self._file_response(payload, f"{spec.filename}-import-template.{fmt}", fmt)

    @action(detail=False, methods=["get"])
    def export(self, request):
        """Every row the caller can see, in the template's column order.

        Runs through the viewset's own filter backends, so whatever the user has
        narrowed the list to on screen is what lands in the file.
        """
        spec = self._spec()
        fmt = self._format(request)
        queryset = self.filter_queryset(self.get_queryset())
        rows = list(queryset.values(*spec.db_keys()))
        if callable(spec.fill_export):
            spec.fill_export(rows)
        payload = (
            build_csv(spec, rows, template=False)
            if fmt == "csv"
            else build_xlsx(spec, rows, template=False)
        )
        stamp = date.today().isoformat()
        return self._file_response(payload, f"{spec.filename}-{stamp}.{fmt}", fmt)

    @action(
        detail=False,
        methods=["post"],
        parser_classes=[MultiPartParser, FormParser],
        url_path="import",
    )
    def import_rows(self, request):
        """Upsert an uploaded .xlsx/.csv.

        A row with a known primary key updates that record; a row without one is
        created. Bad rows are reported by line number and skipped so a single
        typo never blocks a 500-row upload. The whole run is one transaction —
        if the database rejects something mid-way, nothing is half-applied.
        """
        spec = self._spec()
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "Attach a file to import."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            rows, row_errors = parse_upload(upload, spec)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        model = self.get_queryset().model
        created = updated = 0
        failed = list(row_errors)

        with transaction.atomic():
            for index, row in enumerate(rows, start=1):
                key = str(row.get(spec.id_field) or "").strip()
                try:
                    if callable(spec.clean_row):
                        row = spec.clean_row(row)
                    for vkey in spec.virtual_keys():
                        row.pop(vkey, None)
                    if key and model.objects.filter(**{spec.id_field: key}).exists():
                        payload = {k: v for k, v in row.items() if k != spec.id_field}
                        model.objects.filter(**{spec.id_field: key}).update(**payload)
                        updated += 1
                    else:
                        if not key and callable(self.generate_id):
                            row[spec.id_field] = self.generate_id()
                        model.objects.create(**row)
                        created += 1
                except Exception as exc:  # noqa: BLE001 - surfaced to the user
                    failed.append({"row": index + 1, "errors": [str(exc)]})

        return Response(
            {
                "created": created,
                "updated": updated,
                "skipped": len(failed),
                # Cap the payload so a wholly malformed file doesn't return a
                # megabyte of errors the UI can't display anyway.
                "errors": failed[:50],
                "detail": f"Imported {created} new and {updated} updated record(s).",
            }
        )


class ProductViewSet(ImportExportMixin, BaseViewSet):
    module = "products"
    queryset = Product.objects.all()
    serializer_class = ProductSerializer
    search_fields = ["sku", "name", "category", "brand", "unit_type"]
    filterset_fields = ["category", "brand", "unit", "unit_type"]
    ordering_fields = ["sku", "name", "price", "stock", "unit_type"]
    spec = PRODUCT_SPEC


class TargetViewSet(ImportExportMixin, BaseViewSet):
    module = "targets"
    queryset = Target.objects.all()
    serializer_class = TargetSerializer
    search_fields = ["name", "description", "status"]
    filterset_fields = ["status", "honorarium_type"]
    ordering_fields = ["name", "target_value", "start_date", "end_date", "status"]
    spec = TARGET_SPEC

    def get_queryset(self):
        return visibility.scope_by_employee_fk(super().get_queryset(), self.request.user, "employee")

    @action(detail=False, methods=["get"], url_path="team-summary")
    def team_summary(self, request):
        """Hierarchical target roll-up: ASE/FSE/SO targets add up into their
        ASM's team total, and every ASM's team total adds up into their
        DSM's divisional total — automatically, from the reports_to tree,
        not a separately-maintained figure. Only Active targets count.
        Returns one row per person in the signed-in user's downline (plus
        themselves) so the frontend can show a team total at any level
        without re-deriving the tree itself.

        `own_*` is what's assigned directly to that person; `team_*` is
        that plus their entire downline, recursively. This is ASSIGNED
        target only — actual sales achievement is a completely separate
        figure (SalesOrder/dashboard), never merged into this number.
        """
        user = request.user
        people = [user] + list(user.downline())
        id_set = {e.id_no for e in people}

        direct_totals: dict[str, dict] = defaultdict(lambda: {"target_value": Decimal("0")})
        targets = Target.objects.filter(employee_id__in=id_set, status="Active").values(
            "employee_id", "target_value"
        )
        for t in targets:
            bucket = direct_totals[t["employee_id"]]
            bucket["target_value"] += t["target_value"] or Decimal("0")

        children: dict[str, list] = defaultdict(list)
        for e in people:
            if e.reports_to_id and e.reports_to_id in id_set:
                children[e.reports_to_id].append(e.id_no)

        memo: dict[str, dict] = {}

        def rollup(id_no):
            if id_no in memo:
                return memo[id_no]
            total = dict(direct_totals[id_no])
            for child_id in children.get(id_no, []):
                child_total = rollup(child_id)
                total["target_value"] += child_total["target_value"]
            memo[id_no] = total
            return total

        rows = [
            {
                "id_no": e.id_no,
                "own_target_value": direct_totals[e.id_no]["target_value"],
                "team_target_value": rollup(e.id_no)["target_value"],
            }
            for e in people
        ]
        return Response(rows)


#: stage -> (stages it may be reached from, roles allowed to move it there)
TRANSITIONS = {
    "Confirmed": ({"Pending"}, APPROVERS),
    # Warehouse: "Packing Completed" then "Delivery Completed".
    "Packed": ({"Confirmed"}, APPROVERS | {"Warehouse"}),
    "Delivered": ({"Packed"}, APPROVERS | {"Warehouse"}),
    "Cancelled": ({"Pending", "Confirmed", "Packed"}, APPROVERS),
}

#: Pseudo root id for invoices whose srEmail matches no employee.
UNASSIGNED = "__unassigned__"

#: Stages a Warehouse login may see — never Pending (unapproved) or Cancelled.
WAREHOUSE_STAGES = ["Confirmed", "Packed", "Delivered"]


class SalesOrderViewSet(ImportExportMixin, BaseViewSet):
    module = "sales"
    queryset = SalesOrder.objects.prefetch_related("lines").select_related("signature").all()
    serializer_class = SalesOrderSerializer
    search_fields = ["id", "shop", "sr", "bkashTxn", "offer"]
    filterset_fields = ["shop", "sr", "srEmail", "payment", "status", "offer", "date", "stage"]
    ordering_fields = ["date", "amount", "id"]
    spec = SALES_ORDER_SPEC

    def _is_warehouse(self):
        user = self.request.user
        return bool(user and user.is_authenticated and user.role == "Warehouse")

    def get_queryset(self):
        if self._is_warehouse():
            # Approved orders only, company-wide (Warehouse has no downline).
            return super().get_queryset().filter(stage__in=WAREHOUSE_STAGES)
        # Accountant needs every sale for financial reports (income), not
        # just a downline's — they aren't part of the sales hierarchy at all.
        return visibility.scope_by_email(
            super().get_queryset(), self.request.user, "srEmail", full_roles=visibility.EVERYTHING | {"Accountant"}
        )

    def get_serializer_class(self):
        if self._is_warehouse():
            return WarehouseOrderSerializer
        return super().get_serializer_class()

    def get_permissions(self):
        # transition/hierarchy do their own role checks (Warehouse may
        # pack/deliver without any "sales" write grant).
        if self.action in ("transition", "hierarchy", "reservations"):
            return [IsAuthenticated()]
        return super().get_permissions()

    # -- stock reservation -------------------------------------------------
    @action(detail=False, methods=["get"])
    def reservations(self, request):
        """{sku: pieces} reserved by Pending orders — New Order subtracts this
        from on-hand stock so two pending orders can't promise the same goods."""
        from .stock import reserved_pieces

        return Response(reserved_pieces())

    # -- lifecycle -----------------------------------------------------------
    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        """Move an order along Pending -> Confirmed -> Packed -> Delivered
        (or -> Cancelled). The only way `stage` changes (it is read-only on
        the serializer). Stock is deducted exactly once, at Confirmed, and
        put back on Cancelled."""
        from .stock import apply_piece_delta, format_pieces, pieces_by_sku, stock_pieces

        target = str(request.data.get("to") or "").strip()
        if target not in TRANSITIONS:
            return Response({"detail": f"Unknown stage '{target}'."}, status=status.HTTP_400_BAD_REQUEST)
        from_stages, roles = TRANSITIONS[target]
        user = request.user
        if user.role not in roles:
            return Response(
                {"detail": f"Your role may not mark an order as {target}."}, status=status.HTTP_403_FORBIDDEN
            )
        self.get_object()  # 404 when the order is outside this user's scope
        today = timezone.localdate().isoformat()

        with transaction.atomic():
            order = SalesOrder.objects.select_for_update().get(pk=pk)
            if order.stage not in from_stages:
                return Response(
                    {"detail": f"{order.id} is {order.stage}; it can't be moved to {target}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            lines = list(order.lines.all())
            products = {
                p.sku: p for p in Product.objects.select_for_update().filter(sku__in={l.sku for l in lines})
            }

            if target == "Confirmed":
                if not order.stockDeducted:
                    needed = pieces_by_sku(lines, products)
                    short = [
                        f"{products[sku].name}: needs {format_pieces(products[sku], pcs)}, "
                        f"on hand {format_pieces(products[sku], stock_pieces(products[sku]))}"
                        for sku, pcs in needed.items()
                        if sku in products and pcs > stock_pieces(products[sku])
                    ]
                    if short:
                        return Response(
                            {"detail": "Not enough stock to confirm — " + "; ".join(short)},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    for sku, pcs in needed.items():
                        if sku in products:
                            apply_piece_delta(products[sku], -pcs)
                    order.stockDeducted = True
                sig_id = request.data.get("signature")
                sig = None
                if sig_id:
                    sig = DigitalSignature.objects.filter(pk=sig_id, active=True).first()
                    if sig is None:
                        return Response({"detail": "Selected signature not found."}, status=status.HTTP_400_BAD_REQUEST)
                else:
                    sig = DigitalSignature.objects.filter(active=True, is_default=True).first()
                order.signature = sig
                order.confirmedDate = today
                order.confirmedBy = user.name
            elif target == "Packed":
                order.packedDate = today
                order.packedBy = user.name
            elif target == "Delivered":
                order.deliveredDate = today
                order.deliveredBy = user.name
                # Payment method is captured only by an approver's Confirm
                # Delivery; Warehouse never touches sales/payment data.
                if user.role != "Warehouse" and request.data.get("payment"):
                    order.payment = str(request.data["payment"])[:40]
            elif target == "Cancelled":
                if order.stockDeducted:
                    for sku, pcs in pieces_by_sku(lines, products).items():
                        if sku in products:
                            apply_piece_delta(products[sku], pcs)
                    order.stockDeducted = False
                # Undo what placing the order posted: dealer balance, the
                # receivable/revenue pair, and cashback earned on it.
                paid = sum((p.amount for p in Payment.objects.filter(invoiceId=order.id)), Decimal("0"))
                outstanding = max(Decimal("0"), Decimal(order.amount or 0) - paid)
                dealer = Dealer.objects.select_for_update().filter(name=order.shop).first()
                if dealer is not None:
                    dealer.due = max(Decimal("0"), Decimal(dealer.due or 0) - outstanding)
                    dealer.sales30d = max(Decimal("0"), Decimal(dealer.sales30d or 0) - Decimal(order.amount or 0))
                    dealer.save(update_fields=["due", "sales30d"])
                if order.amount:
                    LedgerEntry.objects.create(
                        date=today, account="Sales Revenue", debit=order.amount, credit=0,
                        type="Income", ref=f"{order.id} (cancelled)",
                    )
                    LedgerEntry.objects.create(
                        date=today, account="Accounts Receivable", debit=0, credit=order.amount,
                        type="Asset", ref=f"{order.id} (cancelled)",
                    )
                CashbackTxn.objects.filter(invoiceId=order.id, type="Earned").delete()
                order.cancelledDate = today
            order.stage = target
            order.save()

        order.refresh_from_db()
        return Response(self.get_serializer(order).data)

    # -- hierarchical sales -----------------------------------------------
    @action(detail=False, methods=["get"])
    def hierarchy(self, request):
        """Sales roll-up down the reporting tree, for a date range.

        ?root=<id_no> drills into one person (must be the caller, someone in
        their downline, or anyone for Super Admin/Admin/Manager). Without it,
        company-wide roles start at the DSM list; everyone else at themselves.
        Sales = every non-cancelled invoice whose srEmail is that person
        (own) plus all of their downline's (team). Returns the root, its
        direct reports and the root's own invoices.

        The company-wide top level must add up to every sale, so next to the
        DSMs it also lists anyone whose sales sit under no DSM (blank
        "Reports To", or reporting straight to Admin/Manager) — flagged
        `no_dsm` — and one "Unassigned" row (root=UNASSIGNED) for invoices
        whose srEmail matches no employee at all. `company_total` is the
        plain sum of every invoice in the range, for cross-checking."""
        from django.db.models import Count, Sum

        user = request.user
        if user.role in visibility.NO_SALES_DATA:
            return Response({"detail": "Not available for your role."}, status=status.HTTP_403_FORBIDDEN)
        d_from = (request.query_params.get("from") or "").strip()
        d_to = (request.query_params.get("to") or "").strip()
        root_id = (request.query_params.get("root") or "").strip()

        employees = {e.id_no: e for e in Employee.objects.exclude(status="Pending")}
        children = defaultdict(list)
        for e in employees.values():
            if e.reports_to_id in employees:
                children[e.reports_to_id].append(e.id_no)

        full = user.role in visibility.EVERYTHING
        allowed = set(employees) if full else {user.id_no} | {e.id_no for e in user.downline()}

        orders = SalesOrder.objects.exclude(stage="Cancelled")
        if d_from:
            orders = orders.filter(date__gte=d_from)
        if d_to:
            orders = orders.filter(date__lte=d_to)
        own = {
            r["srEmail"]: (r["total"] or Decimal("0"), r["n"])
            for r in orders.values("srEmail").annotate(total=Sum("amount"), n=Count("id"))
        }

        memo = {}

        def team(id_no, seen=None):
            if id_no in memo:
                return memo[id_no]
            seen = (seen or set()) | {id_no}
            e = employees[id_no]
            total, n = own.get(e.email, (Decimal("0"), 0))
            for c in children.get(id_no, []):
                if c in seen:
                    continue
                ct, cn = team(c, seen)
                total += ct
                n += cn
            memo[id_no] = (total, n)
            return memo[id_no]

        def node(id_no):
            e = employees[id_no]
            o_total, o_n = own.get(e.email, (Decimal("0"), 0))
            t_total, t_n = team(id_no)
            counts = defaultdict(int)
            for c in children.get(id_no, []):
                counts[employees[c].designation] += 1
            return {
                "id_no": e.id_no, "name": e.name, "email": e.email, "designation": e.designation,
                "reports_to": e.reports_to_id,
                "own_sales": o_total, "own_count": o_n,
                "team_sales": t_total, "team_count": t_n,
                "child_count": len(children.get(id_no, [])),
                "child_designations": dict(counts),
            }

        known_emails = {e.email for e in employees.values()}

        def unassigned_orders():
            return orders.exclude(srEmail__in=known_emails)

        if root_id == UNASSIGNED:
            if not full:
                return Response({"detail": "That employee is outside your team."}, status=status.HTTP_403_FORBIDDEN)
            rows = unassigned_orders().order_by("-date", "-id")
            agg = rows.aggregate(total=Sum("amount"), n=Count("id"))
            root = {
                "id_no": UNASSIGNED, "name": "Unassigned", "email": "", "designation": "",
                "reports_to": None, "own_sales": agg["total"] or Decimal("0"), "own_count": agg["n"],
                "team_sales": agg["total"] or Decimal("0"), "team_count": agg["n"],
                "child_count": 0, "child_designations": {},
            }
            invoices = [
                {"id": o.id, "date": o.date, "shop": o.shop, "items": o.items, "amount": o.amount,
                 "stage": o.stage, "sr": o.sr}
                for o in rows[:500]
            ]
            return Response({"root": root, "children": [], "invoices": invoices,
                             "path": [{"id_no": UNASSIGNED, "name": "Unassigned", "designation": ""}], "full": full})

        if root_id:
            if root_id not in employees:
                return Response({"detail": "Employee not found."}, status=status.HTTP_404_NOT_FOUND)
            if root_id not in allowed:
                return Response({"detail": "That employee is outside your team."}, status=status.HTTP_403_FORBIDDEN)
        elif not full:
            root_id = user.id_no

        if root_id:
            root = node(root_id)
            kids = [node(c) for c in children.get(root_id, []) if c in allowed]
            invoices = [
                {"id": o.id, "date": o.date, "shop": o.shop, "items": o.items, "amount": o.amount, "stage": o.stage}
                for o in orders.filter(srEmail=employees[root_id].email).order_by("-date", "-id")[:500]
            ]
            # Breadcrumb from the highest level this user may see down to root.
            path = []
            cur = employees.get(root_id)
            while cur is not None and cur.id_no in allowed:
                path.insert(0, {"id_no": cur.id_no, "name": cur.name, "designation": cur.designation})
                if not full and cur.id_no == user.id_no:
                    break
                cur = employees.get(cur.reports_to_id) if cur.reports_to_id else None
        else:
            root = None
            dsm_ids = [i for i, e in employees.items() if e.designation == "DSM"]
            # Everyone already counted under some DSM.
            covered = set()
            stack = list(dsm_ids)
            while stack:
                i = stack.pop()
                if i in covered:
                    continue
                covered.add(i)
                stack.extend(children.get(i, []))
            # Highest person of each uncovered branch that has sales. A sales
            # role (ASM/ASE/FSE) heads its branch even with no own sales; an
            # Admin/Manager only shows when they sold something themselves —
            # otherwise their reports are listed directly.
            sales_roles = {"ASM", "ASE", "FSE"}

            def heads_branch(i):
                e = employees[i]
                return e.designation in sales_roles or own.get(e.email, (0, 0))[1] > 0

            orphans = []
            for i, e in employees.items():
                if i in covered or team(i)[1] == 0 or not heads_branch(i):
                    continue
                boss = e.reports_to_id
                if boss in employees and boss not in covered and team(boss)[1] > 0 and heads_branch(boss):
                    continue  # their boss is listed instead and includes them
                orphans.append(i)
            kids = [node(i) for i in dsm_ids]
            for i in orphans:
                n = node(i)
                n["no_dsm"] = True
                kids.append(n)
            invoices = []
            path = []
        kids.sort(key=lambda r: (-r["team_sales"], r["name"]))
        extra = {}
        if full and root is None:
            un = unassigned_orders().aggregate(total=Sum("amount"), n=Count("id"))
            if un["n"]:
                kids.append({
                    "id_no": UNASSIGNED, "name": "Unassigned", "email": "", "designation": "",
                    "reports_to": None, "own_sales": un["total"] or Decimal("0"), "own_count": un["n"],
                    "team_sales": un["total"] or Decimal("0"), "team_count": un["n"],
                    "child_count": 0, "child_designations": {}, "unassigned": True,
                })
            tot = orders.aggregate(total=Sum("amount"), n=Count("id"))
            extra = {"company_total": tot["total"] or Decimal("0"), "company_count": tot["n"]}
        return Response({"root": root, "children": kids, "invoices": invoices, "path": path, "full": full, **extra})


class DigitalSignatureViewSet(BaseViewSet):
    """Signatures printed on invoices. Reads are open to every signed-in user
    (the invoice view needs them); writes need module "signatures", which
    only Super Admin's "*" grant covers."""

    module = "signatures"
    queryset = DigitalSignature.objects.all()
    serializer_class = DigitalSignatureSerializer
    search_fields = ["name", "designation"]
    ordering_fields = ["name", "createdAt"]
    pagination_class = None


class OfferViewSet(ImportExportMixin, BaseViewSet):
    module = "offers"
    queryset = Offer.objects.all()
    serializer_class = OfferSerializer
    search_fields = ["id", "name", "type", "reward"]
    filterset_fields = ["type", "status"]
    ordering_fields = ["id", "name", "accrued", "start", "end"]
    spec = OFFER_SPEC


class OfferAccrualViewSet(BaseViewSet):
    # Its own module so a sale can accrue against an offer without granting the
    # seller rights to edit the offer definitions themselves.
    module = "offer-accruals"
    queryset = OfferAccrual.objects.all()
    serializer_class = OfferAccrualSerializer
    search_fields = ["shop", "offer"]
    filterset_fields = ["shop", "offer", "status"]
    ordering_fields = ["shop", "accrued", "purchases"]

    def get_queryset(self):
        # Offer liability (unpaid cashback/reward accruals) is a financial
        # figure Accountant needs company-wide for financial reports.
        return visibility.scope_by_shop(
            super().get_queryset(), self.request.user, full_roles=visibility.EVERYTHING | {"Accountant"}
        )


class DamageRecordViewSet(BaseViewSet):
    # Reuses the "products" module's permissions — anyone who can write
    # products can log a damage/write-off against the same stock.
    module = "products"
    queryset = DamageRecord.objects.all()
    serializer_class = DamageRecordSerializer
    search_fields = ["id", "sku", "productName", "reason", "note"]
    filterset_fields = ["sku", "reason", "date"]
    ordering_fields = ["date", "quantity", "loss_value"]


class StockEntryViewSet(BaseViewSet):
    # Mirror of DamageRecordViewSet — same module, opposite direction.
    module = "products"
    queryset = StockEntry.objects.all()
    serializer_class = StockEntrySerializer
    search_fields = ["id", "sku", "productName", "source", "note"]
    filterset_fields = ["sku", "source", "date"]
    ordering_fields = ["date", "quantity", "added_pcs"]


class SalesmanViewSet(ImportExportMixin, BaseViewSet):
    module = "targets"
    queryset = Salesman.objects.all()
    serializer_class = SalesmanSerializer
    search_fields = ["id", "name", "area", "territory"]
    filterset_fields = ["area", "territory"]
    ordering_fields = ["id", "name", "target", "achieved", "commission"]
    spec = SALESMAN_SPEC
    generate_id = staticmethod(next_salesman_id)

    def get_queryset(self):
        return visibility.scope_by_name(super().get_queryset(), self.request.user, "name")


class AttendanceViewSet(ImportExportMixin, BaseViewSet):
    module = "attendance"
    queryset = Attendance.objects.all()
    serializer_class = AttendanceSerializer
    search_fields = ["sr_id", "name", "email", "status"]
    filterset_fields = ["status", "date", "sr_id"]
    ordering_fields = ["sr_id", "name", "date"]
    spec = ATTENDANCE_SPEC

    def get_queryset(self):
        # Manager and HR run attendance for the whole company (see hr.tsx /
        # attendance.tsx — HR was explicitly given this earlier); everyone
        # else gets self + their downline.
        return visibility.scope_by_email(
            super().get_queryset(), self.request.user, "email", full_roles=visibility.EVERYTHING | {"HR"}
        )

    @action(detail=False, methods=["post"], url_path="check-in")
    def check_in(self, request):
        """Self check-in. The punch time and date are ALWAYS the server's own
        clock — never trust a date/time value from the request body — so
        changing a phone's clock can't backdate a punch into "on time" or
        fabricate a day that wasn't actually worked. (Before this action
        existed, the frontend computed the time client-side and PATCHed it
        straight through, which the server's "recompute status" logic then
        happily evaluated against — recomputing Present/Late from a client-
        controlled time is no safer than trusting the client's status.)
        """
        user = request.user
        now_local = timezone.localtime(timezone.now())
        date_str = now_local.strftime("%Y-%m-%d")
        time_str = now_local.strftime("%H:%M")
        row = Attendance.objects.filter(email=user.email, date=date_str).first()
        if row and row.check_in:
            return Response({"detail": "Already checked in today."}, status=status.HTTP_400_BAD_REQUEST)
        data = {"id": user.id_no, "name": user.name, "email": user.email, "date": date_str, "in": time_str}
        serializer = AttendanceSerializer(row, data=data, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK if row else status.HTTP_201_CREATED)

    @action(detail=False, methods=["post"], url_path="check-out")
    def check_out(self, request):
        """Self check-out — same server-clock rule as check-in above."""
        user = request.user
        now_local = timezone.localtime(timezone.now())
        date_str = now_local.strftime("%Y-%m-%d")
        time_str = now_local.strftime("%H:%M")
        row = Attendance.objects.filter(email=user.email, date=date_str).first()
        if not row or not row.check_in:
            return Response({"detail": "Check in before checking out."}, status=status.HTTP_400_BAD_REQUEST)
        if row.check_out:
            return Response({"detail": "Already checked out today."}, status=status.HTTP_400_BAD_REQUEST)
        serializer = AttendanceSerializer(row, data={"out": time_str}, partial=True, context={"request": request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class LedgerEntryViewSet(BaseViewSet):
    module = "accounting"
    queryset = LedgerEntry.objects.all()
    serializer_class = LedgerEntrySerializer
    search_fields = ["account", "type", "ref"]
    filterset_fields = ["type", "date", "account"]
    ordering_fields = ["date", "debit", "credit"]

    def get_queryset(self):
        # The general ledger has no person field at all, and no sales-floor
        # role has ever had any access to it (write or otherwise) — it's
        # Manager/Administrative/Accountant only, full stop, not downline-scoped.
        qs = super().get_queryset()
        user = self.request.user
        if not user or not user.is_authenticated or user.role not in visibility.FINANCE:
            return qs.none()
        return qs


class PaymentViewSet(ImportExportMixin, BaseViewSet):
    # Written by both the sales flow and the accounting flow (see DERIVED).
    module = "payments"
    queryset = Payment.objects.all()
    serializer_class = PaymentSerializer
    search_fields = ["id", "invoiceId", "shop", "txn"]
    filterset_fields = ["shop", "method", "invoiceId", "date"]
    ordering_fields = ["date", "amount", "id"]
    spec = PAYMENT_SPEC

    def get_queryset(self):
        return visibility.scope_by_shop(
            super().get_queryset(), self.request.user, full_roles=visibility.FINANCE | {"Sales Manager"}
        )


class CashbackTxnViewSet(ImportExportMixin, BaseViewSet):
    module = "cashback"
    queryset = CashbackTxn.objects.all()
    serializer_class = CashbackTxnSerializer
    search_fields = ["id", "shop", "offer", "invoiceId"]
    filterset_fields = ["shop", "type", "offer", "date"]
    ordering_fields = ["date", "amount", "id"]
    spec = CASHBACK_SPEC

    def get_queryset(self):
        return visibility.scope_by_shop(
            super().get_queryset(), self.request.user, full_roles=visibility.FINANCE | {"Sales Manager"}
        )


class PayoutViewSet(BaseViewSet):
    # Reimbursements to shops. Tagged to the "payments" module so finance roles
    # (Accountant, managers) may record them, same as invoice payments.
    module = "payments"
    queryset = Payout.objects.all()
    serializer_class = PayoutSerializer
    search_fields = ["id", "shop", "offer", "method", "note"]
    filterset_fields = ["shop", "method", "offer", "date"]
    ordering_fields = ["date", "amount", "id"]

    def get_queryset(self):
        return visibility.scope_by_shop(
            super().get_queryset(), self.request.user, full_roles=visibility.FINANCE | {"Sales Manager"}
        )


class ShopReviewViewSet(BaseViewSet):
    # Reviews attach to a customer (shop), so they ride the "shops" module: any
    # role that may write shops may leave a review.
    module = "shops"
    queryset = ShopReview.objects.all()
    serializer_class = ShopReviewSerializer
    search_fields = ["shop", "sentiment", "note", "author"]
    filterset_fields = ["shop", "sentiment", "date"]
    ordering_fields = ["date", "id"]

    def get_queryset(self):
        return visibility.scope_by_shop(super().get_queryset(), self.request.user)


# ---------------------------------------------------------------------------
# Settings / master data
#
# module="settings" is granted to no role but Super Admin (whose "*" covers it),
# so every other role gets read-only access - which is all they need, since the
# lists only feed dropdowns in the Product and Shop forms.
# ---------------------------------------------------------------------------
class SettingsViewSet(BaseViewSet):
    module = "settings"
    search_fields = ["name"]
    ordering_fields = ["name"]

    def destroy(self, request, *args, **kwargs):
        """Turn a PROTECT violation into a readable 400 instead of a 500.

        Deleting an Area that still has territories would otherwise blow up with
        an unhandled ProtectedError.
        """
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError as exc:
            blockers = sorted({str(obj) for obj in exc.protected_objects})[:5]
            return Response(
                {
                    "detail": (
                        "This entry is still in use and can't be deleted. "
                        "Set it inactive instead, or remove what depends on it first."
                    ),
                    "used_by": blockers,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )


class BrandViewSet(SettingsViewSet):
    queryset = Brand.objects.all()
    serializer_class = BrandSerializer
    filterset_fields = ["active"]


class UnitViewSet(SettingsViewSet):
    queryset = Unit.objects.all()
    serializer_class = UnitSerializer
    filterset_fields = ["active"]


class ProductCategoryViewSet(SettingsViewSet):
    queryset = ProductCategory.objects.all()
    serializer_class = ProductCategorySerializer
    filterset_fields = ["active"]


class ProductSegmentViewSet(SettingsViewSet):
    queryset = ProductSegment.objects.all()
    serializer_class = ProductSegmentSerializer
    filterset_fields = ["active"]


class AccountHeadViewSet(SettingsViewSet):
    queryset = AccountHead.objects.all()
    serializer_class = AccountHeadSerializer
    filterset_fields = ["active"]


class ExpenseHeadViewSet(SettingsViewSet):
    queryset = ExpenseHead.objects.all()
    serializer_class = ExpenseHeadSerializer
    filterset_fields = ["active"]


class ShopCategoryViewSet(SettingsViewSet):
    queryset = ShopCategory.objects.all()
    serializer_class = ShopCategorySerializer
    filterset_fields = ["active"]


class RegionViewSet(SettingsViewSet):
    queryset = Region.objects.all()
    serializer_class = RegionSerializer
    filterset_fields = ["active"]


class AreaViewSet(SettingsViewSet):
    queryset = Area.objects.select_related("region").all()
    serializer_class = AreaSerializer
    search_fields = ["name", "zone", "code"]
    filterset_fields = ["active", "zone", "region"]


class TerritoryViewSet(SettingsViewSet):
    queryset = Territory.objects.select_related("area").all()
    serializer_class = TerritorySerializer
    search_fields = ["name", "area__name", "code"]
    filterset_fields = ["active", "area"]
    ordering_fields = ["name", "area__name"]


class DealerViewSet(ImportExportMixin, BaseViewSet):
    """Dealer absorbed the old standalone Shop/Outlet model — one CRUD for
    what used to be two (an outlet and the dealer it traded under), so there's
    no separate /shops/ endpoint anymore; everything a sale/payment is
    recorded against lives here."""

    module = "shops"
    queryset = Dealer.objects.select_related("ase").all()
    serializer_class = DealerSerializer
    search_fields = [
        "code", "name", "region", "area", "territory", "contact_number", "address", "owner", "srEmail",
        "ase__id_no", "ase__name",
    ]
    filterset_fields = ["region", "area", "territory", "ase", "category", "zone", "district", "thana", "srEmail"]
    ordering_fields = ["code", "name", "createdAt", "sales30d", "due", "credit"]
    spec = DEALER_SPEC
    generate_id = staticmethod(next_dealer_code)

    def get_queryset(self):
        # Accountant isn't part of the sales hierarchy (no downline), but
        # needs company-wide dealer visibility for receivables (Dealer.due) —
        # same exemption the old ShopViewSet carried.
        if self.request.user.is_authenticated and self.request.user.role in visibility.NO_SALES_DATA:
            # Dealer rows carry dues / 30-day sales — sales information the
            # Warehouse login must not see. (Its challans get the address via
            # WarehouseOrderSerializer instead.)
            return super().get_queryset().none()
        return visibility.scope_by_email(
            super().get_queryset(), self.request.user, "srEmail", full_roles=visibility.EVERYTHING | {"Accountant"}
        )


class CompanySettingsViewSet(SettingsViewSet):
    """Always exactly one row. The frontend treats it as a one-item collection.

    Branding (name, tagline, logo) needs to render on the public Login page
    before anyone has signed in, so reads are open to anyone. Writes still go
    through the normal role-based settings permission — only roles allowed to
    edit "settings" can change the company row.
    """

    serializer_class = CompanySettingsSerializer
    pagination_class = None
    search_fields = []
    ordering_fields = []
    filterset_fields = []

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return [AllowAny()]
        return super().get_permissions()

    def get_queryset(self):
        CompanySettings.load()  # create the singleton on first access
        return CompanySettings.objects.all()


# ---------------------------------------------------------------------------
# Public invoice view (QR code target)
#
# The QR printed on an invoice encodes <frontend>/invoice/<id>?t=<publicToken>.
# A shop owner scans it on their own phone with no account, so this endpoint is
# deliberately unauthenticated — the token is the credential. It returns only
# what belongs on the paper the customer is already holding: the line items,
# the totals, the payment state, and the company's identity. No cost prices, no
# other shops, no staff contact details.
# ---------------------------------------------------------------------------
@api_view(["GET"])
@permission_classes([AllowAny])
def public_invoice(request, invoice_id):
    token = (request.query_params.get("t") or "").strip()
    if not token:
        return Response(
            {"detail": "This invoice link is incomplete. Scan the QR code on the invoice again."},
            status=status.HTTP_403_FORBIDDEN,
        )

    order = SalesOrder.objects.prefetch_related("lines").filter(id=invoice_id).first()
    # One shared message for "no such invoice" and "wrong token" so the endpoint
    # can't be used to confirm which invoice numbers exist.
    if order is None or not order.publicToken or not secrets.compare_digest(order.publicToken, token):
        return Response(
            {"detail": "This invoice link is not valid. Please ask the agency for a fresh copy."},
            status=status.HTTP_404_NOT_FOUND,
        )

    company = CompanySettings.load()
    shop = Dealer.objects.filter(name=order.shop).first()

    # Paid / due are recomputed from the payment log rather than trusted from the
    # order row, so a scanned invoice always shows the true current balance.
    paid = sum(
        (p.amount for p in Payment.objects.filter(invoiceId=order.id)),
        Decimal("0"),
    )
    total = Decimal(order.amount or 0)
    due = max(Decimal("0"), total - paid)
    if due <= 0:
        pay_status = "Paid"
    elif paid > 0:
        pay_status = "Partial"
    else:
        pay_status = "Due"

    return Response(
        {
            "invoice": {
                "id": order.id,
                "date": order.date,
                "shop": order.shop,
                "sr": order.sr,
                "items": order.items,
                "amount": total,
                "gross": order.gross,
                "discount": order.discount,
                "vatPercent": order.vatPercent,
                "vat": order.vat,
                "paid": paid,
                "due": due,
                "payment": order.payment,
                "status": pay_status,
                "stage": order.stage,
                "deliveredDate": order.deliveredDate,
                "offer": order.offer,
                "extraDiscountType": order.extraDiscountType,
                "extraDiscountValue": order.extraDiscountValue,
                "signatureInfo": (
                    {"name": order.signature.name, "designation": order.signature.designation, "image": order.signature.image}
                    if order.signature_id else None
                ),
                "lines": [
                    {"sku": l.sku, "name": l.name, "qty": l.qty, "price": l.price, "unit_type": l.unit_type}
                    for l in order.lines.all()
                ],
            },
            "shop": {
                "name": order.shop,
                "owner": getattr(shop, "owner", ""),
                "address": getattr(shop, "address", ""),
                "phone": getattr(shop, "contact_number", ""),
            },
            "company": {
                "name": company.name,
                "tagline": company.tagline,
                "logo": company.logo,
                "address": company.address,
                "phone": company.phone,
                "email": company.email,
                "website": company.website,
                "currency": company.currency,
                "vatBin": company.vatBin,
                "invoiceFooter": company.invoiceFooter,
            },
        }
    )


# ---------------------------------------------------------------------------
# MTD / YTD product-wise sales report — one row per Dealer, a Volume + Value
# column pair per product. GET for the on-screen table, GET ?ext=xlsx to
# download the same data as the client's Excel template.
# ---------------------------------------------------------------------------
@api_view(["GET"])
@permission_classes([RoleModulePermission])
def product_sales_report(request):
    as_of_param = (request.query_params.get("as_of") or "").strip()
    try:
        as_of = date.fromisoformat(as_of_param) if as_of_param else date.today()
    except ValueError:
        return Response({"detail": "as_of must be a YYYY-MM-DD date."}, status=status.HTTP_400_BAD_REQUEST)

    for param in ("mtd_start", "ytd_start"):
        raw = (request.query_params.get(param) or "").strip()
        if raw:
            try:
                date.fromisoformat(raw)
            except ValueError:
                return Response({"detail": f"{param} must be a YYYY-MM-DD date."}, status=status.HTTP_400_BAD_REQUEST)

    report = build_report(
        as_of,
        region=(request.query_params.get("region") or "").strip(),
        area=(request.query_params.get("area") or "").strip(),
        territory=(request.query_params.get("territory") or "").strip(),
        mtd_start=(request.query_params.get("mtd_start") or "").strip(),
        ytd_start=(request.query_params.get("ytd_start") or "").strip(),
    )

    if (request.query_params.get("ext") or "").lower() == "xlsx":
        payload = build_report_xlsx(report)
        response = HttpResponse(payload, content_type=XLSX_CONTENT_TYPE)
        response["Content-Disposition"] = f'attachment; filename="mtd-ytd-sales-{report["asOf"]}.xlsx"'
        response["Access-Control-Expose-Headers"] = "Content-Disposition"
        return response

    return Response(report)


# ---------------------------------------------------------------------------
# HR Module ViewSets
# ---------------------------------------------------------------------------
class EmployeeViewSet(ImportExportMixin, BaseViewSet):
    """Employee CRUD *is* login/account management — core.Employee is
    settings.AUTH_USER_MODEL (see core/models.py), so there's no separate
    user record to keep in sync. EmployeeSerializer.create()/update() already
    hash the password field; the default ModelViewSet create/update/destroy
    need no overriding here.
    """

    module = "hr"
    queryset = Employee.objects.all()
    serializer_class = EmployeeSerializer
    search_fields = ["id_no", "name", "email", "designation"]
    filterset_fields = ["designation", "joining_date"]
    ordering_fields = ["id_no", "name", "designation", "joining_date", "salary"]
    spec = EMPLOYEE_SPEC
    generate_id = staticmethod(next_employee_id)

    # NOTE: deliberately NOT row-scoped (unlike every other ViewSet in this
    # file) — the basic employee list (name/email/designation/reports_to) is
    # a shared directory that pickers across the app depend on: the New
    # Order "sales officer" field, the HR "Reports To" dropdown, attendance
    # display names, etc. all read the full list for every signed-in user.
    # What IS restricted is the *sensitive* HR fields on each row (salary,
    # DOB, address, promotions/rewards/punishments) — see
    # EmployeeSerializer.to_representation, which redacts those for anyone
    # who isn't Manager/HR and isn't looking at their own record.

    @action(detail=False, methods=["get"])
    def team(self, request):
        """Everyone who reports to the signed-in employee, directly or
        transitively (DSM -> ASM -> ASE -> FSE). Powers the "give sales to
        your downline" picker and the hierarchy-scoped attendance/dashboard
        views on the frontend — read-only, open to any authenticated user."""
        rows = [
            {
                "id_no": e.id_no,
                "name": e.name,
                "email": e.email,
                "designation": e.designation,
                # Who this team member reports to, within the downline tree
                # (the signed-in user's own id_no for direct reports). Lets
                # the frontend group "my ASMs" vs "each ASM's own downline"
                # for a drill-down team view instead of one flat list.
                "reports_to": e.reports_to_id,
            }
            for e in request.user.downline()
            if e.status != "Pending"
        ]
        return Response(rows)


class PromotionHistoryViewSet(BaseViewSet):
    module = "hr"
    queryset = PromotionHistory.objects.all()
    serializer_class = PromotionHistorySerializer
    search_fields = ["id", "employee__name", "promotion_type"]
    filterset_fields = ["employee", "promotion_type", "promotion_date"]
    ordering_fields = ["promotion_date", "employee__name"]

    def get_queryset(self):
        return visibility.scope_hr_related(super().get_queryset(), self.request.user)


class EmployeeRewardViewSet(BaseViewSet):
    module = "hr"
    queryset = EmployeeReward.objects.all()
    serializer_class = EmployeeRewardSerializer
    search_fields = ["id", "employee__name", "reward_type", "description"]
    filterset_fields = ["employee", "reward_type", "date"]
    ordering_fields = ["date", "employee__name"]

    def get_queryset(self):
        return visibility.scope_hr_related(super().get_queryset(), self.request.user)


class EmployeePunishmentViewSet(BaseViewSet):
    module = "hr"
    queryset = EmployeePunishment.objects.all()
    serializer_class = EmployeePunishmentSerializer
    search_fields = ["id", "employee__name", "severity", "offense"]
    filterset_fields = ["employee", "severity", "date"]
    ordering_fields = ["date", "employee__name", "severity"]

    def get_queryset(self):
        return visibility.scope_hr_related(super().get_queryset(), self.request.user)
