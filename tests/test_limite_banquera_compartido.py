"""Límite de banquera: saldo compartido entre cajeras (también en bancas distintas)."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


def _id(entorno, usuario):
    for fila in entorno.c.get("/usuarios", headers=entorno.admin).json():
        if fila["usuario"] == usuario:
            return fila["id"]
    raise AssertionError(usuario)


def test_formulario_limites_es_por_banquera():
    raiz = Path(__file__).resolve().parent.parent
    html = (raiz / "apps" / "web" / "index.html").read_text(encoding="utf-8")
    js = (raiz / "apps" / "web" / "app.js").read_text(encoding="utf-8")
    assert "Límites compartidos por banquera" in html
    assert 'id="lim-banquera"' in html
    assert 'id="lim-cajera"' not in html
    assert 'id="lim-sucursal"' not in html
    assert "pintarBanqueraLimite" in js
    assert "Límite compartido guardado para todas las cajeras de esta banquera." in js


def test_guardar_sin_cajera_comparte_entre_bancas(entorno):
    """Como el formulario: un solo POST sin usuario_id aplica a todas las cajeras."""
    b1 = entorno.banca(saldo=100000, codigo="AW1", nombre="BANCA AWILDA", usuario="awilda")
    b2 = entorno.banca(saldo=100000, codigo="LD1", nombre="BANCA LEIDY", usuario="leidy")
    primera = entorno.sorteo_id("La Primera 12")
    lim = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "25", "monto_max_acumulado": 1000,
    }, headers=entorno.admin)
    assert lim.status_code == 201, lim.text
    assert lim.json()["banquera_id"] == lim.json()["usuario_id"]
    assert lim.json().get("compartido") is True
    assert lim.json().get("banquera")

    h_awilda = b1["headers"]
    h_leidy = entorno.login_terminal("leidy", "1234")
    entorno.vender_ok(h_awilda, [{"tipo": "QN", "sorteos": [primera], "numeros": "25", "monto": 100}])
    entorno.vender_ok(h_leidy, [{"tipo": "QN", "sorteos": [primera], "numeros": "25", "monto": 900}])
    rechazo = entorno.vender(h_leidy, [{"tipo": "QN", "sorteos": [primera], "numeros": "25", "monto": 1}])
    assert rechazo.status_code == 409
    assert "banquera" in rechazo.json()["detail"] or "cajera" in rechazo.json()["detail"]


def test_consumo_de_una_banquera_no_afecta_otra(entorno):
    b1 = entorno.banca(saldo=100000, codigo="BQ1", nombre="BANCA UNO", usuario="caj1")
    b2 = entorno.banca(saldo=100000, codigo="BQ2", nombre="BANCA DOS", usuario="caj2")
    primera = entorno.sorteo_id("La Primera 12")
    admin_a = entorno.c.post("/usuarios", json={
        "nombre": "Banquera A", "usuario": "banqa", "clave": "admin123",
        "rol": "admin", "sucursal_id": b1["sucursal"]["id"],
    }, headers=entorno.admin)
    assert admin_a.status_code == 201, admin_a.text
    admin_b = entorno.c.post("/usuarios", json={
        "nombre": "Banquera B", "usuario": "banqb", "clave": "admin123",
        "rol": "admin", "sucursal_id": b2["sucursal"]["id"],
    }, headers=entorno.admin)
    assert admin_b.status_code == 201, admin_b.text
    tok_a = entorno.c.post("/auth/login", json={"usuario": "banqa", "clave": "admin123"})
    tok_b = entorno.c.post("/auth/login", json={"usuario": "banqb", "clave": "admin123"})
    ha = {"Authorization": f"Bearer {tok_a.json()['token']}"}
    hb = {"Authorization": f"Bearer {tok_b.json()['token']}"}

    ra = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "25", "monto_max_acumulado": 1000,
    }, headers=ha)
    assert ra.status_code == 201, ra.text
    rb = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "25", "monto_max_acumulado": 1000,
    }, headers=hb)
    assert rb.status_code == 201, rb.text
    assert ra.json()["banquera_id"] != rb.json()["banquera_id"]

    entorno.vender_ok(b1["headers"], [{"tipo": "QN", "sorteos": [primera], "numeros": "25", "monto": 100}])
    # Banquera B sigue con RD$1000 disponibles.
    entorno.vender_ok(entorno.login_terminal("caj2", "1234"), [
        {"tipo": "QN", "sorteos": [primera], "numeros": "25", "monto": 1000},
    ])


def test_limite_compartido_entre_cajeras_de_bancas_distintas(entorno):
    """RD$1000: una vende 100, la otra puede 900 y no 901."""
    b1 = entorno.banca(saldo=100000, codigo="BQ3", nombre="BANCA TRES", usuario="caj3")
    b2 = entorno.banca(saldo=100000, codigo="BQ4", nombre="BANCA CUATRO", usuario="caj4")
    primera = entorno.sorteo_id("La Primera 12")
    lim = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "44", "monto_max_acumulado": 1000,
    }, headers=entorno.admin)
    assert lim.status_code == 201, lim.text

    h1 = b1["headers"]
    h2 = entorno.login_terminal("caj4", "1234")
    entorno.vender_ok(h1, [{"tipo": "QN", "sorteos": [primera], "numeros": "44", "monto": 100}])
    entorno.vender_ok(h2, [{"tipo": "QN", "sorteos": [primera], "numeros": "44", "monto": 900}])
    rechazo = entorno.vender(h1, [{"tipo": "QN", "sorteos": [primera], "numeros": "44", "monto": 1}])
    assert rechazo.status_code == 409
    rechazo2 = entorno.vender(h2, [{"tipo": "QN", "sorteos": [primera], "numeros": "44", "monto": 901}])
    assert rechazo2.status_code == 409


def test_venta_rechazada_no_consume_disponible(entorno):
    b = entorno.banca(saldo=100000, usuario="cajx")
    primera = entorno.sorteo_id("La Primera 12")
    lim = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "55", "monto_max_acumulado": 100,
    }, headers=entorno.admin)
    assert lim.status_code == 201, lim.text
    rechazo = entorno.vender(b["headers"], [{"tipo": "QN", "sorteos": [primera], "numeros": "55", "monto": 150}])
    assert rechazo.status_code == 409
    entorno.vender_ok(b["headers"], [{"tipo": "QN", "sorteos": [primera], "numeros": "55", "monto": 100}])


def test_dos_ventas_simultaneas_respetan_tope(entorno):
    b1 = entorno.banca(saldo=100000, codigo="RC1", nombre="RACE 1", usuario="race1")
    b2 = entorno.banca(saldo=100000, codigo="RC2", nombre="RACE 2", usuario="race2")
    primera = entorno.sorteo_id("La Primera 12")
    r = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "66", "monto_max_acumulado": 1000,
    }, headers=entorno.admin)
    assert r.status_code == 201, r.text

    h1 = b1["headers"]
    h2 = entorno.login_terminal("race2", "1234")
    cuerpo = {"tipo": "QN", "sorteos": [primera], "numeros": "66", "monto": 600}

    def _vender(headers):
        return entorno.vender(headers, [cuerpo])

    with ThreadPoolExecutor(max_workers=2) as pool:
        futuros = [pool.submit(_vender, h1), pool.submit(_vender, h2)]
        codigos = sorted(f.result().status_code for f in as_completed(futuros))
    assert codigos.count(200) <= 1
    assert 409 in codigos or codigos.count(200) == 1
    if codigos.count(200) == 1:
        assert codigos == [200, 409]


def test_listado_muestra_nombre_banquera(entorno):
    entorno.banca(saldo=100000, codigo="LST1", nombre="BANCA LISTA", usuario="listop")
    primera = entorno.sorteo_id("La Primera 12")
    lim = entorno.c.post("/limites-cajera", json={
        "sorteo_id": primera, "tipo": "QN", "numeros": "77", "monto_max_acumulado": 50,
    }, headers=entorno.admin)
    assert lim.status_code == 201, lim.text
    bid = lim.json()["banquera_id"]
    lista = entorno.c.get(f"/limites-cajera?banquera_id={bid}", headers=entorno.admin).json()
    fila = next(f for f in lista if f["id"] == lim.json()["id"])
    assert fila["banquera"]
    assert fila["compartido"] is True
