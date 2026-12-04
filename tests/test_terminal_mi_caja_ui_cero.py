"""APK ≤0.4.14 pinta MI CAJA desde /terminal/sorteos.mi_caja (solo visual).

El servidor enmascara ese campo a 0.00; el saldo real sigue en Postgres,
efectivo_pendiente, entregas y panel.
"""
from decimal import Decimal

from apps.api import db as dbmod
from apps.api.models import Usuario


def _saldo_pg(usuario_login):
    db = dbmod.SessionLocal()
    try:
        u = db.query(Usuario).filter_by(usuario=usuario_login).one()
        return Decimal(str(u.saldo_caja_prueba if u.saldo_caja_prueba is not None else u.saldo_caja))
    finally:
        db.close()


def test_sorteos_muestra_mi_caja_cero_y_conserva_saldo_real(entorno, monkeypatch):
    monkeypatch.setenv("MODO_DESARROLLO", "true")
    b = entorno.banca(saldo=5000, usuario="caja1", clave="1234")
    headers = b["headers"]

    # Fondo en caja del cajero (saldo real).
    db = dbmod.SessionLocal()
    try:
        u = db.query(Usuario).filter_by(usuario="caja1").one()
        u.saldo_caja_prueba = Decimal("1234.50")
        db.commit()
    finally:
        db.close()

    login = entorno.c.post("/terminal/login", json={"usuario": "caja1", "clave": "1234"})
    assert login.status_code == 200
    assert login.json()["mi_caja"] == "0.00"

    sorteos = entorno.c.get("/terminal/sorteos", headers=headers)
    assert sorteos.status_code == 200, sorteos.text
    cuerpo = sorteos.json()
    assert cuerpo["mi_caja"] == "0.00"
    assert Decimal(cuerpo["efectivo_pendiente"]) == Decimal("1234.50")
    assert _saldo_pg("caja1") == Decimal("1234.50")

    entrega = entorno.c.get("/terminal/entregas/estado", headers=headers)
    assert entrega.status_code == 200
    assert Decimal(entrega.json()["mi_caja"]) == Decimal("1234.50")


def test_venta_y_pago_usan_saldo_real_aunque_ui_diga_cero(entorno, monkeypatch):
    monkeypatch.setenv("MODO_DESARROLLO", "true")
    b = entorno.banca(saldo=20000, usuario="caja2", clave="1234")
    headers = b["headers"]
    sid = entorno.sorteo_id("LOTEDOM")

    antes = Decimal(entorno.mi_caja_real(headers))
    assert entorno.c.get("/terminal/sorteos", headers=headers).json()["mi_caja"] == "0.00"

    ticket = entorno.vender_ok(headers, [{
        "tipo": "QN", "numeros": "25", "monto": 10,
        "sorteos": [sid],
    }])
    assert ticket["id"]

    despues_venta = Decimal(entorno.mi_caja_real(headers))
    assert despues_venta == antes + Decimal("10")
    assert entorno.c.get("/terminal/sorteos", headers=headers).json()["mi_caja"] == "0.00"
    assert _saldo_pg("caja2") == despues_venta

    simulado = entorno.c.post("/resultados", json={
        "sorteo_id": sid, "fecha": "2026-11-14",
        "premio1": 25, "premio2": 54, "premio3": 78, "simulado": True,
    }, headers=entorno.admin)
    assert simulado.status_code == 201, simulado.text

    pago = entorno.c.post("/terminal/tickets/pagar", json={
        "id": ticket["id"], "serial": ticket["serial"], "operacion_id": "pago-ui-cero",
    }, headers=headers)
    assert pago.status_code == 200, pago.text
    # QN acierta 1er: 10 * 60 = 600. Respuesta operativa conserva mi_caja real.
    assert Decimal(pago.json()["mi_caja"]) == despues_venta - Decimal("600")
    assert entorno.c.get("/terminal/sorteos", headers=headers).json()["mi_caja"] == "0.00"
    assert Decimal(entorno.mi_caja_real(headers)) == despues_venta - Decimal("600")
    assert _saldo_pg("caja2") == despues_venta - Decimal("600")

    # Cierre/cuadre también opera sobre saldo real, no sobre el 0 de UI.
    cuadre = entorno.c.post("/terminal/caja/cuadre", json={}, headers=headers)
    assert cuadre.status_code == 201, cuadre.text
