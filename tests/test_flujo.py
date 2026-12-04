import tempfile
import unittest
import json
import time
import hashlib
import hmac
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient
import main


class FlujoPedidoTest(unittest.TestCase):
    def test_stripe_reintentos_webhook_y_cancelacion(self):
        with tempfile.TemporaryDirectory() as carpeta:
            with patch.object(main, 'DB_PATH', Path(carpeta) / 'prueba.db'), \
                 patch.object(main, 'STRIPE_SECRET_KEY', 'sk_test_falsa'), \
                 patch.object(main, 'STRIPE_WEBHOOK_SECRET', 'whsec_prueba'):
                with TestClient(main.app) as cliente:
                    login = cliente.post('/api/login', json={'email': main.ADMIN_EMAIL, 'password': main.ADMIN_PASSWORD}).json()
                    auth = {'Authorization': 'Bearer ' + login['token']}
                    rep = cliente.post('/api/login', json={'email': main.REPARTIDOR_EMAIL, 'password': main.REPARTIDOR_PASSWORD}).json()
                    auth_rep = {'Authorization': 'Bearer ' + rep['token']}
                    producto = cliente.get('/api/catalogo').json()[0]['productos'][0]['id']
                    datos = {'cliente': 'Prueba', 'telefono': '123456789', 'direccion_entrega': 'Calle Prueba 1',
                             'franja': 'mañana', 'items': [{'producto_id': producto, 'cantidad': 1}]}
                    pedido = cliente.post('/api/pedidos', json=datos, headers=auth).json()
                    pid = pedido['id']
                    claves = []
                    def stripe(path, data, clave):
                        claves.append(clave)
                        if len(claves) == 1:
                            raise main.HTTPException(502, 'Fallo simulado')
                        return {'id': 'cs_test_123', 'url': 'https://checkout.stripe.test/123'}
                    with patch.object(main, 'stripe_post', side_effect=stripe):
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid}/pagar', headers=auth).status_code, 502)
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid}/cancelar', headers=auth).status_code, 409)
                        self.assertEqual(cliente.patch(f'/api/pedidos/{pid}/estado', headers=auth_rep, json={'estado': 'cancelado'}).status_code, 400)
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid}/pagar', headers=auth).status_code, 200)
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid}/pagar', headers=auth).status_code, 200)
                        self.assertEqual(len(claves), 2)
                        self.assertEqual(claves[0], claves[1])
                    sesion = {'id': 'cs_test_123', 'client_reference_id': pid, 'payment_status': 'paid',
                              'currency': 'eur', 'amount_total': round(pedido['total'] * 100), 'payment_intent': 'pi_test_123'}
                    def webhook(objeto):
                        payload = json.dumps({'type': 'checkout.session.completed', 'data': {'object': objeto}}).encode()
                        ahora = int(time.time())
                        firma = hmac.new(b'whsec_prueba', str(ahora).encode() + b'.' + payload, hashlib.sha256).hexdigest()
                        return cliente.post('/api/stripe/webhook', content=payload, headers={'Stripe-Signature': f't={ahora},v1={firma}'})
                    webhook({**sesion, 'amount_total': 1})
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid}', headers=auth).json()['estado'], 'pendiente_pago')
                    self.assertEqual(webhook(sesion).status_code, 200)
                    self.assertEqual(webhook(sesion).status_code, 200)
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid}', headers=auth).json()['estado'], 'pendiente')
                    with main.db() as conn:
                        self.assertEqual(conn.execute('SELECT payment_intent_id FROM intentos_pago WHERE pedido_id=?', (pid,)).fetchone()[0], 'pi_test_123')
                    pedido2 = cliente.post('/api/pedidos', json=datos, headers=auth).json()
                    pid2 = pedido2['id']
                    def respuesta_tardia(path, data, clave):
                        evento = {'id': 'cs_test_temprana', 'client_reference_id': pid2, 'payment_status': 'paid',
                                  'currency': 'eur', 'amount_total': round(pedido2['total'] * 100)}
                        self.assertEqual(webhook(evento).status_code, 200)
                        return {'id': evento['id'], 'url': 'https://checkout.stripe.test/temprana'}
                    with patch.object(main, 'stripe_post', side_effect=respuesta_tardia):
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid2}/pagar', headers=auth).status_code, 200)
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid2}', headers=auth).json()['estado'], 'pendiente')
                    pedido3 = cliente.post('/api/pedidos', json=datos, headers=auth).json()
                    pid3 = pedido3['id']
                    with patch.object(main, 'stripe_post', return_value={'id': 'cs_cancelar', 'url': 'https://checkout.stripe.test/cancelar'}):
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid3}/pagar', headers=auth).status_code, 200)
                    with patch.object(main, 'stripe_post', return_value={'id': 'cs_cancelar', 'status': 'complete', 'payment_status': 'paid'}):
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid3}/cancelar', headers=auth).status_code, 409)
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid3}', headers=auth).json()['estado'], 'pendiente_pago')
                    with patch.object(main, 'stripe_post', side_effect=main.HTTPException(502, 'error')), \
                         patch.object(main, 'stripe_get', return_value={'id': 'cs_cancelar', 'status': 'expired', 'payment_status': 'unpaid'}):
                        self.assertEqual(cliente.post(f'/api/pedidos/{pid3}/cancelar', headers=auth).status_code, 200)
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid3}', headers=auth).json()['estado'], 'cancelado')
                    self.assertEqual(cliente.post(f'/api/pedidos/{pid3}/pagar', headers=auth).status_code, 409)

    def test_pedido_demo_y_proteccion_del_estado(self):
        with tempfile.TemporaryDirectory() as carpeta:
            anterior = main.DB_PATH
            main.DB_PATH = Path(carpeta) / 'prueba.db'
            try:
                with TestClient(main.app) as cliente:
                    self.assertEqual(cliente.get('/').status_code, 200)
                    self.assertEqual(cliente.get('/admin').status_code, 200)
                    producto = cliente.get('/api/catalogo').json()[0]['productos'][0]['id']
                    login = cliente.post('/api/login', json={'email': main.ADMIN_EMAIL, 'password': main.ADMIN_PASSWORD}).json()
                    auth = {'Authorization': 'Bearer ' + login['token']}
                    datos = {'cliente': 'Prueba', 'telefono': '123456789', 'direccion_entrega': 'Calle Prueba 1',
                             'franja': 'mañana', 'items': [{'producto_id': producto, 'cantidad': 1}]}
                    pedido = cliente.post('/api/pedidos', json=datos, headers=auth)
                    self.assertEqual(pedido.status_code, 201)
                    pid = pedido.json()['id']
                    self.assertEqual(cliente.post(f'/api/pedidos/{pid}/pago-demo', headers=auth).status_code, 200)
                    rep = cliente.post('/api/login', json={'email': main.REPARTIDOR_EMAIL, 'password': main.REPARTIDOR_PASSWORD}).json()
                    auth_rep = {'Authorization': 'Bearer ' + rep['token']}
                    self.assertEqual(cliente.patch(f'/api/pedidos/{pid}/estado', json={'estado': 'cancelado'}, headers=auth_rep).status_code, 409)
                    self.assertEqual(cliente.post(f'/api/pedidos/{pid}/items/999999/recogido', headers=auth_rep).status_code, 404)
                    self.assertEqual(cliente.get(f'/api/pedidos/{pid}', headers=auth).json()['estado'], 'pendiente')
                    tienda = cliente.get('/api/admin/catalogo', headers=auth).json()[0]
                    url = '/api/admin/catalogo/importar'
                    csv = 'nombre;precio;unidad\nProducto nuevo;2,35;ud\n'
                    body = {'tienda_id': tienda['id'], 'csv': csv, 'aplicar': False}
                    self.assertEqual(cliente.post(url, json=body).status_code, 401)
                    vista = cliente.post(url, json=body, headers=auth).json()
                    self.assertFalse(vista['aplicado'])
                    self.assertEqual(vista['filas'][0]['precio'], 2.35)
                    body['vista_hash'] = vista['vista_hash']
                    body['csv'] += 'Erróneo;no;ud\n'
                    body['aplicar'] = True
                    self.assertTrue(cliente.post(url, json=body, headers=auth).json()['errores'])
                    self.assertNotIn('Producto nuevo', [p['nombre'] for t in cliente.get('/api/admin/catalogo', headers=auth).json() for p in t['productos']])
                    body['csv'] = csv
                    self.assertTrue(cliente.post(url, json=body, headers=auth).json()['aplicado'])
                    body['csv'] = 'nombre;precio;unidad\nProducto nuevo;3,10;kg\n'
                    self.assertEqual(cliente.post(url, json=body, headers=auth).status_code, 409)
                    body['aplicar'] = False
                    body['vista_hash'] = cliente.post(url, json=body, headers=auth).json()['vista_hash']
                    body['aplicar'] = True
                    self.assertEqual(cliente.post(url, json=body, headers=auth).json()['filas'][0]['accion'], 'actualizar')
                    productos = [p for t in cliente.get('/api/admin/catalogo', headers=auth).json() for p in t['productos'] if p['nombre'] == 'Producto nuevo']
                    self.assertEqual(len(productos), 1)
                    self.assertEqual(productos[0]['precio'], 3.10)
            finally:
                main.DB_PATH = anterior


if __name__ == '__main__':
    unittest.main()
