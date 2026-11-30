"""Máximo do grupo de escolha: fica o que o lojista escolheu, mesmo num dia com menos opções."""
import uuid

from chat_orders import groups
from tests.test_api import app, shop, payload, send  # noqa: F401


def sides(*names):
    return [{'id': f'gua{i}', 'name': n, 'price': 0} for i, n in enumerate(names)]


def group(options, max_=2):
    return [{'id': 'gua', 'name': 'Guarnições (até 2)', 'min': 0, 'max': max_, 'pricing': 'sum', 'options': options}]


def saved(client, pid):
    return next(p for p in client.get('/api/admin/products').json['products'] if p['id'] == pid)


def public(client, pid):
    return next(p for p in client.get('/api/store/minha-loja').json['products'] if p['id'] == pid)


def order(client, pid, ids):
    body = payload(pid, items=[{'product_id': pid, 'quantity': 1, 'option_ids': ids}])
    return send(client, 'POST', '/api/store/minha-loja/orders', body, uuid.uuid4().hex)


def test_max_survives_a_day_with_fewer_options(shop):  # noqa: F811
    client, _ = shop
    created = send(client, 'POST', '/api/admin/products', {'name': 'Marmita M', 'price': 2400, 'active': True,
                                                         'option_groups': group(sides('Repolho'))})
    assert created.status_code == 201, created.json
    pid = created.json['id']
    # Num dia com 1 guarnição: o painel guarda 2, o cliente vê 1.
    assert saved(client, pid)['option_groups'][0]['max'] == 2
    assert public(client, pid)['option_groups'][0]['max'] == 1
    # No dia seguinte, com 2 guarnições, o cliente volta a escolher 2 sem o lojista mexer no máximo.
    product = saved(client, pid)
    product['option_groups'][0]['options'] = sides('Repolho refogado', 'Salada de beterraba')
    assert send(client, 'PUT', f'/api/admin/products/{pid}', {**product, 'expected_stock': product['stock']}).status_code == 200
    assert public(client, pid)['option_groups'][0]['max'] == 2
    assert order(client, pid, ['gua0', 'gua1']).status_code == 201
    too_many = order(client, pid, ['gua0', 'gua1', 'gua0'])
    assert too_many.status_code == 400


def test_order_message_and_whatsapp_bot_use_the_options_limit(shop):  # noqa: F811
    client, _ = shop
    pid = send(client, 'POST', '/api/admin/products', {'name': 'Marmita G', 'price': 2800, 'active': True,
                                                     'option_groups': [{'id': 'mix', 'name': 'Mistura (até 3)', 'min': 1, 'max': 3,
                                                                        'options': sides('Costela', 'Tilápia')}]}).json['id']
    assert saved(client, pid)['option_groups'][0]['max'] == 3
    assert public(client, pid)['option_groups'][0]['max'] == 2
    none = order(client, pid, [])
    assert none.status_code == 400 and 'escolha de 1 a 2 em Mistura' in none.json['error']
    bot = groups({'option_groups': saved(client, pid)['option_groups'], 'extras': []})
    assert bot[0]['max'] == 2
    assert groups({'option_groups': group(sides('A', 'B', 'C'), 2), 'extras': []})[0]['max'] == 2
