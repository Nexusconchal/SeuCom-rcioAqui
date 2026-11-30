"""SeuComércioAqui: loja pública, painel e API no mesmo serviço."""
import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import quote as url_quote, urlparse
from zoneinfo import ZoneInfo

import click
from database import connect, initialize
from business import register_business
from print_agent import register_print_agent
from inventory import register_inventory, recipe_map, recipe_info, ingredient_demand, reserve_ingredients, restore_ingredients, selected_quantities, option_availability
from marketing import register_marketing
from upsell import register_upsell, public_suggestions, attribution
from operations import register_operations, receipt_state
from merchandising import register_merchandising, apply_rules, local_time, catalog_rule_map
from purchasing import register_purchasing, option_recipe_map
from campaign_queue import register_campaign_queue
from customer_segments import register_customer_segments
from cashback import register_cashback
from inbox import register_inbox
from online_payments import register_online_payments
from account_recovery import register_recovery, mail_ready
from reliability import register_reliability
from inbox_context import register_inbox_context
from inbox_service import install_dispatcher
from disk_backup import install_backups
from credit import register_credit
from delivery_map import register_delivery_map
from shipping import register_shipping, postal_fee
from store_network import register_store_network
from production import register_production
from storage import put_image
from notify import notify_store, vapid_keys, valid_push_endpoint, valid_push_keys
from payments import MercadoPago, PaymentError, seal, unseal
from order_flow import MOTOJA_LABEL, register_order_flow
from support import register_support
from billing import add_month, apply_exemptions, billing_ok, billing_state, first_billing_migration, free_month_migration, register_billing
from flask import Flask, abort, g, has_request_context, jsonify, redirect, request, send_from_directory, session
from markupsafe import escape
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE = Path(__file__).resolve().parent
ZONE = ZoneInfo("America/Sao_Paulo")
STATUSES = {"new": {"preparing", "cancelled"}, "preparing": {"ready", "cancelled"},
            "ready": {"delivering", "completed", "cancelled"}, "delivering": {"completed", "cancelled"},
            "completed": set(), "cancelled": set()}
ROLE_LABELS = {"owner": "Dono", "manager": "Gerente", "cashier": "Caixa", "kitchen": "Cozinha"}
# O dono pode tudo. Os demais só acessam o que a função precisa (o servidor confere em cada chamada).
ROLE_BASE = {"admin_store", "merchant_notices", "change_password", "admin_orders", "admin_products", "drivers", "set_open",
             "push_key", "push_subscribe", "push_unsubscribe", "push_test", "order_map_qr",
             "support_thread", "support_unread", "support_send", "print_order"}
ROLE_ALLOWED = {
    "kitchen": ROLE_BASE | {"update_order", "kitchen_item_update"},
    "cashier": ROLE_BASE | {"motoja_send", "update_order", "manual_order", "customers", "customer_orders", "get_summary", "add_expense",
                            "reviews", "store_qrcode", "coupons", "insights", "cash_overview", "cash_open", "cash_close", "cash_adjust", "order_receive",
                            "dining_list", "dining_open", "dining_transfer", "dining_close", "pos_catalog", "pos_quote", "merchant_report", "export_orders", "inbox_list", "inbox_thread", "inbox_claim", "inbox_reply", "inbox_close", "inbox_connection", "inbox_message_action", "inbox_catalog_lookup", "inbox_context", "inbox_media", "inbox_attachment", "delivery_map", "driver_location_link", "route_dispatch", "shipping_settings", "kitchen_item_update", "online_order_check"},
}
MANAGER_DENY = {"motoja_connect", "motoja_disconnect", "whatsapp_connect", "whatsapp_disconnect", "mp_connect", "mp_disconnect", "billing_subscribe", "billing_cancel", "billing_pix", "team_list", "team_add", "team_update", "team_password", "integrations", "create_key", "revoke_key",
                "rename_key", "delete_key", "rotate_key", "test_key", "finance_settings"}
LABELS = {"new": "Novo", "preparing": "Em preparo", "ready": "Pronto",
          "delivering": "Saiu para entrega", "completed": "Concluído", "cancelled": "Cancelado"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


PHONE_SQL = "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(phone,' ',''),'-',''),'(',''),')',''),'+','')"


def phone_key(phone):
    """Telefone só com números e sem o 55 do Brasil, para reconhecer o mesmo cliente."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[2:] if len(digits) > 11 and digits.startswith("55") else digits


WEEKDAYS = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")
HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def minutes(value):
    return int(value[:2]) * 60 + int(value[3:])


def store_status(store, moment=None):
    """Situação da loja para o cliente: (aceita pedidos, texto curto)."""
    # A assinatura vale pelo momento atual (a loja pode assinar antes do horário agendado).
    if not store["enabled"] or not billing_ok(store):
        return False, "Indisponível no momento"
    if not store["open"]:
        return False, "Fechado no momento"
    if not store["auto_hours"]:
        return True, "Aberto agora"
    hours = json.loads(store["hours"] or "{}")
    moment = local_time(store, moment)
    day, current = moment.weekday(), moment.hour * 60 + moment.minute
    for start, end in hours.get(str(day), []):
        s, e = minutes(start), minutes(end)
        if (s < e and s <= current < e) or (e <= s and current >= s):
            return True, "Aberto até " + end
    for start, end in hours.get(str((day - 1) % 7), []):
        if minutes(end) <= minutes(start) and current < minutes(end):
            return True, "Aberto até " + end
    for offset in range(8):
        weekday = (day + offset) % 7
        for start, _ in sorted(hours.get(str(weekday), [])):
            if offset == 0 and minutes(start) <= current:
                continue
            label = "hoje" if offset == 0 else "amanhã" if offset == 1 else WEEKDAYS[weekday]
            return False, f"Fechado • abre {label} às {start}"
    return False, "Fechado no momento"


def create_app(test_config=None):
    app = Flask(__name__, static_folder="static")
    production = os.getenv("APP_ENV") == "production"
    # DATA_ON_DISK=1: banco (SQLite) e fotos ficam no disco do servidor (/data no Render), sem Supabase.
    # DATABASE_URL e STORAGE_* podem continuar cadastrados: são ignorados (voltar = tirar a chave).
    on_disk = os.getenv("DATA_ON_DISK") == "1"
    key = os.getenv("SECRET_KEY", "")
    if production and len(key) < 32:
        raise RuntimeError("SECRET_KEY precisa ter ao menos 32 caracteres em produção.")
    app.config.update(
        SECRET_KEY=key or secrets.token_hex(32), DATABASE_PATH=os.getenv("DATABASE_PATH", str(BASE / "instance" / "seucomercio.sqlite3")),
        DATABASE_URL="" if on_disk else os.getenv("DATABASE_URL", ""), DATABASE_SCHEMA=os.getenv("DATABASE_SCHEMA", "seucomercio"),
        DATABASE_SSLMODE=os.getenv('DATABASE_SSLMODE','require' if production else ''),
        STORAGE_UPLOAD_URL="" if on_disk else os.getenv("STORAGE_UPLOAD_URL", ""), STORAGE_UPLOAD_TOKEN=os.getenv("STORAGE_UPLOAD_TOKEN", ""),
        STORAGE_PUBLIC_URL=os.getenv("STORAGE_PUBLIC_URL", ""), TRIAL_DAYS=int(os.getenv("TRIAL_DAYS", "1")),
        MP_PLATFORM_ACCESS_TOKEN=os.getenv("MP_PLATFORM_ACCESS_TOKEN", ""), PLAN_PRICE=int(os.getenv("PLAN_PRICE_CENTS", "5999")),
        PLAN_FREE_MONTHS=int(os.getenv("PLAN_FREE_MONTHS", "1")),
        MOTOJA_HOSTS={h.strip() for h in os.getenv("MOTOJA_HOSTS", "motoboy-conchal.onrender.com").split(",") if h.strip()},
        EVOLUTION_API_URL=os.getenv("EVOLUTION_API_URL", ""), EVOLUTION_API_KEY=os.getenv("EVOLUTION_API_KEY", ""), BILLING_EXEMPT_EMAILS=os.getenv("BILLING_EXEMPT_EMAILS", ""),
        INBOX_DISPATCH_MODE=os.getenv('INBOX_DISPATCH_MODE','embedded'), OPENROUTER_API_KEY=os.getenv('OPENROUTER_API_KEY',''),
        SMTP_HOST=os.getenv('SMTP_HOST',''), SMTP_PORT=os.getenv('SMTP_PORT','587'),
        SMTP_USER=os.getenv('SMTP_USER',''), SMTP_PASSWORD=os.getenv('SMTP_PASSWORD',''), SMTP_FROM=os.getenv('SMTP_FROM',''),
        RECOVERY_EMAIL_PROVIDER=os.getenv('RECOVERY_EMAIL_PROVIDER','resend'), RESEND_API_KEY=os.getenv('RESEND_API_KEY',''), MAIL_FROM=os.getenv('MAIL_FROM',''),
        VAPID_PRIVATE_KEY=os.getenv("VAPID_PRIVATE_KEY", "").replace("\\n", "\n"), PUSH_CONTACT=os.getenv("PUSH_CONTACT", "suporte@seucomercioaqui.com.br"),
        UPLOAD_DIR=os.getenv("UPLOAD_DIR", str(BASE / "instance" / "uploads")),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=production,
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12), MAX_CONTENT_LENGTH=8 * 1024 * 1024,
        MAX_FORM_PARTS=20, ALLOW_REGISTRATION=os.getenv("ALLOW_REGISTRATION", "1") == "1",
        PUBLIC_URL=(os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/"), RATE_LIMIT_ENABLED=True,
        # Arquivos do app sempre revalidados: depois de publicar, o navegador pega a versão nova (304 quando igual).
        SEND_FILE_MAX_AGE_DEFAULT=0,
    )
    if test_config:
        app.config.update(test_config)
    if production and not app.testing and app.config['DATABASE_URL'] and app.config['DATABASE_SSLMODE'] not in ('require','verify-ca','verify-full'):
        raise RuntimeError('Produção exige TLS na conexão PostgreSQL.')
    hosts = os.getenv("TRUSTED_HOSTS", "")
    if hosts:
        app.config["TRUSTED_HOSTS"] = [h.strip() for h in hosts.split(",") if h.strip()]
    if os.getenv("TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0, x_port=0)
    if production and os.getenv("RENDER") and not app.config["DATABASE_URL"] and not on_disk:
        raise RuntimeError("Render exige DATABASE_URL (ou DATA_ON_DISK=1 com disco) para preservar os dados.")
    if on_disk and os.getenv("RENDER") and not os.path.ismount(Path(app.config["DATABASE_PATH"]).parent):
        # Sem o disco montado, o banco ficaria no armazenamento temporário e sumiria no próximo deploy.
        raise RuntimeError("DATA_ON_DISK=1 exige o disco do Render montado na pasta do banco.")
    Path(app.config["UPLOAD_DIR"]).mkdir(parents=True, exist_ok=True)
    initialize(app.config)
    app.extensions.setdefault("mercadopago", MercadoPago())
    with app.app_context():
        startup = connect(app.config)
        try:
            first_billing_migration(startup, app.config)
            apply_exemptions(startup, app.config)
            free_month_migration(startup)
        except Exception:  # nunca impedir o site de subir por causa da rotina de cobrança
            app.logger.exception("Falha ao preparar as assinaturas na inicialização")
        finally:
            startup.close()

    def db():
        if "db" not in g:
            g.db = connect(app.config)
        return g.db

    @contextmanager
    def transaction():
        conn = db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def one(sql, params=()):
        return db().execute(sql, params).fetchone()

    def rows(sql, params=()):
        return [dict(r) for r in db().execute(sql, params).fetchall()]

    def text(data, field, minimum=0, maximum=200):
        value = data.get(field, "")
        if not isinstance(value, str):
            abort(400, description=f"Campo {field} inválido.")
        value = value.strip()
        if not minimum <= len(value) <= maximum:
            abort(400, description=f"Preencha {field} com {minimum} a {maximum} caracteres.")
        return value

    def integer(data, field, default=0, minimum=0, maximum=100_000_000):
        value = data.get(field, default)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            abort(400, description=f"Campo {field} inválido.")
        return value

    def boolean(data, field, default=False):
        value = data.get(field, default)
        if not isinstance(value, bool):
            abort(400, description=f"Campo {field} inválido.")
        return int(value)

    def image_url(value):
        if not isinstance(value, str) or len(value) > 2000:
            abort(400, description="Imagem inválida.")
        if not value:
            return ""
        if re.fullmatch(r"/media/[a-f0-9]{32}\.webp", value):
            return value
        if re.fullmatch(r"/static/banco-imagens/[a-z0-9]+(?:-[a-z0-9]+)*\.webp", value):
            if not (Path(app.static_folder) / value.removeprefix("/static/")).is_file():
                abort(400, description="Imagem do banco não encontrada.")
            return value
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            abort(400, description="Use uma imagem HTTPS ou envie uma foto.")
        return value

    def data():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            abort(400, description="Envie um objeto JSON válido.")
        return value

    def limited(name, limit, seconds=600, per_ip=True):
        if not app.config["RATE_LIMIT_ENABLED"]:
            return
        stamp = int(time.time())
        key_hash = hashlib.sha256(f"{name}:{request.remote_addr if per_ip else 'key'}".encode()).hexdigest()
        with transaction() as conn:
            current = conn.execute("SELECT * FROM rate_limits WHERE key=?", (key_hash,)).fetchone()
            if current and current["resets_at"] > stamp:
                if current["count"] >= limit:
                    abort(429, description="Muitas tentativas. Aguarde alguns minutos.")
                conn.execute("UPDATE rate_limits SET count=count+1 WHERE key=?", (key_hash,))
            else:
                conn.execute("INSERT INTO rate_limits VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET count=excluded.count,resets_at=excluded.resets_at", (key_hash, 1, stamp + seconds))
            conn.execute("DELETE FROM rate_limits WHERE resets_at<?", (stamp - 600,))

    def owner(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = one("SELECT id,name,email,auth_version,platform_admin FROM users WHERE id=?", (session.get("uid", -1),))
            if not user or user["auth_version"] != session.get("version"):
                abort(401, description="Entre na sua conta.")
            store, role = one("SELECT * FROM stores WHERE owner_id=?", (user["id"],)), "owner"
            if not store:
                member = one("SELECT * FROM store_members WHERE user_id=? AND active=1", (user["id"],))
                if member:
                    store, role = one("SELECT * FROM stores WHERE id=?", (member["store_id"],)), member["role"]
            if not store:
                abort(404, description="Loja não encontrada.")
            endpoint = request.endpoint or ""
            if role != "owner" and (endpoint in MANAGER_DENY if role == "manager" else endpoint not in ROLE_ALLOWED[role]):
                abort(403, description=f"O acesso de {ROLE_LABELS[role]} não permite esta ação. Fale com o dono da loja.")
            g.user, g.store, g.role = user, store, role
            return fn(*args, **kwargs)
        return wrapped

    def owned(table, item_id):
        record = one(f"SELECT * FROM {table} WHERE id=? AND store_id=?", (item_id, g.store["id"]))
        if not record:
            abort(404, description="Registro não encontrado.")
        return record

    def store_dict(store, private=False):
        value = dict(store)
        value.pop('inbox_hook_hash', None)
        value["payments"] = json.loads(value["payments"])
        value["hours"] = json.loads(value["hours"] or "{}")
        value["delivery_zones"] = json.loads(value["delivery_zones"] or "[]")
        value['postal_zones'] = json.loads(value['postal_zones'])
        value["open"], value["auto_hours"] = bool(value["open"]), bool(value["auto_hours"])
        value["allow_scheduling"], value["loyalty_enabled"] = bool(value["allow_scheduling"]), bool(value["loyalty_enabled"])
        value["open_now"], value["status_text"] = store_status(store)
        value["mp_connected"] = bool(value.pop("mp_token", ""))
        value["billing_state"] = billing_state(store)
        value["motoja_connected"] = bool(value.pop("motoja_key", ""))
        for key in ("sub_id", "sub_checked_at"):
            value.pop(key, None)
        value.pop("mp_webhook_key", None)
        if not value["mp_connected"]:
            value["payments"] = [p for p in value["payments"] if p not in ("pix_online","card_online")]
        if not private:
            value.pop("mp_account", None)
            for key in ("motoja_url", "motoja_auto", "motoja_trigger", "wa_instance", "wa_enabled", "billing_exempt", "sub_status", "sub_payer_email", "sub_next_payment", "sub_used_trial", "paid_until", "trial_until", "billing_state"):
                value.pop(key, None)
            for key in ("owner_id", "created_at", "commission_bps", "monthly_fee", "payment_fees", "default_delivery_cost", "enabled",
                        "blocked_reason", "promo_fee", "promo_until", "promo_label"):
                value.pop(key, None)
            # Public responses are an allowlist: future billing/integration
            # columns must never become public merely by being added to stores.
            public_fields = {
                'id','name','slug','description','phone','address','logo','banner','color','open',
                'delivery_fee','minimum_order','delivery_minutes','pix_key','payments','hours','auto_hours',
                'delivery_zones','postal_zones','allow_scheduling','loyalty_enabled','loyalty_goal',
                'loyalty_reward','timezone','cashback_enabled','cashback_bps','open_now','status_text','mp_connected',
            }
            value = {k:v for k,v in value.items() if k in public_fields}
        return value

    def delivery_fee(store, mode, value, subtotal=0):
        """Taxa de entrega: por bairro quando a loja cadastrou bairros, senão a taxa única."""
        if mode != "delivery":
            return 0, ""
        postal = postal_fee(store,value,subtotal)
        if postal is not None:
            return postal
        zones = json.loads(store["delivery_zones"] or "[]")
        if not zones:
            return store["delivery_fee"], ""
        name = text(value, "zone", 0, 60)
        zone = next((z for z in zones if z["name"] == name), None)
        if not zone:
            abort(400, description="Escolha o seu bairro para calcular a entrega.")
        return zone["fee"], zone["name"]

    def schedule(store, value):
        """Horário agendado (UTC ISO) ou '' para agora. Agendar exige a opção ligada e cair dentro do horário da loja."""
        raw = value.get("scheduled_for") or ""
        if not raw:
            return ""
        if not isinstance(raw, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", raw):
            abort(400, description="Horário de agendamento inválido.")
        if not store["allow_scheduling"]:
            abort(400, description="Esta loja não aceita pedidos agendados.")
        try:
            moment = datetime.strptime(raw, "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo(store['timezone']))
        except ValueError:
            abort(400, description="Horário de agendamento inválido.")
        current = local_time(store)
        if moment < current + timedelta(minutes=20) or moment > current + timedelta(days=7):
            abort(400, description="Agende com pelo menos 20 minutos de antecedência e até 7 dias.")
        if not store["enabled"] or not store["open"] or (store["auto_hours"] and not store_status(store, moment)[0]):
            abort(400, description="A loja não estará aberta nesse horário. Escolha outro.")
        return moment.astimezone(timezone.utc).isoformat(timespec="seconds")

    def hours_field(value):
        hours = value.get("hours", {})
        if not isinstance(hours, dict) or any(k not in {str(d) for d in range(7)} for k in hours):
            abort(400, description="Horário de funcionamento inválido.")
        result = {}
        for day, shifts in hours.items():
            if not isinstance(shifts, list) or len(shifts) > 3:
                abort(400, description="Use até 3 turnos por dia.")
            clean = []
            for shift in shifts:
                if (not isinstance(shift, list) or len(shift) != 2 or not all(isinstance(t, str) and HHMM.fullmatch(t) for t in shift)
                        or shift[0] == shift[1]):
                    abort(400, description=f"Horário inválido na {WEEKDAYS[int(day)]}.")
                clean.append(shift)
            if clean:
                result[day] = sorted(clean)
        return result

    def zones_field(value):
        zones = value.get("delivery_zones", [])
        if not isinstance(zones, list) or len(zones) > 100:
            abort(400, description="Use até 100 bairros.")
        result, seen = [], set()
        for zone in zones:
            if not isinstance(zone, dict):
                abort(400, description="Bairro inválido.")
            name = text(zone, "name", 2, 60)
            if name.lower() in seen:
                abort(400, description=f"O bairro {name} está repetido.")
            seen.add(name.lower())
            result.append({"name": name, "fee": integer(zone, "fee", maximum=100_000)})
        return result

    def group_max(group):
        """Quantas escolhas o cliente pode fazer: o máximo do lojista, sem passar do que há de opções."""
        return max(1, min(int(group.get("max") or 1), sum(int(o.get("max_quantity") or 1) for o in group.get("options") or [])))

    def product_dict(product, private=False):
        value = dict(product)
        value["extras"] = json.loads(value["extras"])
        value["option_groups"] = json.loads(value["option_groups"] or "[]")
        value["suggestion_ids"] = json.loads(value["suggestion_ids"] or "[]")
        value["active"], value["featured"] = bool(value["active"]), bool(value["featured"])
        if not private:
            value.pop("unit_cost", None)
            value.pop("low_stock", None)
            value.pop('production_sector',None)
            value["extras"] = [{k:v for k,v in x.items() if k!='unit_cost'} for x in value["extras"]]
            for group in value["option_groups"]:
                group["options"] = [{k:v for k,v in x.items() if k!='unit_cost'} for x in group["options"]]
                group["max"] = group_max(group)
        return value

    def choose_options(product, selected):
        """Valida as escolhas do cliente e devolve (preço unitário, custo unitário ou None, opções escolhidas)."""
        if not isinstance(selected, list) or len(selected) > 60 or any(not isinstance(x, str) for x in selected) :
            abort(400, description="Complementos inválidos.")
        extras = json.loads(product["extras"])
        groups = json.loads(product["option_groups"] or "[]")
        available = {x["id"]: (None, x) for x in extras}
        for group in groups:
            for option in group["options"]:
                available[option["id"]] = (group, option)
        if any(x not in available for x in selected):
            abort(400, description=f"Uma opção de {product['name']} não está mais disponível. Escolha de novo.")
        from collections import Counter
        counts = Counter(selected)
        if any(n > available[x][1].get('max_quantity', 1) or not available[x][1].get('available', True) for x, n in counts.items()):
            abort(400, description='Quantidade de complemento inválida ou ingrediente indisponível.')
        price, costs, chosen = product["price"], [product["unit_cost"]], []
        for x in selected:
            group, option = available[x]
            if group is None:
                price += option["price"]
                costs.append(option.get("unit_cost"))
                chosen.append(option)
        for group in groups:
            picked = [available[x][1] for x in selected if available[x][0] is group]
            limit = group_max(group)
            if not group["min"] <= len(picked) <= limit:
                need = (f"escolha {group['min']}" if group["min"] == limit else
                        f"escolha de {group['min']} a {limit}" if group["min"] else f"escolha até {limit}")
                abort(400, description=f"{product['name']}: {need} em {group['name']}.")
            if picked and group["pricing"] == "max":
                top = max(picked, key=lambda o: o["price"])
                price += top["price"]
            elif picked and group['pricing'] == 'average':
                price += (sum(o['price'] for o in picked) + len(picked)//2)//len(picked)
            else:
                price += sum(o["price"] for o in picked)
            if picked and group.get('recipe_share'):
                values=[o.get('unit_cost') for o in picked]
                costs.append(None if any(c is None for c in values) else (sum(values)+len(values)//2)//len(values))
            elif picked and group['pricing']=='max' and not any(o.get('_recipe_cost') for o in picked):
                costs.append(top.get('unit_cost'))
            else:
                costs.extend(o.get('unit_cost') for o in picked)
            chosen.extend({**o, "name": group["name"] + ": " + o["name"], 'recipe_divisor':len(picked) if group.get('recipe_share') else 1} for o in picked)
        cost = None if any(c is None for c in costs) else sum(costs)
        return price, cost, chosen

    def order_dict(order, private=True):
        value = dict(order)
        cached=getattr(g,'receipt_balances',{})
        value['received_amount']=cached.get(order['id']) if order['id'] in cached else receipt_state(db(),order['store_id'],[order])[0][order['id']]
        value['remaining_amount']=max(0,order['total']-value['received_amount'])
        counts=getattr(g,'customer_counts',None)
        if counts is not None:value['customer_orders']=counts.get(order['phone'],0)
        pre = getattr(g, 'order_prefetch', None)
        value["items"] = [dict(i) for i in pre['items'].get(order['id'], [])] if pre is not None else rows("SELECT id,name,product_id,quantity,unit_price,unit_cost,extras,notes,production_sector,kitchen_state,suggested_by,suggested_by_name FROM order_items WHERE order_id=?", (order["id"],))
        for item in value["items"]:
            item["extras"] = json.loads(item["extras"])
            item["extras"] = [{k:v for k,v in x.items() if k!='unit_cost'} for x in item["extras"]]
            if not private:
                item.pop("suggested_by", None)
                item.pop("suggested_by_name", None)
                item.pop("unit_cost", None)
                item.pop("id", None)
                item.pop("production_sector",None)
                item.pop("kitchen_state",None)
        value["events"] = [dict(e) for e in pre['events'].get(order['id'], [])] if pre is not None else rows("SELECT status,created_at FROM order_events WHERE order_id=? ORDER BY id", (order["id"],))
        value["status_label"] = LABELS[value["status"]]
        motoja = json.loads(value.get("motoja_info") or "{}")
        value["motoja"] = {**motoja, "status": value.get("motoja_status", ""), "label": MOTOJA_LABEL.get(value.get("motoja_status", ""), "")}
        value["motoboy"], value["tracking_url"] = motoja.get("motoboy", ""), motoja.get("trackingUrl", "")
        if private:
            if order["payment"] in ("pix_online","card_online"):
                value["online_payment"]=app.extensions["online_state"](order)
            value["driver_name"] = pre['drivers'].get(value["driver_id"], "") if pre is not None else (one("SELECT name FROM drivers WHERE id=?", (value["driver_id"],)) or {"name": ""})["name"]
        else:
            value = {k: value[k] for k in ("number", "mode", "zone", "scheduled_for", "rating", "motoboy", "tracking_url", "payment", "subtotal", "discount", "delivery_fee",
                "total", "paid", "received_amount", "remaining_amount", "cashback_discount", "cashback_earned", "status", "status_label", "items", "events", "created_at")}
        for key in ("tracking_hash", "payload_hash", "idempotency_key", "motoja_info", "payer_email"):
            value.pop(key, None)
        return value

    def prefetch_orders(found):
        """Itens, andamento e entregador de uma lista de pedidos em poucas consultas (antes eram 3 por pedido).
        O painel recarrega a lista a cada poucos segundos, então isso pesa na cota de dados do banco."""
        items, events, drivers = {}, {}, {}
        ids = [o["id"] for o in found]
        for start in range(0, len(ids), 200):
            chunk = tuple(ids[start:start + 200])
            marks = ",".join("?" * len(chunk))
            for r in rows(f"SELECT order_id,id,name,product_id,quantity,unit_price,unit_cost,extras,notes,production_sector,kitchen_state,suggested_by,suggested_by_name FROM order_items WHERE order_id IN ({marks}) ORDER BY id", chunk):
                items.setdefault(r.pop("order_id"), []).append(r)
            for r in rows(f"SELECT order_id,status,created_at FROM order_events WHERE order_id IN ({marks}) ORDER BY id", chunk):
                events.setdefault(r.pop("order_id"), []).append(r)
        driver_ids = tuple(sorted({o["driver_id"] for o in found if o.get("driver_id")}))
        if driver_ids:
            drivers = {r["id"]: r["name"] for r in rows(f"SELECT id,name FROM drivers WHERE id IN ({','.join('?' * len(driver_ids))})", driver_ids)}
        g.order_prefetch = {"items": items, "events": events, "drivers": drivers}

    def customer_counts(store_id, found):
        """Quantos pedidos cada cliente da lista já fez na loja (sai na notinha), só para os telefones da lista."""
        counts = {}
        phones = sorted({o["phone"] for o in found if o["phone"] not in ("", "00000000000")})
        for start in range(0, len(phones), 200):
            chunk = phones[start:start + 200]
            counts.update({r["phone"]: r["total"] for r in rows(
                f"SELECT phone,COUNT(*) AS total FROM orders WHERE store_id=? AND status!='cancelled' AND phone IN ({','.join('?' * len(chunk))}) GROUP BY phone",
                (store_id, *chunk))})
        return counts

    @app.teardown_appcontext
    def close_db(error=None):
        connection = g.pop("db", None)
        if connection:
            connection.close()

    @app.before_request
    def protect():
        if request.endpoint != 'static' and session.get('uid'):
            fingerprint = hashlib.sha256(session.get('csrf','').encode()).hexdigest()
            if one('SELECT id FROM revoked_sessions WHERE token_hash=? AND expires_at>?', (fingerprint,now())):
                session.clear()
        if request.path.startswith("/api/v1/"):
            app.extensions["partner_auth"]()
            return
        if request.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            expected = session.get("csrf", "")
            supplied = request.headers.get("X-CSRF-Token", "")
            if not expected or not secrets.compare_digest(expected, supplied):
                abort(403, description="Sua sessão expirou. Atualize a página.")
            origin = request.headers.get("Origin")
            allowed = app.config["PUBLIC_URL"] or request.host_url.rstrip("/")
            if origin and origin.rstrip("/") != allowed:
                abort(403, description="Origem da requisição inválida.")

    @app.after_request
    def headers(response):
        # Gunicorn logs route templates, never bearer links, phone numbers,
        # webhook credentials or query strings from the actual request URL.
        request.environ['sca.log_route'] = request.url_rule.rule if request.url_rule else '/unmatched'
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(self), payment=(), usb=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; connect-src 'self' https://viacep.com.br; font-src 'self'; frame-src https://www.openstreetmap.org; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'"
        if production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.path.startswith("/api/") or request.path.startswith("/pedido/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(error):
        if request.path.startswith("/api/"):
            return jsonify(error=error.description), error.code
        return send_from_directory(app.static_folder, "index.html"), error.code

    @app.errorhandler(sqlite3.IntegrityError)
    def conflict(error):
        return jsonify(error="Este cadastro já existe ou possui dados inválidos."), 409

    @app.errorhandler(Exception)
    def unexpected(error):
        app.logger.exception("Falha no servidor")
        return jsonify(error="Não foi possível concluir. Tente novamente."), 500

    @app.get("/health")
    def health():
        one("SELECT 1")
        return jsonify(status="ok", service="SeuComércioAqui")

    def public_base():
        return app.config["PUBLIC_URL"] or request.host_url.rstrip("/")

    @app.get("/")
    @app.get("/entrar")
    @app.get("/painel")
    @app.get("/pedido/<token>")
    @app.get("/entregador/")
    @app.get('/rede/<slug>')
    def page(**kwargs):
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/termos")
    @app.get("/privacidade")
    def legal_page():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/admin")
    def owner_site():
        """Central do Dono: endereço próprio, fora de qualquer menu das lojas."""
        response = send_from_directory(app.static_folder, "index.html")
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/plataforma")
    def old_platform_address():
        return redirect("/admin", 301)

    @app.get("/loja/<slug>")
    def store_page(slug):
        """Mesma aplicação, com título e prévia próprios para o link compartilhado no WhatsApp."""
        html = (Path(app.static_folder) / "index.html").read_text(encoding="utf-8")
        store = one("SELECT name,description,logo,banner,slug FROM stores WHERE slug=?", (slug,))
        if store:
            base = public_base()
            picture = store["banner"] or store["logo"]
            picture = (base + picture if picture.startswith("/") else picture) if picture else base + "/static/og-image.png"
            title = escape(store["name"] + " • Peça pelo cardápio digital")
            summary = escape(store["description"] or "Veja o cardápio e faça seu pedido com entrega ou retirada.")
            meta = (f'<meta property="og:type" content="website"><meta property="og:title" content="{title}">'
                    f'<meta property="og:description" content="{summary}"><meta property="og:image" content="{escape(picture)}">'
                    f'<meta property="og:url" content="{escape(base + "/loja/" + store["slug"])}"><meta name="twitter:card" content="summary_large_image">')
            html = re.sub(r"<title>.*?</title>", f"<title>{title}</title>", html, count=1)
            html = re.sub(r'<meta name="description"[^>]*>', f'<meta name="description" content="{summary}">', html, count=1)
            html = re.sub(r'<meta property="og:[^>]*>|<meta name="twitter:[^>]*>', "", html)
            html = html.replace("</head>", meta + "\n</head>", 1)
        response = app.response_class(html, mimetype="text/html")
        return response, 200 if store else 404

    @app.get("/api/admin/qrcode")
    @owner
    def store_qrcode():
        import segno
        code = segno.make(public_base() + "/loja/" + g.store["slug"], error="m")
        output = io.BytesIO()
        if request.args.get("format") == "png":
            code.save(output, kind="png", scale=16, border=2, dark="#103f42")
            mimetype, extension = "image/png", "png"
        else:
            code.save(output, kind="svg", scale=10, border=2, dark="#103f42", xmldecl=False)
            mimetype, extension = "image/svg+xml", "svg"
        response = app.response_class(output.getvalue(), mimetype=mimetype)
        if request.args.get("download"):
            response.headers["Content-Disposition"] = f'attachment; filename="qrcode-{g.store["slug"]}.{extension}"'
        return response

    @app.get("/api/admin/orders/<int:oid>/map-qr")
    @owner
    def order_map_qr(oid):
        # QR code da via do motoboy: abre o endereço da entrega no mapa. oid=0 é a notinha de teste (endereço da loja).
        import segno
        if oid:
            order = one("SELECT address FROM orders WHERE id=? AND store_id=?", (oid, g.store["id"]))
            if not order or not order["address"]:
                abort(404)
            place = order["address"]
        else:
            place = g.store["address"] or g.store["name"]
        code = segno.make("https://www.google.com/maps/search/?api=1&query=" + url_quote(place), error="m")
        output = io.BytesIO()
        code.save(output, kind="svg", scale=4, border=1, xmldecl=False)
        return app.response_class(output.getvalue(), mimetype="image/svg+xml")

    @app.get("/media/<filename>")
    def media(filename):
        if not re.fullmatch(r"[a-f0-9]{32}\.webp", filename):
            abort(404)
        return send_from_directory(app.config["UPLOAD_DIR"], filename, mimetype="image/webp", max_age=31536000)

    @app.get("/api/session")
    def get_session():
        session.setdefault("csrf", secrets.token_urlsafe(32))
        user = one("SELECT id,name,email,auth_version,platform_admin FROM users WHERE id=?", (session.get("uid", -1),))
        authenticated = bool(user and user["auth_version"] == session.get("version"))
        return jsonify(csrf=session["csrf"], user={"id": user["id"], "name": user["name"], "email": user["email"], "platform_admin": bool(user["platform_admin"])} if authenticated else None,
                       registration=app.config["ALLOW_REGISTRATION"], recovery_available=mail_ready(app))

    def establish(user):
        db().execute("UPDATE users SET last_login_at=? WHERE id=?", (now(), user["id"]))
        session.clear()
        session.update(uid=user["id"], version=user["auth_version"], csrf=secrets.token_urlsafe(32))
        session.permanent = True
        return jsonify(csrf=session["csrf"], user={"id": user["id"], "name": user["name"], "email": user["email"], "platform_admin": bool(user["platform_admin"])})

    @app.post("/api/auth/register")
    def register():
        limited("register", 5, 3600)
        if not app.config["ALLOW_REGISTRATION"]:
            abort(403, description="Novos cadastros estão fechados.")
        value = data()
        name, email = text(value, "name", 2, 100), text(value, "email", 5, 254).lower()
        password, store_name = text(value, "password", 10, 128), text(value, "store_name", 2, 100)
        slug = text(value, "slug", 3, 60).lower()
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or slug in ("admin", "api", "painel", "entrar", "static", "media"):
            abort(400, description="Use letras sem acentos, números e hífens no endereço da loja.")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            abort(400, description="E-mail inválido.")
        if value.get("accept_terms") is not True:
            abort(400, description="Para criar a loja, aceite os Termos de uso e a Política de privacidade.")
        hashed = generate_password_hash(password)
        # 1 mês grátis a partir de hoje, assinando ou não (ver billing.py).
        trial = add_month(datetime.now(timezone.utc)).isoformat(timespec="seconds")
        with transaction() as conn:
            uid = conn.execute("INSERT INTO users(name,email,password_hash,created_at,terms_accepted_at) VALUES(?,?,?,?,?)",
                               (name, email, hashed, now(), now())).lastrowid
            sid = conn.execute("INSERT INTO stores(owner_id,name,slug,created_at,trial_until,monthly_fee) VALUES(?,?,?,?,?,?)",
                               (uid, store_name, slug, now(), trial, app.config["PLAN_PRICE"])).lastrowid
            apply_exemptions(conn, app.config)
            conn.execute("INSERT INTO categories(store_id,name) VALUES(?,?)", (sid, "Destaques"))
        return establish(one("SELECT * FROM users WHERE id=?", (uid,))), 201

    @app.post("/api/auth/login")
    def login():
        limited("login", 15)
        value = data()
        email, password = text(value, "email", 1, 254).lower(), text(value, "password", 1, 128)
        # Além do limite por IP, limita tentativas por conta (protege contra ataque distribuído).
        limited("login-account:" + hashlib.sha256(email.encode()).hexdigest(), 10, 900, per_ip=False)
        user = one("SELECT * FROM users WHERE email=?", (email,))
        if not user or not check_password_hash(user["password_hash"], password):
            abort(401, description="E-mail ou senha incorretos.")
        if user["platform_admin"]:
            db().execute("INSERT INTO audit_log(actor_id,store_id,action,detail,created_at) VALUES(?,?,?,?,?)",
                         (user["id"], None, "auth.admin_login", request.remote_addr or "", now()))
        return establish(user)

    @app.post("/api/auth/logout")
    def logout():
        if session.get('uid') and session.get('csrf'):
            with transaction() as conn:
                conn.execute('DELETE FROM revoked_sessions WHERE expires_at<?',(now(),))
                conn.execute('INSERT INTO revoked_sessions(token_hash,expires_at) VALUES(?,?) ON CONFLICT(token_hash) DO NOTHING',
                    (hashlib.sha256(session['csrf'].encode()).hexdigest(),
                     (datetime.now(timezone.utc)+app.permanent_session_lifetime+timedelta(minutes=5)).isoformat(timespec='seconds')))
        session.clear()
        return jsonify(ok=True)

    @app.put("/api/auth/password")
    @owner
    def change_password():
        limited('password-change:'+str(g.user['id']),10,900,per_ip=False)
        value = data()
        old, new = text(value, "current_password", 1, 128), text(value, "new_password", 10, 128)
        user = one("SELECT * FROM users WHERE id=?", (g.user["id"],))
        if not check_password_hash(user["password_hash"], old):
            abort(400, description="Senha atual incorreta.")
        db().execute("UPDATE users SET password_hash=?,auth_version=auth_version+1 WHERE id=?",
                     (generate_password_hash(new), g.user["id"]))
        return establish(one("SELECT * FROM users WHERE id=?", (g.user["id"],)))

    @app.get("/api/store/<slug>")
    def catalog(slug):
        store = one("SELECT * FROM stores WHERE slug=?", (slug,))
        if not store:
            abort(404, description="Esta loja não foi encontrada.")
        recipes = recipe_map(db(), store['id'])
        rules = catalog_rule_map(db(),store['id'])
        products = []
        for raw in db().execute("SELECT * FROM products WHERE store_id=? AND active=1 ORDER BY featured DESC,position,id", (store['id'],)):
            priced = apply_rules(db(), store, raw, 'web', rules=rules.get(raw['id'],[]))
            if not priced['active']:
                continue
            product = product_dict(priced)
            option_availability(product,recipes)
            capacity, _ = recipe_info(recipes.get(raw['id'], []))
            if capacity is not None:
                product['stock'] = capacity if product['stock'] is None else min(capacity, product['stock'])
            products.append(product)
        public_suggestions(products, store["id"])
        return jsonify(store=store_dict(store), categories=rows("SELECT id,name,position FROM categories WHERE store_id=? ORDER BY position,id", (store["id"],)), products=products)

    def customer_orders_by_phone(conn, sid, phone):
        key = phone_key(phone)
        if len(key) < 10:
            return []
        found = conn.execute(f"SELECT id,phone,status,paid,loyalty_discount FROM orders WHERE store_id=? AND {PHONE_SQL} LIKE ?",
                             (sid, "%" + key[-9:])).fetchall()
        return [o for o in found if phone_key(o["phone"]) == key]

    def loyalty_status(conn, store, phone):
        if not store["loyalty_enabled"] or not phone:
            return None
        history = customer_orders_by_phone(conn, store["id"], phone)
        completed = sum(o["status"] == "completed" and o['paid'] for o in history)
        used = sum(o["status"] != "cancelled" and o["loyalty_discount"] > 0 for o in history)
        goal = max(1, store["loyalty_goal"])
        available = completed // goal > used
        return {"goal": goal, "reward": store["loyalty_reward"], "completed": completed, "available": available,
                "remaining": 0 if available else goal - completed % goal}

    def checkout_loyalty(conn, store, phone, value):
        if not store['loyalty_enabled'] or not phone:
            return None
        # A typed phone number is not proof of identity. In-person orders are
        # authorized by the operator; public checkout uses the existing OTP.
        if not getattr(g,'manual_order',False):
            if not value.get('wallet_token'):
                return None
            verified = app.extensions['wallet_phone'](conn,store['id'],value['wallet_token'])
            if verified != phone_key(phone):
                abort(403,description='A recompensa pertence ao WhatsApp confirmado.')
        return loyalty_status(conn,store,phone)

    def coupon_discount(conn, sid, code, subtotal, phone=""):
        if not code:
            return 0, None
        coupon = conn.execute("SELECT * FROM coupons WHERE store_id=? AND code=? AND active=1", (sid, code.upper())).fetchone()
        today = local_time(conn.execute('SELECT timezone FROM stores WHERE id=?', (sid,)).fetchone()).date().isoformat()
        if not coupon or (coupon["expires"] and coupon["expires"] < today) or (coupon["max_uses"] is not None and coupon["uses"] >= coupon["max_uses"]):
            abort(400, description="Cupom inválido, vencido ou esgotado.")
        if subtotal < coupon["minimum"]:
            abort(400, description=f"Este cupom exige R$ {coupon['minimum']/100:.2f} em produtos.")
        if coupon["first_order"]:
            if len(phone_key(phone)) < 10:
                abort(400, description="Informe seu WhatsApp para usar o cupom de primeira compra.")
            if any(o["status"] != "cancelled" for o in customer_orders_by_phone(conn, sid, phone)):
                abort(400, description="Este cupom é só para a primeira compra na loja.")
        discount = subtotal * coupon["value"] // 100 if coupon["kind"] == "percent" else coupon["value"]
        return min(discount, subtotal), coupon["id"]

    def price_items(conn, store, items, pricing_value=None):
        subtotal, quantities, prepared = 0, {}, []
        recipes = recipe_map(conn, store['id'])
        rules = catalog_rule_map(conn,store['id'])
        pricing_value = pricing_value if pricing_value is not None else (request.get_json(silent=True) or {})
        scheduled_price = schedule(store, pricing_value)
        pricing_moment = datetime.fromisoformat(scheduled_price) if scheduled_price else datetime.now(timezone.utc)
        for item in items:
            if not isinstance(item, dict):
                abort(400, description="Produto inválido.")
            pid, quantity = integer(item, "product_id", minimum=1), integer(item, "quantity", minimum=1, maximum=50)
            product = conn.execute("SELECT * FROM products WHERE id=? AND store_id=? AND active=1", (pid, store["id"])).fetchone()
            if not product:
                abort(400, description="Um produto não está mais disponível.")
            product = apply_rules(conn, store, product, 'dining' if getattr(g, 'manual_order', False) and pricing_value.get('account_id') else 'counter' if getattr(g, 'manual_order', False) else 'web', pricing_moment, rules=rules.get(pid,[]))
            if not product['active']:
                abort(409, description='Este produto não está disponível neste canal e horário.')
            if recipes.get(pid):
                _, product['unit_cost'] = recipe_info(recipes[pid])
            opts = json.loads(product['extras'])
            groups = json.loads(product['option_groups'])
            for option in opts + [o for group in groups for o in group['options']]:
                lines = recipes.get((pid, option['id']), [])
                if lines:
                    capacity, option['unit_cost'] = recipe_info(lines)
                    option['_recipe_cost'] = True
                    option['available'] = capacity != 0
            for group in groups:
                if group.get('recipe_share'):
                    for option in group['options']:
                        lines=recipes.get((pid,option['id']),[])
                        option['available']=all(i['active'] and i['stock']>0 for i in lines)
            product['extras'], product['option_groups'] = json.dumps(opts), json.dumps(groups)
            unit, cost, extras = choose_options(product, item.get("option_ids", []))
            subtotal += quantity * unit
            quantities[pid] = quantities.get(pid, 0) + quantity
            prepared.append((product, quantity, unit, extras, text(item, "notes", 0, 200), cost))
        return subtotal, quantities, prepared

    @app.post("/api/store/<slug>/quote")
    def quote(slug):
        limited("quote", 120)
        return order_quote(slug, data())

    def order_quote(slug, value):
        store = one("SELECT * FROM stores WHERE slug=?", (slug,))
        if not store:
            abort(404, description="Loja não encontrada.")
        accepting, status_text = store_status(store)
        if not schedule(store, value) and not accepting and not getattr(g, 'manual_order', False):
            abort(409, description="A loja não está aceitando pedidos agora. " + status_text + ".")
        mode, items = value.get("mode"), value.get("items")
        if mode not in ("delivery", "pickup") or not isinstance(items, list) or not 1 <= len(items) <= 50:
            abort(400, description="Sacola inválida.")
        subtotal, quantities, prepared = price_items(db(), store, items, value)
        ingredient_demand(recipe_map(db(), store['id']), selected_quantities(quantities, prepared))
        for product, quantity, unit, extras, notes, _ in prepared:
            if product["stock"] is not None and quantities[product["id"]] > product["stock"]:
                abort(409, description=f"Estoque insuficiente: {product['name']}.")
        if subtotal < store["minimum_order"]:
            abort(400, description=f"Pedido mínimo de R$ {store['minimum_order']/100:.2f} em produtos.")
        phone = text(value, "phone", 0, 20)
        discount, _ = coupon_discount(db(), store["id"], text(value, "coupon", 0, 30).upper(), subtotal, phone)
        loyalty = checkout_loyalty(db(), store, phone, value)
        reward = min(loyalty["reward"], subtotal - discount) if loyalty and loyalty["available"] else 0
        cashback = app.extensions['wallet_discount'](db(), store, value, subtotal-discount-reward)
        fee, zone = delivery_fee(store, mode, value, subtotal-discount-reward-cashback)
        app.extensions['credit_validate'](db(), store, value, subtotal-discount-reward-cashback+fee)
        return jsonify(subtotal=subtotal, discount=discount + reward + cashback, loyalty_discount=reward, loyalty=loyalty,
                       cashback_discount=cashback, delivery_fee=fee, zone=zone, total=subtotal-discount-reward-cashback+fee)

    @app.post("/api/store/<slug>/customer")
    def saved_customer(slug):
        """Cadastro do cliente nesta loja, pelo telefone: nome e último endereço de entrega dos pedidos dele."""
        limited("customer-lookup", 12)
        store = one("SELECT id FROM stores WHERE slug=?", (slug,))
        if not store:
            abort(404, description="Loja não encontrada.")
        key = phone_key(str(data().get("phone") or "")[:20])
        if len(key) not in (10, 11):
            return jsonify(found=False)
        history = [o for o in rows(f"""SELECT customer,phone,mode,address,zone,postal_code,keep_customer FROM orders
            WHERE store_id=? AND status!='cancelled' AND {PHONE_SQL} LIKE ? ORDER BY id DESC LIMIT 50""", (store["id"], "%" + key[-9:]))
                   if phone_key(o["phone"]) == key]
        if not history or not history[0]["keep_customer"]:
            return jsonify(found=False)
        last = next((o for o in history if o["mode"] == "delivery" and o["address"] and o["keep_customer"]), None)
        return jsonify(found=True, customer=history[0]["customer"], address=last["address"] if last else "",
                       zone=last["zone"] if last else "", cep=last["postal_code"] if last else "")

    @app.post("/api/store/<slug>/orders")
    def create_order(slug):
        limited("order", 30)
        return place_order(slug, data(), request.headers.get("Idempotency-Key", ""))

    def place_order(slug, value, key, source="web", chat_thread_id=None):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{16,100}", key):
            abort(400, description="Identificador do pedido inválido.")
        digest = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        contact_optional = getattr(g, 'manual_order', False) and value.get('mode') == 'pickup'
        customer, phone = text(value, "customer", 2, 100), text(value, "phone", 0 if contact_optional else 10, 20)
        if (phone or not contact_optional) and (not re.fullmatch(r"[0-9+() \-]{10,20}", phone) or len(re.sub(r"\D", "", phone)) not in (10, 11, 12, 13)):
            abort(400, description="Informe um telefone com DDD.")
        mode, payment = value.get("mode"), value.get("payment")
        if mode not in ("delivery", "pickup"):
            abort(400, description="Escolha entrega ou retirada.")
        address = text(value, "address", 8 if mode == "delivery" else 0, 400)
        payer_email = text(value,"payment_email",0,254)
        if payment in ("pix_online","card_online") and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",payer_email):
            abort(400,description="Informe seu e-mail para o pagamento online.")
        notes = text(value, "notes", 0, 500)
        coupon_code = text(value, "coupon", 0, 30).upper()
        change_for = value.get("change_for")
        if change_for is not None:
            change_for = integer(value, "change_for", minimum=0, maximum=1_000_000)
        items = value.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            abort(400, description="Adicione produtos à sacola.")
        with transaction() as conn:
            store = conn.execute("SELECT * FROM stores WHERE slug=?", (slug,)).fetchone()
            if not store:
                abort(404, description="Loja não encontrada.")
            previous = conn.execute("SELECT * FROM orders WHERE store_id=? AND idempotency_key=?", (store["id"], key)).fetchone()
            if previous:
                if previous["payload_hash"] != digest:
                    abort(409, description="Este identificador já pertence a outro pedido.")
                return jsonify(token=previous["tracking_token"], number=previous["number"], total=previous["total"]), 200
            if source == 'whatsapp':
                from inbox_service import sending_since, preferences, read_json
                thread = conn.execute('SELECT * FROM inbox_threads WHERE id=? AND store_id=?', (chat_thread_id, store['id'])).fetchone()
                cart = read_json(conn, f"inbox.cart.{store['id']}.{chat_thread_id}", {})
                if not thread or thread['assigned_to'] or thread['state'] != 'open' or not store['inbox_bot'] or not sending_since(conn,store['id']) or not preferences(conn,store['id']).get('chat_enabled') or cart.get('key') != key or cart.get('stage') != 'processing':
                    abort(409,description='A montagem foi interrompida ou assumida pela equipe. Confira com o atendente.')
                if cart.get('submitted_at','') < (datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat(timespec='seconds'):
                    abort(409,description='A confirmação expirou. Monte novamente o pedido para conferir as condições atuais.')
            accepting, status_text = store_status(store)
            scheduled = schedule(store, value)
            if not store["enabled"] or (not accepting and not scheduled and not getattr(g, 'manual_order', False)):
                abort(409, description="A loja não está aceitando pedidos agora. " + status_text + ".")
            if (payment not in json.loads(store["payments"]) and not (payment == 'credit' and getattr(g,'manual_order',False))) or (payment in ("pix_online","card_online") and not store["mp_token"]):
                abort(400, description="Forma de pagamento indisponível.")
            subtotal, quantities, prepared = price_items(conn, store, items, value)
            if subtotal < store["minimum_order"]:
                abort(400, description=f"Pedido mínimo de R$ {store['minimum_order']/100:.2f} em produtos.")
            for pid, quantity in quantities.items():
                product = conn.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
                if product["stock"] is not None:
                    if quantity > product["stock"]:
                        abort(409, description=f"Estoque insuficiente: {product['name']}.")
                    conn.execute("UPDATE products SET stock=stock-? WHERE id=?", (quantity, pid))
            discount, coupon_id = coupon_discount(conn, store["id"], coupon_code, subtotal, phone)
            loyalty = checkout_loyalty(conn, store, phone, value)
            reward = min(loyalty["reward"], subtotal - discount) if loyalty and loyalty["available"] else 0
            discount += reward
            cashback = app.extensions['wallet_discount'](conn, store, value, subtotal-discount)
            discount += cashback
            fee, zone = delivery_fee(store, mode, value, subtotal-discount)
            total = subtotal - discount + fee
            app.extensions['credit_validate'](conn, store, value, total)
            if "expected_total" in value and integer(value, "expected_total", maximum=10**14) != total:
                abort(409, description="O preço mudou. Confira o novo total antes de confirmar.")
            if payment == "cash" and change_for is not None and change_for < total:
                abort(400, description="O valor para troco deve cobrir o total.")
            token, stamp = secrets.token_urlsafe(32), now()
            number = conn.execute("SELECT COALESCE(MAX(number),1000)+1 FROM orders WHERE store_id=?", (store["id"],)).fetchone()[0]
            oid = conn.execute("""INSERT INTO orders(store_id,number,tracking_hash,customer,phone,mode,address,payment,change_for,notes,
                subtotal,discount,delivery_fee,total,coupon_id,idempotency_key,payload_hash,tracking_token,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (store["id"], number, hashlib.sha256(token.encode()).hexdigest(),
                customer, phone, mode, address if mode == "delivery" else "", payment, change_for if payment == "cash" else None, notes,
                subtotal, discount, fee, total, coupon_id, key, digest, token, stamp, stamp)).lastrowid
            if total==0 and payment in ('pix_online','card_online'):
                conn.execute('UPDATE orders SET paid=1 WHERE id=?',(oid,))
            if value.get('remember') is False:
                conn.execute('UPDATE orders SET keep_customer=0 WHERE id=?',(oid,))
            reserve_ingredients(conn, store['id'], quantities, oid, number, stamp, prepared)
            app.extensions['attach_dining'](conn, store, oid, value)
            app.extensions['wallet_reserve'](conn, store, oid, value, cashback, subtotal-discount)
            app.extensions['credit_attach'](conn, store, oid, value, total)
            app.extensions['save_destination'](conn, oid, value)
            cep=text(value,'cep',0,9)
            if cep and not re.fullmatch(r'\d{5}-?\d{3}',cep):
                abort(400,description='Informe um CEP válido, com oito dígitos.')
            conn.execute('UPDATE orders SET postal_code=?,payer_email=? WHERE id=?',(cep.replace('-','') if mode=='delivery' else '',payer_email if payment in ('pix_online','card_online') else '',oid))
            app.extensions['marketing_order'](conn, store['id'], oid, value)
            fees=json.loads(store['payment_fees'])
            conn.execute("UPDATE orders SET loyalty_discount=? WHERE id=?", (reward, oid))
            conn.execute("UPDATE orders SET delivery_cost=?,payment_fee=?,platform_fee=?,source=?,zone=?,scheduled_for=? WHERE id=?",
                (store['default_delivery_cost'] if mode=='delivery' else 0,
                 (total*fees.get(payment,0)+5000)//10000,
                 ((subtotal-discount)*store['commission_bps']+5000)//10000,
                 'counter' if getattr(g,'manual_order',False) else source,zone,scheduled,oid))
            for raw_item, (product, quantity, unit, extras, item_notes, cost) in zip(items, prepared):
                source_id, source_name = attribution(raw_item, product, prepared, store["id"])
                conn.execute("INSERT INTO order_items(order_id,product_id,name,quantity,unit_price,unit_cost,extras,notes,production_sector,kitchen_state,suggested_by,suggested_by_name) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             (oid, product["id"], product["name"], quantity, unit, cost, json.dumps([{k:v for k,v in x.items() if k!='unit_cost' and not k.startswith('_')} for x in extras]), item_notes, product['production_sector'], 'preparing' if store['auto_accept'] and not scheduled and (payment not in ('pix_online','card_online') or total==0) else 'new', source_id, source_name))
            for pid, quantity in quantities.items():
                balance=conn.execute('SELECT stock FROM products WHERE id=?',(pid,)).fetchone()[0]
                if balance is not None:
                    conn.execute('INSERT INTO stock_movements(store_id,product_id,delta,balance,reason,created_at) VALUES(?,?,?,?,?,?)',
                        (store['id'],pid,-quantity,balance,'Venda #'+str(number),stamp))
            conn.execute("INSERT INTO order_events(order_id,status,created_at) VALUES(?,?,?)", (oid, "new", stamp))
            if store['auto_accept'] and not scheduled and (payment not in ('pix_online','card_online') or total==0):
                conn.execute("UPDATE orders SET status='preparing' WHERE id=?", (oid,))
                conn.execute("INSERT INTO order_events(order_id,status,created_at) VALUES(?,?,?)", (oid, "preparing", stamp))
            if coupon_id:
                conn.execute("UPDATE coupons SET uses=uses+1 WHERE id=?", (coupon_id,))
        app.extensions["on_new_order"](store["id"], oid)
        if store['auto_accept'] and not scheduled and (payment not in ('pix_online','card_online') or total==0):
            app.extensions["on_status"](store["id"],oid,"preparing")
        if payment in ("pix_online","card_online") and total>0:
            try:
                app.extensions["online_create"](store["id"],oid,"pix" if payment=="pix_online" else "card")
            except PaymentError:
                app.logger.warning("Pagamento online ainda não gerado para o pedido %s", oid)
        if not getattr(g, "manual_order", False):
            when = (" • agendado " + datetime.fromisoformat(scheduled).astimezone(ZoneInfo(store['timezone'])).strftime("%d/%m %H:%M")) if scheduled else ""
            notify_store(app, store["id"], {"title": f"Novo pedido #{number}", "tag": f"pedido-{oid}", "url": "/painel",
                                            "body": f"{customer} • R$ {total/100:.2f}".replace(".", ",") + (" • entrega" if mode == "delivery" else " • retirada") + when})
        return jsonify(token=token, number=number, total=total), 201

    app.extensions['chat_catalog'] = lambda slug: catalog(slug).get_json()
    app.extensions['chat_quote'] = lambda slug, value: order_quote(slug, value).get_json()
    app.extensions['chat_place_order'] = place_order

    @app.post('/api/admin/orders')
    @owner
    def manual_order():
        g.manual_order=True
        return create_order(g.store['slug'])

    @app.get("/api/track/<token>")
    def track(token):
        if not 30 <= len(token) <= 100:
            abort(404, description="Pedido não encontrado.")
        order = one("SELECT * FROM orders WHERE tracking_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
        if not order:
            abort(404, description="Pedido não encontrado.")
        store = one("SELECT * FROM stores WHERE id=?", (order["store_id"],))
        if order["payment"] in ("pix_online","card_online"):
            last = order["pix_checked_at"]
            if not last or datetime.fromisoformat(last) < datetime.now(timezone.utc) - timedelta(seconds=8):
                try:
                    sync_pix(order, store)
                except PaymentError:
                    pass
                order = one("SELECT * FROM orders WHERE id=?", (order["id"],))
        public = order_dict(order, False)
        # A newly created tracking link does not prove ownership of the typed
        # phone. Do not expose that person's historical purchases/rewards.
        public["loyalty"] = None
        public["loyalty_discount"] = order["loyalty_discount"]
        if order["payment"] == "pix_online":
            public["pix"] = {"code": app.extensions["online_state"](order)["code"], "expires": order["pix_expires"],
                             "expired": bool(order["pix_expires"] and datetime.fromisoformat(order["pix_expires"]) < datetime.now(timezone.utc))}
        if order["payment"] in ("pix_online","card_online"):
            public["online_payment"]=app.extensions["online_state"](order)
        return jsonify(order=public, store=store_dict(store))

    def mp_token(store):
        token = unseal(app.config["SECRET_KEY"], store["mp_token"])
        if not token:
            raise PaymentError("Conta do Mercado Pago não conectada.")
        return token

    def create_pix(store_id, oid):
        return app.extensions['online_create'](store_id,oid,'pix')

    def sync_pix(order, store):
        return app.extensions['online_sync'](order,store)

    @app.get("/api/track/<token>/pix.svg")
    def pix_qrcode(token):
        import segno
        order = one("SELECT * FROM orders WHERE tracking_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
        if not order or order["payment"] != "pix_online" or not order["pix_code"] or order["paid"]:
            abort(404, description="Pix não encontrado.")
        payment=app.extensions['online_state'](order)
        if order['status']=='cancelled' or payment['status']!='pending' or not payment['code']:
            abort(404,description='Pix não disponível para pagamento.')
        output = io.BytesIO()
        segno.make(payment['code'], error="m").save(output, kind="svg", scale=8, border=2, xmldecl=False)
        response = app.response_class(output.getvalue(), mimetype="image/svg+xml")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/track/<token>/pix")
    def renew_pix(token):
        limited("pix-renew", 10)
        order = one("SELECT * FROM orders WHERE tracking_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
        if not order or order["payment"] != "pix_online":
            abort(404, description="Pedido não encontrado.")
        if order["paid"] or order["status"] == "cancelled":
            abort(409, description="Este pedido não precisa de um novo Pix.")
        save_payment_email(order,data())
        if order["pix_attempts"] >= 5:
            abort(409, description="Limite de tentativas atingido. Fale com a loja.")
        if order["pix_code"] and order["pix_expires"] and datetime.fromisoformat(order["pix_expires"]) > datetime.now(timezone.utc):
            return jsonify(ok=True)
        try:
            create_pix(order["store_id"], order["id"])
        except PaymentError as error:
            abort(502, description=str(error))
        return jsonify(ok=True)

    def save_payment_email(order,value):
        email=text(value,'payment_email',0,254)
        if not order['payer_email']:
            if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',email):
                abort(400,description='Informe seu e-mail para o pagamento online.')
            db().execute("UPDATE orders SET payer_email=? WHERE id=? AND paid=0 AND status!='cancelled' AND payer_email=''",(email,order['id']))

    @app.post('/api/track/<token>/payment')
    def online_order_start(token):
        limited('online-start',10)
        order=one('SELECT * FROM orders WHERE tracking_hash=?',(hashlib.sha256(token.encode()).hexdigest(),))
        if not order or order['payment'] not in ('pix_online','card_online'):abort(404)
        if order['paid'] or order['status']=='cancelled':abort(409,description='Este pedido não precisa de outro pagamento.')
        save_payment_email(order,data())
        try:
            app.extensions['online_create'](order['store_id'],order['id'],'pix' if order['payment']=='pix_online' else 'card')
        except PaymentError as error:abort(502,description=str(error))
        return jsonify(payment=app.extensions['online_state'](order))

    @app.post('/api/admin/orders/<int:oid>/payment/check')
    @owner
    def online_order_check(oid):
        limited('online-check',30)
        order=owned('orders',oid)
        if order['payment'] not in ('pix_online','card_online'):abort(400)
        try:app.extensions['online_sync'](order,g.store)
        except PaymentError as error:abort(502,description=str(error))
        return jsonify(payment=app.extensions['online_state'](order))

    @app.post('/api/admin/orders/<int:oid>/payment/refund')
    @owner
    def online_order_refund(oid):
        if g.role!='owner':abort(403)
        if data().get('confirm') is not True:abort(400,description='Confirme o estorno integral deste pagamento.')
        order=owned('orders',oid)
        if order['payment'] not in ('pix_online','card_online'):abort(400)
        try:app.extensions['online_refund'](g.store,order)
        except PaymentError as error:abort(502,description=str(error))
        return jsonify(payment=app.extensions['online_state'](order))

    @app.post("/webhooks/mercadopago/<key>")
    def mercadopago_webhook(key):
        limited("mp-webhook", 300, 60)
        store = one("SELECT * FROM stores WHERE mp_webhook_key=?", (key,)) if re.fullmatch(r"[A-Za-z0-9_-]{20,80}", key) else None
        if not store:
            return jsonify(ok=True)
        body = request.get_json(silent=True) or {}
        if not isinstance(body,dict):abort(400)
        data_value=body.get('data') or {}
        if not isinstance(data_value,dict):abort(400)
        payment_id=str(data_value.get('id') or request.args.get('data.id') or request.args.get('id') or '')
        if payment_id.isdigit() and len(payment_id)<30:
            try:app.extensions['online_webhook'](store,payment_id)
            except PaymentError:
                # A retry must be made by the provider; do not acknowledge a failed verification.
                return jsonify(error='Não foi possível conferir o pagamento.'),503
        return jsonify(ok=True)

    @app.put("/api/admin/payments/mercadopago")
    @owner
    def mp_connect():
        token = text(data(), "access_token", 20, 200)
        if not re.fullmatch(r"(APP_USR|TEST)-[A-Za-z0-9-]+", token):
            abort(400, description="Cole o Access Token do Mercado Pago (começa com APP_USR-).")
        try:
            account = app.extensions["mercadopago"].me(token)
        except PaymentError as error:
            abort(400, description="Token não aceito pelo Mercado Pago. Confira se copiou o Access Token de produção. " + str(error))
        label = account.get("nickname") or account.get("email") or str(account.get("id", ""))
        with transaction() as conn:
            pending=conn.execute("SELECT id,collector_id FROM order_payment_attempts WHERE store_id=? AND status IN ('creating','pending','uncertain','authorized','in_process','in_mediation','review') LIMIT 1",(g.store['id'],)).fetchone()
            if pending and str(account.get('id',''))!=pending['collector_id']:
                abort(409,description='Confira ou cancele as cobranças pendentes antes de trocar a conta Mercado Pago.')
            current=conn.execute('SELECT mp_webhook_key FROM stores WHERE id=?',(g.store['id'],)).fetchone()
            key = current['mp_webhook_key'] or secrets.token_urlsafe(24)
            conn.execute("UPDATE stores SET mp_token=?,mp_account=?,mp_webhook_key=? WHERE id=?",
                         (seal(app.config["SECRET_KEY"], token), label, key, g.store["id"]))
        return jsonify(connected=True, account=label)

    @app.delete("/api/admin/payments/mercadopago")
    @owner
    def mp_disconnect():
        with transaction() as conn:
            if conn.execute("SELECT id FROM order_payment_attempts WHERE store_id=? AND status IN ('creating','pending','uncertain','authorized','in_process','in_mediation','review') LIMIT 1",(g.store['id'],)).fetchone():
                abort(409,description='Confira ou cancele as cobranças pendentes antes de desconectar o Mercado Pago.')
            current=conn.execute('SELECT payments FROM stores WHERE id=?',(g.store['id'],)).fetchone()
            payments = [p for p in json.loads(current['payments']) if p not in ("pix_online","card_online")] or ["cash"]
            conn.execute("UPDATE stores SET mp_token='',mp_account='',payments=? WHERE id=?", (json.dumps(payments), g.store["id"]))
        return jsonify(connected=False)

    @app.post("/api/track/<token>/review")
    def review_order(token):
        limited("review", 20)
        value = data()
        rating = integer(value, "rating", minimum=1, maximum=5)
        comment = text(value, "comment", 0, 500)
        with transaction() as conn:
            order = conn.execute("SELECT * FROM orders WHERE tracking_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
            if not order:
                abort(404, description="Pedido não encontrado.")
            if order["status"] != "completed":
                abort(409, description="Você pode avaliar quando o pedido for concluído.")
            if order["rating"] is not None:
                abort(409, description="Este pedido já foi avaliado. Obrigado!")
            conn.execute("UPDATE orders SET rating=?,review=?,reviewed_at=? WHERE id=?", (rating, comment, now(), order["id"]))
        return jsonify(ok=True)

    @app.get("/api/admin/reviews")
    @owner
    def reviews():
        stats = one("SELECT COUNT(rating) AS total,AVG(rating) AS average FROM orders WHERE store_id=? AND rating IS NOT NULL", (g.store["id"],))
        return jsonify(total=stats["total"], average=round(float(stats["average"]), 1) if stats["average"] is not None else None,
                       reviews=rows("SELECT number,customer,rating,review,reviewed_at FROM orders WHERE store_id=? AND rating IS NOT NULL ORDER BY reviewed_at DESC LIMIT 50", (g.store["id"],)))

    @app.get("/api/admin/store")
    @owner
    def admin_store():
        return jsonify(store=store_dict(g.store, True), role=g.role, role_label=ROLE_LABELS[g.role])

    @app.get("/sw.js")
    def service_worker():
        response = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript", max_age=0)
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/api/admin/push/key")
    @owner
    def push_key():
        return jsonify(public_key=vapid_keys(app.config, db())[1])

    @app.post("/api/admin/push/subscribe")
    @owner
    def push_subscribe():
        limited('push-subscribe:'+str(g.user['id']),30,3600,per_ip=False)
        value = data()
        endpoint = text(value, "endpoint", 20, 600)
        keys = value.get("keys")
        if not valid_push_endpoint(endpoint) or not isinstance(keys, dict):
            abort(400, description="Assinatura de aviso inválida.")
        p256dh, auth_key = text(keys, "p256dh", 20, 200), text(keys, "auth", 10, 100)
        if not valid_push_keys(p256dh, auth_key):
            abort(400,description='Chaves do aviso inválidas. Ative os avisos novamente neste aparelho.')
        with transaction() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
            if conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id=?", (g.user["id"],)).fetchone()[0] >= 10:
                conn.execute("DELETE FROM push_subscriptions WHERE id=(SELECT MIN(id) FROM push_subscriptions WHERE user_id=?)", (g.user["id"],))
            conn.execute("INSERT INTO push_subscriptions(store_id,user_id,endpoint,p256dh,auth,created_at) VALUES(?,?,?,?,?,?)",
                         (g.store["id"], g.user["id"], endpoint, p256dh, auth_key, now()))
        return jsonify(ok=True), 201

    @app.post("/api/admin/push/unsubscribe")
    @owner
    def push_unsubscribe():
        endpoint = text(data(), "endpoint", 1, 600)
        db().execute("DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?", (endpoint, g.user["id"]))
        return jsonify(ok=True)

    @app.post("/api/admin/push/test")
    @owner
    def push_test():
        limited("push-test", 10)
        sent = notify_store(app, g.store["id"], {"title": "Teste de aviso", "body": "Tudo certo! Os pedidos novos vão chegar assim.",
                                                 "tag": "teste", "url": "/painel"}, user_id=g.user["id"])
        return jsonify(ok=True, sent=sent)

    @app.post("/api/admin/store/open")
    @owner
    def set_open():
        is_open = boolean(data(), "open")
        if is_open and not g.store["enabled"]:
            abort(403, description="Loja suspensa pela plataforma. Entre em contato com o suporte.")
        db().execute("UPDATE stores SET open=? WHERE id=?", (is_open, g.store["id"]))
        return jsonify(store=store_dict(one("SELECT * FROM stores WHERE id=?", (g.store["id"],)), True))

    def team_member(mid):
        member = one("SELECT * FROM store_members WHERE id=? AND store_id=?", (mid, g.store["id"]))
        if not member:
            abort(404, description="Pessoa da equipe não encontrada.")
        return member

    def role_field(value):
        role = value.get("role")
        if role not in ("manager", "cashier", "kitchen"):
            abort(400, description="Escolha a função: gerente, caixa ou cozinha.")
        return role

    @app.get("/api/admin/team")
    @owner
    def team_list():
        return jsonify(members=rows("""SELECT m.id,m.role,m.active,m.created_at,u.name,u.email,u.last_login_at FROM store_members m
            JOIN users u ON u.id=m.user_id WHERE m.store_id=? ORDER BY m.active DESC,u.name""", (g.store["id"],)))

    @app.post("/api/admin/team")
    @owner
    def team_add():
        value = data()
        name, email = text(value, "name", 2, 100), text(value, "email", 5, 254).lower()
        password, role = text(value, "password", 10, 128), role_field(value)
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            abort(400, description="E-mail inválido.")
        if one("SELECT COUNT(*) FROM store_members WHERE store_id=?", (g.store["id"],))[0] >= 30:
            abort(409, description="Limite de 30 pessoas na equipe.")
        if one("SELECT id FROM users WHERE email=?", (email,)):
            abort(409, description="Este e-mail já tem uma conta. Use outro e-mail para esta pessoa.")
        with transaction() as conn:
            uid = conn.execute("INSERT INTO users(name,email,password_hash,created_at) VALUES(?,?,?,?)",
                               (name, email, generate_password_hash(password), now())).lastrowid
            mid = conn.execute("INSERT INTO store_members(store_id,user_id,role,created_at) VALUES(?,?,?,?)",
                               (g.store["id"], uid, role, now())).lastrowid
            conn.execute("INSERT INTO audit_log(actor_id,store_id,action,detail,created_at) VALUES(?,?,?,?,?)",
                         (g.user["id"], g.store["id"], "team.add", f"{email} ({ROLE_LABELS[role]})", now()))
        return jsonify(id=mid), 201

    @app.patch("/api/admin/team/<int:mid>")
    @owner
    def team_update(mid):
        member, value = team_member(mid), data()
        role = role_field(value) if "role" in value else member["role"]
        active = boolean(value, "active", bool(member["active"]))
        with transaction() as conn:
            conn.execute("UPDATE store_members SET role=?,active=? WHERE id=?", (role, active, mid))
            if role != member["role"] or active != member["active"]:
                # Encerra as sessões abertas para valer a nova permissão na hora.
                conn.execute("UPDATE users SET auth_version=auth_version+1 WHERE id=?", (member["user_id"],))
        return jsonify(ok=True)

    @app.post("/api/admin/team/<int:mid>/password")
    @owner
    def team_password(mid):
        member = team_member(mid)
        password = text(data(), "password", 10, 128)
        db().execute("UPDATE users SET password_hash=?,auth_version=auth_version+1 WHERE id=?",
                     (generate_password_hash(password), member["user_id"]))
        return jsonify(ok=True)

    @app.put("/api/admin/store")
    @owner
    def update_store():
        value = data()
        name, description = text(value, "name", 2, 100), text(value, "description", 0, 500)
        phone, address = text(value, "phone", 0, 20), text(value, "address", 0, 400)
        color = text(value, "color", 7, 7)
        if not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
            abort(400, description="Cor inválida.")
        payments = value.get("payments", [])
        if not g.store['enabled'] and value.get('open'):
            abort(403,description='Loja suspensa pela plataforma. Entre em contato com o suporte.')
        if not isinstance(payments, list) or not payments or any(p not in ("pix", "pix_online", "card_online", "cash", "card") for p in payments):
            abort(400, description="Selecione ao menos uma forma de pagamento.")
        if any(p in payments for p in ("pix_online","card_online")) and not g.store["mp_token"]:
            abort(400, description="Conecte sua conta do Mercado Pago para receber Pix ou cartão online.")
        pix = text(value, "pix_key", 0, 200)
        if "pix" in payments and not pix and "pix_online" not in payments:
            abort(400, description="Informe sua chave Pix ou desative Pix.")
        hours = hours_field(value) if "hours" in value else json.loads(g.store["hours"] or "{}")
        zones = zones_field(value) if "delivery_zones" in value else json.loads(g.store["delivery_zones"] or "[]")
        auto_hours = boolean(value, "auto_hours", bool(g.store["auto_hours"]))
        allow_scheduling = boolean(value, "allow_scheduling", bool(g.store["allow_scheduling"]))
        loyalty_enabled = boolean(value, "loyalty_enabled", bool(g.store["loyalty_enabled"]))
        loyalty_goal = integer(value, "loyalty_goal", g.store["loyalty_goal"], minimum=2, maximum=100)
        loyalty_reward = integer(value, "loyalty_reward", g.store["loyalty_reward"], minimum=100, maximum=100_000)
        if auto_hours and not hours:
            abort(400, description="Informe ao menos um dia de funcionamento ou desative o horário automático.")
        db().execute("""UPDATE stores SET name=?,description=?,phone=?,address=?,color=?,logo=?,banner=?,open=?,
            delivery_fee=?,minimum_order=?,delivery_minutes=?,pix_key=?,payments=?,hours=?,auto_hours=?,delivery_zones=?,allow_scheduling=?,loyalty_enabled=?,loyalty_goal=?,loyalty_reward=? WHERE id=?""",
            (name, description, phone, address, color, image_url(value.get("logo", "")), image_url(value.get("banner", "")),
             boolean(value, "open"), integer(value, "delivery_fee"), integer(value, "minimum_order"),
             text(value, "delivery_minutes", 2, 40), pix, json.dumps(list(dict.fromkeys(payments))),
             json.dumps(hours), int(auto_hours), json.dumps(zones, ensure_ascii=False), int(allow_scheduling), loyalty_enabled, loyalty_goal, loyalty_reward, g.store["id"]))
        return jsonify(store=store_dict(one("SELECT * FROM stores WHERE id=?", (g.store["id"],)), True))

    @app.post("/api/admin/upload")
    @owner
    def upload():
        file = request.files.get("file")
        if not file:
            abort(400, description="Selecione uma imagem.")
        try:
            Image.MAX_IMAGE_PIXELS = 20_000_000
            picture = Image.open(file.stream)
            if picture.format not in ("PNG", "JPEG", "WEBP") or picture.width * picture.height > 20_000_000:
                abort(400, description="Use PNG, JPEG ou WebP com até 20 megapixels.")
            picture.load()
            picture = ImageOps.exif_transpose(picture)
            picture.thumbnail((1800, 1800))
            picture = picture.convert("RGB")
            filename = secrets.token_hex(16) + ".webp"
            output = io.BytesIO()
            picture.save(output, "WEBP", quality=85)
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError, ValueError):
            abort(400, description="Envie uma foto PNG, JPEG ou WebP válida.")
        if app.config["STORAGE_UPLOAD_URL"]:
            url = put_image(app.config, g.store["id"], filename, output.getvalue())
        else:
            (Path(app.config["UPLOAD_DIR"]) / filename).write_bytes(output.getvalue())
            url = "/media/" + filename
        return jsonify(url=url), 201

    @app.get("/api/admin/products")
    @owner
    def admin_products():
        return jsonify(products=[product_dict(p, True) for p in db().execute("SELECT * FROM products WHERE store_id=? ORDER BY position,id", (g.store["id"],))],
                       categories=rows("SELECT * FROM categories WHERE store_id=? ORDER BY position,id", (g.store["id"],)))

    @app.get('/api/admin/pos/catalog')
    @owner
    def pos_catalog():
        channel = 'dining' if request.args.get('channel') == 'dining' else 'counter'
        recipes = recipe_map(db(), g.store['id'])
        rules = catalog_rule_map(db(),g.store['id'])
        result = []
        for raw in db().execute('SELECT * FROM products WHERE store_id=? AND active=1 ORDER BY position,id', (g.store['id'],)):
            product = product_dict(apply_rules(db(), g.store, raw, channel, rules=rules.get(raw['id'],[])))
            if not product['active']:
                continue
            capacity, _ = recipe_info(recipes.get(product['id'], []))
            if capacity is not None:
                product['stock'] = min(product['stock'], capacity) if product['stock'] is not None else capacity
            option_availability(product,recipes)
            result.append(product)
        return jsonify(products=result, categories=rows('SELECT * FROM categories WHERE store_id=? ORDER BY position,id', (g.store['id'],)), store=store_dict(g.store),
                       credit_enabled=bool(one('SELECT id FROM credit_accounts WHERE store_id=? AND active=1 AND credit_limit>0 LIMIT 1',(g.store['id'],))))

    @app.post('/api/admin/pos/quote')
    @owner
    def pos_quote():
        g.manual_order = True
        return quote(g.store['slug'])

    @app.post("/api/admin/categories")
    @owner
    def create_category():
        value = data()
        cid = db().execute("INSERT INTO categories(store_id,name,position) VALUES(?,?,?)",
                           (g.store["id"], text(value, "name", 1, 80), integer(value, "position"))).lastrowid
        return jsonify(id=cid), 201

    @app.delete("/api/admin/categories/<int:cid>")
    @owner
    def delete_category(cid):
        owned("categories", cid)
        with transaction() as conn:
            conn.execute("UPDATE products SET category_id=NULL WHERE category_id=? AND store_id=?", (cid, g.store["id"]))
            conn.execute("DELETE FROM categories WHERE id=?", (cid,))
        return jsonify(ok=True)

    def recipe_share(group, name):
        # Grupos antigos foram gravados com 0/1; o painel devolve esse valor ao editar.
        value = group.get("recipe_share", False)
        if not isinstance(value, (bool, int)) or value not in (0, 1):
            abort(400, description=f"No grupo {name}, a divisão da receita é inválida.")
        return bool(value)

    def product_fields(value):
        category = value.get("category_id")
        if category is not None:
            if not isinstance(category, int) or isinstance(category, bool):
                abort(400, description="Categoria inválida.")
            owned("categories", category)
        stock = value.get("stock")
        if stock is not None:
            stock = integer(value, "stock", minimum=0, maximum=1_000_000)
        extras = value.get("extras", [])
        if not isinstance(extras, list) or len(extras) > 12:
            abort(400, description="Use até 12 complementos.")
        sanitized, seen = [], set()
        for extra in extras:
            if not isinstance(extra, dict):
                abort(400, description="Complemento inválido.")
            eid = text(extra, "id", 1, 40)
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", eid) or eid in seen:
                abort(400, description="Identificador de complemento inválido ou duplicado.")
            seen.add(eid)
            sanitized.append({"id": eid, "name": text(extra, "name", 1, 80), "price": integer(extra, "price"),
                              "max_quantity": integer(extra, 'max_quantity', default=1, minimum=1, maximum=30),
                              "unit_cost":None if extra.get('unit_cost') is None else integer(extra,'unit_cost')})
        groups = value.get("option_groups", [])
        if not isinstance(groups, list) or len(groups) > 10:
            abort(400, description="Use até 10 grupos de escolha.")
        clean_groups = []
        group_ids = set()
        for group in groups:
            if not isinstance(group, dict):
                abort(400, description="Grupo de escolha inválido.")
            gid, gname = text(group, "id", 1, 40), text(group, "name", 1, 60)
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", gid) or gid in group_ids:
                abort(400, description="Identificador de grupo inválido.")
            group_ids.add(gid)
            options = group.get("options", [])
            if not isinstance(options, list) or not 1 <= len(options) <= 30:
                abort(400, description=f"O grupo {gname} precisa de 1 a 30 opções.")
            low, high = integer(group, "min", maximum=30), integer(group, "max", minimum=1, maximum=30)
            if low > high or low > sum(integer(o, "max_quantity", default=1, minimum=1, maximum=30) for o in options if isinstance(o, dict)):
                abort(400, description=f"No grupo {gname}, o mínimo não pode passar do máximo nem da quantidade de opções.")
            pricing = group.get("pricing", "sum")
            if pricing not in ("sum", "max", "average"):
                abort(400, description="Forma de cobrança do grupo inválida.")
            clean = []
            for option in options:
                if not isinstance(option, dict):
                    abort(400, description="Opção inválida.")
                oid = text(option, "id", 1, 40)
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", oid) or oid in seen:
                    abort(400, description="Identificador de opção inválido ou duplicado.")
                seen.add(oid)
                clean.append({"id": oid, "name": text(option, "name", 1, 80), "price": integer(option, "price"),
                              "max_quantity": integer(option, 'max_quantity', default=1, minimum=1, maximum=30),
                              "unit_cost": None if option.get("unit_cost") is None else integer(option, "unit_cost")})
            # Guarda o máximo escolhido pelo lojista. Se hoje houver menos opções, o cliente vê o limite das
            # opções (group_max), mas amanhã, com mais opções, o máximo volta sozinho.
            clean_groups.append({"id": gid, "name": gname, "min": low, "max": high, "pricing": pricing, "recipe_share":recipe_share(group, gname), "options": clean})
        required = any(g["min"] > 0 for g in clean_groups)
        return (category, text(value, "name", 2, 120), text(value, "description", 0, 500),
                integer(value, "price", minimum=0 if required else 1), image_url(value.get("image", "")), boolean(value, "active", True),
                boolean(value, "featured"), stock, json.dumps(sanitized), integer(value, "position"),
                None if value.get('unit_cost') is None else integer(value,'unit_cost'), integer(value,'low_stock',default=5,maximum=1000000),
                json.dumps(clean_groups, ensure_ascii=False),text({'sector':value.get('production_sector','Cozinha')},'sector',1,60))

    @app.post("/api/admin/products")
    @owner
    def create_product():
        fields = product_fields(data())
        with transaction() as conn:
            pid = conn.execute("""INSERT INTO products(store_id,category_id,name,description,price,image,active,featured,stock,extras,position,unit_cost,low_stock,option_groups,production_sector)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (g.store["id"], *fields)).lastrowid
            if fields[7] is not None:
                conn.execute('INSERT INTO stock_movements(store_id,product_id,delta,balance,reason,created_at) VALUES(?,?,?,?,?,?)',
                             (g.store['id'],pid,fields[7],fields[7],'Estoque inicial',now()))
        return jsonify(id=pid), 201

    @app.put("/api/admin/products/<int:pid>")
    @owner
    def update_product(pid):
        value=data()
        fields = list(product_fields(value))
        with transaction() as conn:
            previous=owned('products',pid)
            if 'production_sector' not in value:fields[-1]=previous['production_sector']
            if 'expected_stock' in value:
                expected=value['expected_stock']
                if expected is not None:
                    expected=integer(value,'expected_stock',maximum=1000000)
                if fields[7]==expected:
                    fields[7]=previous['stock']
                elif previous['stock']!=expected:
                    abort(409,description='O estoque mudou enquanto você editava. Atualize o cadastro antes de ajustar a quantidade.')
            conn.execute("""UPDATE products SET category_id=?,name=?,description=?,price=?,image=?,active=?,featured=?,
                         stock=?,extras=?,position=?,unit_cost=?,low_stock=?,option_groups=?,production_sector=? WHERE id=? AND store_id=?""", (*fields, pid, g.store["id"]))
            if fields[7] is not None and fields[7]!=previous['stock']:
                conn.execute('INSERT INTO stock_movements(store_id,product_id,delta,balance,reason,created_at) VALUES(?,?,?,?,?,?)',
                             (g.store['id'],pid,fields[7]-(previous['stock'] or 0),fields[7],'Ajuste no cadastro',now()))
        return jsonify(ok=True)

    @app.delete("/api/admin/products/<int:pid>")
    @owner
    def archive_product(pid):
        # Produto que nunca foi vendido some de vez; o que já está em pedido só é pausado,
        # para não quebrar o histórico de vendas.
        sid = g.store["id"]
        with transaction() as conn:
            owned("products", pid)
            if conn.execute("SELECT 1 FROM order_items WHERE product_id=? LIMIT 1", (pid,)).fetchone():
                conn.execute("UPDATE products SET active=0 WHERE id=? AND store_id=?", (pid, sid))
                return jsonify(ok=True, deleted=False)
            for table in ("recipes", "option_recipes", "catalog_rules", "stock_movements"):
                conn.execute(f"DELETE FROM {table} WHERE product_id=? AND store_id=?", (pid, sid))
            conn.execute("DELETE FROM products WHERE id=? AND store_id=?", (pid, sid))
        return jsonify(ok=True, deleted=True)

    @app.get("/api/admin/orders")
    @owner
    def admin_orders():
        status = request.args.get("status", "")
        if status and status not in STATUSES and status != "active":
            abort(400, description="Status inválido.")
        sql, params = "SELECT * FROM orders WHERE store_id=?", [g.store["id"]]
        if status == "active":
            sql += " AND status NOT IN ('completed','cancelled')"
        elif status:
            sql += " AND status=?"
            params.append(status)
        else:
            # Sem filtro: os em andamento e os das últimas 24 h. O histórico completo vem pelos filtros
            # Concluídos/Cancelados; trazer 30 dias a cada recarga do painel estourava a cota do banco.
            sql += " AND (status NOT IN ('completed','cancelled') OR created_at>=?)"
            params.append((datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds"))
        if g.store["motoja_url"]:
            app.extensions["motoja_refresh"](g.store["id"])
        found=rows(sql + ' ORDER BY id DESC LIMIT 500',params)
        g.receipt_balances=receipt_state(db(),g.store['id'],found)[0]
        # Quantos pedidos cada cliente já fez na loja: sai na notinha ("3 pedidos").
        g.customer_counts=customer_counts(g.store['id'],found)
        prefetch_orders(found)
        return jsonify(orders=[order_dict(o) for o in found])

    @app.patch("/api/admin/orders/<int:oid>")
    @owner
    def update_order(oid):
        value = data()
        if g.role == "kitchen":
            # Cozinha só avança o preparo: não mexe em pagamento, entregador nem cancela.
            value = {"status": value.get("status")} if "status" in value else {}
            if 'status' in value and value['status'] not in ('preparing','ready'):
                abort(403, description="O acesso de Cozinha permite apenas avançar o preparo.")
        with transaction() as conn:
            order = owned("orders", oid)
            status = value.get("status", order["status"])
            if not isinstance(status, str) or status not in STATUSES:
                abort(400, description="Status inválido.")
            if status != order["status"]:
                if status not in ("new","cancelled") and order["payment"] in ("pix_online","card_online") and not order["paid"]:
                    abort(409,description="Aguarde a confirmação do pagamento online antes de preparar ou entregar.")
                if status not in STATUSES[order["status"]] or (order["mode"] == "pickup" and status == "delivering") or (order["mode"] == "delivery" and order["status"] == "ready" and status == "completed"):
                    abort(409, description="Esta mudança de status não é permitida.")
                if status == "cancelled":
                    app.extensions['credit_cancel'](conn, oid)
                    app.extensions['wallet_restore'](conn, g.store['id'], oid)
                    restore_ingredients(conn, g.store['id'], oid, order['number'], now())
                    for item in conn.execute("SELECT product_id,SUM(quantity) AS qty FROM order_items WHERE order_id=? GROUP BY product_id", (oid,)):
                        conn.execute("UPDATE products SET stock=stock+? WHERE id=? AND stock IS NOT NULL", (item["qty"], item["product_id"]))
                        balance=conn.execute('SELECT stock FROM products WHERE id=?',(item['product_id'],)).fetchone()[0]
                        if balance is not None:
                            conn.execute('INSERT INTO stock_movements(store_id,product_id,delta,balance,reason,created_at) VALUES(?,?,?,?,?,?)',
                                (g.store['id'],item['product_id'],item['qty'],balance,'Cancelamento #'+str(order['number']),now()))
                    if order["coupon_id"]:
                        conn.execute("UPDATE coupons SET uses=CASE WHEN uses>0 THEN uses-1 ELSE 0 END WHERE id=?", (order["coupon_id"],))
                conn.execute("INSERT INTO order_events(order_id,status,created_at) VALUES(?,?,?)", (oid, status, now()))
                if status=='preparing':conn.execute("UPDATE order_items SET kitchen_state='preparing' WHERE order_id=? AND kitchen_state='new'",(oid,))
                elif status in ('ready','delivering','completed','cancelled'):conn.execute('UPDATE order_items SET kitchen_state=? WHERE order_id=?',('cancelled' if status=='cancelled' else 'ready',oid))
            paid = value.get("paid", bool(order["paid"]))
            if not isinstance(paid, bool):
                abort(400, description="Pagamento inválido.")
            if paid != bool(order['paid']) and conn.execute('SELECT id FROM order_receipts WHERE store_id=? AND order_id=? LIMIT 1', (g.store['id'], oid)).fetchone():
                abort(409, description='Use o Caixa para receber ou estornar este pedido; ele já tem recebimentos registrados.')
            if paid != bool(order['paid']) and order['payment']=='credit':
                abort(409, description='Receba o fiado pelo Caixa para manter a conta conciliada.')
            if paid != bool(order['paid']) and order['payment'] in ('pix_online','card_online'):
                abort(409, description='Pagamentos online são confirmados pela integração de pagamentos.')
            if paid and not order['paid']:
                app.extensions['cash_confirm_from_order'](conn,order,status)
            driver = value.get("driver_id", order["driver_id"])
            if driver is not None:
                if not isinstance(driver, int) or isinstance(driver, bool):
                    abort(400, description="Entregador inválido.")
                record = owned("drivers", driver)
                if not record["active"] and driver != order["driver_id"]:
                    abort(400, description="Entregador inativo.")
                if order["mode"] != "delivery":
                    abort(400, description="Retirada não usa entregador.")
            conn.execute("UPDATE orders SET status=?,paid=?,driver_id=?,updated_at=? WHERE id=?",
                         (status, int(paid), driver, now(), oid))
        if status=="cancelled" and status!=order["status"] and order["payment"] in ("pix_online","card_online"):
            try:app.extensions["online_cancel"](g.store,order)
            except PaymentError:app.logger.warning("Cancelamento de cobrança pendente exige conferência: pedido %s",oid)
        if status != order["status"]:
            app.extensions["on_status"](g.store["id"], oid, status)
        return jsonify(order=order_dict(one("SELECT * FROM orders WHERE id=?", (oid,))))

    @app.get("/api/admin/drivers")
    @owner
    def drivers():
        return jsonify(drivers=rows("SELECT id,store_id,name,phone,active FROM drivers WHERE store_id=? ORDER BY active DESC,name", (g.store["id"],)))

    @app.post("/api/admin/drivers")
    @owner
    def add_driver():
        value = data()
        did = db().execute("INSERT INTO drivers(store_id,name,phone,active) VALUES(?,?,?,?)",
                           (g.store["id"], text(value, "name", 2, 100), text(value, "phone", 0, 20), boolean(value, "active", True))).lastrowid
        return jsonify(id=did), 201

    @app.put("/api/admin/drivers/<int:did>")
    @owner
    def edit_driver(did):
        owned("drivers", did)
        value = data()
        db().execute("UPDATE drivers SET name=?,phone=?,active=? WHERE id=? AND store_id=?",
                     (text(value, "name", 2, 100), text(value, "phone", 0, 20), boolean(value, "active", True), did, g.store["id"]))
        return jsonify(ok=True)

    @app.get("/api/admin/coupons")
    @owner
    def coupons():
        return jsonify(coupons=rows("SELECT * FROM coupons WHERE store_id=? ORDER BY id DESC", (g.store["id"],)))

    @app.post("/api/admin/coupons")
    @owner
    def add_coupon():
        value = data()
        code = text(value, "code", 3, 30).upper()
        kind = value.get("kind")
        if not re.fullmatch(r"[A-Z0-9_-]+", code) or kind not in ("percent", "fixed"):
            abort(400, description="Cupom inválido.")
        amount = integer(value, "value", minimum=1, maximum=100 if kind == "percent" else 100_000_000)
        expires = text(value, "expires", 0, 10)
        if expires:
            try:
                datetime.strptime(expires, "%Y-%m-%d")
            except ValueError:
                abort(400, description="Validade inválida.")
        maximum = value.get("max_uses")
        if maximum is not None:
            maximum = integer(value, "max_uses", minimum=1, maximum=1_000_000)
        cid = db().execute("INSERT INTO coupons(store_id,code,kind,value,minimum,expires,max_uses,first_order) VALUES(?,?,?,?,?,?,?,?)",
                           (g.store["id"], code, kind, amount, integer(value, "minimum"), expires, maximum, boolean(value, "first_order"))).lastrowid
        return jsonify(id=cid), 201

    @app.patch("/api/admin/coupons/<int:cid>")
    @owner
    def toggle_coupon(cid):
        owned("coupons", cid)
        db().execute("UPDATE coupons SET active=? WHERE id=? AND store_id=?", (boolean(data(), "active"), cid, g.store["id"]))
        return jsonify(ok=True)

    def summary(days):
        midnight = local_time(g.store).replace(hour=0, minute=0, second=0, microsecond=0)
        start = (midnight - timedelta(days=days - 1)).astimezone(timezone.utc).isoformat(timespec="seconds")
        orders = rows("SELECT * FROM orders WHERE store_id=? AND created_at>=? AND status!='cancelled'", (g.store["id"], start))
        expenses = rows("SELECT * FROM expenses WHERE store_id=? AND created_at>=? ORDER BY id DESC", (g.store["id"], start))
        revenue = sum(o["total"] for o in orders if o["status"] == "completed")
        balances,method_totals = receipt_state(db(),g.store['id'],orders)
        received = sum(balances.values())
        outgoing = sum(e["amount"] for e in expenses)
        chart = []
        for i in range(days):
            day = (midnight - timedelta(days=days - 1 - i)).date().isoformat()
            amount = sum(o["total"] for o in orders if o["status"] == "completed" and datetime.fromisoformat(o["created_at"]).astimezone(ZoneInfo(g.store['timezone'])).date().isoformat() == day)
            chart.append({"date": day, "total": amount})
        completed = sum(o["status"] == "completed" for o in orders)
        return {"revenue": revenue, "received": received, "pending_payment": sum(max(0,o['total']-balances[o['id']]) for o in orders),
                "expenses_total": outgoing, "balance": received - outgoing, "orders": len(orders),
                "completed": completed, "ticket": revenue // completed if completed else 0,
                "active": sum(o["status"] not in ("completed", "cancelled") for o in orders),
                "chart": chart, "expenses": expenses,
                "payments": [{"method": m, "total": method_totals.get(m,0)} for m in ("pix", "pix_online", "card_online", "cash", "card", "credit")]}

    @app.get("/api/admin/summary")
    @owner
    def get_summary():
        try:
            days = int(request.args.get("days", "7"))
        except ValueError:
            abort(400, description="Período inválido.")
        if days not in (1, 7, 30):
            abort(400, description="Use 1, 7 ou 30 dias.")
        return jsonify(summary(days))

    @app.post("/api/admin/expenses")
    @owner
    def add_expense():
        value = data()
        category=value.get('category','operating')
        if category not in ('operating','inventory'):
            abort(400,description='Categoria de despesa inválida.')
        eid = db().execute("INSERT INTO expenses(store_id,description,amount,created_at,category) VALUES(?,?,?,?,?)",
                           (g.store["id"], text(value, "description", 2, 200), integer(value, "amount", minimum=1), now(),category)).lastrowid
        return jsonify(id=eid), 201

    @app.delete("/api/admin/expenses/<int:eid>")
    @owner
    def delete_expense(eid):
        owned("expenses", eid)
        db().execute("DELETE FROM expenses WHERE id=? AND store_id=?", (eid, g.store["id"]))
        return jsonify(ok=True)

    @app.get("/api/admin/export")
    @owner
    def export_orders():
        output = io.StringIO()
        writer = csv.writer(output, delimiter=";")
        writer.writerow(["Pedido", "Data UTC", "Cliente", "Status", "Pagamento", "Pago", "Total (R$)"])
        for order in db().execute("SELECT * FROM orders WHERE store_id=? ORDER BY id DESC", (g.store["id"],)):
            name = order["customer"]
            if name.startswith(("=", "+", "-", "@", "\t", "\r")):
                name = "'" + name
            writer.writerow([order["number"], order["created_at"], name, LABELS[order["status"]], order["payment"], "Sim" if order["paid"] else "Não", f"{order['total']/100:.2f}"])
        response = app.response_class("\ufeff" + output.getvalue(), mimetype="text/csv")
        response.headers["Content-Disposition"] = 'attachment; filename="pedidos.csv"'
        return response

    shared = dict(db=db, one=one, rows=rows, owner=owner, owned=owned, data=data, text=text, integer=integer, limited=limited,
                      boolean=boolean, transaction=transaction, now=now)
    register_recovery(app, shared)
    register_reliability(app, dict(shared, order_dict=order_dict))
    register_operations(app, shared)
    register_merchandising(app, shared)
    register_purchasing(app, shared)
    register_campaign_queue(app, shared)
    register_customer_segments(app, shared)
    register_cashback(app, shared)
    register_inbox(app, shared)
    register_inbox_context(app, shared)
    register_online_payments(app, dict(shared,public_base=public_base))
    register_credit(app, shared)
    register_delivery_map(app, shared)
    register_shipping(app, shared)
    register_store_network(app, shared)
    register_production(app, shared)
    register_upsell(app, shared)
    register_inventory(app, dict(db=db,rows=rows,owner=owner,owned=owned,data=data,text=text,integer=integer,
        boolean=boolean,transaction=transaction,now=now))
    register_marketing(app, dict(db=db,one=one,rows=rows,owner=owner,owned=owned,data=data,text=text,integer=integer,
        boolean=boolean,transaction=transaction,limited=limited,now=now,price_items=price_items,public_base=public_base))
    register_business(app, dict(db=db,one=one,rows=rows,owner=owner,owned=owned,data=data,text=text,integer=integer,
        boolean=boolean,transaction=transaction,limited=limited,order_dict=order_dict,now=now))

    def audit_entry(action, detail="", sid=None):
        db().execute("INSERT INTO audit_log(actor_id,store_id,action,detail,created_at) VALUES(?,?,?,?,?)",
                     (g.user["id"] if getattr(g, "user", None) else None, sid, action, detail, now()))

    def public_base_static():
        return app.config["PUBLIC_URL"] or (request.host_url.rstrip("/") if has_request_context() else "")

    register_print_agent(app, dict(db=db, owner=owner, transaction=transaction, now=now))
    register_order_flow(app, dict(db=db, one=one, owner=owner, owned=owned, data=data, text=text, boolean=boolean, transaction=transaction,
                                  limited=limited, now=now, public_base_static=public_base_static))
    register_support(app, dict(db=db, one=one, rows=rows, owner=owner, data=data, text=text, limited=limited, now=now))

    register_billing(app, dict(db=db, one=one, rows=rows, owner=owner, data=data, text=text, transaction=transaction,
                               limited=limited, now=now, public_base=public_base, audit=audit_entry))

    @app.cli.command("seed-demo")
    @click.option("--email", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def seed_demo(email, password):
        """Cria Bistrô da Vila. Não instala senha padrão."""
        from seed import seed
        if len(password) < 10:
            raise click.ClickException("Use uma senha de ao menos 10 caracteres.")
        try:
            seed(db(), email, password)
        except sqlite3.IntegrityError as exc:
            raise click.ClickException("E-mail ou loja de demonstração já existe.") from exc
        click.echo("Loja criada. Entre em /entrar ou visite /loja/bistro-da-vila.")

    @app.cli.command("reset-password")
    @click.option("--email", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def reset_password(email, password):
        """Recuperação administrativa no servidor; invalida as sessões anteriores."""
        if len(password) < 10:
            raise click.ClickException("Use uma senha de ao menos 10 caracteres.")
        cursor = db().execute("UPDATE users SET password_hash=?,auth_version=auth_version+1 WHERE email=?",
                              (generate_password_hash(password), email.lower().strip()))
        if cursor.rowcount != 1:
            raise click.ClickException("Conta não encontrada.")
        click.echo("Senha redefinida.")

    install_dispatcher(app)
    install_backups(app)
    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.getenv("PORT", "8000")), debug=False)
