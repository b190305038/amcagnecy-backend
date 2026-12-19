"""
Role-based permissions for the sales-monitoring API.

There are two layers here:

1. PERMS - the *direct* capability matrix. It mirrors the frontend PERMS matrix
   in src/lib/auth.tsx and answers "may this role deliberately edit this module?"

2. DERIVED - the *side-effect* matrix. The business logic lives in the frontend
   (src/pages/sales.tsx, src/lib/payments.ts), and a single user action fans out
   into several collections. Recording one invoice writes:

       /sales/      the invoice          (driver: "sales")
       /payments/   the cash received    (derived)
       /ledger/     revenue + cash rows  (derived)
       /products/   stock decrement      (derived, stock only)
       /shops/      dues + 30d sales     (derived, balance fields only)
       /cashback/   earned / redeemed    (derived)

   Without DERIVED, every role except Super Admin completed only the first two
   calls and got 403 on the rest - stock never decremented and the ledger never
   balanced. A role that may perform the driving action is therefore also
   allowed to write the collections that action necessarily touches.

Derived access is deliberately narrower than direct access:
  - FIELD_LIMITS caps which fields may change (a Sales Officer may move
    Product.stock but not Product.price).
  - DERIVED_CREATABLE controls which derived collections may be created rather
    than only patched.
  - DERIVED_DELETABLE keeps deletes tight; stock and shop rows are never
    deletable as a side effect.
"""
from rest_framework.permissions import SAFE_METHODS, BasePermission

# ---------------------------------------------------------------------------
# Direct capabilities - keep in sync with PERMS in src/lib/auth.tsx
# ---------------------------------------------------------------------------
# Every module except Accounting, HR, and Settings — DSM and ASM get "all
# access without the Accounts & HR part" (their words). "payments" is
# included (collecting cash is a sales-floor action, not the Accounting
# ledger). Settings is Manager-only (Super Admin) — see PERMS below, where
# Manager keeps it via the "*" wildcard.
_ALL_EXCEPT_ACCOUNTING_AND_HR = [
    "products", "targets", "shops", "sales", "offers", "offer-accruals",
    "attendance", "payments", "cashback",
]

# Area Sales Executive / Field Sales Executive: place orders, check
# in/out — nothing else. No direct Products/Shops
# access, so no stock or pricing visibility; the stock/due/sales30d
# side effects of completing a sale still work via DERIVED below.
_FIELD_SALES = {"write": ["sales", "attendance"], "delete": []}

# Every module an Admin may run. Everything Super Admin can, except Digital
# Signature management ("signatures"), which the spec reserves for Super Admin.
_ADMIN_MODULES = [
    "products", "targets", "shops", "sales", "offers", "offer-accruals",
    "attendance", "payments", "cashback", "accounting", "hr", "settings",
]

#: Roles that may approve (Confirm) / cancel invoices and see every
#: sales-floor row company-wide. "Manager" is the stored value of Super Admin.
APPROVERS = {"Manager", "Admin", "Sales Manager"}

PERMS = {
    "Manager": {"write": ["*"], "delete": ["*"]},
    "Admin": {"write": _ADMIN_MODULES, "delete": _ADMIN_MODULES},
    # Shown as "Manager" in the UI. Runs the sales operation company-wide
    # (approves invoices, sees the full DSM->FSE hierarchy) but, like DSM/ASM,
    # has no Accounts/HR/Settings writes.
    "Sales Manager": {"write": _ALL_EXCEPT_ACCOUNTING_AND_HR, "delete": _ALL_EXCEPT_ACCOUNTING_AND_HR},
    "DSM": {"write": _ALL_EXCEPT_ACCOUNTING_AND_HR, "delete": _ALL_EXCEPT_ACCOUNTING_AND_HR},
    "ASM": {"write": _ALL_EXCEPT_ACCOUNTING_AND_HR, "delete": _ALL_EXCEPT_ACCOUNTING_AND_HR},
    "ASE": _FIELD_SALES,
    "FSE": _FIELD_SALES,
    "Support Staff": {"write": ["products"], "delete": ["products"]},
    # Accounts & Finance: a separate login that gets ONLY the ledger +
    # collecting payments — nothing else. (Accounts-related Reports stay
    # reachable because Reports is a read-only module — reads are always
    # open, see RoleModulePermission.has_permission.)
    "Administrative": {"write": ["accounting", "payments"], "delete": ["accounting"]},
    # Accountant: income/expense/payments/receivables/payables bookkeeping —
    # the same direct write scope as Administrative (ledger + collecting
    # payments). Sales/purchases/financial-reports visibility is read-only
    # (reads are always open) and company-wide rather than downline-scoped —
    # see the full_roles={"Manager", "Accountant"} overrides on
    # SalesOrderViewSet/ShopViewSet/LedgerEntryViewSet/PaymentViewSet/
    # CashbackTxnViewSet/PayoutViewSet/OfferAccrualViewSet in core/views.py.
    # Deliberately NOT Super Admin — no HR, Settings, or sales-floor writes.
    "Accountant": {"write": ["accounting", "payments"], "delete": ["accounting"]},
    # Warehouse: logs physical stock movement (restock/damage entries, both
    # under the "products" module) and views stock reports/Product &
    # Stock — reads are always open regardless of role (see
    # RoleModulePermission.has_permission), so no extra grant is needed for
    # viewing reports. No delete — write-off/correction stays Manager/
    # DSM/ASM/Support Staff's call, not Warehouse's own.
    "Warehouse": {"write": ["products"], "delete": []},
    # HR & Admin: Employee Directory + Attendance only.
    "HR": {"write": ["hr", "attendance"], "delete": ["hr"]},
}

# ---------------------------------------------------------------------------
# Side-effect capabilities: derived module -> modules whose workflows write it
# ---------------------------------------------------------------------------
DERIVED = {
    "payments": ["sales", "accounting"],
    # The ledger viewset declares module="accounting" (see core/views.py).
    "accounting": ["sales"],
    "products": ["sales"],
    "shops": ["sales", "accounting"],
    "cashback": ["sales", "offers"],
    "offer-accruals": ["sales", "offers"],
    "sales": ["accounting"],
}

# Fields a role may touch when its access is *only* derived.
FIELD_LIMITS = {
    # A sale (or a Confirm-Delivery quantity edit) must keep BOTH the flat
    # `stock` mirror AND whichever of cartons/pieces/extra_pcs is the real
    # bucket for that product in step — the Products & Stock page reads
    # cartons/pieces, not `stock`, so patching `stock` alone (the old
    # behaviour) silently let it drift from what that page shows.
    "products": {"stock", "cartons", "pieces", "extra_pcs"},
    "shops": {"due", "sales30d", "credit"},
    "sales": {"paid", "due", "status"},
}

# Derived access that may create rows (everything else is update-only).
DERIVED_CREATABLE = {"payments", "accounting", "cashback", "offer-accruals"}

# Derived access that may delete rows. Stock, shop balances and posted ledger
# entries never qualify - a sale may post to the books but never unpost.
DERIVED_DELETABLE = {"payments", "cashback", "offer-accruals"}

# Keys that identify a row rather than represent a change to it.
IDENTIFIER_KEYS = {"id", "pk", "sku", "code"}


def _direct(role, action, module):
    """True if the role may deliberately perform `action` on `module`."""
    rules = PERMS.get(role, {}).get(action, [])
    return "*" in rules or module in rules


def _derived(role, module):
    """True if any workflow the role may drive necessarily writes `module`."""
    return any(_direct(role, "write", driver) for driver in DERIVED.get(module, []))


def _fields_within_limits(module, data):
    """For derived writes, confirm the payload only touches whitelisted fields."""
    allowed_fields = FIELD_LIMITS.get(module)
    if allowed_fields is None:
        return True
    if not hasattr(data, "keys"):
        return False
    touched = {k for k in data.keys() if k not in IDENTIFIER_KEYS}
    return touched.issubset(allowed_fields)


def allowed(role, method, module, data=None):
    """Resolve a single request against both matrices. Exposed for tests."""
    if method in SAFE_METHODS:
        return True

    if method == "DELETE":
        if _direct(role, "delete", module):
            return True
        return module in DERIVED_DELETABLE and _derived(role, module)

    # POST / PUT / PATCH
    if _direct(role, "write", module):
        return True
    if not _derived(role, module):
        return False
    if method == "POST" and module not in DERIVED_CREATABLE:
        return False
    return _fields_within_limits(module, data if data is not None else {})


class RoleModulePermission(BasePermission):
    """Enforce the matrices above based on the viewset's `module` attribute."""

    message = "Your role does not permit this action on this module."

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if request.method in SAFE_METHODS:
            return True

        module = getattr(view, "module", None)
        if module is None:
            # No module declared -> superusers only for writes.
            return request.user.is_superuser

        if allowed(request.user.role, request.method, module, request.data):
            return True

        # Give the caller a usable message instead of a bare 403.
        if module in FIELD_LIMITS and _derived(request.user.role, module):
            self.message = (
                "Your role may only change %s on '%s' as a side effect of "
                "another action." % (sorted(FIELD_LIMITS[module]), module)
            )
        return False
