"""Server-side stock arithmetic — the Python twin of the frontend's
src/lib/stock.ts. Everything goes through PIECES: a carton product keeps
whole `cartons` + loose `extra_pcs`; a piece product keeps `pieces`; `stock`
is the flat mirror the rest of the app reads (cartons for carton products,
pieces otherwise)."""
from collections import defaultdict


def pcs_per_carton(product):
    return max(1, int(product.pcs_per_carton or 1))


def is_carton(product):
    return (product.unit_type or "PCS") == "Carton"


def stock_pieces(product):
    if is_carton(product):
        cartons = product.cartons if product.cartons else product.stock
        return int(cartons or 0) * pcs_per_carton(product) + int(product.extra_pcs or 0)
    # Older rows carry only the flat `stock` mirror (pieces left at 0).
    return int(product.pieces or product.stock or 0)


def line_pieces(product, qty, unit_type=""):
    """Pieces an invoice line represents, honouring the line's own unit — a
    free line may be in PCS while the product is carton-tracked."""
    qty = max(0, int(qty or 0))
    if product is None:
        return qty
    unit = unit_type or ("Carton" if is_carton(product) else "PCS")
    return qty * pcs_per_carton(product) if unit == "Carton" and is_carton(product) else qty


def apply_piece_delta(product, delta_pcs):
    """Add `delta_pcs` (negative removes) keeping every bucket consistent.
    Never below zero. Saves only the stock columns."""
    total = max(0, stock_pieces(product) + int(delta_pcs))
    if is_carton(product):
        per = pcs_per_carton(product)
        product.cartons, product.extra_pcs = divmod(total, per)
        product.stock = product.cartons
        product.save(update_fields=["cartons", "extra_pcs", "stock"])
    else:
        product.pieces = total
        product.stock = total
        product.save(update_fields=["pieces", "stock"])


def pieces_by_sku(lines, products):
    """{sku: pieces} for an iterable of line-like objects/dicts."""
    out = defaultdict(int)
    for line in lines:
        get = line.get if isinstance(line, dict) else lambda k, d=None, _l=line: getattr(_l, k, d)
        sku = get("sku")
        out[sku] += line_pieces(products.get(sku), get("qty", 0), get("unit_type", ""))
    return out


def reserved_pieces(exclude_order_id=None):
    """{sku: pieces} held by Pending orders whose stock is not yet deducted."""
    from .models import InvoiceLine, Product

    lines = InvoiceLine.objects.filter(order__stage="Pending", order__stockDeducted=False)
    if exclude_order_id:
        lines = lines.exclude(order_id=exclude_order_id)
    lines = list(lines.values("sku", "qty", "unit_type"))
    products = {p.sku: p for p in Product.objects.filter(sku__in={l["sku"] for l in lines})}
    return dict(pieces_by_sku(lines, products))


def format_pieces(product, total):
    """"100 Cartons + 5 PCS | 1,205 PCS" — same text as the frontend."""
    total = max(0, int(total or 0))
    if product is None or not is_carton(product):
        return f"{total:,} PCS"
    cartons, loose = divmod(total, pcs_per_carton(product))
    head = f"{cartons:,} Carton{'s' if cartons != 1 else ''}"
    if loose:
        head += f" + {loose:,} PCS"
    return f"{head} | {total:,} PCS"
