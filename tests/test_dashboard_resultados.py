"""Dashboard: tablero de resultados bajo Resumen (solo lectura)."""
from datetime import date, datetime, time
from pathlib import Path

from apps.api import db as dbmod
from apps.api import servicios
from apps.api.models import Resultado, Sorteo


def _token(entorno):
    admin = entorno.c.post("/auth/login", json={"usuario": "admin", "clave": "admin123"})
    assert admin.status_code == 200, admin.text
    return {"Authorization": f"Bearer {admin.json()['token']}"}


def test_tablero_acepta_fecha_y_incluye_hora_cierre_y_estado_vista(entorno, fijar_hora):
    fijar_hora(datetime(2026, 12, 3, 10, 0, 0))
    token = _token(entorno)
    r = entorno.c.get("/resultados/tablero?fecha=2026-12-03", headers=token)
    assert r.status_code == 200, r.text
    datos = r.json()
    assert datos["fecha"] == "2026-12-03"
    assert datos["hoy"] == "2026-12-03"
    assert datos["zona"] == "America/Santo_Domingo"
    assert len(datos["sorteos"]) >= 1
    fila = next(f for f in datos["sorteos"] if f["nombre"] == "La Primera 12:00 PM")
    assert fila["hora_cierre"]
    assert fila["estado_vista"] == "abierta"
    assert fila.get("confirmado") is False

    # Tras el cierre, sin confirmación → pendiente (relogin: el salto de reloj invalida la sesión).
    fijar_hora(datetime(2026, 12, 3, 23, 50, 0))
    token = _token(entorno)
    tarde = entorno.c.get("/resultados/tablero?fecha=2026-12-03", headers=token)
    assert tarde.status_code == 200, tarde.text
    fila2 = next(f for f in tarde.json()["sorteos"] if f["nombre"] == "La Primera 12:00 PM")
    assert fila2["estado_vista"] == "pendiente"


def test_tablero_muestra_numeros_solo_confirmados(entorno, fijar_hora):
    fijar_hora(datetime(2026, 12, 3, 20, 0, 0))
    token = _token(entorno)
    db = dbmod.nueva_sesion()
    sorteo = db.query(Sorteo).filter_by(nombre="La Primera 12:00 PM", activo=True).one()
    db.add(Resultado(
        sorteo_id=sorteo.id,
        fecha=date(2026, 12, 3),
        premio1=2,
        premio2=9,
        premio3=15,
        estado="confirmado",
        fuente="prueba",
        confirmado_en=datetime(2026, 12, 3, 12, 10, 0),
    ))
    db.commit()
    db.close()
    datos = entorno.c.get("/resultados/tablero?fecha=2026-12-03", headers=token).json()
    fila = next(f for f in datos["sorteos"] if f["nombre"] == "La Primera 12:00 PM")
    assert fila["confirmado"] is True
    assert fila["estado_vista"] == "confirmado"
    assert fila["premio1"] == "02"
    assert fila["premio2"] == "09"
    assert fila["premio3"] == "15"


def test_dashboard_html_incluye_seccion_resultados():
    raiz = Path(__file__).resolve().parent.parent
    html = (raiz / "apps" / "web" / "index.html").read_text(encoding="utf-8")
    js = (raiz / "apps" / "web" / "app.js").read_text(encoding="utf-8")
    css = (raiz / "apps" / "web" / "style.css").read_text(encoding="utf-8")
    assert 'id="inicio-resultados"' in html
    assert 'id="ini-res-fecha"' in html
    assert "Resultados de loterías" in html
    assert "cargarResultadosDashboard" in js
    assert "pintarResultadosDashboard" in js
    assert "errorResultadosDashboard" in js
    assert "America/Santo_Domingo" in js
    assert "rvr-dashboard-1" in html
    assert "/resultados/tablero" in js
    assert "ini-res-abierta" in css
    assert "inicio-res-scroll" in css
    assert "max-height:min(52vh, 420px)" in css
    assert "min-height:140px" in css
    assert "position:sticky" in css
    assert "Pendiente de resultado" in js
    assert "inicio-res-scroll" in js
    sw = (raiz / "apps" / "web" / "sw.js").read_text(encoding="utf-8")
    assert "v17-rvr-dashboard" in sw


def test_estado_vista_helper():
    momento = datetime(2026, 12, 3, 11, 0, 0)
    cierre = time(12, 0)
    assert servicios._estado_vista_tablero(True, date(2026, 12, 3), cierre, momento) == "confirmado"
    assert servicios._estado_vista_tablero(False, date(2026, 12, 3), cierre, momento) == "abierta"
    assert servicios._estado_vista_tablero(
        False, date(2026, 12, 3), cierre, datetime(2026, 12, 3, 12, 1, 0),
    ) == "pendiente"
    assert servicios._estado_vista_tablero(False, date(2026, 12, 2), cierre, momento) == "pendiente"


def test_tablero_separa_hoy_de_fecha_consultada(entorno, fijar_hora):
    fijar_hora(datetime(2026, 12, 3, 15, 0, 0))
    token = _token(entorno)
    r = entorno.c.get("/resultados/tablero?fecha=2026-12-02", headers=token)
    assert r.status_code == 200, r.text
    datos = r.json()
    assert datos["hoy"] == "2026-12-03"
    assert datos["fecha"] == "2026-12-02"
    assert len(datos["sorteos"]) >= 1


def test_tablero_accesible_para_admin_de_banca(entorno, fijar_hora):
    """Admin de sucursal (Castillo / LQNF) debe ver el tablero al iniciar."""
    fijar_hora(datetime(2026, 12, 3, 10, 30, 0))
    # fijar_hora invalida tokens emitidos antes del salto de reloj.
    admin = _token(entorno)
    entorno.admin = admin
    castillo = entorno.sucursal(codigo="1301", nombre="BANCA CASTILLO")
    lqnf = entorno.sucursal(codigo="1401", nombre="LA QUE NO FALLA")
    pares = [
        ("Admin Castillo", "admin_castillo", castillo["id"]),
        ("Admin LQNF", "admin_lqnf", lqnf["id"]),
    ]
    for nombre, usuario, suc in pares:
        creado = entorno.c.post("/usuarios", json={
            "nombre": nombre, "usuario": usuario, "clave": "admin123",
            "rol": "admin", "sucursal_id": suc,
        }, headers=admin)
        assert creado.status_code == 201, creado.text
        login = entorno.c.post("/auth/login", json={"usuario": usuario, "clave": "admin123"})
        assert login.status_code == 200, login.text
        token = {"Authorization": f"Bearer {login.json()['token']}"}
        tab = entorno.c.get("/resultados/tablero", headers=token)
        assert tab.status_code == 200, tab.text
        datos = tab.json()
        assert datos["hoy"] == "2026-12-03"
        assert datos["fecha"] == "2026-12-03"
        assert len(datos["sorteos"]) >= 1
        otra = entorno.c.get("/resultados/tablero?fecha=2026-12-01", headers=token)
        assert otra.status_code == 200, otra.text
        assert otra.json()["fecha"] == "2026-12-01"
        assert otra.json()["hoy"] == "2026-12-03"
