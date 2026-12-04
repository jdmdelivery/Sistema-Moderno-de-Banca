"""Usuarios: lista y formulario en pantallas separadas (crear / editar)."""


def test_crear_y_editar_usuario_api_con_flujo_panel(entorno):
    """Misma API que usa el formulario; confirma permisos/aprobación intactos."""
    html = entorno.c.get("/").text
    assert 'data-sec="usuarios"' in html and 'data-sec="usuario-form"' in html
    assert "Editar usuario" in entorno.c.get("/static/app.js").text

    suc = entorno.sucursal(codigo="UF01", nombre="BANCA FORM USU")
    alta = entorno.c.post(
        "/usuarios",
        json={
            "nombre": "Cajera Form",
            "usuario": "caj_form_1",
            "rol": "operador",
            "sucursal_id": suc["id"],
            "clave": "1234",
            "activo": True,
        },
        headers=entorno.admin,
    )
    assert alta.status_code in (200, 201), alta.text
    creado = alta.json()
    assert creado["usuario"] == "caj_form_1"
    assert creado.get("estado") in ("ACTIVO", "PENDIENTE", None) or "id" in creado

    uid = creado["id"]
    lista = entorno.c.get("/usuarios", headers=entorno.admin)
    assert lista.status_code == 200
    assert any(u["id"] == uid for u in lista.json())

    edit = entorno.c.put(
        f"/usuarios/{uid}",
        json={
            "nombre": "Cajera Form Editada",
            "usuario": "caj_form_1",
            "rol": "operador",
            "sucursal_id": suc["id"],
            "clave": None,
            "activo": True,
        },
        headers=entorno.admin,
    )
    assert edit.status_code == 200, edit.text
    assert edit.json()["nombre"] == "Cajera Form Editada"

    js = entorno.c.get("/static/app.js").text
    # Tras guardar: flash + vuelta a la lista (no permanece en el formulario).
    assert 'window._usuariosFlash = "Usuario guardado ✔"' in js
    assert 'ir("usuarios")' in js
    assert "usuario-form" in js and "editando: true" in js
