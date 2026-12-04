"""Regularización QN 2.ª+3.ª: preview, conserva pago original e idempotencia."""
from apps.api import db as dbmod
from apps.api import regularizacion_qn_acum as reg
from apps.api.models import Jugada, MovimientoCajera, Ticket


def _factores_castillo(entorno):
    for clave, factor in (("1ro", 70), ("2do", 8), ("3ro", 4)):
        r = entorno.c.post("/tabla-pagos", json={
            "tipo": "QN", "clave": clave, "factor": factor, "vigente_desde": "2026-11-14 09:00",
        }, headers=entorno.admin)
        assert r.status_code == 201, r.text


def test_preview_y_ajuste_idempotente_conserva_pago_800(entorno):
    _factores_castillo(entorno)
    b = entorno.banca(saldo=20000, nombre="BANCA CASTILLO", usuario="regqn", clave="1234")
    s = entorno.sorteo_id("La Anguila 9:00 PM")
    ticket = entorno.vender_ok(b["headers"], [
        {"tipo": "QN", "sorteos": [s], "numeros": "03", "monto": 100},
    ])
    entorno.liquidar(s, 19, 3, 3)

    # Simula el bug ya cobrado: premio 800 / 2do / pagada.
    db = dbmod.nueva_sesion()
    t = db.get(Ticket, ticket["id"])
    j = t.jugadas[0]
    assert float(j.premio) == 1200.00
    j.premio = 800
    j.detalle_eval = "2do"
    j.pagada = True
    j.pagado_por_usuario_id = t.usuario_id
    j.pago_operacion_id = "pago-original-800"
    t.premio_total = 800
    t.estado = "pagado"
    t.pagado_por_usuario_id = t.usuario_id
    t.pagado_en_sucursal_id = t.sucursal_vendedora_id
    t.pago_operacion_id = "pago-original-800"
    t.es_prueba = True
    # MI CAJA prueba con saldo para el ajuste
    from apps.api.models import Usuario
    cajero = db.get(Usuario, t.usuario_id)
    cajero.saldo_caja_prueba = 5000
    db.commit()
    jugada_id = j.id
    ticket_id = t.id
    db.close()

    db = dbmod.nueva_sesion()
    preview = reg.preview_desde_ids(db, [ticket_id])
    fila = preview["tickets"][0]
    assert fila["tipo_ticket"] == "prueba"
    assert fila["premio_total_correcto"] == "1200.00"
    assert fila["pago_ya_registrado"] == "800.00"
    assert fila["diferencia_total"] == "400.00"
    plan = fila["jugadas_a_ajustar"][0]
    assert plan["premio_correcto"] == "1200.00"
    assert plan["pago_registrado"] == "800.00"
    assert plan["diferencia"] == "400.00"
    assert plan["conservar_jugada_pagada"] is True
    assert plan["operacion_ajuste"] == reg.operacion_ajuste(ticket_id, jugada_id)

    dry = reg.aplicar_ajuste(db, jugada_id, dry_run=True)
    assert dry["resultado"] == "preview"
    assert dry["diferencia"] == "400.00"
    db.close()

    db = dbmod.nueva_sesion()
    aplicado = reg.aplicar_ajuste(db, jugada_id, dry_run=False)
    assert aplicado["resultado"] == "aplicado"
    j2 = db.get(Jugada, jugada_id)
    t2 = db.get(Ticket, ticket_id)
    assert j2.pagada is True
    assert j2.pago_operacion_id == "pago-original-800"
    assert float(j2.premio) == 1200.00
    assert j2.detalle_eval == "2do+3ro"
    assert float(t2.premio_total) == 1200.00
    movs = db.query(MovimientoCajera).filter_by(tipo=reg.ACCION_AJUSTE).all()
    assert len(movs) == 1
    assert float(movs[0].monto) == 400.00
    assert reg.operacion_ajuste(ticket_id, jugada_id) in (movs[0].referencia or "")
    db.close()

    # Segundo intento: no duplica.
    db = dbmod.nueva_sesion()
    otra = reg.aplicar_ajuste(db, jugada_id, dry_run=False)
    assert otra["resultado"] == "ya_aplicado"
    movs2 = db.query(MovimientoCajera).filter_by(tipo=reg.ACCION_AJUSTE).all()
    assert len(movs2) == 1
    db.close()
