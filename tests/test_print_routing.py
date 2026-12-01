"""Várias impressoras: o pedido sai dividido, cada impressora só com a parte dela."""
import time
import uuid

import pytest

from database import connect
from print_agent import MAX_PRINTERS, clean_printers, route_order, routed_tickets, setup_warnings
from tests.test_api import app, shop, send, payload  # noqa: F401

# ---------- divisão do pedido (sem servidor) ----------
CATEGORY = {1: "Lanches", 2: "Pizzas", 3: "Pastéis", 4: "Bebidas"}


def items():
    return [{"product_id": 1, "name": "X-Burger", "quantity": 2, "unit_price": 2500, "extras": [], "notes": ""},
            {"product_id": 2, "name": "Pizza Calabresa", "quantity": 1, "unit_price": 5000, "extras": [], "notes": ""},
            {"product_id": 3, "name": "Pastel de Carne", "quantity": 3, "unit_price": 900, "extras": [], "notes": ""},
            {"product_id": 4, "name": "Coca 2L", "quantity": 1, "unit_price": 1200, "extras": [], "notes": ""}]


def section_of(item):
    return CATEGORY.get(item["product_id"], "")


def loja():
    return clean_printers([
        {"name": "EPSON TM-T20 Caixa", "label": "Caixa", "caixa": True, "entregador": True, "modes": ["entrega"]},
        {"name": "ELGIN i9 Lanches", "label": "Lanches", "cozinha": True, "sections": ["lanches"]},
        {"name": "ELGIN i9 Pizza", "label": "Pizza", "cozinha": True, "sections": ["Pizzas"]},
        {"name": "MP-4200 Pastel", "label": "Pastel", "cozinha": True, "sections": ["Pastéis"], "paper": 58},
        {"name": "Bematech Entregador", "label": "Entregador", "entregador": True, "on": False},
        {"name": "Daruma Balcao", "label": "Retirada", "caixa": True, "modes": ["retirada"]},
    ])


def view(route):
    return [[r["printer"]["label"], r["via"], *[i["name"] for i in r.get("items", [])]] for r in route]


def test_pedido_com_lanche_pizza_pastel_e_bebida_sai_dividido():
    route = route_order("entrega", items(), loja(), section_of)
    assert view(route) == [["Caixa", "caixa"], ["Caixa", "entregador"], ["Lanches", "cozinha", "X-Burger"],
                           ["Pizza", "cozinha", "Pizza Calabresa"], ["Pastel", "cozinha", "Pastel de Carne"], ["Caixa", "cozinha", "Coca 2L"]]
    assert route[-1]["label"] == "Outros itens", "a bebida, sem impressora de preparo, sai como OUTROS ITENS no caixa"
    pizza = next(r for r in route if r["printer"]["label"] == "Pizza")
    assert pizza["also"] == ["Lanches (2)", "Pastel (3)", "Outros itens (1)"]


def test_retirada_sem_entregador_e_so_nas_impressoras_de_retirada():
    assert view(route_order("retirada", items(), loja(), section_of)) == [
        ["Lanches", "cozinha", "X-Burger"], ["Pizza", "cozinha", "Pizza Calabresa"], ["Pastel", "cozinha", "Pastel de Carne"],
        ["Retirada", "caixa"], ["Retirada", "cozinha", "Coca 2L"]]


def test_doze_impressoras_uma_por_categoria_e_desligada_nao_imprime():
    names = [f"Setor {n}" for n in range(1, 13)]
    printers = clean_printers([{"name": "Caixa", "caixa": True}] + [
        {"name": f"Impressora {n}", "label": s, "cozinha": True, "sections": [s], "on": n != 12} for n, s in enumerate(names, 1)])
    assert len(printers) == 13
    big = [{"product_id": n, "name": f"Item {n}", "quantity": 1, "section": s} for n, s in enumerate(names, 1)]
    route = route_order("entrega", big, printers, lambda i: i["section"])
    own = [r for r in route if r["via"] == "cozinha" and not r.get("others")]
    assert len(own) == 11 and all([i["section"] for i in r["items"]] == [r["printer"]["label"]] for r in own)
    assert [i["name"] for i in next(r for r in route if r.get("others"))["items"]] == ["Item 12"]


def test_lista_conferida_e_avisos():
    with pytest.raises(ValueError, match="nome"):
        clean_printers([{"name": ""}])
    with pytest.raises(ValueError, match="duas vezes"):
        clean_printers([{"name": "A"}, {"name": "a"}])
    with pytest.raises(ValueError, match="até 30"):
        clean_printers([{"name": f"P{n}"} for n in range(MAX_PRINTERS + 1)])
    p = clean_printers([{"name": "X\x00Y", "paper": 58, "modes": ["retirada", "outra"], "sections": ["Pizzas", "pizzas", " "]}])[0]
    assert (p["name"], p["label"], p["paper"], p["modes"], p["sections"], p["on"]) == ("XY", "XY", 58, ["retirada"], ["Pizzas"], True)
    warnings = setup_warnings(loja(), ["Lanches", "Pizzas", "Pastéis", "Bebidas"])
    assert any("Bebidas" in w and "OUTROS ITENS" in w for w in warnings)
    assert any("caixa" in w for w in setup_warnings(clean_printers([{"name": "C", "cozinha": True}])))
    assert setup_warnings(clean_printers([{"name": "C", "caixa": True, "on": False}])) == ["Nenhuma impressora ligada: os pedidos não vão sair no papel."]


def test_cada_notinha_com_a_impressora_o_papel_e_so_os_itens_dela():
    order = {"mode": "delivery", "source": "", "number": 7, "local_created": "01/12 12:00", "customer": "Ana", "phone": "11999990000",
             "zone": "Centro", "address": "Rua A, 1", "items": items(), "notes": "", "subtotal": 12400, "delivery_fee": 500, "discount": 0,
             "total": 12900, "paid_amount": 0, "due": 12900, "payment": "cash", "paid": 0, "change_for": 15000}
    tickets = routed_tickets(order, {"name": "Pastelaria"}, loja(), section_of, "01/12/2026 12:00")
    assert [(t["printer"], t["via"], t["cols"]) for t in tickets] == [
        ("EPSON TM-T20 Caixa", "cliente", 42), ("EPSON TM-T20 Caixa", "motoboy", 42), ("ELGIN i9 Lanches", "cozinha", 42),
        ("ELGIN i9 Pizza", "cozinha", 42), ("MP-4200 Pastel", "cozinha", 32), ("EPSON TM-T20 Caixa", "cozinha", 42)]
    text = ["\n".join(line["t"] for line in t["lines"]) for t in tickets]
    assert "1 x PIZZA CALABRESA" in text[3] and "X-BURGER" not in text[3] and "Também tem: Lanches (2)" in text[3]
    assert "OUTROS ITENS" in text[5] and "COCA 2L" in text[5]
    assert all(name in text[0] for name in ("X-Burger", "Pizza Calabresa", "Coca 2L")), "a via do caixa é completa"
    assert "COBRAR R$ 129,00" in text[1] and "Levar troco: R$ 21,00" in text[1]
    for t in tickets:
        assert all(len(line["t"]) <= t["cols"] for line in t["lines"] if not line["s"])


# ---------- servidor + agente versão 2 ----------
def agent_key(client):
    r = send(client, "POST", "/api/admin/integrations/keys", {"name": "Agente de impressão", "scopes": ["print:jobs"]})
    assert r.status_code == 201
    return {"Authorization": "Bearer " + r.json["token"]}


def menu(client):
    """Lanches, Pizzas, Pastéis e Bebidas, um produto em cada."""
    ids = {}
    for name, price in (("Lanches", 2500), ("Pizzas", 5000), ("Pastéis", 900), ("Bebidas", 1200)):
        cid = send(client, "POST", "/api/admin/categories", {"name": name, "position": len(ids) + 5}).json["id"]
        r = send(client, "POST", "/api/admin/products", {"name": {"Lanches": "X-Burger", "Pizzas": "Pizza Calabresa", "Pastéis": "Pastel de Carne", "Bebidas": "Coca 2L"}[name],
                                                        "description": "Teste", "price": price, "stock": 50, "category_id": cid, "extras": [], "active": True})
        assert r.status_code == 201, r.json
        ids[name] = r.json["id"]
    return ids


def order_of(client, ids, mode="delivery"):
    value = payload(0, mode=mode, payment="cash")
    value["items"] = [{"product_id": ids[n], "quantity": q, "option_ids": [], "notes": "Sem cebola" if n == "Lanches" else ""}
                      for n, q in (("Lanches", 2), ("Pizzas", 1), ("Pastéis", 3), ("Bebidas", 1))]
    if mode != "delivery":
        value.pop("address", None)
    r = send(client, "POST", "/api/store/minha-loja/orders", value, uuid.uuid4().hex)
    assert r.status_code == 201, r.json
    return r.json


def accept_all(app):  # noqa: F811
    conn = connect(app.config)
    conn.execute("UPDATE stores SET auto_accept=1")
    conn.close()


def found(n):
    return [{"name": "EPSON Caixa" if i == 0 else f"ELGIN i9 ({i})", "driver": "Generic / Text Only", "port": f"USB00{i}",
             "thermal": True, "paper": 58 if i == 3 else 80} for i in range(n)]


SETUP = [{"name": "EPSON Caixa", "label": "Caixa", "caixa": True, "entregador": True},
         {"name": "ELGIN i9 (1)", "label": "Lanches", "cozinha": True, "sections": ["Lanches"]},
         {"name": "ELGIN i9 (2)", "label": "Pizza", "cozinha": True, "sections": ["pizzas"]},
         {"name": "ELGIN i9 (3)", "label": "Pastel", "cozinha": True, "sections": ["Pastéis"], "paper": 58},
         {"name": "ELGIN i9 (4)", "label": "Desligada", "caixa": True, "on": False}]


def test_painel_lista_doze_impressoras_e_salva_o_que_cada_uma_imprime(app, shop):  # noqa: F811
    client, _ = shop
    key, agent = agent_key(client), app.test_client()
    assert agent.post("/api/v1/print/hello", headers=key, json={"counter": "EPSON Caixa", "version": "2", "printers": found(12)}).status_code == 200
    view_ = client.get("/api/admin/print-setup").json
    assert view_["agent"]["version"] == "2" and len(view_["agent"]["printers"]) == 12 and view_["agent"]["printers"][3]["paper"] == 58
    assert view_["setup"] == {"printers": [], "revision": 0, "updated_at": None} and view_["max"] == 30
    saved = send(client, "POST", "/api/admin/print-setup", {"printers": SETUP, "revision": 0})
    assert saved.status_code == 200 and saved.json["revision"] == 1 and saved.json["printers"][3]["paper"] == 58
    assert send(client, "POST", "/api/admin/print-setup", {"printers": SETUP, "revision": 0}).status_code == 409
    assert send(client, "POST", "/api/admin/print-setup", {"printers": [{"name": ""}], "revision": 1}).status_code == 422
    assert len(client.get("/api/admin/print-setup").json["setup"]["printers"]) == 5
    assert app.test_client().get("/api/admin/print-setup").status_code == 401


def test_agente_v2_pedido_aceito_sai_dividido_e_o_antigo_continua_igual(app, shop):  # noqa: F811
    client, _ = shop
    ids = menu(client)
    accept_all(app)
    key, agent = agent_key(client), app.test_client()
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json == {"jobs": [], "scan": False}
    assert send(client, "POST", "/api/admin/print-setup", {"printers": SETUP, "revision": 0}).status_code == 200
    created = order_of(client, ids)
    r = agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key)
    assert r.status_code == 200 and not any(ord(ch) > 126 for ch in r.get_data(as_text=True)), "acentos vão como \\uXXXX"
    jobs = r.json["jobs"]
    assert [j["number"] for j in jobs] == [created["number"]]
    job = jobs[0]
    assert job["done"] == f"/api/v1/print/jobs/{job['id']}/done"
    assert [(t["printer"], t["via"], t["cols"]) for t in job["tickets"]] == [
        ("EPSON Caixa", "cliente", 42), ("EPSON Caixa", "motoboy", 42), ("ELGIN i9 (1)", "cozinha", 42),
        ("ELGIN i9 (2)", "cozinha", 42), ("ELGIN i9 (3)", "cozinha", 32), ("EPSON Caixa", "cozinha", 42)]
    text = ["\n".join(line["t"] for line in t["lines"]) for t in job["tickets"]]
    assert "2 x X-BURGER" in text[2] and "Sem cebola" in text[2] and "PIZZA" not in text[2].split("\n", 2)[2]
    assert "1 x PIZZA CALABRESA" in text[3] and "X-BURGER" not in text[3]
    assert "3 x PASTEL DE CARNE" in text[4] and "OUTROS ITENS" in text[5] and "COCA 2L" in text[5]
    assert "ENTREGA (MOTOBOY)" in text[1] and "COBRAR" in text[1]
    # O agente antigo (sem v=2) segue com a notinha do cliente e a da cozinha de sempre.
    old = agent.get("/api/v1/print/jobs?cols=42", headers=key).json["jobs"][0]
    assert set(old) == {"id", "number", "counter", "kitchen"} and any("(COZINHA)" in line["t"] for line in old["kitchen"])
    assert agent.post(job["done"], headers=key).status_code == 200
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["jobs"] == []


def test_agente_v2_sem_impressoras_escolhidas_imprime_como_antes(app, shop):  # noqa: F811
    client, pid = shop
    accept_all(app)
    key, agent = agent_key(client), app.test_client()
    agent.post("/api/v1/print/hello", headers=key, json={"counter": "MP-4200", "kitchen": "ELGIN i9", "kitchen_copy": True, "version": "2", "printers": found(2)})
    send(client, "POST", "/api/store/minha-loja/orders", payload(pid, payment="cash"), uuid.uuid4().hex)
    job = agent.get("/api/v1/print/jobs?v=2&cols=32", headers=key).json["jobs"]
    assert len(job) == 1 and [(t["via"], t["printer"], t["cols"]) for t in job[0]["tickets"]] == [("cliente", "", 32), ("cozinha", "ELGIN i9", 32)]


def test_hello_antes_da_primeira_busca_nao_imprime_pedidos_antigos(app, shop):  # noqa: F811
    client, pid = shop
    accept_all(app)
    send(client, "POST", "/api/store/minha-loja/orders", payload(pid, payment="cash"), uuid.uuid4().hex)
    key, agent = agent_key(client), app.test_client()
    agent.post("/api/v1/print/hello", headers=key, json={"counter": "MP-4200", "version": "2", "printers": found(1)})
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["jobs"] == []


def test_teste_de_impressora_pedido_de_teste_dividido_previa_e_procurar(app, shop):  # noqa: F811
    client, _ = shop
    menu(client)
    assert send(client, "POST", "/api/admin/print-setup/test", {"printer": "EPSON Caixa", "printers": SETUP}).status_code == 409
    key, agent = agent_key(client), app.test_client()
    agent.post("/api/v1/print/hello", headers=key, json={"counter": "EPSON Caixa", "version": "2", "printers": found(4)})
    one = send(client, "POST", "/api/admin/print-setup/test", {"printer": "ELGIN i9 (2)", "printers": SETUP})
    assert one.status_code == 200 and one.json["active"] is True and one.json["updated"] is True
    sample = send(client, "POST", "/api/admin/print-setup/test", {"printers": SETUP, "mode": "retirada"})
    assert sample.status_code == 200
    assert [(t["printer"], t["via"]) for t in sample.json["tickets"]] == [
        ("EPSON Caixa", "cliente"), ("ELGIN i9 (1)", "cozinha"), ("ELGIN i9 (2)", "cozinha"), ("ELGIN i9 (3)", "cozinha"), ("EPSON Caixa", "cozinha")]
    preview = send(client, "POST", "/api/admin/print-setup/preview", {"printers": SETUP, "mode": "entrega"}).json
    assert [p["printer"] for p in preview["plan"]][:3] == ["Caixa", "Caixa", "Lanches"] and preview["plan"][2]["items"] == ["2x X-Burger"]
    assert any(p["others"] for p in preview["plan"]), "categorias sem impressora aparecem como OUTROS ITENS"
    jobs = agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["jobs"]
    assert [j["number"] for j in jobs] == ["TESTE", "TESTE"]
    assert [t["printer"] for t in jobs[0]["tickets"]] == ["ELGIN i9 (2)"] and "preparo: pizzas" in "\n".join(line["t"] for line in jobs[0]["tickets"][0]["lines"])
    assert all(t["lines"][0]["t"] == "*** PEDIDO DE TESTE ***" for t in jobs[1]["tickets"]), "ninguém prepara o pedido de teste"
    for job in jobs:
        assert agent.post(job["done"], headers=key).status_code == 200
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["jobs"] == []
    assert send(client, "POST", "/api/admin/print-setup/scan", {}).status_code == 200
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["scan"] is True
    assert client.get("/api/admin/print-setup").json["scanning"] is True
    time.sleep(1.1)
    agent.post("/api/v1/print/hello", headers=key, json={"counter": "EPSON Caixa", "version": "2", "printers": found(5)})
    assert agent.get("/api/v1/print/jobs?v=2&cols=42", headers=key).json["scan"] is False
    after = client.get("/api/admin/print-setup").json
    assert after["scanning"] is False and len(after["agent"]["printers"]) == 5
