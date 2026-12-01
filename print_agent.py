"""Agente de impressão do Windows: busca pedidos aceitos e devolve as notinhas em texto.

O agente roda no computador da loja (PowerShell, sem navegador) e imprime direto na impressora
escolhida pelo nome. Usa uma chave de integração com a permissão print:jobs. O controle do que já
saiu fica em platform_settings (sem tabela nova): o primeiro contato marca o que já existia, para
não imprimir pedidos antigos ao instalar.

Várias impressoras (agente versão 2): o agente conta ao servidor as impressoras que o computador
tem; o lojista escolhe no painel o que cada uma imprime (via do caixa, comanda de preparo de todas
ou só algumas categorias do cardápio, via do entregador) e para quais pedidos (entrega, retirada).
Um pedido com itens de categorias diferentes sai dividido, uma comanda por setor, e cada notinha já
vem com o nome da impressora certa. Sem nada escolhido, tudo sai na impressora principal como antes.
A lista fica em platform_settings (print.setup.<loja>) e os testes do painel em print.tests.<loja>.
"""
import json
import re
import textwrap
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from flask import abort, g, jsonify, request

from operations import receipt_state

PAY = {"cash": "Dinheiro", "card": "Cartão na entrega/retirada", "pix": "Pix para a loja", "pix_online": "Pix online",
       "card_online": "Cartão online", "credit": "Fiado autorizado"}
WINDOW_HOURS = 6
KEEP = 400
MAX_PRINTERS = 30
MODES = ("entrega", "retirada")
TEST_SECONDS = 600


def money(cents):
    return ("R$ %.2f" % ((cents or 0) / 100)).replace(".", ",")


def phone_text(value):
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if digits.startswith("55") and len(digits) in (12, 13):
        digits = digits[2:]
    if len(digits) == 11:
        return f"({digits[:2]}) {digits[2:7]}-{digits[7:]}"
    if len(digits) == 10:
        return f"({digits[:2]}) {digits[2:6]}-{digits[6:]}"
    return str(value or "")


def kind_of(order):
    if order.get("source") == "counter" and order["mode"] != "delivery":
        return "BALCÃO"
    return "DELIVERY - ENTREGA" if order["mode"] == "delivery" else "DELIVERY - RETIRADA BALCÃO"


def grouped(extras):
    """Escolhas "Grupo: opção" agrupadas pelo grupo, sem o "(até N)"; o resto fica solto."""
    groups, loose = [], []
    for extra in extras:
        name = str(extra.get("name") or "")
        if ": " in name:
            title, option = name.split(": ", 1)
            title = title.split(" (")[0].strip()
            group = next((g_ for g_ in groups if g_[0] == title), None)
            if not group:
                group = (title, [])
                groups.append(group)
            same = next((o for o in group[1] if o[0] == option), None)
            if same:
                same[1] += 1
            else:
                group[1].append([option, 1])
        else:
            same = next((o for o in loose if o[0] == name), None)
            if same:
                same[1] += 1
            else:
                loose.append([name, 1])
    return groups, loose


class Ticket:
    def __init__(self, cols):
        self.cols, self.lines = cols, []

    def add(self, text="", bold=False, center=False, big=False):
        width = max(12, int(self.cols / 1.4)) if big else self.cols
        for part in textwrap.wrap(str(text), width) or [""]:
            self.lines.append({"t": part, "b": bold or big, "c": center, "s": big})

    def pair(self, left, right, bold=False):
        room = self.cols - len(right) - 1
        parts = textwrap.wrap(str(left), max(8, room)) or [""]
        for part in parts[:-1]:
            self.lines.append({"t": part, "b": bold, "c": False, "s": False})
        self.lines.append({"t": parts[-1].ljust(room) + " " + right, "b": bold, "c": False, "s": False})

    def rule(self, char="-"):
        self.lines.append({"t": char * self.cols, "b": False, "c": False, "s": False})

    def choices(self, extras):
        groups, loose = grouped(extras)
        for title, options in groups:
            self.add(" " + title, bold=True)
            for option, n in options:
                self.add(f"   {n} x {option}")
        for name, n in loose:
            self.add(f"   + {str(n) + ' x ' if n > 1 else ''}{name}")


def counter_ticket(order, store, cols, printed):
    t = Ticket(cols)
    t.add(kind_of(order), center=True, big=True)
    t.add(store["name"].upper(), bold=True, center=True)
    t.add(f"Pedido Nº: {order['number']} - {order['local_created']}", bold=True)
    t.add(f"{order['customer']} {phone_text(order['phone'])}", bold=True)
    if order.get("customer_orders"):
        t.add(f"{order['customer_orders']} pedido{'s' if order['customer_orders'] != 1 else ''}", bold=True)
    if order.get("scheduled_label"):
        t.add("AGENDADO: " + order["scheduled_label"], bold=True)
    if order["mode"] == "delivery":
        t.rule()
        t.add("ENTREGA" + (" - " + order["zone"] if order.get("zone") else ""), bold=True)
        t.add(order["address"], bold=True)
    t.rule("=")
    t.pair("PRODUTO", "VENDA", bold=True)
    t.rule("=")
    for item in order["items"]:
        t.pair(item["name"], money(item["unit_price"] * item["quantity"]), bold=True)
        t.add(f"{item['quantity']}x UN {money(item['unit_price'])}")
        t.choices(item["extras"])
        if item.get("notes"):
            t.add("   OBS: " + item["notes"], bold=True)
        t.rule()
    if order.get("notes"):
        t.add("OBS. DO PEDIDO: " + order["notes"], bold=True)
        t.rule()
    t.pair("Produtos", money(order["subtotal"]))
    if order["delivery_fee"]:
        t.pair("Entrega", money(order["delivery_fee"]))
    if order["discount"]:
        t.pair("Desconto", "- " + money(order["discount"]))
    t.rule("=")
    t.pair("Valor total", money(order["total"]), bold=True)
    t.pair("Valor pago", money(order["paid_amount"]))
    t.pair("Cobrar do cliente", money(order["due"]), bold=True)
    t.rule()
    pay = PAY.get(order["payment"], order["payment"]) + (" - JÁ PAGO" if order["paid"] else "")
    t.add(pay, bold=True, center=True)
    if order.get("change_for") and not order["paid"]:
        t.add(f"Troco para {money(order['change_for'])} (levar {money(max(0, order['change_for'] - order['due']))})", bold=True, center=True)
    t.rule()
    t.add(printed, center=True)
    t.add("SeuComércioAqui - documento não fiscal", center=True)
    return t.lines


def kitchen_ticket(order, cols, printed, label="", also=()):
    """Comanda de preparo. Com várias impressoras leva o nome do setor (PIZZA, LANCHES...), só os
    itens dele e o aviso do que mais o pedido tem nos outros setores."""
    t = Ticket(cols)
    if label:
        t.add(kind_of(order), center=True, bold=True)
        t.add(str(label).upper(), center=True, big=True)
    else:
        t.add(kind_of(order) + " (COZINHA)", center=True, big=True)
    t.add(order["customer"], center=True, big=True)
    t.add(f"Pedido Nº: {order['number']}", center=True, big=True)
    t.add("Impresso: " + printed, center=True, bold=True)
    if order.get("scheduled_label"):
        t.add("AGENDADO: " + order["scheduled_label"], bold=True, center=True)
    t.rule()
    for item in order["items"]:
        t.add(f"{item['quantity']} x {item['name'].upper()}", big=True)
        t.choices(item["extras"])
        if item.get("notes"):
            t.add("   OBS: " + item["notes"], bold=True)
    if order.get("notes"):
        t.rule()
        t.add("OBS. DO PEDIDO: " + order["notes"], bold=True)
    t.rule()
    if also:
        t.add("Também tem: " + ", ".join(also), bold=True)
        t.rule()
    return t.lines


def driver_ticket(order, store, cols, printed):
    """Via do entregador: endereço em letra grande e quanto cobrar, com o troco."""
    t = Ticket(cols)
    count = sum(int(i.get("quantity") or 0) for i in order["items"])
    t.add("ENTREGA (MOTOBOY)", center=True, big=True)
    t.add(f"Pedido Nº: {order['number']}", center=True, big=True)
    t.add(store["name"].upper(), bold=True, center=True)
    t.rule()
    t.add(order["customer"], big=True)
    if order.get("phone") and order["phone"] != "00000000000":
        t.add("Tel.: " + phone_text(order["phone"]), bold=True)
    t.add(order.get("address") or "", big=True)
    if order.get("zone"):
        t.add("Região: " + order["zone"], bold=True)
    t.rule()
    if not order["due"]:
        t.add("JÁ PAGO - NÃO COBRAR", center=True, big=True)
    else:
        t.add("COBRAR " + money(order["due"]), center=True, big=True)
        t.add(PAY.get(order["payment"], order["payment"]), bold=True, center=True)
        if order.get("change_for"):
            t.add(f"Levar troco: {money(max(0, order['change_for'] - order['due']))} (paga com {money(order['change_for'])})", bold=True, center=True)
    t.rule()
    t.add(f"{count} {'item' if count == 1 else 'itens'} • Impresso {printed}", center=True)
    return t.lines


# ---------- várias impressoras: a lista do lojista e a divisão do pedido ----------
def _text(value, size):
    return re.sub(r"[\x00-\x1f\x7f]", "", str(value if value is not None else "")).strip()[:size]


def section_key(value):
    return _text(value, 60).casefold()


def cols_of(printer):
    """Bobina de 58 mm = 32 letras por linha; 80 mm = 42."""
    return 32 if printer.get("paper") == 58 else 42


def clean_printers(items):
    """Confere e arruma a lista que vem do painel. ValueError traz a frase para o lojista."""
    if not isinstance(items, list):
        raise ValueError("Lista de impressoras inválida.")
    if len(items) > MAX_PRINTERS:
        raise ValueError(f"Dá para cadastrar até {MAX_PRINTERS} impressoras.")
    seen, ids, out = set(), set(), []
    for index, raw in enumerate(items):
        p = raw if isinstance(raw, dict) else {}
        name = _text(p.get("name"), 120)
        if not name:
            raise ValueError("Toda impressora precisa do nome que aparece no Windows.")
        if name.casefold() in seen:
            raise ValueError(f'A impressora "{name}" apareceu duas vezes.')
        seen.add(name.casefold())
        pid = str(p.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", pid):
            pid = f"p{index + 1}"
        while pid in ids:
            pid += "x"
        ids.add(pid)
        sections = {}
        for value in p.get("sections") if isinstance(p.get("sections"), list) else []:
            section = _text(value, 60)
            if section and section_key(section) not in sections:
                sections[section_key(section)] = section
        modes = p.get("modes")
        out.append({"id": pid, "name": name, "label": _text(p.get("label"), 40) or name, "on": p.get("on") is not False,
                    "paper": 58 if p.get("paper") == 58 else 80, "caixa": bool(p.get("caixa")), "cozinha": bool(p.get("cozinha")),
                    "entregador": bool(p.get("entregador")), "sections": list(sections.values())[:100],
                    "modes": [m for m in MODES if m in modes] if isinstance(modes, list) else list(MODES)})
    return out


def order_mode(order):
    return "entrega" if order.get("mode") == "delivery" else "retirada"


def route_order(mode, items, printers, section_of):
    """Divide o pedido entre as impressoras ligadas. Volta, na ordem das impressoras, uma lista de
    {printer, via ('caixa' | 'cozinha' | 'entregador'), items?, label?, others?, also?}. Itens de
    categoria sem impressora de preparo saem numa comanda OUTROS ITENS na impressora do caixa."""
    active = [p for p in printers or [] if p["on"] and mode in p["modes"] and (p["caixa"] or p["cozinha"] or p["entregador"])]
    out, covered, production = [], set(), False
    for p in active:
        if p["caixa"]:
            out.append({"printer": p, "via": "caixa"})
        if p["cozinha"]:
            production = True
            keys = {section_key(s) for s in p["sections"]}
            mine = [i for i in items if section_key(section_of(i)) in keys] if keys else list(items)
            covered.update(id(i) for i in mine)
            if mine:
                out.append({"printer": p, "via": "cozinha", "items": mine, "label": p["label"], "all": not keys})
        if p["entregador"] and mode == "entrega":
            out.append({"printer": p, "via": "entregador"})
    rest = [i for i in items if id(i) not in covered]
    if production and rest:
        target = next((p for p in active if p["caixa"]), None) or next(p for p in active if p["cozinha"])
        out.append({"printer": target, "via": "cozinha", "items": rest, "label": "Outros itens", "others": True, "all": False})
    kitchens = [t for t in out if t["via"] == "cozinha"]
    for t in kitchens:
        t["also"] = [] if t["all"] else [f"{k['label']} ({sum(int(i.get('quantity') or 1) for i in k['items'])})"
                                         for k in kitchens if k is not t and not k["all"]]
    return out


def setup_warnings(printers, sections=()):
    """Avisos para o painel: o que pode dar errado com a configuração escolhida."""
    printers = printers or []
    on = [p for p in printers if p["on"]]
    working = [p for p in on if p["modes"] and (p["caixa"] or p["cozinha"] or p["entregador"])]
    if not printers:
        return []
    if not on:
        return ["Nenhuma impressora ligada: os pedidos não vão sair no papel."]
    warnings = []
    for p in on:
        if not (p["caixa"] or p["cozinha"] or p["entregador"]):
            warnings.append(f'"{p["label"]}" está ligada, mas não tem nada marcado para imprimir.')
        elif not p["modes"]:
            warnings.append(f'"{p["label"]}" não tem Entrega nem Retirada marcado: não vai imprimir nada.')
    for mode in MODES:
        if working and not any(mode in p["modes"] for p in working):
            warnings.append(f"Pedidos de {mode} não saem em nenhuma impressora.")
    if working and not any(p["caixa"] for p in working):
        warnings.append("Nenhuma impressora imprime a via completa do caixa.")
    kitchens = [p for p in working if p["cozinha"]]
    if kitchens and all(p["sections"] for p in kitchens):
        keys = {section_key(s) for p in kitchens for s in p["sections"]}
        loose = [s for s in sections if section_key(s) not in keys]
        target = next((p for p in working if p["caixa"]), kitchens[0])
        if loose:
            warnings.append(f'Itens de {", ".join(loose)} não têm impressora de preparo: saem numa comanda "OUTROS ITENS" na "{target["label"]}".')
    return warnings


def printer_summary(p):
    if not p["on"]:
        return "Desligada"
    parts = []
    if p["caixa"]:
        parts.append("via do caixa")
    if p["cozinha"]:
        parts.append("preparo: " + (", ".join(p["sections"]) if p["sections"] else "todos os itens"))
    if p["entregador"]:
        parts.append("via do entregador")
    if not parts:
        return "Nada marcado"
    return " • ".join(parts) + (f" (só {p['modes'][0]})" if len(p["modes"]) == 1 else "")


VIA = {"caixa": "cliente", "cozinha": "cozinha", "entregador": "motoboy"}


def routed_tickets(order, store, printers, section_of, printed):
    """Pedido dividido: cada notinha já sai com o nome da impressora do Windows e o papel dela."""
    out = []
    for r in route_order(order_mode(order), order["items"], printers, section_of):
        p, cols = r["printer"], cols_of(r["printer"])
        if r["via"] == "caixa":
            lines = counter_ticket(order, store, cols, printed)
        elif r["via"] == "entregador":
            lines = driver_ticket(order, store, cols, printed)
        else:
            lines = kitchen_ticket({**order, "items": r["items"]}, cols, printed, label=r["label"], also=r["also"])
        out.append({"via": VIA[r["via"]], "printer": p["name"], "label": p["label"], "cols": cols, "lines": lines})
    return out


def test_banner(lines, cols):
    """Aparece em cima de cada notinha do pedido de teste, para ninguém preparar."""
    return [{"t": "*** PEDIDO DE TESTE ***", "b": True, "c": True, "s": True}, {"t": "NÃO PREPARAR", "b": True, "c": True, "s": True},
            {"t": "-" * cols, "b": False, "c": False, "s": False}, *lines]


def printer_test(p, printed):
    t = Ticket(cols_of(p))
    t.add("TESTE DE IMPRESSÃO", center=True, big=True)
    t.add(p["label"], center=True, big=True)
    t.rule()
    t.add("Nome no Windows: " + p["name"])
    t.add("Imprime: " + printer_summary(p), bold=True)
    t.add(f"Papel: {p['paper']} mm")
    t.rule()
    t.add("Se esta notinha saiu aqui, a impressora está certa.")
    t.add("Impresso " + printed, center=True)
    t.rule()
    return t.lines


def found_printers(items):
    """Impressoras que o agente achou no computador (nome, driver, se parece de notinha e o papel)."""
    out = []
    for raw in items if isinstance(items, list) else []:
        p = raw if isinstance(raw, dict) else {}
        name = _text(p.get("name"), 120)
        if name:
            out.append({"name": name, "driver": _text(p.get("driver"), 120), "port": _text(p.get("port"), 60),
                        "thermal": p.get("thermal") is True, "paper": 58 if p.get("paper") == 58 else 80})
    return out[:60]


def register_print_agent(app, helpers):
    h = SimpleNamespace(**helpers)

    def state_key(sid):
        return f"print.agent.{sid}"

    def read_json(conn, key):
        row = conn.execute("SELECT value FROM platform_settings WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row["value"]) if row else None
        except (TypeError, ValueError):
            return None

    def write_json(conn, key, value):
        conn.execute("INSERT INTO platform_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value, separators=(",", ":"))))

    def read_state(conn, sid):
        value = read_json(conn, state_key(sid))
        return value if isinstance(value, dict) else None

    def write_state(conn, sid, value):
        write_json(conn, state_key(sid), value)

    def read_setup(conn, sid):
        value = read_json(conn, f"print.setup.{sid}")
        value = value if isinstance(value, dict) else {}
        return {"printers": value.get("printers") if isinstance(value.get("printers"), list) else [],
                "revision": int(value.get("revision") or 0), "updated_at": value.get("updated_at"), "scan_at": value.get("scan_at")}

    def read_tests(conn, sid):
        value = read_json(conn, f"print.tests.{sid}")
        return value if isinstance(value, list) else []

    def eligible(conn, store):
        # O agente pergunta a cada poucos segundos: aqui só os números dos pedidos (o pedido inteiro só
        # para o que falta imprimir), senão cada pergunta baixava todos os pedidos das últimas horas.
        since = (datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS)).isoformat(timespec="seconds")
        rows = conn.execute("""SELECT id,payment,paid,total FROM orders WHERE store_id=? AND created_at>=?
            AND status IN ('preparing','ready','delivering','completed') ORDER BY id LIMIT 200""", (store["id"], since)).fetchall()
        return [r["id"] for r in rows if r["payment"] not in ("pix_online", "card_online") or r["paid"] or r["total"] == 0]

    def full_orders(conn, store, ids):
        if not ids:
            return []
        return conn.execute(f"SELECT * FROM orders WHERE store_id=? AND id IN ({','.join('?' * len(ids))}) ORDER BY id",
                            (store["id"], *ids)).fetchall()

    def categories_of(conn, sid):
        """Categoria do cardápio de cada produto (Lanches, Pizzas, Pastéis...)."""
        return {r["id"]: r["name"] or "" for r in conn.execute(
            "SELECT p.id,c.name FROM products p LEFT JOIN categories c ON c.id=p.category_id WHERE p.store_id=?", (sid,))}

    def store_sections(conn, sid):
        return [r["name"] for r in conn.execute("SELECT name FROM categories WHERE store_id=? ORDER BY position,id", (sid,))]

    def scoped():
        if "print:jobs" not in json.loads(g.api_key["scopes"]):
            abort(403, description="Esta chave não tem a permissão print:jobs.")

    def columns():
        raw = request.args.get("cols", "42")
        if not raw.isdigit() or not 24 <= int(raw) <= 64:
            abort(400, description="Informe cols entre 24 e 64.")
        return int(raw)

    def prepare(conn, store, raw, balances, zone):
        order = dict(raw)
        items = conn.execute("SELECT name,product_id,quantity,unit_price,extras,notes FROM order_items WHERE order_id=? ORDER BY id", (raw["id"],)).fetchall()
        order["items"] = [{**dict(i), "extras": json.loads(i["extras"] or "[]")} for i in items]
        received = balances.get(raw["id"], 0)
        order["due"] = 0 if order["paid"] or order["payment"] == "credit" else max(0, order["total"] - received)
        order["paid_amount"] = order["total"] if order["paid"] else max(0, order["total"] - order["due"])
        order["local_created"] = datetime.fromisoformat(order["created_at"]).astimezone(zone).strftime("%d/%m %H:%M")
        order["scheduled_label"] = datetime.fromisoformat(order["scheduled_for"]).astimezone(zone).strftime("%d/%m às %H:%M") if order.get("scheduled_for") else ""
        order["customer_orders"] = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE store_id=? AND status!='cancelled' AND phone=?", (store["id"], order["phone"])).fetchone()[0] if order["phone"] not in ("", "00000000000") else 0
        return order

    def stamp_now(store):
        return datetime.now(ZoneInfo(store["timezone"] or "America/Sao_Paulo")).strftime("%d/%m/%Y %H:%M")

    @app.get("/api/v1/print/jobs")
    def print_jobs():
        scoped()
        cols, store = columns(), g.store
        version2 = request.args.get("v") == "2"
        zone = ZoneInfo(store["timezone"] or "America/Sao_Paulo")
        with h.transaction() as conn:
            ids = eligible(conn, store)
            state = read_state(conn, store["id"])
            stamp = h.now()
            if state is None:
                # Primeira vez: o que já existia não é impresso.
                state = {"seen": stamp, "printed": ids[-KEEP:]}
                write_state(conn, store["id"], state)
                orders = []
            else:
                if state.get("seen", "") < (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat(timespec="seconds"):
                    write_state(conn, store["id"], {**state, "seen": stamp})
                done = set(state.get("printed", []))
                orders = full_orders(conn, store, [i for i in ids if i not in done][:10])
            balances = receipt_state(conn, store["id"], orders)[0] if orders else {}
            jobs = []
            printed = datetime.now(zone).strftime("%d/%m/%Y %H:%M")
            if not version2:
                for raw in orders:
                    order = prepare(conn, store, raw, balances, zone)
                    jobs.append({"id": raw["id"], "number": raw["number"], "counter": counter_ticket(order, store, cols, printed),
                                 "kitchen": kitchen_ticket(order, cols, printed)})
                body = json.dumps({"jobs": jobs}, ensure_ascii=True)
                return app.response_class(body, mimetype="application/json")
            # Agente versão 2: testes do painel primeiro, depois os pedidos já com a impressora de cada notinha.
            limit = (datetime.now(timezone.utc) - timedelta(seconds=TEST_SECONDS)).isoformat(timespec="seconds")
            for test in read_tests(conn, store["id"]):
                if not test.get("done") and test.get("at", "") >= limit:
                    jobs.append({"id": test["id"], "number": "TESTE", "done": f"/api/v1/print/tests/{test['id']}/done", "tickets": test.get("tickets", [])})
            setup, hello = read_setup(conn, store["id"]), state.get("hello") or {}
            section_of = None
            if setup["printers"] and orders:
                names = categories_of(conn, store["id"])
                section_of = lambda item: names.get(item.get("product_id"), "")  # noqa: E731
            for raw in orders:
                order = prepare(conn, store, raw, balances, zone)
                if section_of:
                    tickets = routed_tickets(order, store, setup["printers"], section_of, printed)
                else:
                    # Nada escolhido no painel: como sempre, cliente na principal e cozinha onde o agente mandar.
                    tickets = [{"via": "cliente", "printer": "", "cols": cols, "lines": counter_ticket(order, store, cols, printed)}]
                    if hello.get("kitchen_copy", True):
                        tickets.append({"via": "cozinha", "printer": hello.get("kitchen") or "", "cols": cols, "lines": kitchen_ticket(order, cols, printed)})
                jobs.append({"id": raw["id"], "number": raw["number"], "done": f"/api/v1/print/jobs/{raw['id']}/done", "tickets": tickets})
            scan = bool(setup["scan_at"]) and (not hello.get("at") or setup["scan_at"] >= hello["at"])
        body = json.dumps({"jobs": jobs, "scan": scan}, ensure_ascii=True)
        return app.response_class(body, mimetype="application/json")

    @app.post("/api/v1/print/hello")
    def print_hello():
        """O agente versão 2 conta quais impressoras o computador tem (ao ligar, a cada 10 min e quando o painel pede)."""
        scoped()
        value = request.get_json(silent=True)
        value = value if isinstance(value, dict) else {}
        with h.transaction() as conn:
            state = read_state(conn, g.store["id"])
            if state is None:
                state = {"seen": h.now(), "printed": eligible(conn, g.store)[-KEEP:]}
            state["hello"] = {"version": _text(value.get("version"), 10), "counter": _text(value.get("counter"), 120),
                              "kitchen": _text(value.get("kitchen"), 120), "kitchen_copy": value.get("kitchen_copy") is not False,
                              "cols": value.get("cols") if value.get("cols") in (32, 42, 48) else 42,
                              "printers": found_printers(value.get("printers")), "at": h.now()}
            state["seen"] = h.now()
            write_state(conn, g.store["id"], state)
        return jsonify(ok=True)

    @app.post("/api/v1/print/jobs/<int:oid>/done")
    def print_done(oid):
        scoped()
        with h.transaction() as conn:
            if not conn.execute("SELECT id FROM orders WHERE id=? AND store_id=?", (oid, g.store["id"])).fetchone():
                abort(404, description="Pedido não encontrado.")
            state = read_state(conn, g.store["id"]) or {"printed": []}
            printed = [x for x in state.get("printed", []) if x != oid] + [oid]
            write_state(conn, g.store["id"], {**state, "seen": h.now(), "printed": printed[-KEEP:]})
        return jsonify(ok=True)

    @app.post("/api/v1/print/tests/<tid>/done")
    def print_test_done(tid):
        scoped()
        with h.transaction() as conn:
            tests = read_tests(conn, g.store["id"])
            for test in tests:
                if test.get("id") == tid:
                    test["done"] = True
            write_json(conn, f"print.tests.{g.store['id']}", tests)
        return jsonify(ok=True)

    def agent_view(state):
        state = state or {}
        seen = state.get("seen", "")
        active = bool(seen) and seen >= (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat(timespec="seconds")
        return active, seen

    @app.get("/api/admin/print-agent")
    @h.owner
    def print_agent_status():
        active, seen = agent_view(read_state(h.db(), g.store["id"]))
        return jsonify(active=active, last_seen=seen)

    # ---------- painel: impressoras ----------
    def body():
        value = request.get_json(silent=True)
        return value if isinstance(value, dict) else {}

    def valid(items):
        try:
            return clean_printers(items)
        except ValueError as error:
            abort(422, description=str(error))

    def sample_order(conn, store, printers, mode):
        """Um pedido de exemplo com um produto de cada categoria (primeiro as escolhidas nas impressoras)."""
        chosen = {section_key(s) for p in printers for s in p["sections"]}
        picks = {}
        for r in conn.execute("""SELECT p.id,p.name,p.price,c.name AS category FROM products p LEFT JOIN categories c ON c.id=p.category_id
                                 WHERE p.store_id=? ORDER BY c.position,c.id,p.position,p.id""", (store["id"],)):
            picks.setdefault(section_key(r["category"]), dict(r))
        ordered = sorted(picks.items(), key=lambda kv: 0 if kv[0] in chosen else 1)
        products = [v for _, v in ordered][:8] or [{"id": 0, "name": "Produto de teste", "price": 1000, "category": ""}]
        items = [{"name": p["name"], "product_id": p["id"], "quantity": 2 if n == 0 else 1, "unit_price": int(p["price"] or 0),
                  "extras": [], "notes": "Teste" if n == 0 else "", "category": p["category"] or ""} for n, p in enumerate(products)]
        subtotal = sum(i["unit_price"] * i["quantity"] for i in items)
        fee = int(store["delivery_fee"] or 0) if mode == "entrega" else 0
        return {"mode": "delivery" if mode == "entrega" else "pickup", "source": "", "number": "TESTE",
                "local_created": datetime.now(ZoneInfo(store["timezone"] or "America/Sao_Paulo")).strftime("%d/%m %H:%M"), "customer": "Cliente de teste", "phone": "11999999999",
                "customer_orders": 0, "scheduled_label": "", "zone": "", "address": "Rua de Teste, 100, Centro", "items": items,
                "notes": "", "subtotal": subtotal, "delivery_fee": fee, "discount": 0, "total": subtotal + fee,
                "paid_amount": 0, "due": subtotal + fee, "payment": "cash", "paid": 0, "change_for": 0}

    @app.get("/api/admin/print-setup")
    @h.owner
    def print_setup_view():
        conn = h.db()
        state = read_state(conn, g.store["id"]) or {}
        active, seen = agent_view(state)
        setup, hello = read_setup(conn, g.store["id"]), state.get("hello") or {}
        scanning = bool(setup["scan_at"]) and (not hello.get("at") or setup["scan_at"] >= hello["at"]) and \
            setup["scan_at"] >= (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
        return jsonify(agent={"installed": bool(state), "active": active, "last_seen": seen, "version": hello.get("version", ""),
                              "counter": hello.get("counter", ""), "kitchen": hello.get("kitchen", ""),
                              "kitchen_copy": hello.get("kitchen_copy", True), "printers": hello.get("printers", [])},
                       setup={"printers": setup["printers"], "revision": setup["revision"], "updated_at": setup["updated_at"]},
                       sections=store_sections(conn, g.store["id"]), scanning=scanning, max=MAX_PRINTERS)

    @app.post("/api/admin/print-setup")
    @h.owner
    def print_setup_save():
        value = body()
        with h.transaction() as conn:
            current = read_setup(conn, g.store["id"])
            if int(value.get("revision") if str(value.get("revision", "")).isdigit() else -1) != current["revision"]:
                abort(409, description="Outra pessoa mudou as impressoras agora há pouco. Abra de novo para ver como ficou.")
            printers = valid(value.get("printers"))
            write_json(conn, f"print.setup.{g.store['id']}", {"printers": printers, "revision": current["revision"] + 1,
                                                              "updated_at": h.now(), "updated_by": g.user["email"], "scan_at": current["scan_at"]})
        return jsonify(printers=printers, revision=current["revision"] + 1)

    @app.post("/api/admin/print-setup/preview")
    @h.owner
    def print_setup_preview():
        """Como um pedido de exemplo vai sair com a lista que está na tela (mesmo antes de salvar)."""
        value = body()
        printers, mode = valid(value.get("printers")), "retirada" if value.get("mode") == "retirada" else "entrega"
        conn = h.db()
        order = sample_order(conn, g.store, printers, mode)
        plan = [{"printer": r["printer"]["label"], "name": r["printer"]["name"], "via": r["via"], "others": bool(r.get("others")),
                 "items": [f"{i['quantity']}x {i['name']}" for i in r.get("items", [])]}
                for r in route_order(mode, order["items"], printers, lambda i: i["category"])]
        return jsonify(order=[f"{i['quantity']}x {i['name']}" for i in order["items"]], plan=plan,
                       warnings=setup_warnings(printers, store_sections(conn, g.store["id"])))

    @app.post("/api/admin/print-setup/test")
    @h.owner
    def print_setup_test():
        """Teste de uma impressora ou pedido de teste dividido: o agente pega na próxima busca."""
        value = body()
        with h.transaction() as conn:
            state = read_state(conn, g.store["id"])
            if not state:
                abort(409, description="Instale o agente de impressão no computador da loja primeiro.")
            limit = (datetime.now(timezone.utc) - timedelta(seconds=TEST_SECONDS)).isoformat(timespec="seconds")
            tests = [t for t in read_tests(conn, g.store["id"]) if t.get("at", "") >= limit]
            if sum(1 for t in tests if not t.get("done")) >= 5:
                abort(429, description="Já tem testes esperando o computador da loja. Confira se ele está ligado.")
            printers = valid(value.get("printers") if isinstance(value.get("printers"), list) else read_setup(conn, g.store["id"])["printers"])
            printed = stamp_now(g.store)
            if value.get("printer"):
                p = next((x for x in printers if x["name"] == str(value["printer"])), None)
                if not p:
                    abort(404, description="Impressora não encontrada na lista.")
                tickets = [{"via": "teste", "printer": p["name"], "label": p["label"], "cols": cols_of(p), "lines": printer_test(p, printed)}]
            else:
                if not any(p["on"] for p in printers):
                    abort(422, description="Ligue pelo menos uma impressora para o pedido de teste.")
                mode = "retirada" if value.get("mode") == "retirada" else "entrega"
                order = sample_order(conn, g.store, printers, mode)
                tickets = [{**t, "lines": test_banner(t["lines"], t["cols"])}
                           for t in routed_tickets(order, g.store, printers, lambda i: i["category"], printed)]
                if not tickets:
                    abort(422, description="Com essa escolha, nenhuma impressora imprime esse pedido.")
            test_id = uuid.uuid4().hex
            write_json(conn, f"print.tests.{g.store['id']}", (tests + [{"id": test_id, "at": h.now(), "tickets": tickets, "done": False}])[-20:])
            active, _ = agent_view(state)
            version = (state.get("hello") or {}).get("version", "")
        return jsonify(ok=True, id=test_id, active=active, updated=version >= "2",
                       tickets=[{"via": t["via"], "printer": t["printer"], "label": t["label"]} for t in tickets])

    @app.post("/api/admin/print-setup/scan")
    @h.owner
    def print_setup_scan():
        with h.transaction() as conn:
            current = read_json(conn, f"print.setup.{g.store['id']}")
            current = current if isinstance(current, dict) else {"printers": [], "revision": 0}
            write_json(conn, f"print.setup.{g.store['id']}", {**current, "scan_at": h.now()})
        return jsonify(ok=True)
