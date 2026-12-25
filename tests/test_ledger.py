"""The ledger's promises: prices survive restocks, corrections don't duplicate, receipts reconcile
or say so, receipt lines outrank voice-logged prices, and one store is one store."""

import datetime as dt
import json

import pytest

from foodcore import intel, ledger, schema


def add(cli, **kw):
    return cli("add", "--json", json.dumps(kw)).stdout.strip()


def purchases(con, item_id=None):
    sql = "SELECT * FROM purchases" + (" WHERE itemId = ?" if item_id else "") + " ORDER BY date, createdAt"
    return [dict(r) for r in con.execute(sql, (item_id,) if item_id else ())]


def test_migration_is_idempotent_and_versioned(con):
    assert con.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
    assert schema.migrate(con) == schema.VERSION
    cols = {r[1] for r in con.execute("PRAGMA table_info(items)")}
    assert {"price", "receiptId", "productId", "dept", "cat"} <= cols


def test_cli_add_classifies_and_records_price(cli, con):
    iid = add(cli, name="Fairlife 2% milk", storage="fridge", category="dairy", size="1.5 L", price=6.49)
    it = con.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    assert (it["dept"], it["cat"]) == ("dairy", "dairy.milk") and it["productId"]
    ps = purchases(con, iid)
    assert len(ps) == 1 and ps[0]["price"] == 6.49 and ps[0]["source"] == "item"
    assert ps[0]["dim"] == "volume" and ps[0]["unitPrice"] == pytest.approx(6.49 / 1500, rel=1e-3)


def test_restock_merge_keeps_price_history(cli, con):
    """The bug this ledger exists for: `add` merges a restock into the old row (same matchKey),
    overwriting items.price. The old price must survive in the ledger."""
    con.execute("INSERT INTO receipts (id, date, store, total) VALUES ('r1', '2026-09-28', 'Albertsons #46', 10)")
    con.execute("INSERT INTO receipts (id, date, store, total) VALUES ('r2', '2026-10-21', 'Albertsons #46', 10)")
    con.commit()
    a = add(cli, name="Siggi's skyr", storage="fridge", price=7.49, receiptId="r1")
    b = add(cli, name="Siggi's skyr", storage="fridge", price=7.99, receiptId="r2")
    assert a == b  # merged into one inventory row...
    ps = purchases(con, a)
    assert [p["price"] for p in ps] == [7.49, 7.99]  # ...but both prices are on record
    assert [p["date"] for p in ps] == ["2026-09-28", "2026-10-21"]
    assert ps[0]["storeId"] == ps[1]["storeId"] is not None


def test_correction_on_same_receipt_updates_not_duplicates(cli, con):
    con.execute("INSERT INTO receipts (id, date, store, total) VALUES ('r1', '2026-09-28', 'Albertsons', 10)")
    con.commit()
    iid = add(cli, name="Lemon chicken", storage="fridge", price=8.16, receiptId="r1")
    cli("update", "--id", iid, "--set", json.dumps({"price": 6.02}))
    ps = purchases(con, iid)
    assert len(ps) == 1 and ps[0]["price"] == 6.02


def test_dollar_signs_survive_file_input(cli, con, tmp_path):
    f = tmp_path / "item.json"
    f.write_text(json.dumps({"name": "Lemons", "storage": "fridge", "notes": "$1.78 for two (Albertsons)"}))
    iid = cli("add", "--file", f).stdout.strip()
    assert con.execute("SELECT notes FROM items WHERE id = ?", (iid,)).fetchone()[0].startswith("$1.78")


def _receipt(lines, total, tax=0.0, **kw):
    # dated today: a receipt links to pantry rows logged from the day before to three days after it
    return {"store": "Albertsons Store #12, 2200 W Oak Ave, Springfield, IL 62704", "date": dt.date.today().isoformat(),
            "total": total, "tax": tax, "lines": lines, **kw}


def test_receipt_reconciles_and_links(cli, con, tmp_path):
    iid = add(cli, name="Eggs (dozen)", storage="fridge", category="dairy", price=4.49)  # voice guess
    f = tmp_path / "r.json"
    f.write_text(json.dumps(_receipt([
        {"raw": "PETE & GERRY EGGS", "name": "Pete & Gerry's eggs", "brand": "Pete & Gerry's", "price": 6.99,
         "regular": 7.99, "size": "dozen", "itemId": iid, "code": "81565200214"},
        {"raw": "TACO SEASONING MIX", "name": "Taco seasoning mix", "price": 1.67, "regular": 1.99},
        {"raw": "BLACK BOX CAB SAUV", "name": "Black Box Cabernet Sauvignon", "price": 4.50, "taxed": True},
    ], total=13.54, tax=0.38)))
    rep = json.loads(cli("receipt-add", "--file", f).stdout)
    assert rep["reconciliation"]["ok"] and rep["reconciliation"]["diff"] == 0
    assert rep["corrected"] == [{"itemId": iid, "item": "Eggs (dozen)", "was": 4.49, "now": 6.99}]
    it = con.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    assert it["price"] == 6.99 and it["receiptId"] == rep["receiptId"]
    # the voice guess is superseded, not kept as a second "observation"
    ps = [p for p in purchases(con, iid) if not p["supersededBy"]]
    assert [(p["source"], p["price"]) for p in ps] == [("receipt", 6.99)]
    audit = con.execute("SELECT oldPrice, newPrice FROM item_price_audit WHERE itemId = ?", (iid,)).fetchall()
    assert [tuple(a) for a in audit] == [(4.49, 6.99)]
    # receipt-only lines are in the ledger but NOT in the inventory (a house rule)
    assert con.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM purchases WHERE receiptId = ?", (rep["receiptId"],)).fetchone()[0] == 3


def test_receipt_that_does_not_add_up_is_flagged(cli, con, tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps(_receipt([{"raw": "X", "name": "Hummus", "price": 3.89}], total=20.00, tax=0)))
    r = cli("receipt-add", "--file", f)
    rep = json.loads(r.stdout)
    assert not rep["reconciliation"]["ok"] and rep["reconciliation"]["diff"] == 16.11
    assert "does not reconcile" in r.stderr
    assert con.execute("SELECT reconciled FROM receipts").fetchone()[0] == 0


def test_receipt_needs_prices_and_a_date(cli, tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"store": "Target", "total": 1, "lines": [{"raw": "X", "price": 1}]}))
    assert "needs a date" in cli("receipt-add", "--file", f, ok=False).stderr
    f.write_text(json.dumps(_receipt([{"raw": "X"}], total=1)))
    assert "has no price" in cli("receipt-add", "--file", f, ok=False).stderr


def test_reconciled_receipt_blocks_item_level_double_count(cli, con, tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps(_receipt([{"raw": "HUMMUS", "name": "Hummus", "price": 3.89}], total=3.89, id="rx")))
    cli("receipt-add", "--file", f)
    iid = add(cli, name="Garlic hummus", storage="fridge", price=1.98, receiptId="rx")
    assert purchases(con, iid) == []  # the receipt's lines are the whole truth


def test_autolink_only_when_unambiguous(cli, con, tmp_path):
    a = add(cli, name="Organic cilantro", storage="fridge", category="produce")
    add(cli, name="Kefir (the usual)", storage="fridge", category="dairy")
    add(cli, name="Raspberry kefir", storage="fridge", category="dairy")
    today = con.execute("SELECT substr(createdAt,1,10) FROM items LIMIT 1").fetchone()[0]
    f = tmp_path / "r.json"
    f.write_text(json.dumps(_receipt([
        {"raw": "ORGANIC CILANTRO", "name": "Organic cilantro", "price": 1.69},
        {"raw": "LIFEWAY KEFIR", "name": "Lifeway kefir", "price": 6.99},  # two kefirs: leave it
    ], total=8.68, date=today)))
    rep = json.loads(cli("receipt-add", "--file", f).stdout)
    assert [x["itemId"] for x in rep["autoLinked"]] == [a]
    assert [u["name"] for u in rep["unlinkedLines"]] == ["Lifeway kefir"]


def test_store_spellings_fold_together(con):
    a = ledger.resolve_store(con, "Albertsons Store #12, 2200 W Oak Ave, Springfield, IL 62704")
    b = ledger.resolve_store(con, "Albertsons (Oak & Elm)")
    c = ledger.resolve_store(con, "Target Springfield Westgate, 3200 Westgate Dr, Springfield, IL 62711")
    d = ledger.resolve_store(con, "Sprouts (771 W Oak Ave)")
    assert a == b and len({a, c, d}) == 3
    s = con.execute("SELECT * FROM stores WHERE id = ?", (a,)).fetchone()
    assert (s["chain"], s["storeNumber"], s["postal"]) == ("Albertsons", "12", "62704")


def test_same_code_same_chain_is_one_product(cli, con, tmp_path):
    for i, (date, name) in enumerate([("2026-09-28", "Siggis yogurt"), ("2026-10-21", "Siggi's skyr 1.5 lb tub")]):
        f = tmp_path / f"r{i}.json"
        f.write_text(json.dumps(_receipt([{"raw": "SIGGIS YOGURT", "name": name, "code": "69824800141",
                                           "price": 7.49}], total=7.49, date=date)))
        cli("receipt-add", "--file", f)
    assert con.execute("SELECT COUNT(DISTINCT productId) FROM purchases").fetchone()[0] == 1


def test_brand_split_products_share_a_generic(cli, con, tmp_path):
    f = tmp_path / "r.json"
    f.write_text(json.dumps(_receipt([
        {"raw": "GG EGGS", "name": "Good & Gather eggs", "brand": "Good & Gather", "size": "dozen", "price": 2.69},
        {"raw": "PETE & GERRY EGGS", "name": "Pete & Gerry's eggs", "brand": "Pete & Gerry's", "size": "dozen",
         "price": 6.99}], total=9.68)))
    cli("receipt-add", "--file", f)
    rows = con.execute("SELECT name, generic FROM products WHERE generic = 'eggs'").fetchall()
    assert len(rows) == 2
    book = {p["name"]: p for p in intel.price_book(con)}
    assert book["Pete & Gerry's eggs"]["last"]["unitLabel"] == "egg"
    assert book["Pete & Gerry's eggs"]["last"]["unit"] == pytest.approx(0.58, abs=0.01)


def test_user_category_is_sticky(cli, con):
    iid = add(cli, name="Origin X", storage="pantry")
    pid = con.execute("SELECT productId FROM items WHERE id = ?", (iid,)).fetchone()[0]
    ledger.set_product_category(con, pid, "drinks.coffee")
    cli("sweep")
    assert con.execute("SELECT cat FROM items WHERE id = ?", (iid,)).fetchone()[0] == "drinks.coffee"
    assert con.execute("SELECT catSource FROM products WHERE id = ?", (pid,)).fetchone()[0] == "user"


def test_merge_products_remembers(cli, con):
    a = add(cli, name="Stumptown Holler", storage="cupboard")
    b = add(cli, name="Holler Mountain coffee", storage="cupboard")
    pa, pb = (con.execute("SELECT productId FROM items WHERE id = ?", (x,)).fetchone()[0] for x in (a, b))
    assert pa != pb
    ledger.merge_products(con, pa, pb)
    con.commit()
    cli("sweep")
    assert con.execute("SELECT productId FROM items WHERE id = ?", (b,)).fetchone()[0] == pa


def test_legacy_commands_unchanged(cli, con):
    iid = add(cli, name="Greek yogurt", brand="Fage", storage="fridge", category="dairy", expirationDate="2099-01-02")
    inv = json.loads(cli("inventory").stdout)
    assert [r["id"] for r in inv] == [iid]
    assert json.loads(cli("expiring", "--on", "2099-01-02").stdout)[0]["id"] == iid
    assert json.loads(cli("find", "--q", "fage").stdout)[0]["id"] == iid
    cli("delete", "--id", iid, "--notes", "eaten")
    assert json.loads(cli("inventory").stdout) == []
    assert con.execute("SELECT notes FROM items WHERE id = ?", (iid,)).fetchone()[0] == "eaten"
    res = json.loads(cli("shop-add", "--name", "oat milk").stdout)
    assert res["added"] is True


def test_store_display_names_keep_the_street():
    shown = {t: ledger._store_display(ledger.parse_store(t)) for t in (
        "Corner Co-op, 52 Elm St, Maple Falls, OR 97031", "Albertsons Store #12, 2200 W Oak Ave, Springfield, IL 62704",
        "Vons, 19 Sunset Blvd, Springfield, IL 62704", "Target Westgate (Westgate)", "Aldi, 77 N. Main St, Springfield, IL 62704")}
    assert list(shown.values()) == ["Corner Co-op Elm", "Albertsons Oak Ave", "Vons Sunset", "Target Westgate", "Aldi Main"]


def test_shouting_headers_find_the_same_store(con):
    a = ledger.resolve_store(con, "Fieldstone Market #214, 1180 Harbor Rd, Maple Falls, OR 97031")
    assert ledger.resolve_store(con, "FIELDSTONE MARKET Store #214, 1180 Harbor Rd, Maple Falls, OR 97031") == a
    assert ledger.resolve_store(con, "FIELDSTONE MKT, 1180 HARBOR RD, MAPLE FALLS OR 97031") == a   # same street + ZIP
    b = ledger.resolve_store(con, "NORTHGATE GROCERY STORE #9, 77 Pine St, Maple Falls, OR 97031")
    assert b != a
    row = con.execute("SELECT chain, name FROM stores WHERE id = ?", (b,)).fetchone()
    assert tuple(row) == ("Northgate Grocery", "Northgate Grocery Pine")


def test_an_order_number_is_not_a_store():
    p = ledger.parse_store("Amazon.com WF grocery delivery, order #114-1234567-7654321")
    assert (p["chain"], p["branch"], p["storeNumber"]) == ("Whole Foods", "Delivery", None)
    assert ledger._store_display(p) == "Whole Foods Delivery"
    p = ledger.parse_store("Albertsons delivery, Order No. 88812345")
    assert (p["chain"], p["branch"], p["storeNumber"]) == ("Albertsons", "Delivery", None)
    # a real store number survives
    assert ledger.parse_store("Albertsons Store #12, 2200 W Oak Ave, Springfield, IL 62704")["storeNumber"] == "12"


def test_every_delivery_order_is_one_store(con):
    a = ledger.resolve_store(con, "Amazon.com WF grocery delivery, order #114-1234567-7654321")
    b = ledger.resolve_store(con, "Amazon.com - Whole Foods Market delivery, order #113-7654321-1234567")
    assert a == b == "whole-foods-delivery"


def test_sweep_heals_a_store_named_after_an_order(con):
    out = ledger.import_receipt(con, {"date": "2026-11-23", "store": "Amazon.com WF grocery delivery",
                                      "lines": TJ_LINES})
    old = "amazon-com-wf-grocery-delivery-order-114-1234567-7654321"
    with con:   # the row as an older build made it
        con.execute("UPDATE stores SET id = ?, chain = 'Amazon.com', name = ?, branch = ?, storeNumber = '114'"
                    " WHERE id = ?", (old, "Amazon.com WF grocery delivery, order #114-1234567-7654321",
                                      "WF grocery delivery, order #114-1234567-7654321", out["storeId"]))
        for t in ("receipts", "purchases", "store_aliases"):
            con.execute(f"UPDATE {t} SET storeId = ? WHERE storeId = ?", (old, out["storeId"]))
    ledger.sweep(con)
    rows = con.execute("SELECT id, chain, name, storeNumber FROM stores").fetchall()
    assert [tuple(r) for r in rows] == [("whole-foods-delivery", "Whole Foods", "Whole Foods Delivery", None)]
    for t in ("receipts", "purchases", "store_aliases"):
        assert {r[0] for r in con.execute(f"SELECT storeId FROM {t}")} == {"whole-foods-delivery"}
    assert ledger.resolve_store(con, "Amazon.com WF grocery delivery, order #112-0000000-0000001") == "whole-foods-delivery"


def _listed(con, name, when):
    con.execute("INSERT INTO shopping (id, createdAt, updatedAt, name) VALUES (?, ?, ?, ?)", (name, when, when, name))
    con.commit()


def _open(con):
    return sorted(r[0] for r in con.execute("SELECT name FROM shopping WHERE doneAt IS NULL"))


def test_a_receipt_crosses_off_what_it_bought(con):
    for n in ("some light brown sugar", "Onions", "Spanish rice", "Limes", "Hummus"):
        _listed(con, n, "2026-11-01T09:00:00-07:00")
    out = ledger.import_receipt(con, {"date": "2026-11-02", "store": TJ, "lines": [
        {"raw": "C&H LT BRN SUGAR", "name": "C&H light brown sugar", "price": 3.49},
        {"raw": "GREEN ONIONS", "name": "Green onions", "price": 0.99},      # not onions
        {"raw": "NISHIKI RICE 5LB", "name": "Nishiki premium rice 5 lb", "price": 8.39},   # not Spanish rice
        {"raw": "ORG LIMES", "name": "Organic limes", "price": 1.29}]})
    assert sorted(out["listDone"]) == ["Limes", "some light brown sugar"]
    assert _open(con) == ["Hummus", "Onions", "Spanish rice"]


def test_a_trip_before_it_was_listed_leaves_it_on(con):
    _listed(con, "Limes", "2026-11-05T09:00:00-07:00")
    ledger.import_receipt(con, {"date": "2026-11-02", "store": TJ, "lines": [   # logged late, bought before
        {"raw": "ORG LIMES", "name": "Organic limes", "price": 1.29}]})
    assert _open(con) == ["Limes"]


def test_a_ready_meal_is_not_its_main_ingredient(con):
    for n in ("Chicken", "Fajitas meal", "Kung pao chicken"):
        _listed(con, n, "2026-11-01T09:00:00-07:00")
    out = ledger.import_receipt(con, {"date": "2026-11-02", "store": TJ, "lines": [
        {"raw": "CHKN FAJITAS MEAL", "name": "Chicken fajitas meal", "price": 13.10}]})
    assert out["listDone"] == ["Fajitas meal"]
    assert _open(con) == ["Chicken", "Kung pao chicken"]


def test_a_pantry_add_crosses_it_off_too(cli, con):
    _listed(con, "Hummus", "2026-11-01T09:00:00-07:00")
    cli("add", "--name", "Sabra classic hummus", "--storage", "fridge")
    assert _open(con) == []


def test_a_haul_logged_after_its_receipt_is_not_counted_twice(cli, con):
    out = ledger.import_receipt(con, {"date": "2026-10-31", "store": TJ, "total": 10.49, "lines": [
        {"raw": "MONIN VANILLA", "name": "Monin vanilla syrup", "price": 10.49}]})
    # unpacked three minutes later into a new pantry row carrying the receipt's price
    iid = cli("add", "--json", json.dumps({"name": "Monin vanilla syrup", "storage": "pantry", "price": 10.49,
                                           "purchaseDate": "2026-10-31"})).stdout.strip()
    line = con.execute("SELECT id FROM purchases WHERE receiptId = ?", (out["receiptId"],)).fetchone()[0]
    ledger.link_line(con, line, iid)
    live = con.execute("SELECT source, price FROM purchases WHERE supersededBy IS NULL").fetchall()
    assert [tuple(r) for r in live] == [("receipt", 10.49)]
    # unlinking brings the pantry price back
    ledger.link_line(con, line, None)
    assert con.execute("SELECT COUNT(*) FROM purchases WHERE supersededBy IS NULL").fetchone()[0] == 2


def test_a_restock_at_another_price_stays_its_own_purchase(cli, con):
    out = ledger.import_receipt(con, {"date": "2026-10-31", "store": TJ, "lines": [
        {"raw": "MONIN VANILLA", "name": "Monin vanilla syrup", "price": 10.49}]})
    iid = cli("add", "--json", json.dumps({"name": "Monin vanilla syrup", "storage": "pantry", "price": 11.99,
                                           "purchaseDate": "2026-10-31"})).stdout.strip()
    line = con.execute("SELECT id FROM purchases WHERE receiptId = ?", (out["receiptId"],)).fetchone()[0]
    ledger.link_line(con, line, iid)
    assert con.execute("SELECT COUNT(*) FROM purchases WHERE supersededBy IS NULL").fetchone()[0] == 2


TJ = "Trader Joe's #0512, 2200 West Oak Suite 117, Springfield, IL 62704"
TJ_LINES = [{"raw": "LEMON EACH", "name": "Lemons", "price": 0.49}]


def test_a_store_id_nobody_made_falls_back_to_the_printed_store(con):
    out = ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "storeId": "made-up-by-an-agent",
                                      "lines": TJ_LINES})
    store = con.execute("SELECT * FROM stores WHERE id = ?", (out["storeId"],)).fetchone()
    assert store["chain"] == "Trader Joe's" and store["name"] == "Trader Joe's Oak"
    assert store["address"] == "2200 West Oak" and store["storeNumber"] == "0512"


def test_a_real_store_id_is_still_used(con):
    sid = ledger.resolve_store(con, "Albertsons Store #12, 52 Elm St, Springfield, IL 62704")
    assert ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "storeId": sid, "lines": TJ_LINES})["storeId"] == sid


def test_sweep_repairs_a_receipt_filed_under_a_missing_store(con):
    rid = ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "lines": TJ_LINES})["receiptId"]
    with con:
        con.execute("UPDATE receipts SET storeId = 'gone' WHERE id = ?", (rid,))
        con.execute("UPDATE purchases SET storeId = 'gone' WHERE receiptId = ?", (rid,))
        con.execute("DELETE FROM store_aliases")
        con.execute("DELETE FROM stores")
    ledger.sweep(con)
    name = con.execute("SELECT s.name FROM purchases p JOIN stores s ON s.id = p.storeId WHERE p.receiptId = ?", (rid,)).fetchone()
    assert name["name"] == "Trader Joe's Oak"


def test_a_tax_free_receipt_that_adds_up_reconciles(con):
    out = ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "total": 0.49, "lines": TJ_LINES})
    assert con.execute("SELECT reconciled FROM receipts WHERE id = ?", (out["receiptId"],)).fetchone()[0] == 1


def test_a_tax_free_receipt_that_falls_short_does_not(con):
    out = ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "total": 5.00, "lines": TJ_LINES})
    assert con.execute("SELECT reconciled FROM receipts WHERE id = ?", (out["receiptId"],)).fetchone()[0] == 0


def test_sweep_reconciles_a_tax_free_receipt_recorded_earlier(con):
    rid = ledger.import_receipt(con, {"date": "2026-10-28", "store": TJ, "total": 0.49, "lines": TJ_LINES})["receiptId"]
    with con:
        con.execute("UPDATE receipts SET reconciled = 0 WHERE id = ?", (rid,))
    ledger.sweep(con)
    assert con.execute("SELECT reconciled FROM receipts WHERE id = ?", (rid,)).fetchone()[0] == 1
