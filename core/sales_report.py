"""
MTD / YTD product-wise sales report — one row per Dealer; each product appears
once, with its MTD and YTD Volume + Value pairs side by side under it.
Backs both the on-screen report table (JSON) and its Excel export
(multi-level merged header, matching the client-supplied template).

New products need no code change: the product list (and therefore the
column set) is read from the Product table at request time.
"""
from __future__ import annotations

import io
from collections import defaultdict
from datetime import date

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Area, Dealer, InvoiceLine, Product, Territory

BASE_HEADERS = [
    "SL", "Region", "Area", "Area Code", "Territory", "Territory Code",
    "ASE Name", "ASE Code", "Dealer Code", "Dealer Name", "Contact Number", "Address",
]

# openpyxl's Color needs a full 8-digit ARGB hex string; a bare 6-digit
# "rrggbb" gets an implicit "00" (fully transparent) alpha prefix rather than
# "ff" (opaque) — the fill is technically written to the file, just invisible
# once opened in Excel. "ff" makes it actually show.
HEADER_FILL = PatternFill("solid", fgColor="FF1F3A5F")
GROUP_FILL = PatternFill("solid", fgColor="FF2E5B8A")
PRODUCT_FILL = PatternFill("solid", fgColor="FF3E76AC")


def _period_bounds(as_of: date) -> tuple[str, str, str]:
    """(year_start_iso, month_start_iso, as_of_iso) — dates are stored as ISO
    strings, so lexicographic comparison is chronological comparison."""
    return as_of.replace(month=1, day=1).isoformat(), as_of.replace(day=1).isoformat(), as_of.isoformat()


def volume_text(product: Product, qty: float) -> str:
    qty = int(round(qty))
    if qty <= 0:
        return "0"
    if (product.unit_type or "PCS") != "Carton":
        return f"{qty} PCS"
    per = max(1, int(product.pcs_per_carton or 1))
    cartons, extra = divmod(qty, per)
    if cartons and extra:
        return f"{cartons} Carton + {extra} PCS"
    if cartons:
        return f"{cartons} Carton"
    return f"{extra} PCS"


def line_pieces(product: Product | None, qty: float, unit_type: str = "") -> float:
    """Pieces an invoice line represents. A blank unit_type (invoices from
    before that field existed) falls back to the product's own unit."""
    if product is None or (product.unit_type or "PCS") != "Carton":
        return qty
    unit = unit_type or "Carton"
    return qty * max(1, int(product.pcs_per_carton or 1)) if unit == "Carton" else qty


def _area_codes() -> dict:
    return {a.name: a.code for a in Area.objects.all()}


def _territory_codes() -> dict:
    return {(t.area.name, t.name): t.code for t in Territory.objects.select_related("area").all()}


def build_report(
    as_of: date,
    *,
    region: str = "",
    area: str = "",
    territory: str = "",
    mtd_start: str = "",
    ytd_start: str = "",
) -> dict:
    """Everything the JSON view and the Excel export both need.

    MTD/YTD default to the calendar month/year containing `as_of`, but either
    can be overridden with an explicit start date — a custom range rather
    than always "from the 1st of this month" / "from Jan 1".
    """
    year_start, month_start, as_of_iso = _period_bounds(as_of)
    if mtd_start:
        month_start = mtd_start
    if ytd_start:
        year_start = ytd_start

    products = list(Product.objects.all().order_by("brand", "name"))
    dealers = Dealer.objects.select_related("ase").order_by("region", "area", "territory", "name")
    if region:
        dealers = dealers.filter(region=region)
    if area:
        dealers = dealers.filter(area=area)
    if territory:
        dealers = dealers.filter(territory=territory)
    dealers = list(dealers)

    # dealer name -> dealer code. SalesOrder.shop stores the dealer's name
    # directly (Outlet was merged into Dealer — there's no separate model to
    # join through anymore), not its code, so the join still happens on name.
    shop_dealer = dict(Dealer.objects.values_list("name", "code"))

    # Query from whichever of the two periods starts earlier — a custom MTD
    # start before the YTD start would otherwise get silently cut off.
    query_start = min(year_start, month_start)
    lines = InvoiceLine.objects.filter(
        order__date__gte=query_start, order__date__lte=as_of_iso
    ).exclude(order__stage="Cancelled").values("sku", "qty", "price", "unit_type", "order__shop", "order__date", "order__sr")
    by_sku = {p.sku: p for p in products}

    # dealer_code -> sku -> {mtd_qty, mtd_val, ytd_qty, ytd_val}
    agg: dict = defaultdict(lambda: defaultdict(lambda: {"mtd_qty": 0.0, "mtd_val": 0.0, "ytd_qty": 0.0, "ytd_val": 0.0}))
    # dealer_code -> (latest order date seen, that order's "sr") — who is
    # ACTUALLY recording sales for this dealer right now, not just who the
    # dealer happens to have on file as its assigned ASE (Dealer.ase, a
    # static admin assignment that's easy to forget to update — a brand-new
    # employee who starts taking orders for this dealer would otherwise never
    # show up here until someone manually reassigns it).
    latest_sr: dict = {}
    for row in lines:
        dealer_code = shop_dealer.get(row["order__shop"])
        if not dealer_code:
            continue
        raw_qty = float(row["qty"] or 0)
        value = raw_qty * float(row["price"] or 0)
        # Volume is accumulated in PIECES (volume_text splits it back into
        # cartons + pcs). A line's qty is in that line's own unit — a carton
        # line's "10" is 10 cartons, while a free line can be loose pieces of
        # a carton product — so convert per line before summing.
        qty = line_pieces(by_sku.get(row["sku"]), raw_qty, row["unit_type"])
        bucket = agg[dealer_code][row["sku"]]
        bucket["ytd_qty"] += qty
        bucket["ytd_val"] += value
        if row["order__date"] >= month_start:
            bucket["mtd_qty"] += qty
            bucket["mtd_val"] += value
        prev = latest_sr.get(dealer_code)
        if row["order__sr"] and (prev is None or row["order__date"] >= prev[0]):
            latest_sr[dealer_code] = (row["order__date"], row["order__sr"])

    area_codes = _area_codes()
    territory_codes = _territory_codes()

    rows = []
    for idx, dealer in enumerate(dealers, start=1):
        dealer_agg = agg.get(dealer.code, {})
        mtd, ytd = {}, {}
        for product in products:
            bucket = dealer_agg.get(product.sku, {"mtd_qty": 0, "mtd_val": 0, "ytd_qty": 0, "ytd_val": 0})
            mtd[product.sku] = {
                "volume": volume_text(product, bucket["mtd_qty"]),
                "value": round(bucket["mtd_val"], 2),
            }
            ytd[product.sku] = {
                "volume": volume_text(product, bucket["ytd_qty"]),
                "value": round(bucket["ytd_val"], 2),
            }
        rows.append({
            "sl": idx,
            "region": dealer.region,
            "area": dealer.area,
            "areaCode": area_codes.get(dealer.area, ""),
            "territory": dealer.territory,
            "territoryCode": territory_codes.get((dealer.area, dealer.territory), ""),
            # Prefer whoever actually recorded a sale for this dealer within
            # the report period; fall back to the static assignment only when
            # there's no sale yet to read it from.
            "aseName": (latest_sr.get(dealer.code) or (None, None))[1] or (dealer.ase.name if dealer.ase else ""),
            "aseCode": dealer.ase_id or "",
            "dealerCode": dealer.code,
            "dealerName": dealer.name,
            "contactNumber": dealer.contact_number,
            "address": dealer.address,
            "mtd": mtd,
            "ytd": ytd,
        })

    return {
        "asOf": as_of_iso,
        "monthStart": month_start,
        "yearStart": year_start,
        "products": [{"sku": p.sku, "label": f"{p.brand} {p.name}".strip()} for p in products],
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Excel export: 3-row merged header — basic info, then each product ONCE,
# spanning an MTD and a YTD block side by side, each of those spanning a
# Volume + Value pair — then one row per dealer.
#
#   | Product A                     | Product B                     |
#   | MTD Sales     | YTD Sales     | MTD Sales     | YTD Sales     |
#   | Volume| Value | Volume| Value | Volume| Value | Volume| Value |
# ---------------------------------------------------------------------------
PERIODS = (("mtd", "MTD Sales"), ("ytd", "YTD Sales"))
COLS_PER_PRODUCT = len(PERIODS) * 2  # (MTD, YTD) x (Volume, Value)


def _header_cell(ws, row, col, value, fill, size=10):
    cell = ws.cell(row=row, column=col, value=value)
    cell.font = Font(bold=True, color="FFFFFF", size=size)
    cell.fill = fill
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    return cell


def build_report_xlsx(report: dict) -> bytes:
    products = report["products"]
    wb = Workbook()
    ws = wb.active
    ws.title = "MTD & YTD Sales"

    n_base = len(BASE_HEADERS)
    n_products = len(products)

    # Basic headers, merged vertically across the 3 header rows.
    for idx, header in enumerate(BASE_HEADERS, start=1):
        _header_cell(ws, 1, idx, header, HEADER_FILL, size=11)
        ws.merge_cells(start_row=1, start_column=idx, end_row=3, end_column=idx)

    for p_idx, product in enumerate(products):
        start_col = n_base + 1 + p_idx * COLS_PER_PRODUCT
        # Row 1: the product name, once, across all four of its columns.
        _header_cell(ws, 1, start_col, product["label"], PRODUCT_FILL, size=11)
        ws.merge_cells(start_row=1, start_column=start_col, end_row=1, end_column=start_col + COLS_PER_PRODUCT - 1)
        for per_idx, (_key, label) in enumerate(PERIODS):
            col = start_col + per_idx * 2
            # Row 2: MTD Sales / YTD Sales, each across its Volume + Value pair.
            _header_cell(ws, 2, col, label, GROUP_FILL)
            ws.merge_cells(start_row=2, start_column=col, end_row=2, end_column=col + 1)
            # Row 3: Volume / Value sub-headers.
            _header_cell(ws, 3, col, "Volume", GROUP_FILL)
            _header_cell(ws, 3, col + 1, "Value", GROUP_FILL)

    ws.row_dimensions[1].height = 22
    ws.row_dimensions[2].height = 30
    ws.row_dimensions[3].height = 18
    ws.freeze_panes = "A4"

    ws.column_dimensions["A"].width = 6
    for idx, header in enumerate(BASE_HEADERS[1:], start=2):
        ws.column_dimensions[get_column_letter(idx)].width = max(12, len(header) + 2)
    for col in range(n_base + 1, n_base + 1 + n_products * COLS_PER_PRODUCT):
        ws.column_dimensions[get_column_letter(col)].width = 16

    row_at = 4
    for row in report["rows"]:
        values = [
            row["sl"], row["region"], row["area"], row["areaCode"], row["territory"],
            row["territoryCode"], row["aseName"], row["aseCode"], row["dealerCode"],
            row["dealerName"], row["contactNumber"], row["address"],
        ]
        for product in products:
            for period_key, _label in PERIODS:
                cell = row[period_key][product["sku"]]
                values.append(cell["volume"])
                values.append(cell["value"])
        for col, value in enumerate(values, start=1):
            ws.cell(row=row_at, column=col, value=value)
        row_at += 1

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
