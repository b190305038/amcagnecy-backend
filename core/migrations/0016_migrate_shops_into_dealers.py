"""
Data migration — fold every Shop (Outlet) row into its linked Dealer (or, if
it has none, turn the outlet itself into a brand-new Dealer), then repoint
every free-text "shop name" column elsewhere (SalesOrder.shop, Visit.shop,
Payment.shop, CashbackTxn.shop, Payout.shop, OfferAccrual.shop, ShopReview.shop)
and the one real FK (Target.shop) at the result. This is the data half of
removing Outlet as a separate concept — the schema half (dropping the Shop
table, retargeting Target.shop at Dealer) is the migration right after this
one, which only runs once every reference above is already valid.
"""
from django.db import migrations


def migrate_shops(apps, schema_editor):
    Shop = apps.get_model("core", "Shop")
    Dealer = apps.get_model("core", "Dealer")
    SalesOrder = apps.get_model("core", "SalesOrder")
    Visit = apps.get_model("core", "Visit")
    Payment = apps.get_model("core", "Payment")
    CashbackTxn = apps.get_model("core", "CashbackTxn")
    Payout = apps.get_model("core", "Payout")
    OfferAccrual = apps.get_model("core", "OfferAccrual")
    ShopReview = apps.get_model("core", "ShopReview")
    Target = apps.get_model("core", "Target")

    existing_dealer_codes = set(Dealer.objects.values_list("code", flat=True))
    name_map = {}  # old shop name -> dealer name it now maps to
    code_map = {}  # old shop code -> dealer code it now maps to (for Target.shop_id)

    for shop in Shop.objects.all():
        dealer = Dealer.objects.filter(pk=shop.dealer_id).first() if shop.dealer_id else None
        if dealer is None:
            # No linked dealer — this outlet becomes its own dealer. Keep its
            # own code if nothing else has claimed it yet, else disambiguate.
            code = shop.code if shop.code not in existing_dealer_codes else f"DLR-{shop.code}"
            existing_dealer_codes.add(code)
            dealer = Dealer.objects.create(
                code=code,
                name=shop.name,
                region="",
                area=shop.area,
                territory=shop.territory,
            )

        dealer.category = shop.category or dealer.category
        dealer.zone = shop.zone or dealer.zone
        dealer.district = shop.district or dealer.district
        dealer.thana = shop.thana or dealer.thana
        dealer.owner = shop.owner or dealer.owner
        dealer.credit = shop.credit
        dealer.due = shop.due
        dealer.sales30d = shop.sales30d
        dealer.srEmail = shop.srEmail or dealer.srEmail
        dealer.address = dealer.address or shop.address
        dealer.contact_number = dealer.contact_number or shop.phone
        dealer.area = dealer.area or shop.area
        dealer.territory = dealer.territory or shop.territory
        dealer.save()

        name_map[shop.name] = dealer.name
        code_map[shop.code] = dealer.code

    for old_name, new_name in name_map.items():
        if old_name == new_name:
            continue
        SalesOrder.objects.filter(shop=old_name).update(shop=new_name)
        Visit.objects.filter(shop=old_name).update(shop=new_name)
        Payment.objects.filter(shop=old_name).update(shop=new_name)
        CashbackTxn.objects.filter(shop=old_name).update(shop=new_name)
        Payout.objects.filter(shop=old_name).update(shop=new_name)
        OfferAccrual.objects.filter(shop=old_name).update(shop=new_name)
        ShopReview.objects.filter(shop=old_name).update(shop=new_name)

    for old_code, new_code in code_map.items():
        if old_code == new_code:
            continue
        Target.objects.filter(shop_id=old_code).update(shop_id=new_code)


def noop_reverse(apps, schema_editor):
    # One-directional: there's no principled way to split a merged Dealer
    # back into "the Dealer's own data" vs "what used to be a Shop's data"
    # once they've been combined — restoring from a backup is the real
    # rollback path for this migration, same as reset_live_data.py.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0015_dealer_category_dealer_credit_dealer_district_and_more"),
    ]

    operations = [
        migrations.RunPython(migrate_shops, noop_reverse),
    ]
