"""Lista de pedidos do painel: poucos dados por recarga (cota do banco) e o mesmo conteúdo de antes."""
import uuid
from datetime import datetime, timedelta, timezone

from database import connect
from tests.test_api import app, shop, send, payload  # noqa: F401


def new_order(client, pid):
    r = send(client, "POST", "/api/store/minha-loja/orders", payload(pid, payment="cash"), uuid.uuid4().hex)
    assert r.status_code == 201
    return r.json


def test_list_brings_items_events_driver_and_customer_count(app, shop):  # noqa: F811
    client, pid = shop
    new_order(client, pid)
    new_order(client, pid)
    orders = client.get("/api/admin/orders").json["orders"]
    assert len(orders) == 2
    driver = send(client, "POST", "/api/admin/drivers", {"name": "Entregador Teste"}).json["id"]
    assert send(client, "PATCH", f"/api/admin/orders/{orders[0]['id']}", {"driver_id": driver}).status_code == 200
    assert send(client, "PATCH", f"/api/admin/orders/{orders[0]['id']}", {"status": "preparing"}).status_code == 200
    listed = {o["id"]: o for o in client.get("/api/admin/orders?status=active").json["orders"]}
    first, second = listed[orders[0]["id"]], listed[orders[1]["id"]]
    assert first["driver_name"] == "Entregador Teste" and second["driver_name"] == ""
    assert [i["name"] for i in first["items"]] == ["Burger"] and first["items"][0]["extras"][0]["name"] == "Bacon"
    assert [e["status"] for e in first["events"]][-1] == "preparing" and len(first["events"]) > len(second["events"])
    assert first["customer_orders"] == 2 and second["customer_orders"] == 2


def test_default_list_skips_old_finished_orders(app, shop):  # noqa: F811
    client, pid = shop
    old = new_order(client, pid)
    oid = client.get("/api/admin/orders").json["orders"][0]["id"]
    assert send(client, "PATCH", f"/api/admin/orders/{oid}", {"status": "cancelled"}).status_code == 200
    conn = connect(app.config)
    conn.execute("UPDATE orders SET created_at=? WHERE id=?",
                 ((datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds"), oid))
    conn.close()
    new_order(client, pid)
    default = [o["number"] for o in client.get("/api/admin/orders").json["orders"]]
    assert old["number"] not in default and len(default) == 1
    assert [o["number"] for o in client.get("/api/admin/orders?status=cancelled").json["orders"]] == [old["number"]]
