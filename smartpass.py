from datetime import timedelta, timezone
from pymongo import ReturnDocument
from reservas_temporales import ahora
import re
from urllib.parse import urlparse


def campos_pase(fecha, pedido_id):
    return {'folio_publico': 'GS-'+str(pedido_id).upper(), 'estado_pase':'ACTIVO', 'pase_vence_en':fecha+timedelta(hours=48)}


def actualizar_vencidos(pedidos):
    pedidos.update_many({'estado_pase':'ACTIVO','pase_vence_en':{'$lte':ahora()}},{'$set':{'estado_pase':'VENCIDO'}})


def validar(pedidos, valor, operador):
    valor=valor.strip()
    if valor.startswith(('https://','http://')):
        valor=urlparse(valor).path.rstrip('/').split('/')[-1]
    if re.fullmatch(r'[0-9a-f]{64}',valor):
        filtro={'qr_token':valor}
    elif re.fullmatch(r'GS-[0-9A-F]{24}',valor.upper()):
        filtro={'folio_publico':valor.upper()}
    else:
        return {'estado':'NO ENCONTRADO'},404
    actualizar_vencidos(pedidos)
    fecha=ahora()
    pedido=pedidos.find_one_and_update({**filtro,'estado_pase':'ACTIVO','pase_vence_en':{'$gt':fecha}}, {'$set':{'estado_pase':'UTILIZADO','validado_en':fecha,'validado_por':operador}},return_document=ReturnDocument.AFTER)
    if pedido:
        return {'estado':'ACEPTADO','folio':pedido['folio_publico']},200
    pedido=pedidos.find_one(filtro)
    return {'estado':pedido.get('estado_pase','SIN PASE') if pedido else 'NO ENCONTRADO'},409 if pedido else 404
