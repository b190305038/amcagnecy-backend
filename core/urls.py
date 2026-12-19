from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    public_invoice,
    product_sales_report,
    AccountHeadViewSet,
    AreaViewSet,
    AttendanceViewSet,
    BrandViewSet,
    CashbackTxnViewSet,
    CompanySettingsViewSet,
    DamageRecordViewSet,
    DealerViewSet,
    EmployeePunishmentViewSet,
    EmployeeRewardViewSet,
    EmployeeViewSet,
    ExpenseHeadViewSet,
    LedgerEntryViewSet,
    OfferAccrualViewSet,
    OfferViewSet,
    PaymentViewSet,
    PayoutViewSet,
    ProductCategoryViewSet,
    ProductSegmentViewSet,
    ProductViewSet,
    PromotionHistoryViewSet,
    RegionViewSet,
    SalesOrderViewSet,
    DigitalSignatureViewSet,
    SalesmanViewSet,
    ShopCategoryViewSet,
    ShopReviewViewSet,
    StockEntryViewSet,
    TargetViewSet,
    TerritoryViewSet,
    UnitViewSet,
)

router = DefaultRouter()
# Endpoint names align with the frontend COLLECTIONS keys in src/lib/store.ts
router.register("products", ProductViewSet)
router.register("dealers", DealerViewSet)
# "shops" is the SAME ViewSet/table as "dealers" — Outlet was merged into
# Dealer, there's no separate Shop model anymore (see migration
# 0017_remove_shop_retarget_target). Kept as a second route, not removed
# outright, so every frontend call still hitting /api/shops/ keeps working
# without having to track down and update every one of them.
router.register("shops", DealerViewSet, basename="shops")
router.register("sales", SalesOrderViewSet)
router.register("signatures", DigitalSignatureViewSet)
router.register("offers", OfferViewSet)
router.register("offer-accruals", OfferAccrualViewSet)
router.register("salesmen", SalesmanViewSet)
router.register("attendance", AttendanceViewSet)
router.register("ledger", LedgerEntryViewSet)
router.register("payments", PaymentViewSet)
router.register("payouts", PayoutViewSet)
router.register("cashback-txns", CashbackTxnViewSet)
router.register("shop-reviews", ShopReviewViewSet)
router.register("targets", TargetViewSet)
router.register("damage-records", DamageRecordViewSet)
router.register("stock-entries", StockEntryViewSet)

# HR Module
router.register("employees", EmployeeViewSet)
router.register("promotion-histories", PromotionHistoryViewSet)
router.register("employee-rewards", EmployeeRewardViewSet)
router.register("employee-punishments", EmployeePunishmentViewSet)

# Settings / master data (Super Admin writes, everyone reads)
router.register("brands", BrandViewSet)
router.register("units", UnitViewSet)
router.register("product-categories", ProductCategoryViewSet)
router.register("product-segments", ProductSegmentViewSet)
router.register("account-heads", AccountHeadViewSet)
router.register("expense-heads", ExpenseHeadViewSet)
router.register("shop-categories", ShopCategoryViewSet)
router.register("regions", RegionViewSet)
router.register("areas", AreaViewSet)
router.register("territories", TerritoryViewSet)
router.register("company", CompanySettingsViewSet, basename="company")

urlpatterns = [
    # Unauthenticated, token-gated invoice read — the target of the printed QR.
    path("public/invoice/<str:invoice_id>/", public_invoice, name="public-invoice"),
    path("reports/product-sales/", product_sales_report, name="product-sales-report"),
    *router.urls,
]
