"""Servicios centrales: sesiones, terminales, venta, consulta/pago/anulación,
resultados, saldos, caja, cuadre y reportes. Toda regla de negocio vive aquí;
las rutas (main.py) solo traducen HTTP <-> servicio.
"""
import calendar
import json
import uuid
from datetime import datetime, time, timedelta

from sqlalchemy import and_, extract, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from . import motor
from .comun import (
    D,
    ErrorServicio,
    MSG_ANULACION_VENCIDA,
    MSG_USUARIO_BLOQUEADO,
    ZONA,
    ahora_local,
    ahora_oficial,
    modo_desarrollo,
    segundos_para_anular_cajera,
    ventana_anulacion_cajera,
)
from .models import (
    Auditoria,
    Consorcio,
    ComisionCajera,
    CorreccionPendiente,
    Cuadre,
    Jugada,
    LimiteCajera,
    LimiteVenta,
    LiquidacionComision,
    PagoComision,
    CierreCicloCajera,
    AjusteCajaCajera,
    MovimientoCajera,
    MovimientoSaldo,
    Resultado,
    Sesion,
    Sorteo,
    Sucursal,
    TablaPagos,
    Terminal,
    Entrega,
    FondoAsignado,
    Importacion,
    Ticket,
    TipoJugada,
    TransaccionCaja,
    Usuario,
)
from .security import generar_serial, hash_token, nuevo_token

CLAVES_REQUERIDAS = {
    "QN": ["1ro", "2do", "3ro"],
    "PL": ["1-2", "1-3", "2-3"],
    "SP": ["sp"],
    "TR": ["tr"],
}


# ---------------------------------------------------------------- auditoría
def auditar(db, entidad, entidad_id, accion, usuario_id=None, terminal_id=None, detalle=None):
    db.add(
        Auditoria(
            entidad=entidad,
            entidad_id=str(entidad_id),
            accion=accion,
            usuario_id=usuario_id,
            terminal_id=terminal_id,
            detalle_json=json.dumps(detalle or {}, ensure_ascii=False, default=str),
        )
    )


# ----------------------------------------------------------------- sesiones
def crear_sesion(db, usuario, tipo, terminal_id=None, horas=12):
    token = nuevo_token()
    db.add(
        Sesion(
            token_hash=hash_token(token),
            usuario_id=usuario.id,
            tipo=tipo,
            terminal_id=terminal_id,
            expira_en=ahora_local() + timedelta(hours=horas),
        )
    )
    db.flush()
    return token


def sesion_y_usuario(db, token, tipo=None):
    if not token:
        raise ErrorServicio(401, "Falta el token de sesión")
    sesion = db.query(Sesion).filter_by(token_hash=hash_token(token)).first()
    if sesion is None or sesion.expira_en < ahora_local():
        raise ErrorServicio(401, "Sesión inválida o vencida: inicie sesión de nuevo")
    if tipo is not None and sesion.tipo != tipo:
        raise ErrorServicio(401, "Esa sesión no sirve para esta operación")
    usuario = db.get(Usuario, sesion.usuario_id)
    if usuario is None or getattr(usuario, "eliminado", False) or not usuario.activo:
        # Token vigente no sirve si el usuario quedó bloqueado o eliminado.
        if sesion is not None:
            db.delete(sesion)
            db.flush()
        raise ErrorServicio(401, MSG_USUARIO_BLOQUEADO)
    return sesion, usuario


def cerrar_sesion(db, token):
    sesion = db.query(Sesion).filter_by(token_hash=hash_token(token or "")).first()
    if sesion is not None:
        db.delete(sesion)
        db.commit()


def invalidar_sesiones_usuario(db, usuario_id):
    """Borra todas las sesiones panel/terminal del usuario (bloqueo en tiempo real)."""
    for sesion in db.query(Sesion).filter_by(usuario_id=usuario_id).all():
        db.delete(sesion)
    db.flush()


def invalidar_sesiones_terminal(db, terminal_id):
    """Cierra todas las sesiones activas de un aparato (cambio de usuario/sucursal)."""
    if terminal_id is None:
        return
    for sesion in db.query(Sesion).filter_by(terminal_id=terminal_id).all():
        db.delete(sesion)
    db.flush()


def bloquear_usuario(db, admin, usuario_id):
    """Desactiva el acceso (activo=False). No toca caja, tickets ni historial."""
    from . import permisos as perm

    if not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede bloquear usuarios")
    objetivo = db.get(Usuario, usuario_id)
    if objetivo is None:
        raise ErrorServicio(404, "El usuario no existe")
    perm.assert_usuario_en_alcance(db, admin, objetivo)
    if getattr(objetivo, "eliminado", False):
        raise ErrorServicio(409, "Un usuario eliminado no se puede bloquear ni reactivar")
    if objetivo.id == admin.id:
        raise ErrorServicio(400, "No puede bloquearse a sí mismo")
    if not objetivo.activo:
        raise ErrorServicio(409, "El usuario ya está bloqueado")
    if objetivo.rol in ("admin", "super_admin"):
        activos = (
            db.query(Usuario)
            .filter(
                Usuario.rol.in_(("admin", "super_admin")), Usuario.activo.is_(True),
                Usuario.eliminado.is_(False), Usuario.id != objetivo.id,
            )
            .count()
        )
        if activos < 1:
            raise ErrorServicio(400, "No se puede bloquear la última cuenta administradora activa")
    objetivo.activo = False
    invalidar_sesiones_usuario(db, objetivo.id)
    auditar(
        db, "usuario", objetivo.id, "bloqueo", usuario_id=admin.id,
        detalle={
            "bloqueado_usuario": objetivo.usuario,
            "bloqueado_nombre": objetivo.nombre,
            "bloqueado_rol": objetivo.rol,
            "por": admin.usuario,
            "cuando": ahora_oficial(db).isoformat(sep=" "),
        },
    )
    db.commit()
    db.refresh(objetivo)
    return objetivo


def desbloquear_usuario(db, admin, usuario_id):
    """Restaura el acceso. No altera caja, movimientos ni historial."""
    from . import permisos as perm

    if not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede desbloquear usuarios")
    objetivo = db.get(Usuario, usuario_id)
    if objetivo is None:
        raise ErrorServicio(404, "El usuario no existe")
    perm.assert_usuario_en_alcance(db, admin, objetivo)
    if getattr(objetivo, "eliminado", False):
        raise ErrorServicio(409, "Un usuario eliminado no se puede desbloquear")
    if objetivo.activo:
        raise ErrorServicio(409, "El usuario ya está activo")
    if perm.estado_aprobacion_de(objetivo) != perm.ESTADO_APROBADO:
        raise ErrorServicio(409, "Un cajero pendiente o rechazado no se puede desbloquear: debe aprobarse antes")
    objetivo.activo = True
    objetivo.suspendido = False
    auditar(
        db, "usuario", objetivo.id, "desbloqueo", usuario_id=admin.id,
        detalle={
            "desbloqueado_usuario": objetivo.usuario,
            "desbloqueado_nombre": objetivo.nombre,
            "desbloqueado_rol": objetivo.rol,
            "por": admin.usuario,
            "cuando": ahora_oficial(db).isoformat(sep=" "),
        },
    )
    db.commit()
    db.refresh(objetivo)
    return objetivo


def _usuario_tiene_historial(db, usuario_id):
    """True si hay FKs a usuarios que impiden borrar la fila (tickets, caja, auditoría…)."""
    if db.query(Ticket.id).filter(
        (Ticket.usuario_id == usuario_id)
        | (Ticket.pagado_por_usuario_id == usuario_id)
        | (Ticket.anulado_por == usuario_id)
    ).first():
        return True
    if db.query(Jugada.id).filter(Jugada.pagado_por_usuario_id == usuario_id).first():
        return True
    if db.query(MovimientoCajera.id).filter(MovimientoCajera.usuario_id == usuario_id).first():
        return True
    if db.query(FondoAsignado.id).filter(
        (FondoAsignado.usuario_id == usuario_id) | (FondoAsignado.autorizado_por == usuario_id)
    ).first():
        return True
    if db.query(LimiteCajera.id).filter(LimiteCajera.usuario_id == usuario_id).first():
        return True
    if db.query(ComisionCajera.id).filter(ComisionCajera.usuario_id == usuario_id).first():
        return True
    if db.query(LiquidacionComision.id).filter(
        (LiquidacionComision.usuario_id == usuario_id)
        | (LiquidacionComision.pagada_por == usuario_id)
    ).first():
        return True
    if db.query(Entrega.id).filter(
        (Entrega.usuario_id == usuario_id) | (Entrega.recibida_por == usuario_id)
    ).first():
        return True
    if db.query(TablaPagos.id).filter(TablaPagos.creado_por == usuario_id).first():
        return True
    if db.query(Resultado.id).filter(
        (Resultado.confirmado_por == usuario_id) | (Resultado.propuesto_por == usuario_id)
    ).first():
        return True
    if db.query(Auditoria.id).filter(Auditoria.usuario_id == usuario_id).first():
        return True
    return False


def _eliminacion_logica(db, admin, objetivo, motivo_limpio, cuando):
    objetivo.activo = False
    objetivo.eliminado = True
    objetivo.eliminado_en = cuando
    objetivo.eliminado_por = admin.id
    objetivo.motivo_eliminacion = motivo_limpio
    auditar(
        db, "usuario", objetivo.id, "eliminacion_logica", usuario_id=admin.id,
        detalle={
            "eliminado_usuario": objetivo.usuario,
            "eliminado_nombre": objetivo.nombre,
            "eliminado_rol": objetivo.rol,
            "tipo": "logica",
            "motivo": motivo_limpio,
            "por": admin.usuario,
            "cuando": cuando.isoformat(sep=" "),
        },
    )
    db.commit()
    db.refresh(objetivo)
    return {"modo": "logica", "usuario": objetivo}


def eliminar_usuario(db, admin, usuario_id, motivo=None):
    """Elimina un usuario: físico sin historial, lógico si hay movimientos o FKs."""
    from . import permisos as perm

    if not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede eliminar usuarios")
    objetivo = db.get(Usuario, usuario_id)
    if objetivo is None:
        raise ErrorServicio(404, "El usuario no existe")
    perm.assert_usuario_en_alcance(db, admin, objetivo)
    if getattr(objetivo, "eliminado", False):
        raise ErrorServicio(409, "El usuario ya está eliminado")
    if objetivo.id == admin.id:
        raise ErrorServicio(400, "No puede eliminarse a sí mismo")
    if objetivo.rol in ("admin", "super_admin"):
        activos = (
            db.query(Usuario)
            .filter(
                Usuario.rol.in_(("admin", "super_admin")), Usuario.activo.is_(True),
                Usuario.eliminado.is_(False), Usuario.id != objetivo.id,
            )
            .count()
        )
        if activos < 1:
            raise ErrorServicio(400, "No se puede eliminar la última cuenta administradora activa")
    invalidar_sesiones_usuario(db, objetivo.id)
    motivo_limpio = (motivo or "").strip()[:200] or None
    cuando = ahora_oficial(db)
    if _usuario_tiene_historial(db, objetivo.id):
        return _eliminacion_logica(db, admin, objetivo, motivo_limpio, cuando)
    datos = {
        "eliminado_usuario": objetivo.usuario,
        "eliminado_nombre": objetivo.nombre,
        "eliminado_rol": objetivo.rol,
        "tipo": "fisica",
        "motivo": motivo_limpio,
        "por": admin.usuario,
        "cuando": cuando.isoformat(sep=" "),
    }
    uid = objetivo.id
    try:
        auditar(db, "usuario", uid, "eliminacion_fisica", usuario_id=admin.id, detalle=datos)
        db.delete(objetivo)
        db.commit()
    except IntegrityError:
        # Cualquier FK no cubierta (p. ej. auditoría previa) → baja lógica.
        db.rollback()
        objetivo = db.get(Usuario, uid)
        if objetivo is None:
            raise ErrorServicio(404, "El usuario no existe")
        if getattr(objetivo, "eliminado", False):
            raise ErrorServicio(409, "El usuario ya está eliminado")
        return _eliminacion_logica(db, admin, objetivo, motivo_limpio, cuando)
    return {"modo": "fisica", "id": uid, "detalle": datos}


# ---------------------------------------------------------------- terminales
def terminal_de_sucursal(db, sucursal):
    """La terminal de trabajo de una sucursal (2026-11-14: sin token ni
    activación — el operador entra con usuario y contraseña y el servidor
    resuelve la terminal desde SU sucursal). Devuelve la primera terminal
    activa; si la sucursal no tiene ninguna, la crea (número 1). Si tiene
    pero están todas revocadas, devuelve None y el login se rechaza."""
    terminales = (
        db.query(Terminal)
        .filter_by(sucursal_id=sucursal.id)
        .order_by(Terminal.numero_terminal)
        .all()
    )
    for t in terminales:
        if t.activa:
            return t
    if terminales:
        return None
    t = Terminal(
        sucursal_id=sucursal.id,
        numero_terminal=1,
        serial_sunmi=f"APP-{sucursal.codigo}",
        activa=True,
    )
    db.add(t)
    db.flush()
    return t


def terminal_para_dispositivo(db, sucursal, dispositivo_id, modelo=None, android=None, version=None,
                              usuario_id=None):
    """Resuelve la terminal del aparato según el usuario autenticado.

    El serial identifica el dispositivo para auditoría. Si el mismo aparato
    inicia sesión con un cajero de otra sucursal, se reasigna a esa sucursal
    (no se bloquea). Un dispositivo revocado sigue bloqueado en todas partes.
    """
    if not dispositivo_id or not str(dispositivo_id).strip():
        terminal = terminal_de_sucursal(db, sucursal)
        _anotar_terminal(terminal, modelo, android, version)
        return terminal
    serial = str(dispositivo_id).strip()[:60]
    todas = (
        db.query(Terminal)
        .filter_by(sucursal_id=sucursal.id)
        .order_by(Terminal.numero_terminal)
        .all()
    )
    propia = db.query(Terminal).filter_by(serial_sunmi=serial).first()
    if propia is not None:
        if not propia.activa:
            return None
        if propia.sucursal_id != sucursal.id:
            propia = _reasignar_terminal_a_sucursal(
                db, propia, sucursal, usuario_id=usuario_id,
            )
        _anotar_terminal(propia, modelo, android, version)
        return propia
    activas = [t for t in todas if t.activa]
    if todas and not activas:
        return None
    if len(activas) == 1 and str(activas[0].serial_sunmi).startswith("APP-"):
        activas[0].serial_sunmi = serial
        _anotar_terminal(activas[0], modelo, android, version)
        return activas[0]
    numero = max((t.numero_terminal for t in todas), default=0) + 1
    nueva = Terminal(
        sucursal_id=sucursal.id,
        numero_terminal=numero,
        serial_sunmi=serial,
        activa=True,
    )
    db.add(nueva)
    db.flush()
    _anotar_terminal(nueva, modelo, android, version)
    return nueva


def _siguiente_numero_terminal(db, sucursal_id):
    actual = (
        db.query(Terminal.numero_terminal)
        .filter_by(sucursal_id=sucursal_id)
        .order_by(Terminal.numero_terminal.desc())
        .first()
    )
    return (actual[0] if actual else 0) + 1


def _reasignar_terminal_a_sucursal(db, terminal, sucursal, usuario_id=None):
    """Mueve el aparato a la sucursal del cajero que acaba de autenticarse.

    Cierra sesiones previas del dispositivo. Conserva el mismo serial y el
    mismo id de terminal (auditoría). Los tickets viejos siguen con su
    sucursal_vendedora_id; no se mezclan cajas ni ventas.
    """
    origen_id = terminal.sucursal_id
    nuevo_numero = _siguiente_numero_terminal(db, sucursal.id)
    invalidar_sesiones_terminal(db, terminal.id)
    terminal.sucursal_id = sucursal.id
    terminal.numero_terminal = nuevo_numero
    auditar(
        db, "terminal", terminal.id, "reasignacion_sucursal",
        usuario_id=usuario_id, terminal_id=terminal.id,
        detalle={
            "serial_sunmi": terminal.serial_sunmi,
            "sucursal_origen_id": origen_id,
            "sucursal_destino_id": sucursal.id,
            "sucursal_destino": sucursal.nombre,
            "numero_terminal": terminal.numero_terminal,
        },
    )
    db.flush()
    return terminal


def _anotar_terminal(terminal, modelo, android, version):
    if terminal is None:
        return
    terminal.ultima_conexion_en = ahora_local()
    if modelo:
        terminal.modelo = str(modelo)[:80]
    if android:
        terminal.android_api = str(android)[:10]
    if version:
        terminal.version_app = str(version)[:30]


# --------------------------------------------------------------------- venta
def _tabla_vigente(db, tipo_id, momento):
    filas = (
        db.query(TablaPagos)
        .filter(
            TablaPagos.tipo_jugada_id == tipo_id,
            TablaPagos.vigente_desde <= momento,
            (TablaPagos.vigente_hasta.is_(None)) | (TablaPagos.vigente_hasta > momento),
        )
        .all()
    )
    return {f.clave: D(f.factor) for f in filas}


APERTURA_VENTAS = time(6, 0)
AVISO_CIERRE_SEGUNDOS = 5 * 60


def estado_sorteo(sorteo, momento):
    """El servidor decide si se puede vender. El reloj del teléfono no cuenta."""
    if sorteo is None:
        return {"estado": "cerrada", "abierto": False, "motivo": "El sorteo indicado no existe",
                "segundos_para_cierre": None}
    if not sorteo.activo:
        return {"estado": "cerrada", "abierto": False,
                "motivo": f"El sorteo {sorteo.nombre} está inactivo",
                "segundos_para_cierre": None}
    dias = {d.strip() for d in (sorteo.dias_activos or "").split(",") if d.strip()}
    if str(momento.isoweekday()) not in dias:
        return {"estado": "cerrada", "abierto": False,
                "motivo": f"El sorteo {sorteo.nombre} no juega hoy",
                "segundos_para_cierre": None}
    if momento.time() < APERTURA_VENTAS:
        return {"estado": "cerrada", "abierto": False,
                "motivo": "Las ventas abren a las 6:00 AM",
                "segundos_para_cierre": None}
    cierre = datetime.combine(momento.date(), sorteo.hora_cierre)
    segundos = int((cierre - momento).total_seconds())
    if segundos <= 0:
        return {
            "estado": "cerrada",
            "abierto": False,
            "motivo": (
                f"El sorteo {sorteo.nombre} ya cerró "
                f"(cierre {sorteo.hora_cierre.strftime('%H:%M')}). Vuelve a abrir a las 6:00 AM."
            ),
            "segundos_para_cierre": 0,
        }
    return {
        "estado": "proxima" if segundos <= AVISO_CIERRE_SEGUNDOS else "abierta",
        "abierto": True,
        "motivo": "",
        "segundos_para_cierre": segundos,
    }


def _verificar_sorteo_abierto(sorteo, momento):
    info = estado_sorteo(sorteo, momento)
    if not info["abierto"]:
        raise ErrorServicio(400, info["motivo"])
    return sorteo


def _parse_numeros(codigo_tipo, numeros):
    """Devuelve (n1, n2, n3). n2/n3 son None según el tipo.

    TR admite seis dígitos seguidos (122538) o XX-XX-XX. Conserva el orden
    de entrada; la clave de límites ordena el multiset por separado.
    """
    bruto = str(numeros).replace(" ", "")
    partes = [p for p in bruto.split("-") if p != ""]
    if codigo_tipo == "TR":
        if len(partes) == 1 and len(partes[0]) == 6 and partes[0].isdigit():
            partes = [partes[0][0:2], partes[0][2:4], partes[0][4:6]]
    elif codigo_tipo != "QN" and len(partes) == 1 and len(partes[0]) == 4 and partes[0].isdigit():
        partes = [partes[0][:2], partes[0][2:]]
    try:
        nums = [int(p) for p in partes]
    except ValueError:
        raise ErrorServicio(400, f"Números inválidos: «{numeros}»")
    for n in nums:
        if n < 0 or n > 99:
            raise ErrorServicio(400, "Cada número debe estar entre 00 y 99")
    if codigo_tipo == "QN":
        if len(nums) != 1:
            raise ErrorServicio(400, "La quiniela lleva un solo número")
        return nums[0], None, None
    if codigo_tipo == "TR":
        if len(nums) != 3:
            raise ErrorServicio(400, "La tripleta lleva tres números (ej. 12-25-38)")
        return nums[0], nums[1], nums[2]
    if len(nums) != 2:
        raise ErrorServicio(400, "Esta jugada lleva dos números (ej. 26-58)")
    return nums[0], nums[1], None


def clave_numero(n1, n2, n3=None):
    """Clave de límites/acumulado. PL/SP ordenan la pareja; TR ordena el trío."""
    if n2 is None:
        return f"{n1:02d}"
    if n3 is None:
        a, b = sorted([n1, n2])
        return f"{a:02d}-{b:02d}"
    a, b, c = sorted([n1, n2, n3])
    return f"{a:02d}-{b:02d}-{c:02d}"


def numeros_jugada(n1, n2, n3=None):
    """Texto visible en ticket: QN/PL/SP como hasta ahora; TR en orden de entrada."""
    if n2 is None:
        return f"{n1:02d}"
    if n3 is None:
        a, b = sorted([n1, n2])
        return f"{a:02d}-{b:02d}"
    return f"{n1:02d}-{n2:02d}-{n3:02d}"


TODAS_LAS_LOTERIAS = 0
CUALQUIER_NUMERO = "*"


def _par_sorteos_limite(sorteo_id, sorteo2_id=0):
    """Normaliza el par de loterías para SP (orden estable). QN/PL/TR → (id, 0)."""
    a = int(sorteo_id or 0)
    b = int(sorteo2_id or 0)
    if b and a:
        return tuple(sorted((a, b)))
    return (a, 0)


def _etiqueta_sorteos(db, sorteo_id, sorteo2_id=0):
    s1 = db.get(Sorteo, sorteo_id) if sorteo_id else None
    if not sorteo2_id:
        if not sorteo_id:
            return "Todas las loterías"
        return s1.nombre if s1 else "?"
    s2 = db.get(Sorteo, sorteo2_id)
    n1 = s1.nombre if s1 else "?"
    n2 = s2.nombre if s2 else "?"
    return f"{n1} × {n2}"


def _acumulado_numero(
    db, sorteo_id, tipo_id, clave, fecha, usuario_id=None, sorteo2_id=0, es_prueba=False,
    usuario_ids=None,
):
    """Suma montos del día cuya clave (QN/PL/SP ordenada, TR multiset) coincide.
    SP acumula el cruce de loterías sin importar el orden guardado en la jugada.
    Solo suma tickets del mismo ámbito (real o prueba) que la venta en curso.
    `usuario_ids` suma el pool compartido de una banquera."""
    sid, sid2 = _par_sorteos_limite(sorteo_id, sorteo2_id)
    consulta = (
        db.query(Jugada)
        .join(Ticket)
        .filter(
            Jugada.tipo_jugada_id == tipo_id,
            Jugada.fecha == fecha,
            Ticket.estado != "anulado",
            Ticket.es_prueba.is_(bool(es_prueba)),
        )
    )
    if sid2:
        consulta = consulta.filter(
            or_(
                and_(Jugada.sorteo_id == sid, Jugada.sorteo2_id == sid2),
                and_(Jugada.sorteo_id == sid2, Jugada.sorteo2_id == sid),
            )
        )
    else:
        consulta = consulta.filter(Jugada.sorteo_id == sid)
    if usuario_ids is not None:
        ids = [int(x) for x in usuario_ids if x is not None]
        if not ids:
            return D(0)
        consulta = consulta.filter(Ticket.usuario_id.in_(ids))
    elif usuario_id is not None:
        consulta = consulta.filter(Ticket.usuario_id == usuario_id)
    total = D(0)
    for jugada in consulta.all():
        if clave_numero(jugada.n1, jugada.n2, jugada.n3) == clave:
            total += D(jugada.monto)
    return total


def _banquera_id_de(db, operador):
    """Admin (banquera) que agrupa a la cajera para el tope compartido."""
    from . import permisos as perm

    if operador is None:
        return None
    lim = (
        db.query(LimiteCajera)
        .filter(
            LimiteCajera.usuario_id == operador.id,
            LimiteCajera.banquera_id.isnot(None),
        )
        .order_by(LimiteCajera.id.desc())
        .first()
    )
    if lim is not None:
        return lim.banquera_id
    sid = getattr(operador, "sucursal_id", None)
    if sid:
        admin_home = (
            db.query(Usuario)
            .filter(
                Usuario.rol == "admin",
                Usuario.sucursal_id == sid,
                Usuario.activo.is_(True),
                Usuario.eliminado.is_(False),
            )
            .order_by(Usuario.id)
            .first()
        )
        if admin_home is not None:
            return admin_home.id
        lim = (
            db.query(LimiteCajera)
            .filter(
                LimiteCajera.sucursal_id == sid,
                LimiteCajera.banquera_id.isnot(None),
            )
            .order_by(LimiteCajera.id.desc())
            .first()
        )
        if lim is not None:
            return lim.banquera_id
        # Tope canónico de una banquera cuyo alcance cubre esta banca.
        candidatos = []
        for (bid,) in (
            db.query(LimiteCajera.banquera_id)
            .filter(LimiteCajera.banquera_id.isnot(None))
            .distinct()
            .all()
        ):
            banquera = db.get(Usuario, bid)
            if banquera is None:
                continue
            if banquera.sucursal_id == sid:
                return bid
            alcance = perm.alcance_sucursal_ids(db, banquera)
            if alcance is None and banquera.sucursal_id is None:
                candidatos.append(bid)
            elif alcance is not None and int(sid) in alcance:
                candidatos.append(bid)
        if len(candidatos) == 1:
            return candidatos[0]
    return None


def _usuario_ids_pool_banquera(db, banquera_id):
    """Cajeras que consumen el mismo saldo de la banquera (todas sus bancas)."""
    from . import permisos as perm

    if banquera_id is None:
        return set()
    banquera = db.get(Usuario, banquera_id)
    ids = set()
    if banquera is not None:
        alcance = perm.alcance_sucursal_ids(db, banquera)
        q = db.query(Usuario.id).filter(
            Usuario.rol == "operador",
            Usuario.activo.is_(True),
            Usuario.eliminado.is_(False),
        )
        if alcance is None:
            # Compat global: si la banquera tiene banca sede, no mezclar otras banqueras.
            if getattr(banquera, "sucursal_id", None) is not None:
                ids = {
                    int(r[0])
                    for r in q.filter(Usuario.sucursal_id == int(banquera.sucursal_id)).all()
                }
            else:
                ids = {int(r[0]) for r in q.all()}
        elif alcance:
            ids = {int(r[0]) for r in q.filter(Usuario.sucursal_id.in_(list(alcance))).all()}
    # Incluye cajeras con límite explícito bajo esa banquera (bancas distintas).
    ids |= {
        int(r[0])
        for r in db.query(LimiteCajera.usuario_id)
        .filter(LimiteCajera.banquera_id == banquera_id)
        .distinct()
        .all()
        if r[0] is not None
    }
    return ids


def _limites_cajera_aplicables(filas, sorteo_id, sorteo2_id, clave):
    """Filtra límites de cajera que aplican a esta jugada (incluye * y todas las loterías)."""
    sid, sid2 = _par_sorteos_limite(sorteo_id, sorteo2_id)
    aplicables = []
    for fila in filas:
        if fila.clave_numero not in (clave, CUALQUIER_NUMERO):
            continue
        fs1, fs2 = _par_sorteos_limite(fila.sorteo_id, getattr(fila, "sorteo2_id", 0) or 0)
        if sid2:
            if (fs1, fs2) in ((0, 0), (sid, sid2)):
                aplicables.append(fila)
        else:
            if fs2 == 0 and fs1 in (sid, TODAS_LAS_LOTERIAS):
                aplicables.append(fila)
    return aplicables


def _revisar_tope(nombre, clave, sorteo, tope, ya, extra):
    if tope is None:
        return
    if D(ya) + D(extra) > D(tope):
        raise ErrorServicio(
            409,
            f"{nombre} para el número {clave} en {sorteo}: el máximo acumulado es ${D(tope)}",
        )


def vender(db, terminal, operador, jugadas_in, ahora=None, operacion_id=None):
    """Vende un ticket completo. Modelo de CAJA (2026-11-14): vender NO
    exige saldo — la cajera cobra en efectivo y cada venta SUMA a la caja
    de la sucursal. Valida todo antes de crear nada; si algo falla, no hay
    venta ni número consumido. Con operacion_id, un reenvío de la misma
    operación devuelve el ticket ya creado (nunca duplica la venta)."""
    ahora = ahora or ahora_local()
    fecha = ahora.date()
    consorcio = db.query(Consorcio).first()
    if operador is None or getattr(operador, "sucursal_id", None) != terminal.sucursal_id:
        raise ErrorServicio(403, "La sesión no corresponde a la sucursal de este dispositivo")
    sucursal = db.get(Sucursal, terminal.sucursal_id)
    if sucursal is None or not sucursal.activa:
        raise ErrorServicio(403, "La sucursal de esta terminal está inactiva")
    if operacion_id:
        previo = db.query(Ticket).filter_by(operacion_id=str(operacion_id)).first()
        if previo is not None:
            if previo.terminal_id != terminal.id:
                raise ErrorServicio(409, "Esa operación ya fue registrada por otra terminal")
            return ticket_a_dict(db, previo)
    if not jugadas_in:
        raise ErrorServicio(400, "El ticket no tiene jugadas")

    expandidas = []
    total = D(0)
    for entrada in jugadas_in:
        tipo = db.query(TipoJugada).filter_by(codigo=str(entrada["tipo"]).upper()).first()
        if tipo is None or not tipo.activo:
            raise ErrorServicio(400, f"Tipo de jugada no válido o inactivo: {entrada['tipo']}")
        n1, n2, n3 = _parse_numeros(tipo.codigo, entrada["numeros"])
        monto = D(entrada["monto"])
        if monto < D(consorcio.monto_min_jugada):
            raise ErrorServicio(400, f"El monto mínimo por jugada es ${D(consorcio.monto_min_jugada)}")
        if monto > D(consorcio.monto_max_jugada):
            raise ErrorServicio(400, f"El monto máximo por jugada es ${D(consorcio.monto_max_jugada)}")
        factores = _tabla_vigente(db, tipo.id, ahora)
        faltan = [c for c in CLAVES_REQUERIDAS[tipo.codigo] if c not in factores]
        if faltan:
            raise ErrorServicio(
                409,
                f"La tabla de pagos está incompleta para {tipo.codigo} (faltan: {', '.join(faltan)}). "
                "El consorcio debe completarla en el panel.",
            )
        sorteo_ids = entrada.get("sorteos") or []
        if tipo.codigo == "SP":
            if len(sorteo_ids) != 2:
                raise ErrorServicio(400, "El Súper Palé requiere exactamente dos loterías")
            s1 = _verificar_sorteo_abierto(db.get(Sorteo, sorteo_ids[0]), ahora)
            s2 = _verificar_sorteo_abierto(db.get(Sorteo, sorteo_ids[1]), ahora)
            if s1.id == s2.id:
                raise ErrorServicio(400, "El Súper Palé debe cruzar dos loterías diferentes")
            expandidas.append({"tipo": tipo, "sorteo": s1, "sorteo2": s2, "n1": n1, "n2": n2, "n3": n3,
                               "monto": monto, "factores": factores})
            total += monto
        else:
            if not sorteo_ids:
                raise ErrorServicio(400, "Cada jugada necesita al menos una lotería seleccionada (DISP)")
            for sid in sorteo_ids:
                s = _verificar_sorteo_abierto(db.get(Sorteo, sid), ahora)
                expandidas.append({"tipo": tipo, "sorteo": s, "sorteo2": None, "n1": n1, "n2": n2, "n3": n3,
                                   "monto": monto, "factores": factores})
                total += monto

    # El tope general y el de la banquera se revisan por número, lotería y fecha.
    # El más bajo de los dos bloquea. Un tope de "todos" aplica a cada número por separado.
    # SP: el par de loterías se normaliza; TR/PL: la clave ordena la combinación (anti-evasión).
    # El acumulado de banquera es compartido entre todas sus cajeras (también en otras bancas).
    # El acumulado usa el mismo ámbito real/prueba que la venta actual.
    venta_es_prueba = modo_desarrollo()
    acumulado_general = {}
    acumulado_cajera = {}
    banquera_id = _banquera_id_de(db, operador)
    pool_banquera = _usuario_ids_pool_banquera(db, banquera_id) if banquera_id else set()
    if operador is not None and getattr(operador, "id", None):
        pool_banquera = set(pool_banquera) | {int(operador.id)}
    for e in expandidas:
        clave = clave_numero(e["n1"], e["n2"], e["n3"])
        sid2 = e["sorteo2"].id if e["sorteo2"] is not None else 0
        sid, sid2 = _par_sorteos_limite(e["sorteo"].id, sid2)
        llave = (sid, sid2, e["tipo"].id, clave)
        etiqueta = _etiqueta_sorteos(db, sid, sid2) if sid2 else e["sorteo"].nombre
        if sid2:
            general = (
                db.query(LimiteVenta)
                .filter(
                    LimiteVenta.tipo_jugada_id == e["tipo"].id,
                    LimiteVenta.clave_numero == clave,
                    or_(
                        and_(LimiteVenta.sorteo_id == sid, LimiteVenta.sorteo2_id == sid2),
                        and_(LimiteVenta.sorteo_id == sid2, LimiteVenta.sorteo2_id == sid),
                    ),
                )
                .with_for_update()
                .first()
            )
        else:
            general = (
                db.query(LimiteVenta)
                .filter_by(
                    sorteo_id=sid, sorteo2_id=0, tipo_jugada_id=e["tipo"].id, clave_numero=clave,
                )
                .with_for_update()
                .first()
            )
        if general is not None:
            ya = _acumulado_numero(
                db, sid, e["tipo"].id, clave, fecha, sorteo2_id=sid2, es_prueba=venta_es_prueba,
            )
            extra = acumulado_general.get(llave, D(0)) + e["monto"]
            _revisar_tope("Límite alcanzado", clave, etiqueta, general.monto_max_acumulado, ya, extra)
            acumulado_general[llave] = extra
        filtros_banquera = [LimiteCajera.usuario_id == operador.id]
        if banquera_id is not None:
            filtros_banquera.append(LimiteCajera.banquera_id == banquera_id)
        candidatos = (
            db.query(LimiteCajera)
            .filter(
                or_(*filtros_banquera),
                LimiteCajera.tipo_jugada_id == e["tipo"].id,
                LimiteCajera.clave_numero.in_([clave, CUALQUIER_NUMERO]),
            )
            .order_by(LimiteCajera.id)
            .with_for_update()
            .all()
        )
        propios = _limites_cajera_aplicables(candidatos, sid, sid2, clave)
        if propios:
            tope = min(propios, key=lambda fila: D(fila.monto_max_acumulado))
            # Bloqueo de escritura (PG FOR UPDATE + SQLite) antes de leer el acumulado.
            for fila in sorted(propios, key=lambda f: f.id):
                db.execute(
                    update(LimiteCajera)
                    .where(LimiteCajera.id == fila.id)
                    .values(monto_max_acumulado=fila.monto_max_acumulado)
                )
            db.flush()
            if getattr(tope, "banquera_id", None):
                ya = _acumulado_numero(
                    db, sid, e["tipo"].id, clave, fecha,
                    sorteo2_id=sid2, es_prueba=venta_es_prueba,
                    usuario_ids=pool_banquera or {operador.id},
                )
                etiqueta_tope = "Límite de la banquera alcanzado"
            else:
                ya = _acumulado_numero(
                    db, sid, e["tipo"].id, clave, fecha, operador.id,
                    sorteo2_id=sid2, es_prueba=venta_es_prueba,
                )
                etiqueta_tope = "Límite de la cajera alcanzado"
            extra = acumulado_cajera.get(llave, D(0)) + e["monto"]
            _revisar_tope(
                etiqueta_tope, clave, etiqueta,
                tope.monto_max_acumulado, ya, extra,
            )
            acumulado_cajera[llave] = extra

    # El cierre se vuelve a leer en esta misma transacción, antes de consumir
    # un número de ticket. Si uno de los sorteos ya cerró, no se guarda nada.
    momento_cierre = ahora_local()
    if momento_cierre.date() != fecha:
        raise ErrorServicio(400, "La venta no se completó: cambió el día de operación. No se guardó el ticket.")
    for e in expandidas:
        _verificar_sorteo_abierto(e["sorteo"], momento_cierre)
        if e["sorteo2"] is not None:
            _verificar_sorteo_abierto(e["sorteo2"], momento_cierre)

    # Consecutivo GLOBAL del consorcio (incremento atómico dentro de la venta)
    db.execute(
        update(Consorcio)
        .where(Consorcio.id == consorcio.id)
        .values(siguiente_ticket=Consorcio.siguiente_ticket + 1)
    )
    db.flush()
    nuevo_id = db.query(Consorcio.siguiente_ticket).filter_by(id=consorcio.id).scalar() - 1

    serial = generar_serial()
    while db.query(Ticket).filter_by(serial=serial).first() is not None:
        serial = generar_serial()

    prueba = modo_desarrollo()
    ticket = Ticket(
        id=nuevo_id,
        serial=serial,
        sucursal_vendedora_id=sucursal.id,
        terminal_id=terminal.id,
        usuario_id=operador.id,
        vendido_en=ahora,
        operacion_id=str(operacion_id) if operacion_id else None,
        fecha=fecha,
        total=total,
        estado="vendido",
        premio_total=D(0),
        es_prueba=prueba,
    )
    db.add(ticket)
    db.flush()
    for e in expandidas:
        db.add(
            Jugada(
                ticket_id=ticket.id,
                tipo_jugada_id=e["tipo"].id,
                sorteo_id=e["sorteo"].id,
                sorteo2_id=e["sorteo2"].id if e["sorteo2"] else None,
                fecha=fecha,
                numeros=numeros_jugada(e["n1"], e["n2"], e["n3"]),
                n1=e["n1"],
                n2=e["n2"],
                n3=e["n3"],
                monto=e["monto"],
                factores_json=json.dumps({k: str(v) for k, v in e["factores"].items()}),
            )
        )
    if not prueba:
        sucursal.saldo_actual = D(sucursal.saldo_actual) + total
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo="venta",
                monto=total,
                referencia=f"Ticket {ticket.id}",
                saldo_resultante=sucursal.saldo_actual,
                creado_por=operador.id,
            )
        )
        mover_caja_cajera(db, operador.id, sucursal.id, "venta", total, f"Ticket {ticket.id}", 1)
    else:
        mover_caja_cajera(
            db, operador.id, sucursal.id, "venta_prueba", total, f"Ticket de prueba {ticket.id}", 1,
            bolsa="prueba",
        )
    auditar(db, "ticket", ticket.id, "venta", usuario_id=operador.id, terminal_id=terminal.id,
            detalle={"total": str(total), "jugadas": len(expandidas), "sucursal": sucursal.codigo,
                     "es_prueba": prueba})
    db.commit()
    db.refresh(ticket)
    return ticket_a_dict(db, ticket)


# ------------------------------------------------------- consulta/pago/anula
def normalizar_serial_busqueda(serial) -> str:
    """Normaliza S/N para comparación: mayúsculas en legado; dígitos intactos."""
    s = str(serial or "").strip()
    if s.isdigit():
        # Conserva ceros a la izquierda; no aplicar upper (igual para dígitos).
        return s
    return s.upper()


def buscar_ticket(db, ticket_id, serial, bloquear=False):
    """Busca por id + serial. Acepta S/N numérico nuevo y alfanumérico antiguo."""
    serial_norm = normalizar_serial_busqueda(serial)
    if not str(ticket_id).isdigit():
        raise ErrorServicio(404, "Ticket no encontrado: verifique el ID y el Serial del ticket")
    consulta = db.query(Ticket).filter(Ticket.id == int(ticket_id))
    if bloquear:
        consulta = consulta.with_for_update()
    ticket = consulta.first()
    if ticket is None:
        raise ErrorServicio(404, "Ticket no encontrado: verifique el ID y el Serial del ticket")
    guardado = normalizar_serial_busqueda(ticket.serial)
    if guardado != serial_norm:
        raise ErrorServicio(404, "Ticket no encontrado: verifique el ID y el Serial del ticket")
    return ticket


def _info_anulacion(db, ticket, ahora=None):
    ahora = ahora or ahora_oficial(db)
    queda = segundos_para_anular_cajera(ticket.vendido_en, ahora)
    abierta = ticket.estado == "vendido" and ventana_anulacion_cajera(ticket.vendido_en, ahora)
    return {
        "puede_anular_cajera": abierta,
        "segundos_para_anular": queda if ticket.estado == "vendido" else 0,
        "anulado_en": ticket.anulado_en.isoformat(sep=" ") if ticket.anulado_en else None,
        "anulado_motivo": ticket.anulado_motivo,
        "anulado_por": (
            db.get(Usuario, ticket.anulado_por).nombre
            if ticket.anulado_por and db.get(Usuario, ticket.anulado_por)
            else None
        ),
        "mensaje_anular": (
            None if abierta or ticket.estado != "vendido"
            else MSG_ANULACION_VENCIDA
        ),
    }


def ticket_a_dict(db, ticket, saldo_restante=None):
    jugadas = []
    for j in ticket.jugadas:
        loterias = [j.sorteo.nombre if j.sorteo else "?"]
        if j.sorteo2 is not None:
            loterias.append(j.sorteo2.nombre)
        jugadas.append(
            {
                "tipo": j.tipo.codigo if j.tipo else "?",
                "tipo_nombre": j.tipo.nombre if j.tipo else "?",
                "loterias": loterias,
                "numeros": j.numeros,
                "monto": str(D(j.monto)),
                "evaluada": bool(j.evaluada),
                "premio": str(D(j.premio)) if j.premio is not None else None,
                "detalle_eval": j.detalle_eval,
                "pagada": bool(j.pagada) or ticket.estado == "pagado",
            }
        )
    datos = {
        "id": ticket.id,
        "serial": ticket.serial,
        "qr": f"LOT:{ticket.id}:{ticket.serial}",
        "banca": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "?",
        "banca_codigo": ticket.sucursal_vendedora.codigo if ticket.sucursal_vendedora else "?",
        "terminal_serial": ticket.terminal.serial_sunmi if ticket.terminal else None,
        "terminal_numero": ticket.terminal.numero_terminal if ticket.terminal else None,
        "fecha_hora": ticket.vendido_en.isoformat(sep=" ") if ticket.vendido_en else None,
        "fecha": ticket.fecha.isoformat() if ticket.fecha else None,
        "jugadas": jugadas,
        "total": str(D(ticket.total)),
        "estado": ticket.estado,
        "premio_total": str(D(ticket.premio_total)),
        "es_prueba": bool(ticket.es_prueba),
        "reimpresiones": int(ticket.reimpresiones or 0),
        "cajero": db.get(Usuario, ticket.usuario_id).nombre if ticket.usuario_id and db.get(Usuario, ticket.usuario_id) else "",
    }
    # Metadatos Opción B (APK nuevas). APK viejas ignoran el campo.
    try:
        from .impresion_servidor import meta_impresion

        datos["impresion"] = meta_impresion(ticket.id, ticket.serial)
    except Exception:
        pass
    datos.update(_info_anulacion(db, ticket))
    datos["anulacion_admin"] = info_anulacion_admin(db, ticket)
    datos["puede_anular_admin"] = bool(datos["anulacion_admin"].get("puede_anular"))
    if ticket.estado == "pagado":
        pagador = db.get(Usuario, ticket.pagado_por_usuario_id) if ticket.pagado_por_usuario_id else None
        datos["pago"] = {
            "sucursal": ticket.sucursal_pago.nombre if ticket.sucursal_pago else "?",
            "sucursal_codigo": ticket.sucursal_pago.codigo if ticket.sucursal_pago else "?",
            "fecha_hora": ticket.pagado_en.isoformat(sep=" ") if ticket.pagado_en else None,
            "monto": str(D(ticket.premio_total)),
            "operacion_id": ticket.pago_operacion_id or str(ticket.id),
            "cajero": pagador.nombre if pagador else "",
            "cajero_id": ticket.pagado_por_usuario_id,
        }
        datos["comprobante"] = comprobante_premio(db, ticket)
    if saldo_restante is not None:
        datos["saldo_restante"] = str(D(saldo_restante))
    return datos


def _numero_oficial(db, sorteo_id, fecha):
    """Solo el resultado de esa fecha y ese sorteo. Nunca el de otro día."""
    if sorteo_id is None or fecha is None:
        return None
    fila = db.query(Resultado).filter_by(sorteo_id=sorteo_id, fecha=fecha).first()
    if fila is None or fila.estado == "error_fuente":
        return None
    return f"{int(fila.premio1):02d}-{int(fila.premio2):02d}-{int(fila.premio3):02d}", fila.fuente


def _premio_ya_cobrado(jugada, ticket):
    if not jugada.evaluada or jugada.premio is None or D(jugada.premio) <= 0:
        return False
    if jugada.pagada:
        return True
    # Código viejo: el ticket quedaba "pagado" sin marcar jugadas.pagada.
    # Si ninguna jugada tiene marca individual, todo el premio del ticket
    # se considera cobrado (evita reabrir pagos duplicados).
    # Si hay mezcla (algunas pagadas y otras no), solo cuentan las marcadas:
    # las no marcadas son tramos nuevos pendientes.
    if ticket.estado == "pagado":
        if not any(j.pagada for j in ticket.jugadas):
            return True
    return False


def _linea_premio(db, ticket, jugada):
    codigo = jugada.tipo.codigo if jugada.tipo else ""
    tipo = _NOMBRE_JUGADA.get(codigo, jugada.tipo.nombre if jugada.tipo else "?")
    loterias = []
    numeros = []
    for sorteo in (jugada.sorteo, jugada.sorteo2):
        if sorteo is None:
            continue
        loterias.append(sorteo.nombre)
        oficial = _numero_oficial(db, sorteo.id, jugada.fecha)
        if oficial is not None:
            numeros.append(oficial[0])
    cobrado = _premio_ya_cobrado(jugada, ticket)
    cajero = None
    if jugada.pagado_por_usuario_id:
        cajero = db.get(Usuario, jugada.pagado_por_usuario_id)
    elif cobrado and ticket.pagado_por_usuario_id:
        cajero = db.get(Usuario, ticket.pagado_por_usuario_id)
    return {
        "loteria": " · ".join(loterias),
        "fecha": jugada.fecha.isoformat() if jugada.fecha else "",
        "tipo": codigo,
        "tipo_nombre": tipo,
        "numeros": jugada.numeros,
        "monto_jugado": str(D(jugada.monto)),
        "numero_ganador": " · ".join(numeros),
        "acierto": jugada.detalle_eval or "",
        "premio": str(D(jugada.premio)),
        "estado_pago": "pagado" if cobrado else "pendiente",
        "pagado_en": jugada.pagado_en.isoformat(sep=" ") if jugada.pagado_en else (
            ticket.pagado_en.isoformat(sep=" ") if cobrado and ticket.pagado_en else None
        ),
        "cajero": cajero.nombre if cajero else "",
        "empresa": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "",
    }


def _linea_sin_premio(jugada):
    codigo = jugada.tipo.codigo if jugada.tipo else ""
    tipo = _NOMBRE_JUGADA.get(codigo, jugada.tipo.nombre if jugada.tipo else "?")
    loterias = []
    for sorteo in (jugada.sorteo, jugada.sorteo2):
        if sorteo is not None:
            loterias.append(sorteo.nombre)
    return {
        "loteria": " · ".join(loterias),
        "fecha": jugada.fecha.isoformat() if jugada.fecha else "",
        "tipo": codigo,
        "tipo_nombre": tipo,
        "numeros": jugada.numeros,
        "monto_jugado": str(D(jugada.monto)),
    }


def _agregar_bloque_premio(lineas, fila):
    """Bloque corto: lotería, número del ticket, premio y estado (sin perdedoras)."""
    estado = "PAGADO" if fila["estado_pago"] == "pagado" else "GANADOR"
    if fila.get("tipo_nombre"):
        lineas.append(fila["tipo_nombre"])
    lineas.extend([
        f"Lotería: {fila['loteria']}",
        f"Número: {fila['numeros']}",
        f"Jugada: {fila['numeros']}",
        f"Premio: RD${fila['premio']}",
        f"Estado: {estado}",
    ])
    # Compatibilidad: número oficial del sorteo (si existe) y monto jugado.
    if fila.get("numero_ganador"):
        lineas.append(f"Número ganador: {fila['numero_ganador']}")
    if fila.get("monto_jugado"):
        lineas.append(f"Monto jugado: ${fila['monto_jugado']}")
    if fila["estado_pago"] == "pagado" and fila.get("cajero"):
        lineas.append(f"Cajero: {fila['cajero']}")
    if fila.get("pagado_en"):
        lineas.append(f"Fecha de pago: {fila['pagado_en']}")
    lineas.append("")


def _fecha_txt(iso):
    try:
        y, m, d = (iso or "").split("-")
        return f"{d}/{m}/{y}"
    except Exception:
        return iso or ""


def _vista_pago(db, ticket):
    """Pantalla limpia de pago: solo premios y estado por lotería (sin recibo completo)."""
    premios = []
    perdedoras = []
    pendientes = []
    vistos_pend = set()
    loterias_con_premio = set()
    loterias_solo_perdida = {}
    for jugada in ticket.jugadas:
        if jugada.evaluada and jugada.premio is not None and D(jugada.premio) > 0:
            fila = _linea_premio(db, ticket, jugada)
            premios.append(fila)
            loterias_con_premio.add(fila["loteria"])
            continue
        if jugada.evaluada:
            perd = _linea_sin_premio(jugada)
            perdedoras.append(perd)
            if perd["loteria"] not in loterias_solo_perdida:
                loterias_solo_perdida[perd["loteria"]] = perd
            continue
        for sorteo in (jugada.sorteo, jugada.sorteo2):
            if sorteo is None:
                continue
            clave = (sorteo.id, jugada.fecha)
            if clave in vistos_pend:
                continue
            vistos_pend.add(clave)
            pendientes.append({
                "loteria": sorteo.nombre,
                "fecha": jugada.fecha.isoformat() if jugada.fecha else "",
            })
    # NO GANÓ solo a nivel lotería, y solo si esa lotería no tiene ningún premio.
    no_ganaron = [
        fila for nombre, fila in loterias_solo_perdida.items()
        if nombre not in loterias_con_premio
        and not any(p["loteria"] == nombre for p in pendientes)
    ]
    por_cobrar = [fila for fila in premios if fila["estado_pago"] == "pendiente"]
    ya_pagados = [fila for fila in premios if fila["estado_pago"] == "pagado"]
    pendiente = sum((D(fila["premio"]) for fila in por_cobrar), D(0))
    pagado = sum((D(fila["premio"]) for fila in ya_pagados), D(0))
    if ticket.estado == "pagado":
        # Ticket cerrado a nivel cabecera: nada queda por cobrar (código viejo o pago total).
        pendiente = D(0)
        pagado = sum((D(fila["premio"]) for fila in premios), D(0)) or D(ticket.premio_total)
    lineas = []
    if ticket.es_prueba:
        lineas.append("PRUEBA — NO OFICIAL")
    empresa = ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "?"
    codigo = ticket.sucursal_vendedora.codigo if ticket.sucursal_vendedora else "?"
    lineas.extend([
        f"EMPRESA: {empresa}",
        f"CÓDIGO: {codigo}",
        f"TICKET #{ticket.id}",
        f"SERIAL: {ticket.serial}",
        "",
    ])
    sin_premios = not premios and not pendientes
    finalizado_sin_premio = sin_premios and (
        ticket.estado in ("no_ganador", "pagado") or bool(no_ganaron)
    )
    todo_cobrado = pendiente <= 0 and bool(premios) and (
        ticket.estado == "pagado" or (bool(ya_pagados) and not por_cobrar)
    )
    ultimo_pago = None
    for fila in ya_pagados:
        ts = fila.get("pagado_en")
        if ts and (ultimo_pago is None or ts > ultimo_pago):
            ultimo_pago = ts

    if ticket.estado == "anulado":
        lineas.append("TICKET ANULADO")
    elif ticket.estado == "vencido":
        lineas.append("TICKET VENCIDO")
    elif finalizado_sin_premio:
        lineas.append("TICKET FINALIZADO — SIN PREMIOS")
    elif todo_cobrado and pendientes and ticket.estado != "pagado":
        lineas.append("PREMIO PAGADO — QUEDAN SORTEOS PENDIENTES")
    elif todo_cobrado:
        lineas.append("ESTE TICKET YA SE PAGÓ")
    elif sin_premios and not no_ganaron:
        lineas.append("TICKET SIN PREMIOS")

    # Agrupa por lotería: ganadores pendientes, pagados, luego pendientes de sorteo / no ganó.
    por_loteria = {}
    orden = []
    for fila in por_cobrar + ya_pagados:
        clave = fila["loteria"]
        if clave not in por_loteria:
            por_loteria[clave] = {"cobrar": [], "pagados": []}
            orden.append(clave)
        if fila["estado_pago"] == "pendiente":
            por_loteria[clave]["cobrar"].append(fila)
        else:
            por_loteria[clave]["pagados"].append(fila)

    # Ticket ya cerrado: resumen compacto por lotería (sin reabrir cobro).
    if todo_cobrado and pendiente <= 0 and not por_cobrar:
        for clave in orden:
            lineas.extend([
                f"Lotería: {clave}",
                "Estado: PAGADO",
                "",
            ])
    else:
        for clave in orden:
            grupo = por_loteria[clave]
            subtotal = D(0)
            for fila in grupo["cobrar"] + grupo["pagados"]:
                _agregar_bloque_premio(lineas, fila)
                if fila["estado_pago"] == "pendiente":
                    subtotal += D(fila["premio"])
            if len(grupo["cobrar"]) > 1:
                lineas.append(f"Subtotal {clave}: RD${subtotal}")
                lineas.append("")

    if pendientes and ticket.estado not in ("anulado", "vencido", "pagado"):
        if pendiente > 0:
            lineas.append("SORTEOS PENDIENTES")
        for fila in pendientes:
            lineas.extend([
                f"Lotería: {fila['loteria']}",
                "Estado: PENDIENTE DE SORTEO",
                "",
            ])
        if pendiente > 0:
            lineas.append("Esos sorteos no se pagan todavía. No se usan resultados de otros días.")
            lineas.append("")
    if no_ganaron and ticket.estado not in ("anulado", "vencido"):
        for fila in no_ganaron:
            lineas.extend([
                f"Lotería: {fila['loteria']}",
                "Estado: NO GANÓ",
                "",
            ])

    if premios and ticket.estado not in ("anulado", "vencido"):
        if pendiente > 0:
            lineas.append(f"PREMIO TOTAL: RD${pendiente + pagado}")
            lineas.append(f"PREMIO YA PAGADO: RD${pagado}")
            lineas.append(f"TOTAL NUEVO POR PAGAR: RD${pendiente}")
            lineas.append(f"SE COBRARÁ: RD${pendiente}")
            lineas.append(f"PREMIO PENDIENTE: RD${pendiente}")
        else:
            lineas.append(f"TOTAL PREMIOS PAGADOS: RD${pagado}")
            if ultimo_pago:
                lineas.append(f"ÚLTIMO PAGO: {ultimo_pago}")
            lineas.append("PREMIO YA PAGADO: RD$" + str(pagado))
            lineas.append("TOTAL NUEVO POR PAGAR: RD$0.00")
            lineas.append("PREMIO PENDIENTE: RD$0.00")
    puede = (
        ticket.estado not in ("anulado", "vencido", "pagado")
        and pendiente > 0
        and not (ticket.es_prueba and not modo_desarrollo())
    )
    return {
        "premios": premios,
        "premios_por_pagar": por_cobrar,
        "premios_pagados": ya_pagados,
        "jugadas_sin_premio": perdedoras,
        "loterias_no_ganaron": no_ganaron,
        "sorteos_pendientes": pendientes,
        "premio_pendiente": str(pendiente),
        "premio_pagado": str(pagado),
        "importe_a_cobrar": str(pendiente),
        "texto_pago": "\n".join(lineas).rstrip(),
        "puede_pagar": puede,
    }


MSG_TICKET_OTRA_CAJERA = "ESTE TICKET PERTENECE A OTRA CAJERA"


def _exigir_vendedor_ticket(ticket, exigir_vendedor_id):
    """Terminal: solo el cajero que vendió puede consultar/pagar ese ticket."""
    if exigir_vendedor_id is None:
        return
    if ticket is None or ticket.usuario_id != exigir_vendedor_id:
        raise ErrorServicio(403, MSG_TICKET_OTRA_CAJERA)


def consultar_ticket(
    db, ticket_id, serial, operacion_comprobante=None, exigir_vendedor_id=None,
    caja_usuario_id=None,
):
    ticket = buscar_ticket(db, ticket_id, serial)
    _exigir_vendedor_ticket(ticket, exigir_vendedor_id)
    datos = ticket_a_dict(db, ticket)
    datos["no_oficial"] = bool(ticket.es_prueba)
    if ticket.es_prueba and not modo_desarrollo():
        datos["puede_pagar"] = False
        datos["veredicto"] = "TICKET DE PRUEBA"
        datos["mensaje"] = "Ticket de prueba: no se paga y no afecta la caja"
        datos.update(_vista_pago(db, ticket))
        datos["puede_pagar"] = False
        return datos
    datos["puede_pagar"] = ticket.estado in ("ganador", "parcial")
    if ticket.estado == "ganador":
        datos["veredicto"] = (
            "TICKET GANADOR — PENDIENTE DE PAGO — NO OFICIAL"
            if ticket.es_prueba else "TICKET GANADOR — PENDIENTE DE PAGO"
        )
        datos["mensaje"] = f"Ticket ganador: pague ${D(ticket.premio_total)}"
    elif ticket.estado == "parcial":
        datos["veredicto"] = "PAGO PARCIAL"
        datos["mensaje"] = "Ticket con pago parcial"
    elif ticket.estado == "pagado":
        p = datos["pago"]
        datos["veredicto"] = "TICKET YA PAGADO — NO OFICIAL" if ticket.es_prueba else "TICKET YA PAGADO"
        datos["mensaje"] = (
            f"Ya pagado en la sucursal {p['sucursal']}, el día {p['fecha_hora']}"
        )
    elif ticket.estado == "no_ganador":
        datos["veredicto"] = "TICKET NO GANADOR"
        datos["mensaje"] = "El ticket no ganó"
    elif ticket.estado == "anulado":
        datos["veredicto"] = "TICKET ANULADO"
        datos["mensaje"] = "El ticket está anulado"
    elif ticket.estado == "vencido":
        datos["veredicto"] = "TICKET VENCIDO"
        datos["mensaje"] = "El ticket está vencido"
    else:
        datos["veredicto"] = "RESULTADOS PENDIENTES"
        datos["mensaje"] = "Ticket vendido: aún faltan resultados por liquidar"
    datos.update(_vista_pago(db, ticket))
    # El botón de cobro depende del importe pendiente real de las jugadas, no solo del estado.
    datos["puede_pagar"] = (
        D(datos["premio_pendiente"]) > 0
        and ticket.estado not in ("anulado", "vencido", "pagado")
        and not (ticket.es_prueba and not modo_desarrollo())
    )
    if ticket.estado == "pagado" or D(datos["premio_pendiente"]) <= 0:
        datos["puede_pagar"] = False
        datos["premio_pendiente"] = "0.00"
        datos["importe_a_cobrar"] = "0.00"
    if D(datos.get("premio_pendiente") or 0) > 0:
        if ticket.estado == "parcial" or datos.get("sorteos_pendientes"):
            datos["veredicto"] = "PREMIOS CONFIRMADOS — SE PUEDEN PAGAR"
            datos["mensaje"] = f"Cobrar ahora ${datos['importe_a_cobrar']}"
        elif ticket.estado == "ganador":
            datos["mensaje"] = f"Ticket ganador: pague ${datos['premio_pendiente']}"
    elif ticket.estado == "pagado" or (
        datos.get("premios_pagados") and not datos.get("premios_por_pagar")
        and not datos.get("sorteos_pendientes")
    ):
        if datos.get("premios_pagados") or ticket.estado == "pagado":
            datos["veredicto"] = "ESTE TICKET YA SE PAGÓ"
            # Conserva el detalle de sucursal/fecha si ya se armó arriba.
            if "Ya pagado en la sucursal" not in (datos.get("mensaje") or ""):
                datos["mensaje"] = "Todos los premios de este ticket ya fueron pagados."
        else:
            datos["veredicto"] = "TICKET FINALIZADO — SIN PREMIOS"
            datos["mensaje"] = "Este ticket no tiene premios por pagar."
    elif ticket.estado == "parcial" or (
        datos.get("premios_pagados") and datos.get("sorteos_pendientes")
    ):
        datos["veredicto"] = "PREMIO PAGADO — QUEDAN SORTEOS PENDIENTES"
        datos["mensaje"] = "Ya se cobraron los premios confirmados. Esperando sorteos pendientes."
    elif ticket.estado == "no_ganador":
        datos["veredicto"] = "TICKET FINALIZADO — SIN PREMIOS"
        datos["mensaje"] = "Este ticket no tiene premios por pagar."
    texto = comprobante_premio(db, ticket, operacion_id=operacion_comprobante)
    if texto:
        datos["comprobante"] = texto
        pago_datos = _datos_comprobante_premio(db, ticket, operacion_id=operacion_comprobante)
        if pago_datos:
            datos["comprobante_datos"] = pago_datos
            datos["impresion_pago"] = {
                "modo": "imagen_servidor",
                "ancho_px": 384,
                "url": (
                    f"/terminal/tickets/{int(ticket.id)}/pago/imagen"
                    f"?serial={ticket.serial}"
                    f"&operacion={pago_datos['operacion_id']}"
                ),
                "fallback": "comprobante",
                "operacion_id": pago_datos["operacion_id"],
            }
    # Aviso de deuda contable (MI CAJA) — no bloquea; la UI confirma el pago.
    uid_caja = caja_usuario_id or exigir_vendedor_id or ticket.usuario_id
    cajero_caja = db.get(Usuario, uid_caja) if uid_caja else None
    if cajero_caja is not None and D(datos.get("premio_pendiente") or 0) > 0:
        datos.update(_aviso_caja_negativa(mi_caja_de(cajero_caja), datos["premio_pendiente"]))
        datos.update(indicadores_caja(db, cajero_caja))
    return datos


def _error_no_pagable(db, ticket):
    """El error exacto según el estado de un ticket que no está ganador."""
    if ticket.estado == "pagado":
        p = ticket_a_dict(db, ticket)["pago"]
        raise ErrorServicio(
            409,
            f"Ya pagado en la sucursal {p['sucursal']}, el día {p['fecha_hora']}. No se puede pagar dos veces.",
        )
    if ticket.estado == "anulado":
        raise ErrorServicio(409, "El ticket está anulado: no se puede pagar")
    if ticket.estado == "no_ganador":
        raise ErrorServicio(409, "El ticket no ganó: no hay premio que pagar")
    if ticket.estado == "vencido":
        raise ErrorServicio(409, "El ticket está vencido: no se puede pagar")
    raise ErrorServicio(409, "El ticket aún no es ganador: faltan resultados por liquidar")


def reimprimir_ticket(
    db, ticket_id, serial, usuario_id, terminal_id=None,
    exigir_vendedor_id=None, sucursal_id=None,
):
    """Registra una copia. No crea venta, no mueve la caja y no cambia el estado."""
    ticket = buscar_ticket(db, ticket_id, serial)
    _exigir_vendedor_ticket(ticket, exigir_vendedor_id)
    if sucursal_id is not None and int(ticket.sucursal_vendedora_id or 0) != int(sucursal_id):
        raise ErrorServicio(403, "Este ticket pertenece a otra empresa")
    if ticket.estado == "anulado":
        raise ErrorServicio(409, "Ticket anulado: no se puede reimprimir como válido")
    saldo = None
    sucursal = db.get(Sucursal, ticket.sucursal_vendedora_id)
    if sucursal is not None:
        saldo = D(sucursal.saldo_actual)
    estado = ticket.estado
    ticket.reimpresiones = int(ticket.reimpresiones or 0) + 1
    ticket.ultima_reimpresion_en = ahora_local()
    auditar(
        db, "ticket", ticket.id, "reimpresion", usuario_id=usuario_id, terminal_id=terminal_id,
        detalle={"cantidad": ticket.reimpresiones, "fecha": ticket.ultima_reimpresion_en.isoformat(sep=" "),
                 "usuario_id": usuario_id},
    )
    db.commit()
    db.refresh(ticket)
    if ticket.estado != estado or (sucursal is not None and D(sucursal.saldo_actual) != saldo):
        raise ErrorServicio(500, "La reimpresión no debe cambiar el ticket ni la caja")
    datos = consultar_ticket(db, ticket_id, serial, exigir_vendedor_id=exigir_vendedor_id)
    datos["reimpresion"] = True
    datos["leyenda"] = "COPIA — REIMPRESIÓN"
    # PNG de copia: misma URL con marca para que el papel lleve COPIA arriba.
    try:
        from .impresion_servidor import meta_impresion

        datos["impresion"] = meta_impresion(ticket.id, ticket.serial, reimpresion=True)
    except Exception:
        pass
    return datos


def listar_historial_ventas_terminal(
    db,
    operador,
    terminal,
    desde=None,
    hasta=None,
    ticket_id=None,
    pagina=1,
    por_pagina=20,
):
    """Tickets propios de la cajera en su empresa. Solo lectura. Más recientes primero."""
    if operador is None or terminal is None:
        raise ErrorServicio(401, "Sesión de terminal no válida")
    if not getattr(terminal, "activa", False):
        raise ErrorServicio(401, "Terminal no autorizada")
    if operador.sucursal_id and int(operador.sucursal_id) != int(terminal.sucursal_id):
        raise ErrorServicio(403, "Sesión de otra sucursal")
    pagina = max(1, int(pagina or 1))
    por_pagina = min(max(1, int(por_pagina or 20)), 50)
    q = (
        db.query(Ticket)
        .filter(Ticket.usuario_id == int(operador.id))
        .filter(Ticket.sucursal_vendedora_id == int(terminal.sucursal_id))
    )
    if ticket_id is not None and str(ticket_id).strip() != "":
        if not str(ticket_id).isdigit():
            raise ErrorServicio(400, "El número de ticket no es válido")
        q = q.filter(Ticket.id == int(ticket_id))
    else:
        if desde is not None:
            q = q.filter(Ticket.fecha >= desde)
        if hasta is not None:
            q = q.filter(Ticket.fecha <= hasta)
        if desde is not None and hasta is not None and hasta < desde:
            raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    total = q.count()
    tickets = (
        q.order_by(Ticket.id.desc())
        .offset((pagina - 1) * por_pagina)
        .limit(por_pagina)
        .all()
    )
    filas = []
    for t in tickets:
        vendido = t.vendido_en
        filas.append({
            "id": t.id,
            "serial": t.serial,
            "fecha": t.fecha.isoformat() if t.fecha else None,
            "fecha_hora": vendido.isoformat(sep=" ") if vendido else None,
            "hora": vendido.strftime("%I:%M %p") if vendido else None,
            "total": str(D(t.total)),
            "estado": t.estado,
            "es_prueba": bool(t.es_prueba),
            "puede_reimprimir": t.estado != "anulado",
        })
    paginas = max(1, (total + por_pagina - 1) // por_pagina) if total else 1
    return {
        "tickets": filas,
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "paginas": paginas,
        "desde": desde.isoformat() if desde else None,
        "hasta": hasta.isoformat() if hasta else None,
    }


def mi_caja_de(usuario):
    if usuario is None:
        return D(0)
    if modo_desarrollo():
        return D(usuario.saldo_caja_prueba or 0)
    return D(usuario.saldo_caja or 0)


def _respuesta_pago(db, ticket_id, serial, usuario_id, operacion_id=None):
    datos = consultar_ticket(db, ticket_id, serial, operacion_comprobante=operacion_id)
    cajero = db.get(Usuario, usuario_id)
    if cajero is not None:
        datos.update(indicadores_caja(db, cajero))
    return datos


def _premios_sin_cobrar(ticket):
    return [
        j for j in ticket.jugadas
        if j.evaluada and j.premio is not None and D(j.premio) > 0 and not j.pagada
    ]


def _aviso_caja_negativa(mi_caja, premio):
    """Metadatos de deuda contable si el premio supera MI CAJA (sin inventar efectivo)."""
    mi = D(mi_caja)
    pr = D(premio)
    despues = mi - pr
    excede = pr > mi
    return {
        "mi_caja": str(mi),
        "premio_a_pagar": str(pr),
        "mi_caja_despues_si_paga": str(despues),
        "premio_excede_mi_caja": excede,
        "deuda_contable_si_paga": str(D(abs(despues))) if despues < 0 else "0.00",
        "aviso_caja_negativa": (
            f"MI CAJA tiene ${mi} y el premio es ${pr}. "
            f"Si confirma el pago, MI CAJA quedará en ${despues} (deuda contable). "
            "No inventa efectivo físico ni descuenta dos veces el Banco General."
            if excede else None
        ),
    }


def _cobrar_premios(
    db, ticket, sucursal_pagadora_id, terminal_id, usuario_id, operacion_id, prueba,
    confirmar_caja_negativa=None, exigir_confirmacion_deuda=False,
):
    """Cobra, una sola vez, los premios ya comparados con un resultado.

    Los sorteos sin resultado se quedan fuera. Dos cajeros que escanean el
    mismo ticket reservan las jugadas con una sola actualización.

    MI CAJA puede quedar negativa tras un premio válido (deuda contable).
    No se genera ajuste automático. El Banco General real sigue requiriendo
    fondos suficientes; en modo prueba no se toca.
    """
    if ticket.estado in ("anulado", "vencido", "pagado"):
        _error_no_pagable(db, ticket)
    op = str(operacion_id).strip()[:40] if operacion_id else uuid.uuid4().hex
    if any(j.pago_operacion_id == op for j in ticket.jugadas):
        return _respuesta_pago(db, ticket.id, ticket.serial, usuario_id, operacion_id=op)
    sucursal = db.get(Sucursal, sucursal_pagadora_id)
    cajero = db.get(Usuario, usuario_id)
    pendientes = _premios_sin_cobrar(ticket)
    if not pendientes:
        if any(not j.evaluada for j in ticket.jugadas):
            raise ErrorServicio(409, "El ticket aún no es ganador: faltan resultados por liquidar")
        _error_no_pagable(db, ticket)
    # Antes de cobrar: cada jugada debe respaldarse con el resultado confirmado
    # de SU fecha y SU sorteo. Un resultado de otro día no autoriza el pago.
    for jugada in pendientes:
        respaldo = motor.premio_respaldado(db, jugada, prueba=prueba)
        if respaldo is None:
            raise ErrorServicio(
                409,
                "No hay resultado confirmado de la fecha y el sorteo de esta jugada. "
                "No se paga con resultados de otro día.",
            )
        premio_ok, _detalle, _fila = respaldo
        if D(premio_ok) != D(jugada.premio or 0):
            raise ErrorServicio(
                409,
                "El premio guardado no coincide con el resultado confirmado de esa fecha. "
                "No se pagó.",
            )
    premio = sum((D(j.premio) for j in pendientes), D(0))
    caja_real = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    if cajero is None:
        raise ErrorServicio(400, "No hay cajero autenticado para registrar el pago")
    mi_caja = mi_caja_de(cajero)
    aviso = _aviso_caja_negativa(mi_caja, premio)
    if aviso["premio_excede_mi_caja"] and exigir_confirmacion_deuda and not confirmar_caja_negativa:
        auditar(
            db, "ticket", ticket.id, "pago_requiere_confirmacion_deuda",
            usuario_id=usuario_id, terminal_id=terminal_id,
            detalle={**aviso, "es_prueba": bool(prueba)},
        )
        db.commit()
        raise ErrorServicio(
            409,
            (aviso["aviso_caja_negativa"] or "")
            + " Confirme el pago con confirmar_caja_negativa=true.",
        )
    if not prueba:
        # Consorcio: sin efectivo en Banco General el premio queda pendiente.
        if sucursal is None or caja_real < premio:
            auditar(db, "ticket", ticket.id, "pago_bloqueado", usuario_id=usuario_id,
                    terminal_id=terminal_id,
                    detalle={"motivo": "caja_insuficiente", "premio": str(premio),
                             "caja": str(caja_real), "sucursal_pagadora": sucursal_pagadora_id})
            db.commit()
            raise ErrorServicio(
                409,
                f"Advertencia: la caja de esta sucursal tiene ${caja_real} y el premio es ${premio}. "
                "No se pagó: el premio queda pendiente hasta que el consorcio entregue "
                "efectivo a la sucursal.",
            )
    ahora = ahora_local()
    filas = (
        db.execute(
            update(Jugada)
            .where(
                Jugada.ticket_id == ticket.id,
                Jugada.evaluada.is_(True),
                Jugada.premio > 0,
                Jugada.pagada.is_(False),
            )
            .values(
                pagada=True,
                pagado_en=ahora,
                pagado_por_usuario_id=usuario_id,
                pago_operacion_id=op,
            )
        ).rowcount
        or 0
    )
    if filas < 1:
        db.rollback()
        db.expire_all()
        _error_no_pagable(db, buscar_ticket(db, ticket.id, ticket.serial))
    reclamadas = db.query(Jugada).filter_by(ticket_id=ticket.id, pago_operacion_id=op).all()
    monto = sum((D(j.premio or 0) for j in reclamadas), D(0))
    if monto != premio or len(reclamadas) != filas:
        db.rollback()
        raise ErrorServicio(409, "No se pudo reservar el premio. No se descontó la caja.")
    db.expire_all()
    sucursal = db.get(Sucursal, sucursal_pagadora_id)
    ticket = db.get(Ticket, ticket.id)
    if prueba:
        mover_caja_cajera(
            db, usuario_id, sucursal.id, "pago_premio_prueba", monto,
            f"Pago de prueba ticket {ticket.id}", -1, bolsa="prueba",
        )
        if D(sucursal.saldo_actual) != caja_real:
            db.rollback()
            raise ErrorServicio(500, "Un pago de prueba no puede cambiar la caja real")
        accion = "pago_prueba"
    else:
        sucursal.saldo_actual = D(sucursal.saldo_actual) - monto
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo="pago_premio",
                monto=monto,
                referencia=f"Pago ticket {ticket.id}",
                saldo_resultante=sucursal.saldo_actual,
                creado_por=usuario_id,
            )
        )
        mover_caja_cajera(db, usuario_id, sucursal.id, "pago_premio", monto, f"Pago ticket {ticket.id}", -1)
        accion = "pago"
    motor.recomputar_ticket(db, ticket)
    if ticket.estado == "pagado":
        ticket.pagado_en_sucursal_id = sucursal_pagadora_id
        ticket.pagado_por_terminal_id = terminal_id
        ticket.pagado_por_usuario_id = usuario_id
        ticket.pagado_en = ahora
        ticket.pago_operacion_id = op
    cajero_despues = db.get(Usuario, usuario_id)
    mi_despues = mi_caja_de(cajero_despues)
    auditar(
        db, "ticket", ticket.id, accion, usuario_id=usuario_id, terminal_id=terminal_id,
        detalle={
            "monto": str(monto),
            "empresa": sucursal.nombre if sucursal else "",
            "sucursal_pagadora": sucursal_pagadora_id,
            "no_oficial": prueba,
            "mi_caja_antes": str(mi_caja),
            "mi_caja_despues": str(mi_despues),
            "deuda_contable": mi_despues < 0,
            "ajuste_automatico": False,
            "descuenta_caja_general": not prueba,
            "jugadas": [
                {
                    "loteria": " · ".join(
                        nombre for nombre in (
                            j.sorteo.nombre if j.sorteo else None,
                            j.sorteo2.nombre if j.sorteo2 else None,
                        ) if nombre
                    ),
                    "sorteo_id": j.sorteo_id,
                    "fecha": j.fecha.isoformat() if j.fecha else "",
                    "tipo": j.tipo.codigo if j.tipo else "",
                    "premio": str(D(j.premio or 0)),
                }
                for j in reclamadas
            ],
        },
    )
    db.commit()
    db.expire_all()
    resp = _respuesta_pago(db, ticket.id, ticket.serial, usuario_id, operacion_id=op)
    resp["deuda_contable"] = mi_despues < 0
    resp["mi_caja_antes_pago"] = str(mi_caja)
    return resp


def pagar_ticket(
    db, ticket_id, serial, sucursal_pagadora_id, terminal_id, usuario_id,
    operacion_id=None, exigir_vendedor_id=None,
    confirmar_caja_negativa=None, exigir_confirmacion_deuda=False,
):
    """Cobra los premios disponibles de un ticket. Un segundo intento no los cobra otra vez.

    Permite que MI CAJA quede negativa (deuda contable). No crea ajuste automático.
    """
    ticket = buscar_ticket(db, ticket_id, serial)
    _exigir_vendedor_ticket(ticket, exigir_vendedor_id)
    if operacion_id:
        op = str(operacion_id).strip()[:40]
        previo = db.query(Ticket).filter_by(pago_operacion_id=op).first()
        if previo is not None and previo.id == ticket.id and previo.estado == "pagado":
            return _respuesta_pago(db, ticket_id, serial, usuario_id, operacion_id=op)
        if any((j.pago_operacion_id or "") == op for j in (ticket.jugadas or [])):
            return _respuesta_pago(db, ticket_id, serial, usuario_id, operacion_id=op)
    if ticket.es_prueba:
        if not modo_desarrollo():
            raise ErrorServicio(409, "Ticket de prueba: no se paga y no afecta la caja")
        return _cobrar_premios(
            db, ticket, sucursal_pagadora_id, terminal_id, usuario_id, operacion_id, True,
            confirmar_caja_negativa=confirmar_caja_negativa,
            exigir_confirmacion_deuda=exigir_confirmacion_deuda,
        )
    return _cobrar_premios(
        db, ticket, sucursal_pagadora_id, terminal_id, usuario_id, operacion_id, False,
        confirmar_caja_negativa=confirmar_caja_negativa,
        exigir_confirmacion_deuda=exigir_confirmacion_deuda,
    )


def _ya_movio_anulacion(db, ticket):
    """Evita duplicar el movimiento de caja si dos peticiones llegan juntas."""
    ref = f"Anulación ticket {ticket.id}"
    ref_prueba = f"Anulación de prueba ticket {ticket.id}"
    if db.query(MovimientoCajera).filter(
        MovimientoCajera.referencia.in_((ref, ref_prueba)),
        MovimientoCajera.tipo.in_(("anulacion", "anulacion_prueba")),
    ).first() is not None:
        return True
    if (
        not ticket.es_prueba
        and db.query(MovimientoSaldo).filter_by(
            sucursal_id=ticket.sucursal_vendedora_id,
            tipo="anulacion",
            referencia=ref,
        ).first()
        is not None
    ):
        return True
    return False


_ESTADOS_ANULABLES_CAJERA = ("vendido",)
_ESTADOS_ANULABLES_ADMIN = ("vendido", "ganador", "no_ganador", "parcial")


def _sorteos_cerrados_ticket(ticket, ahora):
    """Nombres de sorteos del ticket cuya hora de cierre ya pasó."""
    cerrados = []
    vistos = set()
    for j in ticket.jugadas or []:
        for s in (j.sorteo, j.sorteo2):
            if s is None or s.nombre in vistos:
                continue
            cerrado = j.fecha < ahora.date() or (
                j.fecha == ahora.date() and ahora.time() >= s.hora_cierre
            )
            if cerrado:
                vistos.add(s.nombre)
                cerrados.append(s.nombre)
    return cerrados


def _premios_pendientes_anulacion(ticket):
    """Premios ganadores aún no cobrados (se invalidan al anular por admin)."""
    filas = []
    total = D(0)
    for j in ticket.jugadas or []:
        if not j.evaluada or j.premio is None or D(j.premio) <= 0:
            continue
        if j.pagada:
            continue
        total += D(j.premio)
        filas.append({
            "jugada_id": j.id,
            "numeros": j.numeros,
            "premio": str(D(j.premio)),
            "loterias": [
                s.nombre for s in (j.sorteo, j.sorteo2) if s is not None
            ],
        })
    return filas, total


def info_anulacion_admin(db, ticket, ahora=None):
    """Datos para la ventana de confirmación del Panel (solo lectura)."""
    ahora = ahora_oficial(db, forzar=ahora)
    cerrados = _sorteos_cerrados_ticket(ticket, ahora)
    pendientes, total_pend = _premios_pendientes_anulacion(ticket)
    pagadas = [j for j in (ticket.jugadas or []) if j.pagada]
    puede = (
        ticket.estado in _ESTADOS_ANULABLES_ADMIN
        and not pagadas
        and ticket.estado != "pagado"
        and not _ya_movio_anulacion(db, ticket)
    )
    advertencias = []
    if cerrados:
        advertencias.append(
            "Uno o más sorteos ya cerraron: " + ", ".join(cerrados)
            + ". El administrador puede anular igualmente."
        )
    if pendientes:
        advertencias.append(
            f"Este ticket tiene premios pendientes por RD${total_pend}. "
            "Al anular se invalidan y no podrán cobrarse."
        )
    if ticket.estado == "pagado" or pagadas:
        advertencias.append(
            "Hay premios ya pagados. No se puede anular directamente; "
            "requiere reversión auditada de pagos."
        )
    vendedor = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
    return {
        "puede_anular": puede,
        "estado": ticket.estado,
        "total": str(D(ticket.total)),
        "cajera": vendedor.nombre if vendedor else "—",
        "cajera_usuario": vendedor.usuario if vendedor else "—",
        "sucursal": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "—",
        "loterias": _loterias_ticket(ticket),
        "sorteos_cerrados": cerrados,
        "premios_pendientes": pendientes,
        "premios_pendientes_total": str(total_pend),
        "tiene_premios_pagados": bool(pagadas) or ticket.estado == "pagado",
        "advertencias": advertencias,
    }


def anular_ticket(db, ticket_id, serial, usuario_id, terminal_id=None, ahora=None, motivo=None,
                   ventana_cajera=False):
    """Anula un ticket. La seguridad vive aquí, no en la SUNMI.

    - Cajera (ventana_cajera=True): solo sus tickets, solo < 5 minutos y con
      sorteos aún abiertos.
    - Admin del Panel (ventana_cajera=False): puede anular con sorteos cerrados,
      tickets perdidos o ganadores pendientes de pago. Nunca con premios ya
      pagados (total o parcial). No borra el historial.
    """
    ahora = ahora_oficial(db, forzar=ahora)
    motivo_txt = str(motivo or "").strip()[:200]
    if not motivo_txt:
        raise ErrorServicio(400, "Indique el motivo de la anulación")
    ticket = buscar_ticket(db, ticket_id, serial, bloquear=True)
    if ticket.estado == "anulado":
        raise ErrorServicio(409, "El ticket ya está anulado")
    if ventana_cajera:
        if ticket.usuario_id != usuario_id:
            raise ErrorServicio(403, "Solo puede anular sus propios tickets")
        if not ventana_anulacion_cajera(ticket.vendido_en, ahora):
            raise ErrorServicio(403, MSG_ANULACION_VENCIDA)
        if ticket.estado != "vendido":
            raise ErrorServicio(409, "Solo puede anular tickets vendidos")
        for j in ticket.jugadas:
            for s in (j.sorteo, j.sorteo2):
                if s is None:
                    continue
                if j.fecha < ahora.date() or (j.fecha == ahora.date() and ahora.time() >= s.hora_cierre):
                    raise ErrorServicio(409, f"No se puede anular: el sorteo {s.nombre} ya cerró")
    if ticket.estado == "pagado":
        datos = ticket_a_dict(db, ticket)
        p = datos.get("pago") or {}
        raise ErrorServicio(
            409,
            f"El ticket ya fue pagado en la sucursal {p.get('sucursal', '?')} "
            f"el {p.get('fecha_hora', '?')}. No se puede anular directamente; "
            "requiere reversión auditada de pagos.",
        )
    if any(j.pagada for j in ticket.jugadas):
        raise ErrorServicio(
            409,
            "Este ticket ya tiene premios pagados (total o parcial). "
            "No se puede anular directamente; requiere reversión auditada de pagos.",
        )
    if ticket.estado == "vencido":
        raise ErrorServicio(409, "No se puede anular un ticket vencido")
    if not ventana_cajera and ticket.estado not in _ESTADOS_ANULABLES_ADMIN:
        raise ErrorServicio(409, f"No se puede anular un ticket en estado «{ticket.estado}»")
    if _ya_movio_anulacion(db, ticket):
        raise ErrorServicio(409, "El ticket ya está anulado")

    estado_previo = ticket.estado
    cerrados = _sorteos_cerrados_ticket(ticket, ahora)
    pendientes, total_pend = _premios_pendientes_anulacion(ticket)
    estados_ok = _ESTADOS_ANULABLES_CAJERA if ventana_cajera else _ESTADOS_ANULABLES_ADMIN

    # UPDATE atómico: si otra petición ya anuló, rowcount=0 y no hay doble movimiento.
    marcados = (
        db.query(Ticket)
        .filter(Ticket.id == ticket.id, Ticket.estado.in_(estados_ok))
        .update(
            {
                "estado": "anulado",
                "anulado_en": ahora,
                "anulado_por": usuario_id,
                "anulado_motivo": motivo_txt,
            },
            synchronize_session="fetch",
        )
    )
    if marcados != 1:
        raise ErrorServicio(409, "El ticket ya está anulado")
    db.refresh(ticket)

    # Invalidar premios pendientes: el historial de monto ganador se conserva
    # en auditoría; las jugadas dejan de ser cobrables.
    for j in ticket.jugadas or []:
        if j.pagada:
            continue
        if j.evaluada and j.premio is not None and D(j.premio) > 0:
            # Conserva premio original en detalle; marca no cobrable vía ticket anulado.
            # No se toca el monto histórico en la jugada para auditoría de liquidación.
            pass

    sucursal = db.get(Sucursal, ticket.sucursal_vendedora_id)
    if not ticket.es_prueba:
        sucursal.saldo_actual = D(sucursal.saldo_actual) - D(ticket.total)
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo="anulacion",
                monto=D(ticket.total),
                referencia=f"Anulación ticket {ticket.id}",
                saldo_resultante=sucursal.saldo_actual,
                creado_por=usuario_id,
            )
        )
        mover_caja_cajera(
            db, ticket.usuario_id, sucursal.id, "anulacion", D(ticket.total),
            f"Anulación ticket {ticket.id}", -1, motivo=ticket.anulado_motivo,
        )
    elif modo_desarrollo():
        mover_caja_cajera(
            db, ticket.usuario_id, sucursal.id, "anulacion_prueba", D(ticket.total),
            f"Anulación de prueba ticket {ticket.id}", -1, motivo=ticket.anulado_motivo,
            bolsa="prueba",
        )
    quien = db.get(Usuario, usuario_id)
    vendedor = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
    auditar(
        db, "ticket", ticket.id, "anulacion", usuario_id=usuario_id, terminal_id=terminal_id,
        detalle={
            "total_devuelto": "0.00" if ticket.es_prueba else str(D(ticket.total)),
            "motivo": ticket.anulado_motivo,
            "usuario_id": usuario_id,
            "usuario": quien.usuario if quien else None,
            "nombre": quien.nombre if quien else None,
            "fecha": ahora.isoformat(sep=" "),
            "vendido_en": ticket.vendido_en.isoformat(sep=" ") if ticket.vendido_en else None,
            "desde_panel": not ventana_cajera,
            "es_prueba": bool(ticket.es_prueba),
            "estado_previo": estado_previo,
            "sorteos_cerrados": cerrados,
            "premios_pendientes_invalidados": pendientes,
            "premios_pendientes_total": str(total_pend),
            "cajera_id": ticket.usuario_id,
            "cajera": vendedor.nombre if vendedor else None,
            "cajera_usuario": vendedor.usuario if vendedor else None,
            "sucursal_id": ticket.sucursal_vendedora_id,
            "importe_ticket": str(D(ticket.total)),
        },
    )
    db.commit()
    db.refresh(ticket)
    return ticket_a_dict(db, ticket)


def aplicar_limite_todas(db, tipo_codigo, numeros, monto, usuario_id, reemplazar=False, aplicar=False):
    """Crea el mismo límite en todos los sorteos configurados.

    Con reemplazar en falso conserva el límite individual que ya exista.
    Sin aplicar solo calcula el resumen y no escribe."""
    tipo = db.query(TipoJugada).filter_by(codigo=str(tipo_codigo).upper()).first()
    if tipo is None:
        raise ErrorServicio(404, "Tipo de jugada no válido")
    if D(monto) <= D(0):
        raise ErrorServicio(400, "El monto máximo debe ser mayor que cero")
    n1, n2, n3 = _parse_numeros(tipo.codigo, numeros)
    clave = clave_numero(n1, n2, n3)
    sorteos = db.query(Sorteo).order_by(Sorteo.id).all()
    creados = []
    actualizados = []
    omitidos = []
    for sorteo in sorteos:
        existente = db.query(LimiteVenta).filter_by(
            sorteo_id=sorteo.id, sorteo2_id=0, tipo_jugada_id=tipo.id, clave_numero=clave,
        ).first()
        if existente is None:
            creados.append({"id": sorteo.id, "sorteo": sorteo.nombre})
            if aplicar:
                db.add(LimiteVenta(
                    sorteo_id=sorteo.id, sorteo2_id=0, tipo_jugada_id=tipo.id, clave_numero=clave,
                    monto_max_acumulado=D(monto)))
        elif reemplazar:
            actualizados.append({"id": sorteo.id, "sorteo": sorteo.nombre})
            if aplicar:
                existente.monto_max_acumulado = D(monto)
        else:
            omitidos.append({"id": sorteo.id, "sorteo": sorteo.nombre,
                             "monto_max_acumulado": str(D(existente.monto_max_acumulado))})
    if aplicar:
        db.flush()
        auditar(db, "limite", clave, "aplicar_todas", usuario_id=usuario_id, detalle={
            "tipo": tipo.codigo, "clave": clave, "monto": str(D(monto)), "reemplazar": bool(reemplazar),
            "creados": len(creados), "actualizados": len(actualizados), "omitidos": len(omitidos),
        })
        db.commit()
    return {
        "tipo": tipo.codigo,
        "clave": clave,
        "monto_max_acumulado": str(D(monto)),
        "sorteos": len(sorteos),
        "creados": len(creados),
        "actualizados": len(actualizados),
        "omitidos": len(omitidos),
        "reemplazar": bool(reemplazar),
        "aplicado": bool(aplicar),
        "detalle_omitidos": omitidos,
    }


def limite_cajera_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    sucursal = db.get(Sucursal, fila.sucursal_id)
    banquera = db.get(Usuario, getattr(fila, "banquera_id", None)) if getattr(fila, "banquera_id", None) else None
    tipo = db.get(TipoJugada, fila.tipo_jugada_id)
    sid2 = int(getattr(fila, "sorteo2_id", 0) or 0)
    codigo = tipo.codigo if tipo else "?"
    if fila.clave_numero == CUALQUIER_NUMERO:
        numero = "Todos los números" if codigo == "QN" else "Cualquier combinación"
    else:
        numero = fila.clave_numero
    banquera_nombre = ""
    if banquera is not None:
        banquera_nombre = banquera.nombre or banquera.usuario or ""
    compartido = bool(getattr(fila, "banquera_id", None)) and (
        banquera is not None and fila.usuario_id == banquera.id
    )
    return {
        "id": fila.id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "sucursal": sucursal.nombre if sucursal else "",
        "banquera_id": getattr(fila, "banquera_id", None),
        "banquera": banquera_nombre,
        "compartido": compartido,
        "sorteo_id": fila.sorteo_id,
        "sorteo2_id": sid2,
        "sorteo": _etiqueta_sorteos(db, fila.sorteo_id, sid2),
        "tipo": codigo,
        "clave_numero": fila.clave_numero,
        "numero": numero,
        "monto_max_acumulado": str(D(fila.monto_max_acumulado)),
    }


def _clave_limite(tipo, numeros):
    if numeros is None or str(numeros).strip() in ("", "*", "TODOS"):
        return CUALQUIER_NUMERO
    n1, n2, n3 = _parse_numeros(tipo.codigo, numeros)
    return clave_numero(n1, n2, n3)


def _sucursal_ancla_banquera(db, admin):
    """Sucursal para anclar el tope canónico de la banquera."""
    from . import permisos as perm

    if getattr(admin, "sucursal_id", None):
        return int(admin.sucursal_id)
    alcance = perm.alcance_sucursal_ids(db, admin)
    if alcance:
        return int(sorted(alcance)[0])
    primera = db.query(Sucursal).order_by(Sucursal.id).first()
    if primera is None:
        raise ErrorServicio(400, "No hay bancas para asociar el límite")
    return int(primera.id)


def guardar_limite_cajera(
    db, admin, usuario_id, sorteo_id, tipo_codigo, numeros, monto, limite_id=None, sorteo2_id=None,
):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede guardar límites de cajera")
    if D(monto) <= 0:
        raise ErrorServicio(400, "El monto máximo debe ser mayor que cero")
    # Sin cajera: tope canónico de la banquera (compartido entre todas sus cajeras).
    compartido = usuario_id is None or int(usuario_id) == 0
    cajera = None
    if not compartido:
        cajera = db.get(Usuario, usuario_id)
        if cajera is None or cajera.rol != "operador" or not cajera.activo or not cajera.sucursal_id:
            raise ErrorServicio(400, "Seleccione una cajera activa")
        perm.assert_usuario_en_alcance(db, admin, cajera)
        ancla_usuario_id = cajera.id
        ancla_sucursal_id = cajera.sucursal_id
    else:
        ancla_usuario_id = admin.id
        ancla_sucursal_id = _sucursal_ancla_banquera(db, admin)
    tipo = db.query(TipoJugada).filter_by(codigo=str(tipo_codigo).upper()).first()
    if tipo is None or tipo.codigo not in ("QN", "PL", "SP", "TR"):
        raise ErrorServicio(400, "El tipo de límite no es válido")
    sorteo = int(sorteo_id or 0)
    sorteo2 = int(sorteo2_id or 0)
    if tipo.codigo == "SP":
        if sorteo and sorteo2:
            if sorteo == sorteo2:
                raise ErrorServicio(400, "El Súper Palé requiere dos loterías diferentes")
            if db.get(Sorteo, sorteo) is None or db.get(Sorteo, sorteo2) is None:
                raise ErrorServicio(404, "La lotería no existe")
            sorteo, sorteo2 = _par_sorteos_limite(sorteo, sorteo2)
        elif not sorteo and not sorteo2:
            sorteo, sorteo2 = 0, 0
        else:
            raise ErrorServicio(400, "Indique las dos loterías del Súper Palé, o TODAS en ambas")
    else:
        sorteo2 = 0
        if sorteo and db.get(Sorteo, sorteo) is None:
            raise ErrorServicio(404, "La lotería no existe")
    clave = _clave_limite(tipo, numeros)
    if compartido:
        otro = (
            db.query(LimiteCajera)
            .filter(
                LimiteCajera.banquera_id == admin.id,
                LimiteCajera.usuario_id == admin.id,
                LimiteCajera.sorteo_id == sorteo,
                LimiteCajera.sorteo2_id == sorteo2,
                LimiteCajera.tipo_jugada_id == tipo.id,
                LimiteCajera.clave_numero == clave,
            )
            .first()
        )
        if otro is None:
            otro = (
                db.query(LimiteCajera)
                .filter(
                    LimiteCajera.banquera_id == admin.id,
                    LimiteCajera.sorteo_id == sorteo,
                    LimiteCajera.sorteo2_id == sorteo2,
                    LimiteCajera.tipo_jugada_id == tipo.id,
                    LimiteCajera.clave_numero == clave,
                )
                .order_by(LimiteCajera.id)
                .first()
            )
    else:
        otro = (
            db.query(LimiteCajera)
            .filter_by(
                usuario_id=cajera.id, sorteo_id=sorteo, sorteo2_id=sorteo2,
                tipo_jugada_id=tipo.id, clave_numero=clave,
            )
            .first()
        )
    if limite_id:
        fila = db.get(LimiteCajera, limite_id)
        if fila is None:
            raise ErrorServicio(404, "El límite no existe")
        if otro is not None and otro.id != fila.id:
            raise ErrorServicio(409, "Ese límite ya existe")
    elif otro is not None:
        fila = otro
    else:
        fila = LimiteCajera(usuario_id=ancla_usuario_id, sucursal_id=ancla_sucursal_id)
        db.add(fila)
    fila.usuario_id = ancla_usuario_id
    fila.sucursal_id = ancla_sucursal_id
    fila.banquera_id = admin.id
    fila.sorteo_id = sorteo
    fila.sorteo2_id = sorteo2
    fila.tipo_jugada_id = tipo.id
    fila.clave_numero = clave
    fila.monto_max_acumulado = D(monto)
    db.flush()
    auditar(db, "limite_cajera", fila.id, "limite_cajera", usuario_id=admin.id, detalle={
        "cajera_id": None if compartido else cajera.id,
        "banquera_id": admin.id, "sorteo_id": sorteo, "sorteo2_id": sorteo2,
        "tipo": tipo.codigo, "clave": clave, "monto": str(D(monto)),
        "compartido": compartido,
    })
    db.commit()
    db.refresh(fila)
    return limite_cajera_a_dict(db, fila)


def listar_limites_cajera(db, usuario_id=None, sucursal_id=None, banquera_id=None):
    q = db.query(LimiteCajera)
    if usuario_id is not None:
        q = q.filter(LimiteCajera.usuario_id == usuario_id)
    if sucursal_id is not None:
        q = q.filter(LimiteCajera.sucursal_id == sucursal_id)
    if banquera_id is not None:
        q = q.filter(LimiteCajera.banquera_id == banquera_id)
    filas = [limite_cajera_a_dict(db, fila) for fila in q.order_by(LimiteCajera.id.desc()).all()]
    # Una fila por tope de banquera (evita duplicados viejos por cajera).
    if banquera_id is not None and usuario_id is None:
        vistos = set()
        unicos = []
        for fila in filas:
            llave = (
                fila.get("banquera_id"),
                fila.get("sorteo_id"),
                fila.get("sorteo2_id"),
                fila.get("tipo"),
                fila.get("clave_numero"),
            )
            if llave in vistos:
                continue
            vistos.add(llave)
            unicos.append(fila)
        return unicos
    return filas


def borrar_limite_cajera(db, admin, limite_id):
    if admin is None or admin.rol != "admin":
        raise ErrorServicio(403, "Solo un administrador puede eliminar límites de cajera")
    fila = db.get(LimiteCajera, limite_id)
    if fila is None:
        raise ErrorServicio(404, "El límite no existe")
    db.delete(fila)
    auditar(db, "limite_cajera", limite_id, "eliminacion", usuario_id=admin.id, detalle={})
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- resultados
def guardar_resultado(db, sorteo_id, fecha, p1, p2, p3, usuario, fuente="manual", simulado=False):
    """Crea o corrige un resultado en estado PROPUESTO. Nunca toca uno
    confirmado/liquidado: para corregirlo hay que revertirlo primero.

    Un resultado simulado solo existe en modo desarrollo. Liquida tickets de
    prueba y no se confirma como oficial ni reemplaza un resultado de RDLotto.
    """
    if simulado:
        if not modo_desarrollo():
            raise ErrorServicio(403, "Un resultado simulado solo existe en modo desarrollo")
        fuente = "simulado"
    sorteo = db.get(Sorteo, sorteo_id)
    if sorteo is None:
        raise ErrorServicio(404, "El sorteo no existe")
    numeros = [p1, p2, p3]
    for n in numeros:
        if n is None or int(n) < 0 or int(n) > 99:
            raise ErrorServicio(400, "Cada premio debe ser un número entre 00 y 99")
    # Tres tómbolas independientes (00–99 cada una): el mismo número puede
    # repetirse en 1.º/2.º/3.º. No se exige que los tres premios sean distintos.
    premios = tuple(int(n) for n in numeros)
    r = db.query(Resultado).filter_by(sorteo_id=sorteo_id, fecha=fecha).first()
    if simulado and r is not None and (r.fuente in ("rdlotto", "conectate") or r.externo):
        raise ErrorServicio(
            409,
            "Esa lotería ya tiene un resultado de RDLotto. El resultado simulado no lo reemplaza.",
        )
    if r is not None and r.estado in ("confirmado", "liquidado"):
        raise ErrorServicio(
            409,
            "Este resultado ya fue confirmado/liquidado. Para corregirlo, primero revierta la liquidación.",
        )
    if simulado and r is not None and r.id is not None:
        pagados = motor.pruebas_pagadas_con(db, r)
        if pagados:
            db.add(
                CorreccionPendiente(
                    resultado_id=r.id,
                    premio1=premios[0], premio2=premios[1], premio3=premios[2],
                    fuente="simulado",
                    detalle="RESULTADO SIMULADO — NO OFICIAL. No se movió dinero.",
                )
            )
            db.commit()
            raise ErrorServicio(
                409,
                "Hay un pago de prueba con este resultado. La corrección quedó pendiente "
                "y no movió la caja.",
            )
        motor.reabrir_pruebas(db, r)
    if r is None:
        r = Resultado(sorteo_id=sorteo_id, fecha=fecha, estado="propuesto")
        db.add(r)
    r.premio1, r.premio2, r.premio3 = premios
    r.fuente = fuente
    if simulado:
        r.estado = "propuesto"
    r.propuesto_por = usuario.id
    r.propuesto_en = ahora_local()
    db.flush()
    auditar(db, "resultado", r.id, "registro_resultado",
            usuario_id=usuario.id,
            detalle={"sorteo": sorteo.nombre, "fecha": str(fecha),
                     "numeros": [f"{n:02d}" for n in premios], "fuente": fuente,
                     "leyenda": "RESULTADO SIMULADO — NO OFICIAL" if simulado else ""})
    if not simulado and fuente == "manual":
        from .estabilizacion import bloquear_manual
        bloquear_manual(db, sorteo_id, fecha)
    db.commit()
    db.refresh(r)
    r._tickets_prueba = 0
    if simulado:
        r._tickets_prueba = motor.liquidar_resultado_prueba(db, r)
        db.commit()
        db.refresh(r)
    return r


def confirmar_resultado(db, resultado_id, usuario):
    """Confirmar = liquidar en la misma operación: el motor evalúa QN/PL/SP/TR
    y marca cada ticket. El resultado queda en estado LIQUIDADO."""
    r = db.get(Resultado, resultado_id)
    if r is None:
        raise ErrorServicio(404, "El resultado no existe")
    if r.fuente == "simulado":
        raise ErrorServicio(
            409,
            "RESULTADO SIMULADO — NO OFICIAL. No se confirma ni liquida tickets reales.",
        )
    if r.estado == "liquidado":
        raise ErrorServicio(409, "Este resultado ya fue confirmado y liquidado")
    if r.estado == "recibido":
        raise ErrorServicio(409, "El resultado todavía es provisional. No se habilita el pago.")
    if r.estado not in ("propuesto", "en_verificacion", "confirmado"):
        raise ErrorServicio(409, "Este resultado no está listo para confirmarse.")
    ahora = ahora_local()
    r.estado = "confirmado"
    r.confirmado_por = usuario.id
    r.confirmado_en = ahora
    auditar(db, "resultado", r.id, "confirmacion", usuario_id=usuario.id,
            detalle={"sorteo": r.sorteo.nombre, "fecha": str(r.fecha)})
    afectados = motor.liquidar_resultado(db, r)
    r.estado = "liquidado"
    r.liquidado_en = ahora_local()
    auditar(db, "resultado", r.id, "liquidacion", usuario_id=usuario.id,
            detalle={"tickets_afectados": afectados})
    db.commit()
    db.refresh(r)
    return r, afectados


def revertir_resultado(db, resultado_id, usuario):
    r = db.get(Resultado, resultado_id)
    if r is None:
        raise ErrorServicio(404, "El resultado no existe")
    if r.estado != "liquidado":
        raise ErrorServicio(409, "Solo se puede revertir un resultado ya liquidado")
    afectados = motor.revertir_liquidacion(db, r)
    r.estado = "propuesto"
    r.liquidado_en = None
    auditar(db, "resultado", r.id, "reversion", usuario_id=usuario.id,
            detalle={"tickets_afectados": afectados})
    db.commit()
    db.refresh(r)
    return r, afectados


_RESULTADOS_VISIBLES = ("propuesto", "en_verificacion", "recibido", "confirmado", "liquidado")
_RESULTADOS_CONFIRMADOS = ("confirmado", "liquidado")


def _causa_king_pendiente(db, nombre, hoy):
    """Lee la última discrepancia King del día para mostrar la causa técnica."""
    if db is None:
        return None
    filas = (
        db.query(Auditoria)
        .filter(Auditoria.accion == "discrepancia_operador")
        .order_by(Auditoria.id.desc())
        .limit(30)
        .all()
    )
    for fila in filas:
        try:
            detalle = json.loads(fila.detalle_json or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if detalle.get("sorteo") != nombre:
            continue
        if detalle.get("fecha") and detalle.get("fecha") != hoy.isoformat():
            continue
        causa = detalle.get("causa") or "numeros_distintos"
        if causa == "operador_atrasado_acepta_rdlotto":
            # Informativo: el reloj ya aceptó RDLotto verified de hoy.
            continue
        if causa in ("operador_aun_muestra_ayer", "rdlotto_verified_sin_operador_hoy"):
            # Causas del código LIVE viejo; tras el fix local ya no bloquean.
            continue
        if causa == "operador_hoy_sin_rdlotto_verified":
            return (
                "El operador ya publicó hoy; falta RDLotto verified con "
                "los mismos números."
            )
        if causa == "numeros_distintos":
            return (
                "Operador y RDLotto no coinciden "
                f"({detalle.get('operador')} vs {detalle.get('rdlotto')}). "
                "No se confirma."
            )
        break
    return None


def _estado_panel(db, sorteo, resultado, hoy, momento, fallo):
    from .conectate_widget import RECONOCIDOS, motivo_sin_fuente

    if sorteo.nombre not in RECONOCIDOS:
        return "SIN FUENTE", motivo_sin_fuente(sorteo.nombre)
    if resultado is not None and resultado.fecha == hoy and resultado.estado != "error_fuente":
        if resultado.estado in ("confirmado", "liquidado"):
            return "RESULTADO RECIBIDO", resultado.fuente or ""
        from . import estabilizacion as _estab
        return (
            "EN REVISIÓN",
            f"PROVISIONAL. Faltan tres lecturas iguales o los {_estab.MINUTOS_ESTABLES} minutos.",
        )
    if fallo and momento.time() >= sorteo.hora_cierre:
        return "ERROR DE CONSULTA", fallo
    from .conectate_firmado import es_especial

    if es_especial(sorteo.nombre):
        return (
            "PENDIENTE",
            "Todavía no hay tres números. Hace falta que el operador y "
            "Conéctate coincidan en fecha, hora y números.",
        )
    from . import operador_king

    if operador_king.es_king(sorteo.nombre):
        causa = _causa_king_pendiente(db, sorteo.nombre, hoy)
        if causa:
            return "PENDIENTE", causa
        return (
            "PENDIENTE",
            "Todavía no hay tres números. Hace falta que el operador "
            "(kinglotterysxm.com) y RDLotto verified coincidan en fecha, "
            "sesión y números. No se usan números de otro horario.",
        )
    return "PENDIENTE", "Todavía no hay tres números. La fuente es el widget de Conéctate."


def _sorteo_juega_en(sorteo, dia):
    dias = {d.strip() for d in (sorteo.dias_activos or "").split(",") if d.strip()}
    return str(dia.isoweekday()) in dias


def _estado_vista_tablero(confirmado, fecha, hora_cierre, momento):
    """Vista compacta del Dashboard: confirmado | abierta | pendiente."""
    if confirmado:
        return "confirmado"
    if fecha > momento.date():
        return "abierta"
    if fecha < momento.date():
        return "pendiente"
    cierre = datetime.combine(fecha, hora_cierre)
    return "abierta" if momento < cierre else "pendiente"


def tablero_resultados(db, hoy=None):
    """Sorteos del día con estado de resultado. No confirma ni paga.

    Incluye hora de cierre y estado_vista para el Dashboard (Abierta /
    números confirmados / Pendiente de resultado). Solo loterías activas
    ese día de la semana.
    """
    hoy = hoy or ahora_local().date()
    momento = ahora_local()
    ultima = (
        db.query(Importacion)
        .filter(Importacion.fecha_objetivo == hoy)
        .order_by(Importacion.id.desc())
        .first()
    )
    fallo = None
    if ultima is not None and not ultima.ok:
        fallo = ultima.detalle or "La última consulta falló"
    datos = consulta_resultados(db, hoy)
    por_id = {fila["id"]: fila for fila in datos["sorteos"]}
    sorteos = db.query(Sorteo).filter_by(activo=True).order_by(Sorteo.orden, Sorteo.id).all()
    filas = []
    for sorteo in sorteos:
        if not _sorteo_juega_en(sorteo, hoy):
            continue
        resultado = (
            db.query(Resultado)
            .filter(Resultado.sorteo_id == sorteo.id, Resultado.fecha == hoy, Resultado.estado != "error_fuente")
            .order_by(Resultado.id.desc())
            .first()
        )
        estado, motivo = _estado_panel(db, sorteo, resultado, hoy, momento, fallo)
        base = dict(por_id.get(sorteo.id, {}) or {})
        if not base:
            base = {
                "id": sorteo.id,
                "nombre": sorteo.nombre,
                "hora": sorteo.hora_sorteo.strftime("%H:%M"),
                "fecha": None,
                "premio1": None,
                "premio2": None,
                "premio3": None,
                "estado": None,
                "confirmado": False,
                "vigente": False,
                "pendiente": True,
            }
        base["hora_cierre"] = sorteo.hora_cierre.strftime("%H:%M")
        base["estado_panel"] = estado
        base["motivo_fuente"] = motivo
        base["estado_vista"] = _estado_vista_tablero(
            bool(base.get("confirmado")), hoy, sorteo.hora_cierre, momento,
        )
        filas.append(base)
    # `hoy` = día oficial RD ahora; `fecha` = día consultado (puede ser otro).
    return {
        "hoy": momento.date().isoformat(),
        "fecha": hoy.isoformat(),
        "zona": "America/Santo_Domingo",
        "sorteos": filas,
    }


def consulta_resultados(db, hoy):
    """Lectura para la terminal. No confirma, no liquida y no mueve dinero.

    Solo las cifras de `hoy` se muestran como resultado vigente. Si no hay
    resultado de hoy, la fila queda PENDIENTE (sin números de días anteriores
    en la pantalla principal). Una referencia histórica opcional puede ir
    etiquetada con su propia fecha; nunca sustituye al resultado del día.
    """
    sorteos = db.query(Sorteo).filter_by(activo=True).order_by(Sorteo.orden, Sorteo.id).all()
    guardados = (
        db.query(Resultado)
        .filter(Resultado.estado.in_(_RESULTADOS_VISIBLES))
        .order_by(Resultado.fecha.desc(), Resultado.id.desc())
        .all()
    )
    por_sorteo = {}
    for resultado in guardados:
        por_sorteo.setdefault(resultado.sorteo_id, []).append(resultado)
    filas = []
    for sorteo in sorteos:
        elegido = None
        for resultado in por_sorteo.get(sorteo.id, []):
            if resultado.fecha == hoy:
                elegido = resultado
                break
        if elegido is None:
            for resultado in por_sorteo.get(sorteo.id, []):
                if resultado.fecha < hoy:
                    elegido = resultado
                    break
        if elegido is None:
            filas.append({
                "id": sorteo.id,
                "nombre": sorteo.nombre,
                "hora": sorteo.hora_sorteo.strftime("%H:%M"),
                "fecha": None,
                "premio1": None,
                "premio2": None,
                "premio3": None,
                "estado": None,
                "confirmado": False,
                "vigente": False,
                "pendiente": True,
            })
            continue
        vigente = elegido.fecha == hoy
        # Sin resultado de hoy no se muestran cifras de días anteriores como
        # si fueran el sorteo actual: eso confundía PENDIENTE con números viejos.
        if not vigente:
            filas.append({
                "id": sorteo.id,
                "nombre": sorteo.nombre,
                "hora": sorteo.hora_sorteo.strftime("%H:%M"),
                "fecha": None,
                "fecha_anterior": elegido.fecha.isoformat(),
                "premio1": None,
                "premio2": None,
                "premio3": None,
                "estado": None,
                "confirmado": False,
                "vigente": False,
                "pendiente": True,
                "referencia": f"{elegido.premio1:02d}-{elegido.premio2:02d}-{elegido.premio3:02d}",
            })
            continue
        filas.append({
            "id": sorteo.id,
            "nombre": sorteo.nombre,
            "hora": sorteo.hora_sorteo.strftime("%H:%M"),
            "fecha": elegido.fecha.isoformat(),
            "premio1": f"{elegido.premio1:02d}",
            "premio2": f"{elegido.premio2:02d}",
            "premio3": f"{elegido.premio3:02d}",
            "estado": elegido.estado,
            "confirmado": elegido.estado in _RESULTADOS_CONFIRMADOS,
            "vigente": True,
            "pendiente": False,
        })
    return {"hoy": hoy.isoformat(), "zona": "America/Santo_Domingo", "sorteos": filas}


def resultado_a_dict(r):
    return {
        "id": r.id,
        "sorteo_id": r.sorteo_id,
        "sorteo": r.sorteo.nombre if r.sorteo else "?",
        "fecha": r.fecha.isoformat(),
        "premio1": f"{r.premio1:02d}",
        "premio2": f"{r.premio2:02d}",
        "premio3": f"{r.premio3:02d}",
        "estado": r.estado,
        "fuente": r.fuente,
        "leyenda": "RESULTADO SIMULADO — NO OFICIAL" if r.fuente == "simulado" else "",
        "no_oficial": r.fuente == "simulado",
        "version": int(r.version or 1),
        "externo": r.externo,
        "confirmado_en": r.confirmado_en.isoformat(sep=" ") if r.confirmado_en else None,
        "liquidado_en": r.liquidado_en.isoformat(sep=" ") if r.liquidado_en else None,
    }


def mover_caja_cajera(db, usuario_id, sucursal_id, tipo, monto, referencia, signo, motivo=None, bolsa="real"):
    """signo 1 suma al cajón de esa persona; signo -1 lo resta. No toca otra cajera.

    bolsa "prueba" mueve solo el balance de desarrollo. La caja real no cambia.
    """
    if not usuario_id:
        return None
    usuario = db.get(Usuario, usuario_id)
    if usuario is None or usuario.sucursal_id != sucursal_id:
        return None
    monto = D(monto)
    if bolsa == "prueba":
        actual = D(usuario.saldo_caja_prueba or 0)
        usuario.saldo_caja_prueba = actual + monto if signo > 0 else actual - monto
        resultante = usuario.saldo_caja_prueba
    else:
        actual = D(usuario.saldo_caja or 0)
        usuario.saldo_caja = actual + monto if signo > 0 else actual - monto
        resultante = usuario.saldo_caja
    mov = MovimientoCajera(
        usuario_id=usuario.id,
        sucursal_id=sucursal_id,
        tipo=tipo,
        monto=monto,
        saldo_resultante=resultante,
        referencia=referencia,
        motivo=(motivo or "")[:200] or None,
    )
    db.add(mov)
    return mov


_RECAUDACION_REAL = ("venta", "anulacion", "pago_premio")
_RECAUDACION_PRUEBA = ("venta_prueba", "anulacion_prueba", "pago_premio_prueba")
_FONDO_TIPOS = {"aporte_prueba", "transferencia_general"}
_FONDO_ETIQUETA = "FONDO ASIGNADO POR ADMINISTRADOR"


def fondo_a_dict(db, fondo):
    cajera = db.get(Usuario, fondo.usuario_id)
    sucursal = db.get(Sucursal, fondo.sucursal_id)
    admin = db.get(Usuario, fondo.autorizado_por)
    return {
        "id": fondo.id,
        "operacion_id": fondo.operacion_id,
        "usuario_id": fondo.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fondo.sucursal_id,
        "sucursal": sucursal.nombre if sucursal else "",
        "autorizado_por": fondo.autorizado_por,
        "administrador": admin.nombre if admin else "",
        "tipo": fondo.tipo,
        "etiqueta": _FONDO_ETIQUETA,
        "origen": "Aporte de prueba" if fondo.tipo == "aporte_prueba" else "Transferencia desde caja general",
        "monto": str(D(fondo.monto)),
        "motivo": fondo.motivo or "",
        "mi_caja": str(mi_caja_de(cajera)),
        "saldo_caja": str(D(cajera.saldo_caja or 0)) if cajera else "0.00",
        "saldo_caja_prueba": str(D(cajera.saldo_caja_prueba or 0)) if cajera else "0.00",
        "saldo_cajera_resultante": str(D(fondo.saldo_cajera_resultante)),
        "saldo_general": str(D(sucursal.saldo_actual)) if sucursal else None,
        "saldo_general_resultante": str(D(fondo.saldo_general_resultante)),
        "es_venta": False,
        "sale_de_caja_general": fondo.tipo == "transferencia_general",
        "incluido_en_caja_general": False,
        "creado_en": fondo.creado_en.isoformat(sep=" ") if fondo.creado_en else None,
    }


def _fondo_repetido(previo, usuario_id, sucursal_id, monto, tipo, admin_id):
    return (
        previo.usuario_id == usuario_id
        and previo.sucursal_id == sucursal_id
        and D(previo.monto) == monto
        and previo.tipo == tipo
        and previo.autorizado_por == admin_id
    )


def asignar_fondo(db, admin, usuario_id, sucursal_id, monto, tipo, operacion_id, motivo=None):
    """Acredita el cajón de una cajera una sola vez por operación.

    El aporte de prueba no toca la caja general. La transferencia sale de
    esa caja y no se suma otra vez encima del consolidado.
    """
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede asignar fondos")
    perm.assert_sucursal_permitida(db, admin, sucursal_id)
    perm.assert_permiso_sucursal(db, admin, sucursal_id, "puede_asignar_fondos")
    if not operacion_id or not str(operacion_id).strip():
        raise ErrorServicio(400, "La asignación necesita un identificador de operación")
    op = str(operacion_id).strip()[:40]
    monto = D(monto)
    if monto <= 0:
        raise ErrorServicio(400, "El fondo debe ser mayor que cero")
    if tipo not in _FONDO_TIPOS:
        raise ErrorServicio(400, "Elija un aporte de prueba o una transferencia desde la caja general")
    previa = db.query(FondoAsignado).filter_by(operacion_id=op).first()
    if previa is not None:
        if _fondo_repetido(previa, usuario_id, sucursal_id, monto, tipo, admin.id):
            return fondo_a_dict(db, previa)
        raise ErrorServicio(409, "Esa operación ya se registró con otros datos. No se acreditó de nuevo.")
    cajera = db.get(Usuario, usuario_id)
    if cajera is None or cajera.rol != "operador" or not cajera.activo:
        raise ErrorServicio(400, "Seleccione una cajera activa")
    if cajera.id == admin.id:
        raise ErrorServicio(403, "Una cajera no puede asignarse fondos")
    if cajera.sucursal_id != sucursal_id:
        raise ErrorServicio(400, "La cajera no pertenece a esa sucursal")
    sucursal = db.get(Sucursal, sucursal_id)
    if sucursal is None:
        raise ErrorServicio(404, "La sucursal no existe")
    general_antes = D(sucursal.saldo_actual)
    real_antes = D(cajera.saldo_caja or 0)
    prueba_antes = D(cajera.saldo_caja_prueba or 0)
    if tipo == "transferencia_general":
        filas = (
            db.execute(
                update(Sucursal)
                .where(Sucursal.id == sucursal.id, Sucursal.saldo_actual >= monto)
                .values(saldo_actual=Sucursal.saldo_actual - monto)
            ).rowcount
            or 0
        )
        if filas != 1:
            db.rollback()
            raise ErrorServicio(
                409,
                f"La caja general tiene ${general_antes} y el fondo es ${monto}. No se asignó.",
            )
        db.expire(sucursal)
        sucursal = db.get(Sucursal, sucursal_id)
        if D(sucursal.saldo_actual) != general_antes - monto:
            db.rollback()
            raise ErrorServicio(409, "La caja general cambió. No se asignó el fondo.")
        bolsa = "real"
        tipo_mov = "fondo_general"
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo="fondo_cajera",
                monto=monto,
                referencia=f"{_FONDO_ETIQUETA} {op}",
                saldo_resultante=sucursal.saldo_actual,
                creado_por=admin.id,
            )
        )
    else:
        bolsa = "prueba"
        tipo_mov = "fondo_prueba"
    mov = mover_caja_cajera(
        db, cajera.id, sucursal.id, tipo_mov, monto, _FONDO_ETIQUETA, 1,
        motivo=(motivo or "").strip()[:200] or None, bolsa=bolsa,
    )
    if mov is None:
        db.rollback()
        raise ErrorServicio(409, "No se pudo acreditar el cajón de la cajera")
    mov.creado_en = ahora_local()
    db.flush()
    db.expire(cajera)
    cajera = db.get(Usuario, usuario_id)
    db.expire(sucursal)
    sucursal = db.get(Sucursal, sucursal_id)
    if tipo == "aporte_prueba":
        if D(sucursal.saldo_actual) != general_antes or D(cajera.saldo_caja or 0) != real_antes:
            db.rollback()
            raise ErrorServicio(500, "Un aporte de prueba no puede mover la caja general ni la caja real")
        if D(cajera.saldo_caja_prueba or 0) != prueba_antes + monto:
            db.rollback()
            raise ErrorServicio(409, "El cajón de prueba cambió. No se asignó el fondo.")
        resultante = D(cajera.saldo_caja_prueba or 0)
    else:
        if D(cajera.saldo_caja or 0) != real_antes + monto or D(cajera.saldo_caja_prueba or 0) != prueba_antes:
            db.rollback()
            raise ErrorServicio(409, "El cajón real cambió o se mezcló con la caja de prueba. No se asignó.")
        resultante = D(cajera.saldo_caja or 0)
    fondo = FondoAsignado(
        operacion_id=op,
        usuario_id=cajera.id,
        sucursal_id=sucursal.id,
        autorizado_por=admin.id,
        tipo=tipo,
        monto=monto,
        motivo=(motivo or "").strip()[:200] or None,
        saldo_cajera_resultante=resultante,
        saldo_general_resultante=D(sucursal.saldo_actual),
        creado_en=ahora_local(),
    )
    db.add(fondo)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(FondoAsignado).filter_by(operacion_id=op).first()
        if previa is not None and _fondo_repetido(previa, usuario_id, sucursal_id, monto, tipo, admin.id):
            return fondo_a_dict(db, previa)
        raise ErrorServicio(409, "Esa operación ya se registró. No se acreditó de nuevo.")
    auditar(
        db, "fondo", fondo.id, "fondo_asignado", usuario_id=admin.id,
        detalle={
            "cajera_id": cajera.id, "sucursal_id": sucursal.id, "tipo": tipo,
            "monto": str(monto), "operacion_id": op, "etiqueta": _FONDO_ETIQUETA,
        },
    )
    db.commit()
    db.refresh(fondo)
    return fondo_a_dict(db, fondo)


def listar_fondos(db, sucursal_id=None, usuario_id=None):
    q = db.query(FondoAsignado)
    if sucursal_id is not None:
        q = q.filter(FondoAsignado.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(FondoAsignado.usuario_id == usuario_id)
    return [fondo_a_dict(db, fondo) for fondo in q.order_by(FondoAsignado.id.desc()).all()]


def ventas_del_dia(db, usuario, momento=None):
    """Ventas netas de esta cajera en la fecha local de República Dominicana.

    Suma tickets propios no anulados del día (America/Santo_Domingo).
    Una anulación de un ticket de hoy lo saca del total; anular un ticket
    de ayer no toca las ventas de hoy. Los premios pagados no restan.
    La identidad sale de la sesión; no se acepta otro usuario_id.
    """
    if usuario is None:
        return str(D(0))
    momento = momento or ahora_local()
    hoy = momento.date() if hasattr(momento, "date") else momento
    inicio = datetime.combine(hoy, time.min)
    fin = inicio + timedelta(days=1)
    prueba = modo_desarrollo()
    total = db.query(func.coalesce(func.sum(Ticket.total), 0)).filter(
        Ticket.usuario_id == usuario.id,
        Ticket.es_prueba.is_(bool(prueba)),
        Ticket.estado != "anulado",
        Ticket.vendido_en >= inicio,
        Ticket.vendido_en < fin,
    ).scalar()
    return str(D(total))


def indicadores_caja(db, usuario):
    """Cifras del ciclo abierto.

    MI CAJA es el efectivo que queda en el cajón (no se reinicia a medianoche).
    VENTAS DEL DÍA son ventas netas de esta cajera en la fecha local DR.
    RECAUDACIÓN es ventas menos anulaciones menos premios pagados (ciclo).
    El fondo asignado y las entregas explican la diferencia:
    MI CAJA = fondo asignado + recaudación − entregas del ciclo.
    """
    if usuario is None:
        cero = str(D(0))
        ahora = ahora_local()
        return {
            "mi_caja": cero,
            "mi_venta": cero,
            "premios_por_pagar": cero,
            "premios_pendientes_mios": cero,
            "premios_pendientes_sucursal": None,
            "premios_pendientes_globales": None,
            "ventas_dia": cero,
            "fecha_local": ahora.date().isoformat(),
            "zona": "America/Santo_Domingo",
            "efectivo_pendiente": cero,
            "entrega_pendiente": cero,
            "recaudacion_ciclo": cero,
            "fondo_inicial": None,
            "fondo_asignado": cero,
            "entregas_ciclo": cero,
            "ajustes_ciclo": cero,
            "cuadre": cero,
            "diferencia": cero,
            "es_prueba": modo_desarrollo(),
        }
    prueba = modo_desarrollo()
    saldo = mi_caja_de(usuario)
    ahora = ahora_local()
    ventas_hoy = ventas_del_dia(db, usuario, ahora)
    if prueba:
        ventas = ("venta_prueba",)
        restas = ("anulacion_prueba", "pago_premio_prueba")
        fondos = ("fondo_prueba",)
        entregas_tipos = ("entrega_prueba",)
        ajustes_tipos = ("ajuste_banca_negativa_prueba",)
        otra = ("venta", "anulacion", "pago_premio", "fondo_general", "entrega", "ajuste_banca_negativa")
    else:
        ventas = ("venta",)
        restas = ("anulacion", "pago_premio")
        fondos = ("fondo_general",)
        entregas_tipos = ("entrega",)
        ajustes_tipos = ("ajuste_banca_negativa",)
        otra = (
            "venta_prueba", "anulacion_prueba", "pago_premio_prueba", "fondo_prueba",
            "entrega_prueba", "ajuste_banca_negativa_prueba",
        )
    marca = usuario.ciclo_caja_prueba_movimiento_id if prueba else usuario.ciclo_caja_movimiento_id
    q = db.query(MovimientoCajera).filter(MovimientoCajera.usuario_id == usuario.id)
    if marca:
        q = q.filter(MovimientoCajera.id > marca)
    recaudacion = D(0)
    fondo = D(0)
    entregas = D(0)
    ajustes = D(0)
    for mov in q.all():
        tipo = str(mov.tipo)
        monto = D(mov.monto)
        if tipo in otra:
            continue
        if tipo in ventas:
            recaudacion += monto
        elif tipo in restas:
            recaudacion -= monto
        elif tipo in fondos:
            fondo += monto
        elif tipo in entregas_tipos:
            entregas += monto
        elif tipo in ajustes_tipos:
            ajustes += monto
    # MI CAJA = fondo + recaudación − entregas + ajustes de banca negativa (sin Banco General).
    cuadre = fondo + recaudacion - entregas + ajustes
    # PAGAR en terminal = solo premios del usuario autenticado (no hereda la sucursal).
    mios = _premios_pendientes_filtro(db, sucursal_id=usuario.sucursal_id, usuario_id=usuario.id)
    sucursal_pend = None
    globales = None
    if getattr(usuario, "rol", None) in ("admin", "supervisor") and usuario.sucursal_id is not None:
        sucursal_pend = _premios_pendientes_filtro(db, sucursal_id=usuario.sucursal_id, usuario_id=None)
    if getattr(usuario, "rol", None) == "super_admin":
        globales = _premios_pendientes_filtro(db, sucursal_id=None, usuario_id=None)
        if usuario.sucursal_id is not None:
            sucursal_pend = _premios_pendientes_filtro(db, sucursal_id=usuario.sucursal_id, usuario_id=None)
    return {
        "mi_caja": str(saldo),
        "mi_venta": ventas_hoy,
        "premios_por_pagar": str(mios),
        "premios_pendientes_mios": str(mios),
        "premios_pendientes_sucursal": None if sucursal_pend is None else str(sucursal_pend),
        "premios_pendientes_globales": None if globales is None else str(globales),
        "ventas_dia": ventas_hoy,
        "fecha_local": ahora.date().isoformat(),
        "zona": "America/Santo_Domingo",
        "efectivo_pendiente": str(saldo),
        "entrega_pendiente": str(saldo),
        "recaudacion_ciclo": str(recaudacion),
        "fondo_inicial": None,
        "fondo_asignado": str(fondo),
        "entregas_ciclo": str(entregas),
        "ajustes_ciclo": str(ajustes),
        "cuadre": str(cuadre),
        "diferencia": str(saldo - cuadre),
        "es_prueba": prueba,
    }


def ajuste_caja_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    admin = db.get(Usuario, fila.autorizado_por)
    suc = db.get(Sucursal, fila.sucursal_id)
    return {
        "id": fila.id,
        "operacion_id": fila.operacion_id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "sucursal": suc.nombre if suc else "",
        "autorizado_por": fila.autorizado_por,
        "administrador": admin.nombre if admin else "",
        "monto": str(D(fila.monto)),
        "balance_anterior": str(D(fila.balance_anterior)),
        "balance_posterior": str(D(fila.balance_posterior)),
        "motivo": fila.motivo or "",
        "movimiento_id": fila.movimiento_id,
        "es_prueba": bool(fila.es_prueba),
        "creado_en": fila.creado_en.isoformat(sep=" ") if fila.creado_en else None,
        "descuenta_caja_general": False,
        "es_venta": False,
        "es_premio": False,
        "es_fondo": False,
    }


def _entregas_periodo_cajero(db, cajero_id, desde, hasta, prueba):
    ini = datetime.combine(desde, time.min)
    fin = datetime.combine(hasta, time.max)
    q = db.query(Entrega).filter(
        Entrega.usuario_id == cajero_id,
        Entrega.es_prueba.is_(bool(prueba)),
        Entrega.creado_en >= ini,
        Entrega.creado_en <= fin,
    )
    return D(sum((D(e.monto) for e in q.all()), D(0)))


def control_cajeros(db, admin, desde, hasta, sucursal_id=None):
    """Panel CONTROL DE CAJEROS: métricas de período + BALANCE REAL = MI CAJA."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede ver el control de cajeros")
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    sid = perm.resolver_filtro_sucursal(db, admin, sucursal_id)
    prueba = modo_desarrollo()
    q = db.query(Usuario).filter(Usuario.rol == "operador", Usuario.activo.is_(True))
    if sid is not None:
        q = q.filter(Usuario.sucursal_id == sid)
    filas = []
    tot_ventas = D(0)
    tot_premios = D(0)
    tot_balance = D(0)
    n_pos = n_neg = n_cero = 0
    for cajero in q.order_by(Usuario.nombre).all():
        if cajero.sucursal_id is None:
            continue
        perm.assert_usuario_en_alcance(db, admin, cajero)
        periodo = _periodo_ventas_cajero(db, cajero, desde, hasta, prueba)
        caja = indicadores_caja(db, cajero)
        balance = D(caja["mi_caja"])
        entregado = _entregas_periodo_cajero(db, cajero.id, desde, hasta, prueba)
        ventas = D(periodo["ventas_netas"])
        premios = D(periodo["premios_pagados"])
        neto = D(ventas - premios)
        ajustes = D(caja.get("ajustes_ciclo") or 0)
        if balance < 0:
            estado = "deuda"
            n_neg += 1
        elif balance > 0:
            estado = "positivo"
            n_pos += 1
        else:
            estado = "cuadrado"
            n_cero += 1
        suc = db.get(Sucursal, cajero.sucursal_id)
        filas.append({
            "usuario_id": cajero.id,
            "nombre": cajero.nombre,
            "usuario": cajero.usuario,
            "sucursal_id": cajero.sucursal_id,
            "sucursal": suc.nombre if suc else "",
            "ventas": str(ventas),
            "premios_pagados": str(premios),
            "entregado_admin": str(D(entregado)),
            "neto_periodo": str(neto),
            "ajustes": str(ajustes),
            "balance_real": str(balance),
            "fondo_asignado": caja["fondo_asignado"],
            "estado": estado,
            "puede_ajustar": balance < 0,
            "mi_caja": str(balance),
        })
        tot_ventas += ventas
        tot_premios += premios
        tot_balance += balance
    # Negativos primero, luego nombre.
    filas.sort(key=lambda f: (0 if f["estado"] == "deuda" else 1 if f["estado"] == "positivo" else 2, f["nombre"]))
    suc_nombre = ""
    if sid is not None:
        s = db.get(Sucursal, sid)
        suc_nombre = s.nombre if s else ""
    elif admin.sucursal_id:
        s = db.get(Sucursal, admin.sucursal_id)
        suc_nombre = s.nombre if s else ""
    else:
        suc_nombre = "Todas las sucursales"
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "zona": "America/Santo_Domingo",
        "sucursal_id": sid,
        "sucursal": suc_nombre,
        "es_prueba": prueba,
        "resumen": {
            "total_cajeros": len(filas),
            "cajeros_positivos": n_pos,
            "cajeros_negativos": n_neg,
            "cajeros_cuadrados": n_cero,
            "ventas_totales": str(D(tot_ventas)),
            "premios_pagados": str(D(tot_premios)),
            "balance_total": str(D(tot_balance)),
        },
        "cajeros": filas,
        "nota_balance": (
            "BALANCE REAL = MI CAJA actual (acumulado). "
            "Ventas/premios/entregas/neto son del período filtrado."
        ),
    }


def aplicar_ajuste_banca_negativa(db, admin, usuario_id, monto, motivo, operacion_id, balance_visto):
    """Ajuste contable hasta cubrir deuda (máx. a RD$0). No toca Banco General."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede ajustar banca negativa")
    op = (operacion_id or "").strip()
    if not op or len(op) > 40:
        raise ErrorServicio(400, "operacion_id inválido")
    previa = db.query(AjusteCajaCajera).filter_by(operacion_id=op).first()
    if previa is not None:
        return ajuste_caja_a_dict(db, previa)

    importe = D(monto)
    if importe <= 0:
        raise ErrorServicio(400, "El monto del ajuste debe ser mayor que cero")
    motivo_txt = (motivo or "").strip()
    if len(motivo_txt) < 3:
        raise ErrorServicio(400, "Indique el motivo del ajuste")
    if len(motivo_txt) > 200:
        raise ErrorServicio(400, "Motivo demasiado largo")

    # Bloqueo de fila: dos admins no pueden ajustar el mismo cajero a la vez.
    cajero = (
        db.query(Usuario)
        .filter(Usuario.id == usuario_id)
        .with_for_update()
        .first()
    )
    if cajero is None or cajero.rol != "operador" or not cajero.activo or not cajero.sucursal_id:
        raise ErrorServicio(400, "Seleccione un cajero activo")
    perm.assert_usuario_en_alcance(db, admin, cajero)

    sucursal = db.get(Sucursal, cajero.sucursal_id)
    general_antes = D(sucursal.saldo_actual) if sucursal is not None else None
    real_antes = D(cajero.saldo_caja or 0)
    prueba_antes = D(cajero.saldo_caja_prueba or 0)

    prueba = modo_desarrollo()
    balance = mi_caja_de(cajero)
    visto = D(balance_visto)
    if D(abs(balance - visto)) > D("0.009"):
        raise ErrorServicio(
            409,
            f"El balance cambió (actual {balance}). Cierre y vuelva a confirmar el ajuste.",
        )
    if balance >= 0:
        raise ErrorServicio(400, "Solo se puede ajustar cajeros con balance negativo")
    deuda = D(abs(balance))
    if importe > deuda:
        raise ErrorServicio(400, f"El ajuste no puede superar la deuda vigente ({deuda})")

    tipo_mov = "ajuste_banca_negativa_prueba" if prueba else "ajuste_banca_negativa"
    bolsa = "prueba" if prueba else "real"
    mov = mover_caja_cajera(
        db, cajero.id, cajero.sucursal_id, tipo_mov, importe, op, 1,
        motivo=motivo_txt, bolsa=bolsa,
    )
    if mov is None:
        db.rollback()
        raise ErrorServicio(409, "No se pudo registrar el ajuste en el cajón")
    mov.creado_en = ahora_local()
    db.flush()
    db.expire(cajero)
    cajero = db.get(Usuario, usuario_id)
    nuevo = mi_caja_de(cajero)
    if nuevo > 0:
        db.rollback()
        raise ErrorServicio(400, "El ajuste no puede dejar el balance positivo")
    if prueba:
        if D(cajero.saldo_caja or 0) != real_antes:
            db.rollback()
            raise ErrorServicio(500, "Un ajuste de prueba no puede mover la caja real")
        if D(cajero.saldo_caja_prueba or 0) != prueba_antes + importe:
            db.rollback()
            raise ErrorServicio(409, "El cajón de prueba cambió. No se aplicó el ajuste.")
    else:
        if D(cajero.saldo_caja or 0) != real_antes + importe:
            db.rollback()
            raise ErrorServicio(409, "El cajón real cambió. No se aplicó el ajuste.")
        if D(cajero.saldo_caja_prueba or 0) != prueba_antes:
            db.rollback()
            raise ErrorServicio(500, "Un ajuste real no puede mover la caja de prueba")
    if sucursal is not None:
        db.expire(sucursal)
        sucursal = db.get(Sucursal, cajero.sucursal_id)
        if D(sucursal.saldo_actual) != general_antes:
            db.rollback()
            raise ErrorServicio(500, "El ajuste no puede tocar el Banco General")

    fila = AjusteCajaCajera(
        operacion_id=op,
        usuario_id=cajero.id,
        sucursal_id=cajero.sucursal_id,
        autorizado_por=admin.id,
        monto=importe,
        balance_anterior=balance,
        balance_posterior=nuevo,
        motivo=motivo_txt,
        movimiento_id=mov.id if mov is not None else None,
        es_prueba=prueba,
        creado_en=ahora_local(),
    )
    db.add(fila)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(AjusteCajaCajera).filter_by(operacion_id=op).first()
        if previa is not None:
            return ajuste_caja_a_dict(db, previa)
        raise ErrorServicio(409, "Esa operación ya se registró. No se ajustó de nuevo.")
    auditar(
        db, "ajuste_caja", fila.id, "ajuste_banca_negativa", usuario_id=admin.id,
        detalle={
            "cajera_id": cajero.id,
            "monto": str(importe),
            "anterior": str(balance),
            "posterior": str(nuevo),
            "operacion_id": op,
            "descuenta_caja_general": False,
        },
    )
    db.commit()
    db.refresh(fila)
    return ajuste_caja_a_dict(db, fila)


def listar_ajustes_caja(db, admin, sucursal_id=None, usuario_id=None):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede ver el historial de ajustes")
    sid = perm.resolver_filtro_sucursal(db, admin, sucursal_id)
    prueba = modo_desarrollo()
    q = db.query(AjusteCajaCajera).filter(AjusteCajaCajera.es_prueba.is_(bool(prueba)))
    if sid is not None:
        q = q.filter(AjusteCajaCajera.sucursal_id == sid)
    if usuario_id is not None:
        cajero = db.get(Usuario, usuario_id)
        if cajero is None:
            raise ErrorServicio(404, "Cajero no encontrado")
        perm.assert_usuario_en_alcance(db, admin, cajero)
        q = q.filter(AjusteCajaCajera.usuario_id == usuario_id)
    return [ajuste_caja_a_dict(db, f) for f in q.order_by(AjusteCajaCajera.id.desc()).limit(200).all()]


def _premios_pendientes_filtro(db, sucursal_id=None, usuario_id=None):
    """Suma de premios confirmados sin pagar.

    - usuario_id: solo tickets vendidos por ese cajero (indicador personal).
    - sucursal_id sin usuario_id: todos los cajeros de esa banca (admins).
    - ambos None: globales (solo Super Admin).
    No cambia quién puede pagar un ticket válido; solo el indicador contable.
    """
    prueba = modo_desarrollo()
    q = db.query(Ticket).filter(
        Ticket.es_prueba.is_(prueba),
        Ticket.estado.in_(("ganador", "parcial", "vendido")),
    )
    if sucursal_id is not None:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    total = D(0)
    for ticket in q.order_by(Ticket.id).all():
        if _premio_pendiente_valido(db, ticket):
            total += _importe_sin_cobrar(ticket)
    return total


def _premios_por_pagar_sucursal(db, usuario):
    """Compat: total de la sucursal del usuario (admins / reportes)."""
    if usuario is None or usuario.sucursal_id is None:
        return D(0)
    return _premios_pendientes_filtro(db, sucursal_id=usuario.sucursal_id, usuario_id=None)


def estado_entrega(db, operador, sucursal, terminal):
    ahora = ahora_local()
    datos = {
        "cajera": operador.nombre,
        "sucursal": sucursal.nombre if sucursal else "?",
        "terminal": terminal.serial_sunmi if terminal else "?",
        "fecha_hora": ahora.strftime("%d-%m-%Y %I:%M %p"),
    }
    datos.update(indicadores_caja(db, operador))
    return datos


def entregar_efectivo(db, operador, sucursal, terminal, monto, operacion_id):
    """Descuenta solo el cajón de esta cajera. No toca la caja de la sucursal."""
    if not operacion_id or not str(operacion_id).strip():
        raise ErrorServicio(400, "La entrega necesita un identificador de operación")
    op = str(operacion_id).strip()[:40]
    previa = db.query(Entrega).filter_by(operacion_id=op).first()
    if previa is not None:
        if previa.usuario_id != operador.id:
            raise ErrorServicio(409, "Esa operación pertenece a otra cajera")
        datos = entrega_a_dict(db, previa)
        datos.update(indicadores_caja(db, db.get(Usuario, operador.id)))
        return datos
    monto = D(monto)
    if monto <= 0:
        raise ErrorServicio(400, "El monto a entregar debe ser mayor que cero")
    prueba = modo_desarrollo()
    usuario = db.get(Usuario, operador.id)
    if usuario is None:
        raise ErrorServicio(401, "La cajera de esta sesión no existe")
    columna = Usuario.saldo_caja_prueba if prueba else Usuario.saldo_caja
    anterior = D(usuario.saldo_caja_prueba if prueba else usuario.saldo_caja)
    if monto > anterior:
        raise ErrorServicio(
            409,
            f"No se puede entregar ${monto}. El efectivo disponible de esta cajera es ${anterior}.",
        )
    caja_sucursal = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    otra_bolsa = D(usuario.saldo_caja if prueba else usuario.saldo_caja_prueba or 0)
    cambiado = (
        db.execute(
            update(Usuario).where(Usuario.id == usuario.id, columna >= monto).values({columna: columna - monto})
        ).rowcount
        or 0
    )
    if cambiado != 1:
        db.rollback()
        raise ErrorServicio(409, "No se pudo entregar: el efectivo disponible cambió. Consulte de nuevo.")
    db.expire(usuario)
    usuario = db.get(Usuario, operador.id)
    restante = D(usuario.saldo_caja_prueba if prueba else usuario.saldo_caja)
    if restante != anterior - monto:
        db.rollback()
        raise ErrorServicio(409, "No se pudo entregar: el efectivo disponible cambió. Consulte de nuevo.")
    if D(sucursal.saldo_actual) != caja_sucursal:
        db.rollback()
        raise ErrorServicio(500, "Una entrega de cajera no puede cambiar la caja de la sucursal")
    if D(usuario.saldo_caja if prueba else usuario.saldo_caja_prueba or 0) != otra_bolsa:
        db.rollback()
        raise ErrorServicio(500, "Una entrega no puede mezclar el dinero de prueba con el real")
    mov = MovimientoCajera(
        usuario_id=usuario.id,
        sucursal_id=sucursal.id,
        tipo="entrega_prueba" if prueba else "entrega",
        monto=monto,
        saldo_resultante=restante,
        referencia=f"Entrega {op}",
    )
    db.add(mov)
    db.flush()
    if restante == 0:
        if prueba:
            usuario.ciclo_caja_prueba_movimiento_id = mov.id
        else:
            usuario.ciclo_caja_movimiento_id = mov.id
    entrega = Entrega(
        operacion_id=op,
        usuario_id=usuario.id,
        sucursal_id=sucursal.id,
        terminal_id=terminal.id if terminal is not None else None,
        monto=monto,
        saldo_anterior=anterior,
        saldo_restante=restante,
        es_prueba=prueba,
        estado="confirmada",
    )
    db.add(entrega)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(Entrega).filter_by(operacion_id=op).first()
        if previa is not None and previa.usuario_id == operador.id:
            return entrega_a_dict(db, previa)
        raise ErrorServicio(409, "Esa entrega ya fue registrada")
    ahora = ahora_local()
    entrega.texto = _texto_entrega(sucursal, terminal, usuario.nombre, entrega, ahora, prueba)
    auditar(db, "entrega", entrega.id, "entrega_cajera", usuario_id=usuario.id,
            terminal_id=terminal.id if terminal is not None else None,
            detalle={"monto": str(monto), "saldo_restante": str(restante), "es_prueba": prueba,
                     "operacion_id": op})
    db.commit()
    db.refresh(entrega)
    datos = entrega_a_dict(db, entrega)
    datos.update(indicadores_caja(db, usuario))
    return datos


def entrega_por_operacion(db, operador_id, operacion_id):
    if not operacion_id:
        raise ErrorServicio(404, "No hay una entrega registrada con esa operación")
    entrega = db.query(Entrega).filter_by(operacion_id=str(operacion_id).strip()[:40]).first()
    if entrega is None or entrega.usuario_id != operador_id:
        raise ErrorServicio(404, "No hay una entrega registrada con esa operación")
    return entrega_a_dict(db, entrega)


def entrega_para_reimprimir(db, operador_id, entrega_id):
    entrega = db.get(Entrega, int(entrega_id))
    if entrega is None or entrega.usuario_id != operador_id:
        raise ErrorServicio(404, "La entrega no existe")
    return entrega_a_dict(db, entrega)


def listar_entregas(db, usuario, sucursal_id=None):
    from . import permisos as perm

    if not perm.es_admin_panel(usuario) and usuario.rol != "supervisor":
        raise ErrorServicio(403, "Su rol no puede consultar las entregas")
    sid = perm.resolver_filtro_sucursal(db, usuario, sucursal_id)
    q = db.query(Entrega)
    if sid is not None:
        q = q.filter(Entrega.sucursal_id == sid)
    filas = [entrega_a_dict(db, e) for e in q.order_by(Entrega.id.desc()).limit(200).all()]
    return {
        "reales": [f for f in filas if not f["es_prueba"]],
        "prueba": [f for f in filas if f["es_prueba"]],
    }


def recibir_entrega(db, entrega_id, usuario):
    """Marca la recepción física. No vuelve a descontar el dinero."""
    from . import permisos as perm

    if not perm.es_admin_panel(usuario) and usuario.rol != "supervisor":
        raise ErrorServicio(403, "Su rol no puede recibir una entrega")
    entrega = db.get(Entrega, int(entrega_id))
    if entrega is None:
        raise ErrorServicio(404, "La entrega no existe")
    perm.assert_sucursal_permitida(db, usuario, entrega.sucursal_id)
    cajero = db.get(Usuario, entrega.usuario_id)
    sucursal = db.get(Sucursal, entrega.sucursal_id)
    caja_cajero = D(cajero.saldo_caja or 0) if cajero is not None else D(0)
    caja_prueba = D(cajero.saldo_caja_prueba or 0) if cajero is not None else D(0)
    caja_sucursal = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    if entrega.recibida_en is None:
        entrega.recibida_en = ahora_local()
        entrega.recibida_por = usuario.id
        auditar(db, "entrega", entrega.id, "recepcion_efectivo", usuario_id=usuario.id,
                detalle={"monto": str(D(entrega.monto)), "es_prueba": bool(entrega.es_prueba)})
        db.commit()
        db.refresh(entrega)
    if cajero is not None and (D(cajero.saldo_caja or 0) != caja_cajero or D(cajero.saldo_caja_prueba or 0) != caja_prueba):
        raise ErrorServicio(500, "Recibir una entrega no puede cambiar la caja de la cajera")
    if sucursal is not None and D(sucursal.saldo_actual) != caja_sucursal:
        raise ErrorServicio(500, "Recibir una entrega no puede cambiar la caja de la sucursal")
    return entrega_a_dict(db, entrega)


def entrega_a_dict(db, entrega):
    usuario = db.get(Usuario, entrega.usuario_id)
    sucursal = db.get(Sucursal, entrega.sucursal_id)
    terminal = db.get(Terminal, entrega.terminal_id) if entrega.terminal_id else None
    receptor = db.get(Usuario, entrega.recibida_por) if entrega.recibida_por else None
    datos = {
        "id": entrega.id,
        "numero": entrega.id,
        "operacion_id": entrega.operacion_id,
        "cajera": usuario.nombre if usuario else "?",
        "sucursal": sucursal.nombre if sucursal else "?",
        "banca": sucursal.nombre if sucursal else "?",
        "sucursal_id": entrega.sucursal_id,
        "terminal": terminal.serial_sunmi if terminal else "?",
        "fecha_hora": entrega.creado_en.strftime("%d-%m-%Y %I:%M %p") if entrega.creado_en else "",
        "monto": str(D(entrega.monto)),
        "saldo_anterior": str(D(entrega.saldo_anterior)),
        "saldo_restante": str(D(entrega.saldo_restante)),
        "estado": "CONFIRMADA",
        "recepcion": "RECIBIDA" if entrega.recibida_en else "PENDIENTE",
        "recibida_en": entrega.recibida_en.isoformat(sep=" ") if entrega.recibida_en else None,
        "recibida_por_nombre": receptor.nombre if receptor else "",
        "es_prueba": bool(entrega.es_prueba),
        "leyenda": "PRUEBA — NO OFICIAL" if entrega.es_prueba else "",
        "texto": entrega.texto or "",
    }
    # Meta opcional para APK futuras (PNG servidor). Las APK actuales usan "texto".
    datos["impresion"] = {
        "modo": "imagen_servidor",
        "ancho_px": 384,
        "url": f"/terminal/entregas/{int(entrega.id)}/imagen",
        "fallback": "texto",
    }
    return datos


def _texto_entrega(sucursal, terminal, cajero, entrega, cuando, prueba, receptor_nombre=""):
    lineas = [
        (sucursal.nombre if sucursal else "SUCURSAL").upper(),
        "ENTREGA DE DINERO",
    ]
    if prueba:
        lineas.append("PRUEBA — NO OFICIAL")
    lineas += [
        cuando.strftime("%d-%m-%Y %I:%M %p"),
        f"Cajero: {cajero}",
    ]
    if receptor_nombre:
        lineas.append(f"Recibe: {receptor_nombre}")
    lineas += [
        f"Sucursal: {sucursal.nombre if sucursal else '?'}",
        f"Terminal: {terminal.serial_sunmi if terminal else '?'}",
        f"Número de entrega: {entrega.id}",
    ]
    if getattr(entrega, "operacion_id", None):
        lineas.append(f"Operación: {entrega.operacion_id}")
    lineas += [
        f"Monto entregado: RD${D(entrega.monto)}",
        f"Saldo anterior: RD${D(entrega.saldo_anterior)}",
        f"Saldo restante: RD${D(entrega.saldo_restante)}",
        "Estado: CONFIRMADA",
        # Compatibilidad con pruebas/APK que buscan el título anterior.
        "COMPROBANTE DE ENTREGA",
    ]
    return "\n".join(lineas)


def _jugadas_ganadoras(ticket):
    return [
        j for j in ticket.jugadas
        if j.evaluada and j.premio is not None and D(j.premio) > 0
    ]


def _etiqueta_pago_ganador(ticket):
    ganadoras = _jugadas_ganadoras(ticket)
    if ganadoras:
        cobradas = sum(1 for j in ganadoras if j.pagada)
        if cobradas == 0:
            return "PENDIENTE"
        if cobradas < len(ganadoras):
            return "PARCIALMENTE PAGADO"
        # Todas las ganadoras confirmadas están cobradas (pueden faltar sorteos).
        return "PAGADO"
    if ticket.estado == "pagado":
        return "PAGADO"
    if ticket.estado == "parcial":
        return "PARCIALMENTE PAGADO"
    return "PENDIENTE"


def _loterias_unicas_ganadoras(ticket):
    nombres = []
    vistos = set()
    for jugada in _jugadas_ganadoras(ticket):
        for sorteo in (jugada.sorteo, jugada.sorteo2):
            if sorteo is None or sorteo.nombre in vistos:
                continue
            vistos.add(sorteo.nombre)
            nombres.append(sorteo.nombre)
    return nombres


def _resumen_pago_ganador(db, ticket):
    premio = D(ticket.premio_total)
    pendiente = _importe_sin_cobrar(ticket)
    pagado = premio - pendiente
    if pagado < 0:
        pagado = D(0)
    pagadores = []
    vistos = set()
    for jugada in _jugadas_ganadoras(ticket):
        if not _premio_ya_cobrado(jugada, ticket):
            continue
        uid = jugada.pagado_por_usuario_id or ticket.pagado_por_usuario_id
        if uid is None or uid in vistos:
            continue
        vistos.add(uid)
        quien = db.get(Usuario, uid)
        if quien is not None:
            pagadores.append(quien.nombre)
    if not pagadores and ticket.pagado_por_usuario_id:
        quien = db.get(Usuario, ticket.pagado_por_usuario_id)
        if quien is not None:
            pagadores.append(quien.nombre)
    horas = [j.pagado_en for j in _jugadas_ganadoras(ticket) if j.pagado_en]
    if ticket.pagado_en:
        horas.append(ticket.pagado_en)
    ultimo = max(horas).isoformat(sep=" ") if horas else None
    return {
        "premio_total": str(premio),
        "importe_pagado": str(pagado),
        "importe_pendiente": str(pendiente),
        "estado_pago": _etiqueta_pago_ganador(ticket),
        "cajero_pago": " · ".join(pagadores),
        "pagado_en": ultimo,
    }


def _filas_ganadores(db, fecha, sorteo_id, sucursal_id, usuario_id, estado, prueba):
    # Incluye "vendido" con premios ya liquidados en alguna lotería (faltan otras).
    q = db.query(Ticket).filter(
        Ticket.es_prueba.is_(prueba),
        Ticket.estado.in_(("ganador", "parcial", "pagado", "vendido")),
    )
    if fecha is not None:
        q = q.filter(Ticket.fecha == fecha)
    if sucursal_id:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id:
        q = q.filter(Ticket.usuario_id == usuario_id)
    if sorteo_id:
        q = q.join(Jugada).filter(
            ((Jugada.sorteo_id == sorteo_id) | (Jugada.sorteo2_id == sorteo_id)),
            Jugada.evaluada.is_(True),
            Jugada.premio > 0,
        )
    vistos = []
    ids = set()
    for ticket in q.order_by(Ticket.id.desc()).all():
        if ticket.id in ids:
            continue
        if not _jugadas_ganadoras(ticket):
            continue
        ids.add(ticket.id)
        vistos.append(ticket)
    filas = []
    for ticket in vistos:
        pago = _resumen_pago_ganador(db, ticket)
        etiqueta = pago["estado_pago"]
        if estado in ("ganador", "pendiente") and etiqueta != "PENDIENTE":
            continue
        if estado == "parcial" and etiqueta != "PARCIALMENTE PAGADO":
            continue
        if estado == "pagado" and etiqueta != "PAGADO":
            continue
        loterias = _loterias_unicas_ganadoras(ticket)
        vendedor = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
        filas.append({
            "id": ticket.id,
            "serial": ticket.serial,
            "loterias": " · ".join(loterias),
            "loterias_lista": loterias,
            "fecha": ticket.fecha.isoformat() if ticket.fecha else None,
            "cajero": vendedor.nombre if vendedor else "",
            "cajero_id": ticket.usuario_id,
            "banca": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "?",
            "sucursal_id": ticket.sucursal_vendedora_id,
            "premio": pago["premio_total"],
            "importe_pagado": pago["importe_pagado"],
            "importe_pendiente": pago["importe_pendiente"],
            "estado": ticket.estado,
            "estado_pago": pago["estado_pago"],
            "cajero_pago": pago["cajero_pago"],
            "pagado_en": pago["pagado_en"],
            "no_oficial": prueba,
            "leyenda": "PRUEBA — NO OFICIAL" if prueba else "",
        })
    return filas


def detalle_ticket_ganador(db, ticket_id):
    """Solo jugadas ganadoras, agrupadas por lotería. Lectura para el panel."""
    ticket = db.get(Ticket, ticket_id)
    if ticket is None:
        raise ErrorServicio(404, "Ticket no encontrado")
    if ticket.estado not in ("ganador", "parcial", "pagado", "vendido"):
        raise ErrorServicio(409, "Este ticket no es un ganador liquidado")
    if ticket.estado == "vendido" and not _jugadas_ganadoras(ticket):
        raise ErrorServicio(409, "Este ticket no es un ganador liquidado")
    pago = _resumen_pago_ganador(db, ticket)
    vendedor = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
    grupos = {}
    for jugada in _jugadas_ganadoras(ticket):
        for sorteo in (jugada.sorteo, jugada.sorteo2):
            if sorteo is None:
                continue
            clave = sorteo.id
            if clave not in grupos:
                oficial = _numero_oficial(db, sorteo.id, jugada.fecha)
                grupos[clave] = {
                    "loteria": sorteo.nombre,
                    "sorteo_id": sorteo.id,
                    "hora_sorteo": sorteo.hora_sorteo.strftime("%H:%M") if sorteo.hora_sorteo else "",
                    "fecha": jugada.fecha.isoformat() if jugada.fecha else None,
                    "resultado_oficial": oficial[0] if oficial else None,
                    "fuente_resultado": oficial[1] if oficial else None,
                    "jugadas": [],
                }
            # Evitar duplicar la misma jugada en Súper Palé (dos sorteos).
            if any(x["jugada_id"] == jugada.id for x in grupos[clave]["jugadas"]):
                continue
            pagador = None
            if jugada.pagado_por_usuario_id:
                pagador = db.get(Usuario, jugada.pagado_por_usuario_id)
            elif ticket.estado == "pagado" and ticket.pagado_por_usuario_id:
                pagador = db.get(Usuario, ticket.pagado_por_usuario_id)
            cobrada = _premio_ya_cobrado(jugada, ticket)
            codigo = jugada.tipo.codigo if jugada.tipo else ""
            grupos[clave]["jugadas"].append({
                "jugada_id": jugada.id,
                "numeros": jugada.numeros,
                "tipo": codigo,
                "tipo_nombre": _NOMBRE_JUGADA.get(codigo, jugada.tipo.nombre if jugada.tipo else "?"),
                "monto": str(D(jugada.monto)),
                "premio": str(D(jugada.premio)),
                "detalle_eval": jugada.detalle_eval,
                "estado_premio": "PAGADO" if cobrada else "PENDIENTE",
                "pagada": cobrada,
                "pagado_en": jugada.pagado_en.isoformat(sep=" ") if jugada.pagado_en else (
                    ticket.pagado_en.isoformat(sep=" ") if cobrada and ticket.pagado_en else None
                ),
                "pagado_por": pagador.nombre if pagador else "",
            })
    # Súper Palé: una jugada aparece en dos loterías; está bien. Para QN/PL una sola.
    # Compactar SP: si una jugada está en dos grupos, dejarla solo en el primero
    # y anotar ambas loterías en la jugada del grupo principal.
    vistos_jugada = {}
    ordenados = []
    for grupo in sorted(grupos.values(), key=lambda g: g["loteria"]):
        propias = []
        for jugada in grupo["jugadas"]:
            jid = jugada["jugada_id"]
            if jid in vistos_jugada:
                vistos_jugada[jid]["loterias"].append(grupo["loteria"])
                continue
            jugada["loterias"] = [grupo["loteria"]]
            vistos_jugada[jid] = jugada
            propias.append(jugada)
        if propias:
            grupo["jugadas"] = propias
            ordenados.append(grupo)
    return {
        "id": ticket.id,
        "serial": ticket.serial,
        "fecha": ticket.fecha.isoformat() if ticket.fecha else None,
        "vendido_en": ticket.vendido_en.isoformat(sep=" ") if ticket.vendido_en else None,
        "cajero": vendedor.nombre if vendedor else "",
        "cajero_id": ticket.usuario_id,
        "banca": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "?",
        "estado": ticket.estado,
        "estado_pago": pago["estado_pago"],
        "premio_total": pago["premio_total"],
        "importe_pagado": pago["importe_pagado"],
        "importe_pendiente": pago["importe_pendiente"],
        "cajero_pago": pago["cajero_pago"],
        "pagado_en": pago["pagado_en"],
        "no_oficial": bool(ticket.es_prueba),
        "leyenda": "PRUEBA — NO OFICIAL" if ticket.es_prueba else "",
        "grupos": ordenados,
    }


def listar_ganadores(db, fecha=None, sorteo_id=None, sucursal_id=None, usuario_id=None, estado=None):
    """Los totales son solo de tickets reales. Las pruebas van en otra lista."""
    filas = _filas_ganadores(db, fecha, sorteo_id, sucursal_id, usuario_id, estado, False)
    premios = sum((D(f["premio"]) for f in filas), D(0))
    pagados = sum((D(f["importe_pagado"]) for f in filas), D(0))
    pendientes = sum((D(f["importe_pendiente"]) for f in filas), D(0))
    pruebas = _filas_ganadores(db, fecha, sorteo_id, sucursal_id, usuario_id, estado, True) if modo_desarrollo() else []
    return {
        "tickets": filas,
        "total_tickets": len(filas),
        "total_premios": str(premios),
        "premios_pagados": str(pagados),
        "premios_pendientes": str(pendientes),
        "prueba": pruebas,
    }


# -------------------------------------------------------------------- saldos
def recargar_saldo(db, sucursal_id, monto, referencia, usuario):
    from . import permisos as perm

    monto = D(monto)
    if monto <= 0:
        raise ErrorServicio(400, "El monto de la recarga debe ser mayor que cero")
    perm.assert_sucursal_permitida(db, usuario, sucursal_id)
    sucursal = db.get(Sucursal, sucursal_id)
    if sucursal is None:
        raise ErrorServicio(404, "La sucursal no existe")
    sucursal.saldo_actual = D(sucursal.saldo_actual) + monto
    mov = MovimientoSaldo(
        sucursal_id=sucursal.id,
        tipo="recarga",
        monto=monto,
        referencia=referencia or "Recarga del consorcio",
        saldo_resultante=sucursal.saldo_actual,
        creado_por=usuario.id,
    )
    db.add(mov)
    auditar(db, "sucursal", sucursal.id, "recarga_saldo", usuario_id=usuario.id,
            detalle={"monto": str(monto), "saldo_resultante": str(sucursal.saldo_actual)})
    db.commit()
    db.refresh(mov)
    return mov


# ---------------------------------------------------------------------- caja
def registrar_caja(db, tipo, monto, concepto, sucursal_id, terminal_id, usuario_id):
    monto = D(monto)
    if monto <= 0:
        raise ErrorServicio(400, "El monto debe ser mayor que cero")
    if tipo not in ("recibir_efectivo", "gasto"):
        raise ErrorServicio(400, "Tipo de movimiento de caja no válido")
    if tipo == "gasto" and not (concepto and concepto.strip()):
        raise ErrorServicio(400, "El gasto requiere un concepto obligatorio")
    tx = TransaccionCaja(
        sucursal_id=sucursal_id,
        terminal_id=terminal_id,
        usuario_id=usuario_id,
        tipo=tipo,
        monto=monto,
        concepto=(concepto or "").strip(),
        fecha=ahora_local().date(),
    )
    db.add(tx)
    sucursal = db.get(Sucursal, sucursal_id)
    if sucursal is not None:
        if tipo == "recibir_efectivo":
            sucursal.saldo_actual = D(sucursal.saldo_actual) + monto
        else:  # gasto
            sucursal.saldo_actual = D(sucursal.saldo_actual) - monto
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo=tipo,
                monto=monto,
                referencia=tx.concepto or tipo,
                saldo_resultante=sucursal.saldo_actual,
                creado_por=usuario_id,
            )
        )
    auditar(db, "caja", tx.id or "nueva", "registro_caja", usuario_id=usuario_id,
            terminal_id=terminal_id,
            detalle={"tipo": tipo, "monto": str(monto), "concepto": tx.concepto})
    db.commit()
    db.refresh(tx)
    return tx


def _suma(db, columna, filtros):
    return D(db.query(func.coalesce(func.sum(columna), 0)).filter(*filtros).scalar())


def entregar_cuadre(db, sucursal_id, terminal_id, usuario_id, fecha=None, efectivo_contado=None,
                    limitar_a_usuario=None):
    """Cuadre del día: ventas − premios pagados − gastos + efectivo recibido.
    La diferencia entre lo contado y lo esperado queda registrada tal cual."""
    fecha = fecha or ahora_local().date()
    q = db.query(Cuadre).filter(Cuadre.fecha == fecha, Cuadre.sucursal_id == sucursal_id)
    q = q.filter(Cuadre.terminal_id == terminal_id) if terminal_id else q.filter(Cuadre.terminal_id.is_(None))
    if q.first() is not None:
        raise ErrorServicio(409, "Ya se entregó el cuadre de esta terminal/sucursal para esa fecha")

    f_ventas = [Ticket.fecha == fecha, Ticket.estado != "anulado", Ticket.es_prueba.is_(False)]
    f_premios = [Ticket.estado == "pagado", func.date(Ticket.pagado_en) == fecha]
    f_caja = [TransaccionCaja.fecha == fecha]
    if terminal_id:
        f_ventas.append(Ticket.terminal_id == terminal_id)
        f_premios.append(Ticket.pagado_por_terminal_id == terminal_id)
        f_caja.append(TransaccionCaja.terminal_id == terminal_id)
    else:
        f_ventas.append(Ticket.sucursal_vendedora_id == sucursal_id)
        f_premios.append(Ticket.pagado_en_sucursal_id == sucursal_id)
        f_caja.append(TransaccionCaja.sucursal_id == sucursal_id)
    if limitar_a_usuario is not None:
        f_ventas.append(Ticket.usuario_id == limitar_a_usuario)
        f_premios.append(Ticket.pagado_por_usuario_id == limitar_a_usuario)
        f_caja.append(TransaccionCaja.usuario_id == limitar_a_usuario)

    ventas = _suma(db, Ticket.total, f_ventas)
    premios = _suma(db, Ticket.premio_total, f_premios)
    gastos = _suma(db, TransaccionCaja.monto, f_caja + [TransaccionCaja.tipo == "gasto"])
    recibidos = _suma(db, TransaccionCaja.monto, f_caja + [TransaccionCaja.tipo == "recibir_efectivo"])
    total_a_entregar = D(ventas - premios - gastos + recibidos)
    diferencia = None
    if efectivo_contado is not None:
        diferencia = D(D(efectivo_contado) - total_a_entregar)

    cuadre = Cuadre(
        sucursal_id=sucursal_id,
        terminal_id=terminal_id,
        fecha=fecha,
        ventas_total=ventas,
        premios_pagados_total=premios,
        gastos_total=gastos,
        efectivo_recibido_total=recibidos,
        total_a_entregar=total_a_entregar,
        efectivo_contado=D(efectivo_contado) if efectivo_contado is not None else None,
        diferencia=diferencia,
        entregado_por=usuario_id,
    )
    db.add(cuadre)
    db.flush()
    db.add(
        TransaccionCaja(
            sucursal_id=sucursal_id,
            terminal_id=terminal_id,
            usuario_id=usuario_id,
            tipo="entrega_cuadre",
            monto=total_a_entregar,
            concepto="Entrega de cuadre",
            fecha=fecha,
        )
    )
    sucursal = db.get(Sucursal, sucursal_id)
    if sucursal is not None:
        sucursal.saldo_actual = D(sucursal.saldo_actual) - D(total_a_entregar)
        db.add(
            MovimientoSaldo(
                sucursal_id=sucursal.id,
                tipo="entrega_cuadre",
                monto=abs(D(total_a_entregar)),
                referencia=f"Cuadre {fecha}",
                saldo_resultante=sucursal.saldo_actual,
                creado_por=usuario_id,
            )
        )
    auditar(db, "cuadre", cuadre.id, "entrega_cuadre", usuario_id=usuario_id,
            terminal_id=terminal_id,
            detalle={"fecha": str(fecha), "total_a_entregar": str(total_a_entregar),
                     "diferencia": str(diferencia) if diferencia is not None else None})
    db.commit()
    db.refresh(cuadre)
    return cuadre


def consolidado_cajas(db, sucursal_id):
    """Suma informativa de los cajones. No se escribe en la caja de la sucursal."""
    cajeras = (
        db.query(Usuario)
        .filter(Usuario.sucursal_id == sucursal_id, Usuario.rol == "operador")
        .all()
    )
    real = sum((D(u.saldo_caja or 0) for u in cajeras), D(0))
    prueba = sum((D(u.saldo_caja_prueba or 0) for u in cajeras), D(0))
    return {
        "cajeras": len(cajeras),
        "cajas_reales": str(real),
        "cajas_prueba": str(prueba),
        "informativo": True,
        "incluido_en_caja_general": False,
    }


def cuadre_a_dict(c):
    return {
        "id": c.id,
        "sucursal_id": c.sucursal_id,
        "terminal_id": c.terminal_id,
        "fecha": c.fecha.isoformat(),
        "ventas_total": str(D(c.ventas_total)),
        "premios_pagados_total": str(D(c.premios_pagados_total)),
        "gastos_total": str(D(c.gastos_total)),
        "efectivo_recibido_total": str(D(c.efectivo_recibido_total)),
        "total_a_entregar": str(D(c.total_a_entregar)),
        "efectivo_contado": str(D(c.efectivo_contado)) if c.efectivo_contado is not None else None,
        "diferencia": str(D(c.diferencia)) if c.diferencia is not None else None,
    }


# ------------------------------------------------------------------ reportes
def _tickets_rango(db, desde, hasta, sucursal_id=None, usuario_id=None, es_prueba=False):
    q = db.query(Ticket).filter(
        Ticket.fecha >= desde, Ticket.fecha <= hasta, Ticket.es_prueba.is_(bool(es_prueba)),
    )
    if sucursal_id:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    return q.order_by(Ticket.id).all()


def _ticket_resumen(db, t, detalle_premios=False):
    fila = {
        "id": t.id,
        "serial": t.serial,
        "banca": t.sucursal_vendedora.nombre if t.sucursal_vendedora else "?",
        "fecha": t.fecha.isoformat(),
        "total": str(D(t.total)),
        "estado": t.estado,
        "premio_total": str(D(t.premio_total)),
        "pago": ticket_a_dict(db, t).get("pago"),
        "cajero_id": t.usuario_id,
    }
    if detalle_premios:
        vista = _vista_pago(db, t)
        fila["premios_por_pagar"] = vista.get("premios_por_pagar") or []
        fila["premios_pagados"] = vista.get("premios_pagados") or []
        fila["sorteos_pendientes"] = vista.get("sorteos_pendientes") or []
        fila["premio_pendiente"] = vista.get("premio_pendiente")
        fila["premio_pagado"] = vista.get("premio_pagado")
        fila["importe_a_cobrar"] = vista.get("importe_a_cobrar")
        fila["puede_pagar"] = bool(vista.get("puede_pagar"))
        # Resumen corto para lista SUNMI (solo premios confirmados / disponibles).
        lineas = []
        for p in fila["premios_por_pagar"]:
            lineas.append({
                "loteria": p.get("loteria"),
                "numeros": p.get("numeros"),
                "premio": p.get("premio"),
                "estado": "PENDIENTE",
            })
        for p in fila["premios_pagados"]:
            lineas.append({
                "loteria": p.get("loteria"),
                "numeros": p.get("numeros"),
                "premio": p.get("premio"),
                "estado": "PAGADO",
            })
        fila["lineas_premio"] = lineas
    return fila


def reporte_ventas(db, desde, hasta, usuario_id=None, sucursal_id=None, limite=500):
    """Todas las ventas del rango con el usuario que vendió cada ticket
    (la vista del consorcio para ver todo lo que vendió cada cajera).
    El total vendido excluye los anulados: ese dinero volvió al cliente."""
    q = db.query(Ticket).filter(Ticket.fecha >= desde, Ticket.fecha <= hasta)
    if usuario_id:
        q = q.filter(Ticket.usuario_id == usuario_id)
    if sucursal_id:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    tickets = q.order_by(Ticket.id.desc()).limit(min(limite, 1000)).all()
    nombres = {}
    filas = []
    total_vendido = D(0)
    total_premios = D(0)
    for t in tickets:
        if t.usuario_id not in nombres:
            u = db.get(Usuario, t.usuario_id) if t.usuario_id else None
            nombres[t.usuario_id] = (u.nombre, u.usuario) if u else ("—", "—")
        nombre, login = nombres[t.usuario_id]
        fila = _ticket_resumen(db, t)
        fila["operador"] = nombre
        fila["operador_usuario"] = login
        fila["es_prueba"] = bool(t.es_prueba)
        fila["vendido_en"] = t.vendido_en.isoformat(sep=" ") if t.vendido_en else None
        filas.append(fila)
        if t.estado != "anulado":
            total_vendido += D(t.total)
        if t.estado in ("ganador", "pagado"):
            total_premios += D(t.premio_total)
    return {
        "desde": desde.isoformat(), "hasta": hasta.isoformat(),
        "tickets": filas, "total_tickets": len(filas),
        "total_vendido": str(total_vendido), "total_premios": str(total_premios),
        "modo_desarrollo": modo_desarrollo(),
        "aviso": "MODO DESARROLLO — DATOS DE PRUEBA" if modo_desarrollo() else "",
    }


def _loterias_ticket(ticket):
    nombres = []
    vistos = set()
    for j in ticket.jugadas or []:
        for s in (j.sorteo, j.sorteo2):
            if s is None or s.nombre in vistos:
                continue
            vistos.add(s.nombre)
            nombres.append(s.nombre)
    return nombres


def listar_tickets_panel(
    db,
    desde=None,
    hasta=None,
    sucursal_id=None,
    usuario_id=None,
    estado=None,
    ticket_id=None,
    pagina=1,
    por_pagina=50,
):
    """Lista administrativa de tickets. Más recientes primero. No borra nada."""
    pagina = max(1, int(pagina or 1))
    por_pagina = min(max(1, int(por_pagina or 50)), 100)
    q = db.query(Ticket)
    if ticket_id is not None and str(ticket_id).strip() != "":
        if not str(ticket_id).isdigit():
            raise ErrorServicio(400, "El número de ticket no es válido")
        q = q.filter(Ticket.id == int(ticket_id))
    else:
        if desde is not None:
            q = q.filter(Ticket.fecha >= desde)
        if hasta is not None:
            q = q.filter(Ticket.fecha <= hasta)
    if sucursal_id:
        q = q.filter(Ticket.sucursal_vendedora_id == int(sucursal_id))
    if usuario_id:
        q = q.filter(Ticket.usuario_id == int(usuario_id))
    if estado:
        clave = str(estado).strip().lower()
        if clave not in ("", "todos", "todas"):
            q = q.filter(Ticket.estado == clave)
    total = q.count()
    tickets = (
        q.order_by(Ticket.id.desc())
        .offset((pagina - 1) * por_pagina)
        .limit(por_pagina)
        .all()
    )
    filas = []
    for t in tickets:
        vendedor = db.get(Usuario, t.usuario_id) if t.usuario_id else None
        filas.append({
            "id": t.id,
            "serial": t.serial,
            "vendido_en": t.vendido_en.isoformat(sep=" ") if t.vendido_en else None,
            "fecha": t.fecha.isoformat() if t.fecha else None,
            "cajera": vendedor.nombre if vendedor else "—",
            "cajera_usuario": vendedor.usuario if vendedor else "—",
            "usuario_id": t.usuario_id,
            "sucursal_id": t.sucursal_vendedora_id,
            "sucursal": t.sucursal_vendedora.nombre if t.sucursal_vendedora else "—",
            "sucursal_codigo": t.sucursal_vendedora.codigo if t.sucursal_vendedora else "—",
            "loterias": _loterias_ticket(t),
            "total": str(D(t.total)),
            "estado": t.estado,
            "premio_total": str(D(t.premio_total)),
            "es_prueba": bool(t.es_prueba),
            "puede_anular": (
                t.estado in _ESTADOS_ANULABLES_ADMIN
                and not any(j.pagada for j in (t.jugadas or []))
            ),
        })
    paginas = max(1, (total + por_pagina - 1) // por_pagina) if total else 1
    return {
        "tickets": filas,
        "total": total,
        "pagina": pagina,
        "por_pagina": por_pagina,
        "paginas": paginas,
        "modo_desarrollo": modo_desarrollo(),
    }


_ESTADOS_REPORTE_TICKETS = (
    "vendido", "ganador", "parcial", "pagado", "anulado", "no_ganador", "vencido",
)
_ETIQUETA_ESTADO_TICKET = {
    "vendido": "Válidos",
    "ganador": "Ganadores",
    "parcial": "Parcialmente pagados",
    "pagado": "Pagados",
    "anulado": "Anulados",
    "no_ganador": "No ganadores",
    "vencido": "Vencidos",
}
_ORDEN_GRUPO_TICKET = (
    "vendido", "ganador", "parcial", "pagado", "no_ganador", "vencido", "anulado",
)
_ORDENES_REPORTE_TICKET = ("numero", "fecha", "banca", "monto", "estado")


def _hhmm(valor, defecto):
    texto = str(valor or "").strip()
    if not texto:
        return defecto
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(texto, fmt).time().replace(second=0, microsecond=0)
        except ValueError:
            continue
    raise ErrorServicio(400, "Hora inválida: use HH:MM")


def _nombre_usuario(db, usuario_id):
    if not usuario_id:
        return ""
    quien = db.get(Usuario, usuario_id)
    return quien.nombre if quien else ""


def _pagos_reporte(db, ticket):
    """Historial de cobros. Varios pagos parciales quedan en filas distintas."""
    grupos = {}
    orden = []
    for jugada in ticket.jugadas or []:
        if not _premio_ya_cobrado(jugada, ticket):
            continue
        monto = D(jugada.premio or 0)
        if monto <= 0:
            continue
        uid = jugada.pagado_por_usuario_id or ticket.pagado_por_usuario_id
        cuando = jugada.pagado_en or ticket.pagado_en
        op = jugada.pago_operacion_id or ticket.pago_operacion_id or f"ticket-{ticket.id}"
        clave = (op, uid, cuando)
        if clave not in grupos:
            grupos[clave] = {
                "usuario": _nombre_usuario(db, uid),
                "usuario_id": uid,
                "fecha": cuando.isoformat(sep=" ") if cuando else "",
                "monto": D(0),
                "operacion_id": op,
            }
            orden.append(clave)
        grupos[clave]["monto"] += monto
    pagos = []
    for clave in orden:
        fila = grupos[clave]
        fila["monto"] = str(fila["monto"])
        pagos.append(fila)
    return pagos


def _fila_reporte_ticket(db, ticket):
    vendedor = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
    pagos = _pagos_reporte(db, ticket)
    premio = D(ticket.premio_total or 0)
    pagado = sum((D(p["monto"]) for p in pagos), D(0))
    nombres = []
    for pago in pagos:
        if pago["usuario"] and pago["usuario"] not in nombres:
            nombres.append(pago["usuario"])
    fechas = [p["fecha"] for p in pagos if p["fecha"]]
    anulado = ticket.estado == "anulado" or ticket.anulado_en is not None
    return {
        "id": ticket.id,
        "serial": ticket.serial,
        "vendido_en": ticket.vendido_en.isoformat(sep=" ") if ticket.vendido_en else "",
        "fecha": ticket.fecha.isoformat() if ticket.fecha else "",
        "cajera": ((vendedor.nombre or "").strip() if vendedor else "") or "Cajero sin registrar",
        "cajera_usuario": vendedor.usuario if vendedor else "",
        "usuario_id": ticket.usuario_id,
        "sucursal_id": ticket.sucursal_vendedora_id,
        "sucursal": ticket.sucursal_vendedora.nombre if ticket.sucursal_vendedora else "",
        "sucursal_codigo": ticket.sucursal_vendedora.codigo if ticket.sucursal_vendedora else "",
        "total": str(D(ticket.total)),
        "premio_total": str(premio),
        "importe_pagado": str(pagado),
        "estado": ticket.estado,
        "etiqueta_estado": _ETIQUETA_ESTADO_TICKET.get(ticket.estado, (ticket.estado or "").upper()),
        "usuario_pago": " · ".join(nombres),
        "fecha_pago": max(fechas) if fechas else "",
        "usuario_anulo": _nombre_usuario(db, ticket.anulado_por) if anulado else "",
        "fecha_anulacion": (
            ticket.anulado_en.isoformat(sep=" ") if anulado and ticket.anulado_en else ""
        ),
        "pagos": pagos,
        "es_prueba": bool(ticket.es_prueba),
    }


def _clave_orden_ticket(fila, orden):
    if orden == "fecha":
        return (fila["vendido_en"] or "", fila["id"])
    if orden == "banca":
        return (fila["sucursal_codigo"] or "", fila["sucursal"] or "", fila["id"])
    if orden == "monto":
        return (-D(fila["total"]), fila["id"])
    if orden == "estado":
        try:
            grupo = _ORDEN_GRUPO_TICKET.index(fila["estado"])
        except ValueError:
            grupo = 99
        return (grupo, fila["id"])
    return (fila["id"],)


def reporte_tickets(
    db, admin, desde, hasta, sucursal_id=None, usuario_id=None,
    estado=None, ticket_id=None, grupo_id=None, hora_desde=None,
    hora_hasta=None, sorteo_id=None, ruta_id=None, orden=None,
):
    """Consulta de tickets. Respeta el alcance y no modifica ventas ni recibos."""
    from . import permisos as perm

    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    h_desde = _hhmm(hora_desde, time(0, 0))
    h_hasta = _hhmm(hora_hasta, time(23, 59))
    if h_hasta < h_desde:
        raise ErrorServicio(400, "La hora hasta no puede ser anterior a la hora desde")
    sid = perm.resolver_filtro_sucursal(db, admin, sucursal_id)
    uid = int(usuario_id) if usuario_id not in (None, "", 0) else None
    if uid is not None:
        cajero = db.get(Usuario, uid)
        perm.assert_usuario_en_alcance(db, admin, cajero)
        if cajero.rol != "operador":
            raise ErrorServicio(400, "El filtro de cajero solo acepta un operador")
        if sid is not None and cajero.sucursal_id != sid:
            raise ErrorServicio(400, "El cajero no pertenece a la banca seleccionada")
    clave = (estado or "").strip().lower()
    if clave in ("todos", "todas", "*"):
        clave = ""
    if clave and clave not in _ESTADOS_REPORTE_TICKETS:
        raise ErrorServicio(400, "Estado no reconocido")
    tid = None
    if ticket_id not in (None, ""):
        if not str(ticket_id).strip().isdigit():
            raise ErrorServicio(400, "El número de ticket no es válido")
        tid = int(str(ticket_id).strip())
    gid = (grupo_id or "").strip().lower() or None
    if gid in ("todos", "todas", "*"):
        gid = None
    if gid is not None and gid != GRUPO_PRINCIPAL_ID:
        raise ErrorServicio(400, "Grupo no reconocido")
    rid = (ruta_id or "").strip().lower() or None
    if rid in ("todos", "todas", "*"):
        rid = None
    if rid is not None:
        raise ErrorServicio(400, "No hay rutas configuradas en este entorno")
    orden_clave = (orden or "numero").strip().lower() or "numero"
    if orden_clave not in _ORDENES_REPORTE_TICKET:
        raise ErrorServicio(400, "Orden no reconocido")
    sorteo = None
    if sorteo_id not in (None, "", 0):
        sorteo = db.get(Sorteo, int(sorteo_id))
        if sorteo is None:
            raise ErrorServicio(400, "Lotería no reconocida")

    q = db.query(Ticket).filter(Ticket.fecha >= desde, Ticket.fecha <= hasta)
    if sid is not None:
        q = q.filter(Ticket.sucursal_vendedora_id == sid)
    elif gid is not None:
        permitidas = perm.filtrar_query_sucursal(db.query(Sucursal), Sucursal.id, db, admin).all()
        ids = [s.id for s in permitidas if _grupo_de_sucursal(s)[0] == gid]
        q = q.filter(Ticket.sucursal_vendedora_id.in_(ids or [-1]))
    if uid is not None:
        q = q.filter(Ticket.usuario_id == uid)
    if clave:
        q = q.filter(Ticket.estado == clave)
    if tid is not None:
        q = q.filter(Ticket.id == tid)
    if sorteo is not None:
        q = q.filter(Ticket.id.in_(
            db.query(Jugada.ticket_id).filter(or_(
                Jugada.sorteo_id == sorteo.id,
                Jugada.sorteo2_id == sorteo.id,
            ))
        ))
    dia_completo = h_desde == time(0, 0) and h_hasta == time(23, 59)
    if not dia_completo:
        minuto = extract("hour", Ticket.vendido_en) * 60 + extract("minute", Ticket.vendido_en)
        q = q.filter(
            Ticket.vendido_en.isnot(None),
            minuto >= h_desde.hour * 60 + h_desde.minute,
            minuto <= h_hasta.hour * 60 + h_hasta.minute,
        )
    total = q.count()
    tope = 5000
    recortados = (
        q.with_entities(Ticket.id).order_by(Ticket.id.desc()).limit(tope).all()
    )
    ids = [fila[0] for fila in recortados]
    tickets = db.query(Ticket).filter(Ticket.id.in_(ids)).all() if ids else []
    filas = [_fila_reporte_ticket(db, t) for t in tickets]
    agrupar = not clave
    if agrupar:
        def _orden_grupo(fila):
            try:
                grupo = _ORDEN_GRUPO_TICKET.index(fila["estado"])
            except ValueError:
                grupo = 99
            return (grupo, _clave_orden_ticket(fila, orden_clave))
        filas.sort(key=_orden_grupo)
    else:
        filas.sort(key=lambda fila: _clave_orden_ticket(fila, orden_clave))
    grupos = []
    if agrupar:
        por_estado = {}
        for fila in filas:
            por_estado.setdefault(fila["estado"], []).append(fila)
        for estado_fila in _ORDEN_GRUPO_TICKET:
            items = por_estado.get(estado_fila) or []
            if not items:
                continue
            grupos.append({
                "estado": estado_fila,
                "etiqueta": _ETIQUETA_ESTADO_TICKET.get(estado_fila, estado_fila),
                "cantidad": len(items),
            })
    suma = D(0)
    suma_premio = D(0)
    for f in filas:
        suma += D(f["total"])
        suma_premio += D(f["premio_total"] or 0)
    banca = None
    if sid is not None:
        suc = db.get(Sucursal, sid)
        banca = f"{suc.codigo} — {suc.nombre}" if suc else str(sid)
    cajero_txt = None
    if uid is not None:
        caj = db.get(Usuario, uid)
        cajero_txt = caj.nombre if caj else str(uid)
    ahora = ahora_local()
    return {
        "empresa": "BANCA MODERNA",
        "titulo": "REPORTE DE TICKETS",
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "impreso": ahora.strftime("%d/%m/%Y %I:%M %p"),
        "filtros": {
            "sucursal_id": sid,
            "banca": banca or "TODAS LAS BANCAS",
            "grupo_id": gid,
            "grupo": GRUPO_PRINCIPAL_NOMBRE if gid else "TODOS LOS GRUPOS",
            "usuario_id": uid,
            "cajero": cajero_txt or "TODOS LOS CAJEROS",
            "estado": clave or "todos",
            "ticket_id": tid,
            "hora_desde": h_desde.strftime("%H:%M"),
            "hora_hasta": h_hasta.strftime("%H:%M"),
            "sorteo_id": sorteo.id if sorteo else None,
            "loteria": sorteo.nombre if sorteo else "TODAS LAS LOTERÍAS",
            "ruta": "TODAS LAS RUTAS",
            "orden": orden_clave,
        },
        "agrupar_estado": agrupar,
        "grupos": grupos,
        "tickets": filas,
        "total": total,
        "mostrados": len(filas),
        "recorte": total > len(filas),
        "suma": str(suma),
        "suma_premio": str(suma_premio),
        "ledger": "prueba" if modo_desarrollo() else "reales",
    }


def consulta_ticket_reporte(db, admin, ticket_id):
    """Detalle de jugadas para el reporte. No paga, no anula y no arma el recibo."""
    from . import permisos as perm

    ticket = db.get(Ticket, int(ticket_id))
    perm.assert_ticket_en_alcance(db, admin, ticket)
    fila = _fila_reporte_ticket(db, ticket)
    jugadas = []
    for jugada in ticket.jugadas or []:
        loterias = [jugada.sorteo.nombre] if jugada.sorteo else []
        if jugada.sorteo2 is not None:
            loterias.append(jugada.sorteo2.nombre)
        cobrada = _premio_ya_cobrado(jugada, ticket)
        uid = jugada.pagado_por_usuario_id or (ticket.pagado_por_usuario_id if cobrada else None)
        cuando = jugada.pagado_en or (ticket.pagado_en if cobrada else None)
        codigo = jugada.tipo.codigo if jugada.tipo else ""
        sorteos = []
        for sorteo in (jugada.sorteo, jugada.sorteo2):
            if sorteo is None:
                continue
            horario = ""
            if sorteo.hora_sorteo is not None:
                horario = sorteo.hora_sorteo.strftime("%I:%M %p")
                if horario.startswith("0"):
                    horario = horario[1:]
            sorteos.append({"nombre": sorteo.nombre, "horario": horario})
        jugadas.append({
            "tipo": codigo,
            "tipo_nombre": _NOMBRE_JUGADA.get(codigo, jugada.tipo.nombre if jugada.tipo else ""),
            "numeros": jugada.numeros,
            "loterias": loterias,
            "sorteos": sorteos,
            "monto": str(D(jugada.monto)),
            "evaluada": bool(jugada.evaluada),
            "premio": str(D(jugada.premio or 0)) if jugada.premio is not None else None,
            "pagada": cobrada,
            "pagado_en": cuando.isoformat(sep=" ") if cuando else "",
            "pagado_por": _nombre_usuario(db, uid),
        })
    grupos = []
    indice = {}
    for jugada in jugadas:
        clave = tuple((s["nombre"], s["horario"]) for s in jugada["sorteos"])
        if clave not in indice:
            bloque = {"sorteos": jugada["sorteos"], "jugadas": []}
            indice[clave] = bloque
            grupos.append(bloque)
        indice[clave]["jugadas"].append(jugada)
    premio = D(fila["premio_total"] or 0)
    pagado = D(fila["importe_pagado"] or 0)
    pendiente = premio - pagado
    if pendiente < 0:
        pendiente = D(0)
    return {
        "id": ticket.id,
        "serial": ticket.serial,
        "banca": f"{fila['sucursal_codigo']} {fila['sucursal']}".strip(),
        "banca_codigo": fila["sucursal_codigo"],
        "banca_nombre": fila["sucursal"],
        "fecha_hora": fila["vendido_en"],
        "cajero": fila["cajera"],
        "estado": ticket.estado,
        "etiqueta_estado": fila["etiqueta_estado"],
        "total": fila["total"],
        "premio_ganado": str(premio),
        "importe_pagado": str(pagado),
        "importe_pendiente": str(pendiente),
        "pagos": fila["pagos"],
        "usuario_anulo": fila["usuario_anulo"],
        "fecha_anulacion": fila["fecha_anulacion"],
        "anulado_motivo": ticket.anulado_motivo or "",
        "usuario_pago": fila["usuario_pago"],
        "fecha_pago": fila["fecha_pago"],
        "jugadas": jugadas,
        "grupos": grupos,
        "empresa": "BANCA MODERNA",
    }


_NOMBRE_JUGADA = {"QN": "QUINIELA", "PL": "PALÉ", "SP": "SÚPER PALÉ", "TR": "TRIPLETA"}


def _jugadas_de_operacion(ticket, operacion_id=None):
    """Premios cobrados de una operación; si no se indica, la más reciente."""
    cobradas = [j for j in ticket.jugadas if _premio_ya_cobrado(j, ticket)]
    if not cobradas:
        return [], None
    if operacion_id:
        op = str(operacion_id).strip()[:40]
        filtradas = [j for j in cobradas if (j.pago_operacion_id or "") == op]
        return filtradas, op
    # Última operación por pagado_en (reimpresión sin repetir cobro).
    con_op = [j for j in cobradas if j.pago_operacion_id]
    if not con_op:
        return cobradas, ticket.pago_operacion_id or str(ticket.id)
    mejor_op = None
    mejor_ts = None
    for j in con_op:
        ts = j.pagado_en
        if ts is None:
            continue
        if mejor_ts is None or ts > mejor_ts:
            mejor_ts = ts
            mejor_op = j.pago_operacion_id
    if mejor_op is None:
        mejor_op = con_op[-1].pago_operacion_id
    return [j for j in cobradas if j.pago_operacion_id == mejor_op], mejor_op


def _datos_comprobante_premio(db, ticket, operacion_id=None):
    """Datos del recibo de una operación de pago. No cobra ni altera premios."""
    ganadoras, op = _jugadas_de_operacion(ticket, operacion_id=operacion_id)
    if not ganadoras:
        return None
    sucursal = ticket.sucursal_pago or ticket.sucursal_vendedora
    cajero = db.get(Usuario, ticket.pagado_por_usuario_id) if ticket.pagado_por_usuario_id else None
    if cajero is None:
        for jugada in ganadoras:
            if jugada.pagado_por_usuario_id:
                cajero = db.get(Usuario, jugada.pagado_por_usuario_id)
                break
    total = D(0)
    filas = []
    for jugada in ganadoras:
        loterias = [jugada.sorteo.nombre] if jugada.sorteo else []
        if jugada.sorteo2 is not None:
            loterias.append(jugada.sorteo2.nombre)
        premio = D(jugada.premio)
        total += premio
        codigo = (jugada.tipo.codigo if jugada.tipo else "") or ""
        codigo = str(codigo).upper()
        filas.append({
            "tipo": codigo,
            "tipo_nombre": _NOMBRE_JUGADA.get(codigo, jugada.tipo.nombre if jugada.tipo else ""),
            "numeros": jugada.numeros,
            "premio": str(premio),
            "loterias": loterias,
        })
    parcial = ticket.estado != "pagado"
    if parcial:
        if any(not j.evaluada for j in ticket.jugadas):
            nota = "PAGO PARCIAL — QUEDAN SORTEOS PENDIENTES"
        else:
            nota = "PAGO PARCIAL — QUEDA PREMIO PENDIENTE"
    else:
        nota = ""
    fecha_hora = ""
    if any(j.pagado_en for j in ganadoras):
        fecha_hora = max(j.pagado_en for j in ganadoras if j.pagado_en).strftime("%d-%m-%Y %I:%M %p")
    elif ticket.pagado_en:
        fecha_hora = ticket.pagado_en.strftime("%d-%m-%Y %I:%M %p")
    op_id = op or ticket.pago_operacion_id or str(ticket.id)
    return {
        "banca": (sucursal.nombre if sucursal else "BANCA MODERNA") or "BANCA MODERNA",
        "ticket_id": ticket.id,
        "serial": ticket.serial or "",
        "cajero": cajero.nombre if cajero else "",
        "operacion_id": op_id,
        "fecha_hora": fecha_hora,
        "jugadas": filas,
        "total": str(total),
        "parcial": parcial,
        "nota_parcial": nota,
        "es_prueba": bool(ticket.es_prueba),
    }


def comprobante_premio(db, ticket, operacion_id=None):
    """Recibo 58 mm solo de los premios de esa operación. Reimprimir no cobra."""
    datos = _datos_comprobante_premio(db, ticket, operacion_id=operacion_id)
    if not datos:
        return ""
    lineas = [
        # Marca de sistema (compatibilidad con comprobantes/APK anteriores).
        "BANCA MODERNA",
        str(datos["banca"]).upper(),
        "PAGO DE PREMIOS",
        # Compatibilidad con pruebas/APK que buscan el título anterior.
        "RECIBO DE PAGO",
    ]
    if datos["es_prueba"]:
        lineas.append("PRUEBA — NO OFICIAL")
    lineas.append(f"Fecha y hora: {datos['fecha_hora']}")
    lineas.append(f"Ticket: {datos['ticket_id']}")
    if datos.get("serial"):
        lineas.append(f"S/N: {datos['serial']}")
    lineas.append(f"Cajero: {datos['cajero']}")
    # Agrupar por lotería para lectura clara (solo jugadas de esta operación).
    por_lot = {}
    orden = []
    for fila in datos["jugadas"]:
        clave = " · ".join(fila["loterias"]) if fila["loterias"] else "LOTERÍA"
        if clave not in por_lot:
            por_lot[clave] = []
            orden.append(clave)
        por_lot[clave].append(fila)
    for clave in orden:
        lineas.append(f"Lotería: {clave}")
        for fila in por_lot[clave]:
            tipo = fila.get("tipo") or ""
            lineas.append(f"Tipo: {tipo}" if tipo else "Tipo: —")
            lineas.append(f"Número ganador: {fila['numeros']}")
            lineas.append(f"Premio: RD${D(fila['premio'])}")
    if datos["parcial"] and datos["nota_parcial"]:
        lineas.append(datos["nota_parcial"])
    lineas.extend([
        f"TOTAL PAGADO: RD${D(datos['total'])}",
        f"PREMIO PAGADO: RD${D(datos['total'])}",
        f"Operación: {datos['operacion_id']}",
        "ESTADO: PAGADO",
        "GRACIAS POR SU VISITA",
    ])
    return "\n".join(lineas)


def periodo_quincena(anio, mes, cual):
    """Quincena 1: día 1 al 15. Quincena 2: día 16 al último día del mes."""
    if cual == 1:
        return datetime(anio, mes, 1).date(), datetime(anio, mes, 15).date()
    ultimo = calendar.monthrange(anio, mes)[1]
    return datetime(anio, mes, 16).date(), datetime(anio, mes, ultimo).date()


def _pct_texto(valor):
    texto = f"{D(valor):.2f}"
    if texto.endswith(".00"):
        return texto[:-3]
    if texto.endswith("0"):
        return texto[:-1]
    return texto


def _porcentaje_vigente(db, usuario_id, momento):
    fila = (
        db.query(ComisionCajera)
        .filter(ComisionCajera.usuario_id == usuario_id, ComisionCajera.vigente_desde <= momento)
        .order_by(ComisionCajera.vigente_desde.desc(), ComisionCajera.id.desc())
        .first()
    )
    return D(fila.porcentaje) if fila is not None else D(0)


def comision_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    admin = db.get(Usuario, fila.autorizado_por)
    return {
        "id": fila.id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "porcentaje": _pct_texto(fila.porcentaje),
        "porcentaje_anterior": None if fila.porcentaje_anterior is None else _pct_texto(fila.porcentaje_anterior),
        "vigente_desde": fila.vigente_desde.isoformat(sep=" "),
        "autorizado_por": fila.autorizado_por,
        "administrador": admin.nombre if admin else "",
        "creado_en": fila.creado_en.isoformat(sep=" ") if fila.creado_en else None,
    }


def _momento_aplicacion_desde_ciclo(db, cajera, prueba=False):
    """Inicio del ciclo abierto para autorizar % sobre ventas ya hechas sin inventar %.

    Con cierre: usa cerrado_en (las ventas del ciclo nuevo tienen vendido_en > ese momento).
    Sin cierre: usa el momento de la primera venta del bucket (origen del ciclo).
    """
    inicio = _inicio_ciclo_perfil(db, cajera, bool(prueba))
    if inicio is not None:
        return inicio
    q = (
        db.query(Ticket)
        .filter(Ticket.usuario_id == cajera.id, Ticket.es_prueba.is_(bool(prueba)))
        .order_by(Ticket.id.asc())
    )
    momentos = []
    for ticket in q.all():
        momentos.append(ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time()))
    if momentos:
        return min(momentos)
    return ahora_local()


def _pct_si_hubiera_fila(db, usuario_id, momento, pct_prop, vigente_prop):
    """Simula % vigente si existiera una fila (pct_prop, vigente_prop) sin escribir en BD."""
    actual = (
        db.query(ComisionCajera)
        .filter(ComisionCajera.usuario_id == usuario_id, ComisionCajera.vigente_desde <= momento)
        .order_by(ComisionCajera.vigente_desde.desc(), ComisionCajera.id.desc())
        .first()
    )
    if vigente_prop <= momento:
        if actual is None:
            return D(pct_prop)
        if vigente_prop > actual.vigente_desde:
            return D(pct_prop)
        if vigente_prop == actual.vigente_desde:
            # La fila nueva tendría id mayor → gana.
            return D(pct_prop)
        return D(actual.porcentaje)
    return D(actual.porcentaje) if actual is not None else D(0)


def preview_aplicar_comision_ciclo(db, admin, usuario_id, porcentaje):
    """Vista previa del balance si se autoriza aplicar % desde inicio del ciclo. Solo lectura."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede consultar la vista previa")
    pct = D(porcentaje)
    if pct < 0 or pct > 100:
        raise ErrorServicio(400, "El porcentaje debe estar entre 0 y 100")
    cajera = db.get(Usuario, usuario_id)
    if cajera is None or cajera.rol != "operador" or not cajera.activo or not cajera.sucursal_id:
        raise ErrorServicio(400, "Seleccione una cajera activa")
    perm.assert_usuario_en_alcance(db, admin, cajera)
    prueba = bool(modo_desarrollo())
    actual = saldo_comision_cajera(db, cajera, prueba=prueba)
    vigente = _momento_aplicacion_desde_ciclo(db, cajera, prueba)
    inicio = _inicio_ciclo_perfil(db, cajera, prueba)
    q = db.query(Ticket).filter(
        Ticket.usuario_id == cajera.id,
        Ticket.es_prueba.is_(prueba),
        Ticket.sucursal_vendedora_id == cajera.sucursal_id,
    )
    if inicio is not None:
        q = q.filter(
            or_(
                Ticket.vendido_en > inicio,
                and_(Ticket.vendido_en.is_(None), Ticket.fecha > inicio.date()),
            )
        )
    ventas = D(0)
    sin_pct = D(0)
    comision_proj = D(0)
    tickets_validos = 0
    tickets_anulados = 0
    for ticket in q.all():
        if ticket.estado == "anulado":
            tickets_anulados += 1
            continue
        tickets_validos += 1
        total = D(ticket.total)
        ventas += total
        momento = ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time())
        pct_hoy = _porcentaje_vigente(db, cajera.id, momento)
        if pct_hoy == 0:
            sin_pct += total
        comision_proj += D(total * _pct_si_hubiera_fila(db, cajera.id, momento, pct, vigente) / D(100))
    pagada = _total_pagos_comision(db, cajera.id, prueba, desde_momento=inicio)
    pendiente_proj = D(max(D(0), comision_proj - pagada))
    ya_cubierto = (
        db.query(ComisionCajera)
        .filter(
            ComisionCajera.usuario_id == cajera.id,
            ComisionCajera.porcentaje == pct,
            ComisionCajera.vigente_desde <= vigente,
        )
        .first()
        is not None
    )
    return {
        "usuario_id": cajera.id,
        "cajera": cajera.nombre,
        "usuario": cajera.usuario,
        "sucursal_id": cajera.sucursal_id,
        "porcentaje_propuesto": _pct_texto(pct),
        "aplicar_desde": vigente.isoformat(sep=" "),
        "ciclo_desde": inicio.isoformat(sep=" ") if inicio else None,
        "tickets_validos": tickets_validos,
        "tickets_anulados": tickets_anulados,
        "ventas_validas": str(D(ventas)),
        "ventas_sin_porcentaje": str(D(sin_pct)),
        "balance_actual": actual["comision_pendiente"],
        "comision_pagada": str(pagada),
        "comision_proyectada": str(D(comision_proj)),
        "balance_proyectado": str(pendiente_proj),
        "ya_aplicado_mismo_pct": ya_cubierto,
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
        "requiere_confirmacion": True,
        "nota": (
            "Vista previa. No modifica datos hasta confirmar GUARDAR con "
            "«Aplicar desde inicio del ciclo abierto»."
        ),
    }


def guardar_comision(db, admin, usuario_id, porcentaje, aplicar_desde_inicio_ciclo=False):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede modificar comisiones")
    pct = D(porcentaje)
    if pct < 0 or pct > 100:
        raise ErrorServicio(400, "El porcentaje debe estar entre 0 y 100")
    cajera = db.get(Usuario, usuario_id)
    if cajera is None or cajera.rol != "operador" or not cajera.activo or not cajera.sucursal_id:
        raise ErrorServicio(400, "Seleccione una cajera activa")
    perm.assert_usuario_en_alcance(db, admin, cajera)
    ahora = ahora_local()
    aplicar = bool(aplicar_desde_inicio_ciclo)
    ultima = (
        db.query(ComisionCajera)
        .filter(ComisionCajera.usuario_id == cajera.id)
        .order_by(ComisionCajera.vigente_desde.desc(), ComisionCajera.id.desc())
        .first()
    )
    # Sin autorización expresa: no reescribe el pasado ni duplica el mismo %.
    if ultima is not None and D(ultima.porcentaje) == pct and not aplicar:
        return comision_a_dict(db, ultima)

    usar_prueba = bool(modo_desarrollo())
    if aplicar:
        vigente = _momento_aplicacion_desde_ciclo(db, cajera, usar_prueba)
        # Idempotencia: si ya hay el mismo % cubriendo desde (o antes de) el inicio del ciclo, no insertar otra fila.
        cubierta = (
            db.query(ComisionCajera)
            .filter(
                ComisionCajera.usuario_id == cajera.id,
                ComisionCajera.porcentaje == pct,
                ComisionCajera.vigente_desde <= vigente,
            )
            .order_by(ComisionCajera.vigente_desde.asc(), ComisionCajera.id.asc())
            .first()
        )
        if cubierta is not None:
            return comision_a_dict(db, cubierta)
    else:
        vigente = ahora

    fila = ComisionCajera(
        usuario_id=cajera.id,
        sucursal_id=cajera.sucursal_id,
        porcentaje=pct,
        porcentaje_anterior=D(ultima.porcentaje) if ultima is not None else None,
        vigente_desde=vigente,
        autorizado_por=admin.id,
        creado_en=ahora,
    )
    db.add(fila)
    db.flush()
    auditar(
        db, "comision", fila.id, "comision_cajera", usuario_id=admin.id,
        detalle={
            "cajera_id": cajera.id,
            "anterior": None if ultima is None else str(D(ultima.porcentaje)),
            "nuevo": str(pct),
            "aplicar_desde_inicio_ciclo": aplicar,
            "vigente_desde": vigente.isoformat(sep=" "),
            "no_borra_datos": True,
        },
    )
    db.commit()
    db.refresh(fila)
    return comision_a_dict(db, fila)


def listar_comisiones(db, sucursal_id=None, usuario_id=None):
    q = db.query(ComisionCajera)
    if sucursal_id is not None:
        q = q.filter(ComisionCajera.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(ComisionCajera.usuario_id == usuario_id)
    return [comision_a_dict(db, fila) for fila in q.order_by(ComisionCajera.id.desc()).all()]


def _comision_tickets(db, desde, hasta, sucursal_id, usuario_id, prueba, desde_momento=None):
    q = db.query(Ticket).filter(
        Ticket.sucursal_vendedora_id == sucursal_id,
        Ticket.es_prueba.is_(prueba),
    )
    if desde is not None:
        q = q.filter(Ticket.fecha >= desde)
    if hasta is not None:
        q = q.filter(Ticket.fecha <= hasta)
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    if desde_momento is not None:
        q = q.filter(
            or_(
                Ticket.vendido_en > desde_momento,
                and_(Ticket.vendido_en.is_(None), Ticket.fecha > desde_momento.date()),
            )
        )
    tickets = q.order_by(Ticket.id).all()
    grupos = {}
    anulados = 0
    vendidos = 0
    ventas = D(0)
    premios = D(0)
    for ticket in tickets:
        if ticket.estado == "anulado":
            anulados += 1
            continue
        vendidos += 1
        ventas += D(ticket.total)
        if ticket.estado == "pagado":
            premios += D(ticket.premio_total)
        momento = ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time())
        pct = _porcentaje_vigente(db, ticket.usuario_id, momento)
        clave = (ticket.usuario_id, str(pct))
        grupo = grupos.setdefault(clave, {"ventas": D(0), "tickets": 0, "porcentaje": pct, "usuario_id": ticket.usuario_id})
        grupo["ventas"] += D(ticket.total)
        grupo["tickets"] += 1
    desglose = []
    total = D(0)
    for grupo in grupos.values():
        monto = D(grupo["ventas"] * grupo["porcentaje"] / D(100))
        total += monto
        cajera = db.get(Usuario, grupo["usuario_id"])
        desglose.append({
            "usuario_id": grupo["usuario_id"],
            "cajera": cajera.nombre if cajera else "",
            "porcentaje": _pct_texto(grupo["porcentaje"]),
            "ventas": str(D(grupo["ventas"])),
            "tickets": grupo["tickets"],
            "comision": str(monto),
        })
    desglose.sort(key=lambda fila: (fila["cajera"], fila["porcentaje"]))
    porcentajes = {fila["porcentaje"] for fila in desglose}
    return {
        "ventas_validas": str(D(ventas)),
        "tickets_vendidos": vendidos,
        "tickets_anulados": anulados,
        "premios_pagados": str(D(premios)),
        "porcentaje": next(iter(porcentajes)) if len(porcentajes) == 1 else None,
        "comision": str(D(total)),
        "desglose": desglose,
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def liquidacion_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    responsable = db.get(Usuario, fila.pagada_por) if fila.pagada_por else None
    return {
        "id": fila.id,
        "operacion_id": fila.operacion_id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "desde": fila.desde.isoformat(),
        "hasta": fila.hasta.isoformat(),
        "ventas_reales": str(D(fila.ventas_reales)),
        "comision_real": str(D(fila.comision_real)),
        "ventas_prueba": str(D(fila.ventas_prueba)),
        "comision_prueba": str(D(fila.comision_prueba)),
        "importe": str(D(fila.importe)),
        "es_prueba": bool(fila.es_prueba),
        "estado": fila.estado,
        "detalle": fila.detalle,
        "pagada_en": fila.pagada_en.isoformat(sep=" ") if fila.pagada_en else None,
        "pagada_por": fila.pagada_por,
        "responsable": responsable.nombre if responsable else "",
        "creado_en": fila.creado_en.isoformat(sep=" ") if fila.creado_en else None,
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def registrar_liquidacion(db, admin, usuario_id, desde, hasta, operacion_id):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede liquidar comisiones")
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    if not operacion_id or not str(operacion_id).strip():
        raise ErrorServicio(400, "La liquidación necesita un identificador de operación")
    op = str(operacion_id).strip()[:40]
    cajera = db.get(Usuario, usuario_id)
    if cajera is None or cajera.rol != "operador" or not cajera.sucursal_id:
        raise ErrorServicio(400, "Seleccione una cajera")
    perm.assert_usuario_en_alcance(db, admin, cajera)
    previa_op = db.query(LiquidacionComision).filter_by(operacion_id=op).first()
    if previa_op is not None:
        if previa_op.usuario_id == cajera.id and previa_op.desde == desde and previa_op.hasta == hasta:
            return liquidacion_a_dict(db, previa_op)
        raise ErrorServicio(409, "Esa operación ya liquidó otro período")
    previa = db.query(LiquidacionComision).filter_by(usuario_id=cajera.id, desde=desde, hasta=hasta).first()
    if previa is not None:
        return liquidacion_a_dict(db, previa)
    calculo = comision_periodo(db, desde, hasta, cajera.sucursal_id, cajera.id)
    real = calculo["real"]
    prueba = calculo["prueba"] or {"ventas_validas": "0.00", "comision": "0.00", "desglose": []}
    prueba_activa = bool(modo_desarrollo() and D(prueba["ventas_validas"]) > 0 and D(real["ventas_validas"]) == 0)
    importe = D(prueba["comision"] if prueba_activa else real["comision"])
    fila = LiquidacionComision(
        operacion_id=op,
        usuario_id=cajera.id,
        sucursal_id=cajera.sucursal_id,
        desde=desde,
        hasta=hasta,
        ventas_reales=D(real["ventas_validas"]),
        comision_real=D(real["comision"]),
        ventas_prueba=D(prueba["ventas_validas"]),
        comision_prueba=D(prueba["comision"]),
        importe=importe,
        es_prueba=prueba_activa,
        estado="pendiente",
        detalle=json.dumps({"real": real["desglose"], "prueba": prueba["desglose"]}, ensure_ascii=False),
        creado_en=ahora_local(),
    )
    db.add(fila)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(LiquidacionComision).filter_by(usuario_id=cajera.id, desde=desde, hasta=hasta).first()
        if previa is not None:
            return liquidacion_a_dict(db, previa)
        raise ErrorServicio(409, "Esa quincena ya tiene una liquidación")
    db.commit()
    db.refresh(fila)
    return liquidacion_a_dict(db, fila)


def pagar_liquidacion(db, admin, liquidacion_id):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede marcar una comisión como pagada")
    fila = db.get(LiquidacionComision, liquidacion_id)
    if fila is None:
        raise ErrorServicio(404, "La liquidación no existe")
    perm.assert_sucursal_permitida(db, admin, fila.sucursal_id)
    if fila.estado == "pagada":
        raise ErrorServicio(409, "Esa comisión ya está pagada. No se descontó dinero.")
    cajera = db.get(Usuario, fila.usuario_id)
    sucursal = db.get(Sucursal, fila.sucursal_id)
    general = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    real = D(cajera.saldo_caja or 0) if cajera is not None else D(0)
    prueba = D(cajera.saldo_caja_prueba or 0) if cajera is not None else D(0)
    fila.estado = "pagada"
    fila.pagada_en = ahora_local()
    fila.pagada_por = admin.id
    db.flush()
    if sucursal is not None and D(sucursal.saldo_actual) != general:
        db.rollback()
        raise ErrorServicio(500, "Marcar la comisión no puede cambiar la caja general")
    if cajera is not None and (D(cajera.saldo_caja or 0) != real or D(cajera.saldo_caja_prueba or 0) != prueba):
        db.rollback()
        raise ErrorServicio(500, "Marcar la comisión no puede cambiar MI CAJA")
    auditar(
        db, "liquidacion", fila.id, "comision_pagada", usuario_id=admin.id,
        detalle={"importe": str(D(fila.importe)), "cajera_id": fila.usuario_id, "estado": "pagada"},
    )
    db.commit()
    db.refresh(fila)
    return liquidacion_a_dict(db, fila)


def listar_liquidaciones(db, sucursal_id=None, usuario_id=None):
    q = db.query(LiquidacionComision)
    if sucursal_id is not None:
        q = q.filter(LiquidacionComision.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(LiquidacionComision.usuario_id == usuario_id)
    return [liquidacion_a_dict(db, fila) for fila in q.order_by(LiquidacionComision.id.desc()).all()]


def _tiene_porcentaje_registrado(db, usuario_id, momento):
    return (
        db.query(ComisionCajera.id)
        .filter(ComisionCajera.usuario_id == usuario_id, ComisionCajera.vigente_desde <= momento)
        .first()
        is not None
    )


def _inicio_ciclo_perfil(db, cajera, prueba=False):
    """Momento del último cierre de perfil; None = ciclo desde el origen."""
    if cajera is None:
        return None
    cid = cajera.ciclo_perfil_prueba_cierre_id if prueba else cajera.ciclo_perfil_cierre_id
    if not cid:
        return None
    cierre = db.get(CierreCicloCajera, cid)
    return cierre.cerrado_en if cierre is not None else None


def _usar_prueba_comision(db, cajera):
    if not modo_desarrollo() or cajera is None or not cajera.sucursal_id:
        return False
    inicio_real = _inicio_ciclo_perfil(db, cajera, False)
    inicio_prueba = _inicio_ciclo_perfil(db, cajera, True)
    real = _comision_tickets(
        db, None, None, cajera.sucursal_id, cajera.id, False, desde_momento=inicio_real,
    )
    prueba_calc = _comision_tickets(
        db, None, None, cajera.sucursal_id, cajera.id, True, desde_momento=inicio_prueba,
    )
    return bool(D(prueba_calc["ventas_validas"]) > 0 and D(real["ventas_validas"]) == 0)


def _total_pagos_comision(db, usuario_id, es_prueba, desde_momento=None):
    q = db.query(func.coalesce(func.sum(PagoComision.monto), 0)).filter(
        PagoComision.usuario_id == usuario_id,
        PagoComision.es_prueba.is_(bool(es_prueba)),
    )
    if desde_momento is not None:
        q = q.filter(PagoComision.creado_en > desde_momento)
    return D(q.scalar() or 0)


def pago_comision_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    admin = db.get(Usuario, fila.pagado_por)
    return {
        "id": fila.id,
        "operacion_id": fila.operacion_id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "monto": str(D(fila.monto)),
        "comision_generada": str(D(fila.comision_acumulada)),
        "comision_acumulada": str(D(fila.comision_acumulada)),
        "comision_pagada_antes": str(D(fila.comision_pagada_antes)),
        "saldo_pendiente_antes": str(D(fila.saldo_pendiente_antes)),
        "saldo_pendiente": str(D(fila.saldo_pendiente_despues)),
        "saldo_pendiente_despues": str(D(fila.saldo_pendiente_despues)),
        "es_prueba": bool(fila.es_prueba),
        "pagado_por": fila.pagado_por,
        "administrador": admin.nombre if admin else "",
        "creado_en": fila.creado_en.isoformat(sep=" ") if fila.creado_en else None,
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def cierre_ciclo_a_dict(db, fila):
    cajera = db.get(Usuario, fila.usuario_id)
    admin = db.get(Usuario, fila.cerrado_por)
    suc = db.get(Sucursal, fila.sucursal_id)
    return {
        "id": fila.id,
        "operacion_id": fila.operacion_id,
        "usuario_id": fila.usuario_id,
        "cajera": cajera.nombre if cajera else "",
        "usuario": cajera.usuario if cajera else "",
        "sucursal_id": fila.sucursal_id,
        "sucursal": suc.nombre if suc else "",
        "cerrado_en": fila.cerrado_en.isoformat(sep=" ") if fila.cerrado_en else None,
        "cerrado_por": fila.cerrado_por,
        "administrador": admin.nombre if admin else "",
        "ventas_ciclo": str(D(fila.ventas_ciclo)),
        "premios_ciclo": str(D(fila.premios_ciclo)),
        "comision_generada": str(D(fila.comision_generada)),
        "comision_pagada": str(D(fila.comision_pagada_ciclo)),
        "comision_pagada_en_cierre": str(D(fila.comision_pagada_en_cierre)),
        "fondo_asignado": str(D(fila.fondo_asignado)),
        "entregas_ciclo": str(D(fila.entregas_ciclo)),
        "recaudacion_ciclo": str(D(fila.recaudacion_ciclo)),
        "mi_caja_al_cerrar": str(D(fila.mi_caja_al_cerrar)),
        "tickets_vendidos": int(fila.tickets_vendidos or 0),
        "tickets_anulados": int(fila.tickets_anulados or 0),
        "tickets_vigentes": int(fila.tickets_vigentes or 0),
        "pago_comision_id": fila.pago_comision_id,
        "porcentaje_vigente": _pct_texto(fila.porcentaje_vigente),
        "es_prueba": bool(fila.es_prueba),
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def metricas_ciclo_perfil(db, cajera, prueba=False):
    """Ventas/premios/tickets del ciclo abierto (independiente de DESDE/HASTA)."""
    cero = {
        "ventas_ciclo": "0.00",
        "ventas_netas": "0.00",
        "premios_pagados": "0.00",
        "premios_ciclo": "0.00",
        "ventas_brutas": "0.00",
        "anulaciones": "0.00",
        "recaudacion": "0.00",
        "tickets_vendidos": 0,
        "tickets_anulados": 0,
        "tickets_vigentes": 0,
        "ciclo_desde": None,
    }
    if cajera is None:
        return cero
    inicio = _inicio_ciclo_perfil(db, cajera, prueba)
    q = db.query(Ticket).filter(Ticket.usuario_id == cajera.id, Ticket.es_prueba.is_(bool(prueba)))
    if inicio is not None:
        q = q.filter(
            or_(
                Ticket.vendido_en > inicio,
                and_(Ticket.vendido_en.is_(None), Ticket.fecha > inicio.date()),
            )
        )
    tickets = q.all()
    brutas = sum((D(t.total) for t in tickets), D(0))
    anulados = [t for t in tickets if t.estado == "anulado"]
    anulaciones = sum((D(t.total) for t in anulados), D(0))
    vigentes = [t for t in tickets if t.estado != "anulado"]
    netas = sum((D(t.total) for t in vigentes), D(0))
    # Premios pagados por esta cajera dentro del ciclo.
    qp = (
        db.query(Jugada)
        .join(Ticket, Jugada.ticket_id == Ticket.id)
        .filter(
            Ticket.es_prueba.is_(bool(prueba)),
            Jugada.pagada.is_(True),
            Jugada.pagado_por_usuario_id == cajera.id,
        )
    )
    if inicio is not None:
        qp = qp.filter(Jugada.pagado_en > inicio)
    premios = sum((D(j.premio or 0) for j in qp.all()), D(0))
    return {
        "ventas_ciclo": str(D(netas)),
        "ventas_netas": str(D(netas)),
        "premios_pagados": str(D(premios)),
        "premios_ciclo": str(D(premios)),
        "ventas_brutas": str(D(brutas)),
        "anulaciones": str(D(anulaciones)),
        "recaudacion": str(D(netas - premios)),
        "tickets_vendidos": len(tickets),
        "tickets_anulados": len(anulados),
        "tickets_vigentes": len(vigentes),
        "ciclo_desde": inicio.isoformat(sep=" ") if inicio else None,
    }


def saldo_comision_cajera(db, cajera, prueba=False):
    """Comisión del ciclo abierto − pagos del ciclo. No toca cajas."""
    if cajera is None or not cajera.sucursal_id:
        return {
            "porcentaje_vigente": "0",
            "comision_acumulada": "0.00",
            "comision_pagada": "0.00",
            "comision_pendiente": "0.00",
            "pagado_en_exceso": "0.00",
            "ventas_validas": "0.00",
            "ventas_sin_porcentaje": "0.00",
            "tickets_sin_porcentaje": 0,
            "tickets_vendidos": 0,
            "tickets_anulados": 0,
            "desglose": [],
            "ciclo_desde": None,
            "nota_balance": None,
            "descuenta_mi_caja": False,
            "descuenta_caja_general": False,
        }
    inicio = _inicio_ciclo_perfil(db, cajera, bool(prueba))
    calculo = _comision_tickets(
        db, None, None, cajera.sucursal_id, cajera.id, bool(prueba), desde_momento=inicio,
    )
    acumulada = D(calculo["comision"])
    pagada = _total_pagos_comision(db, cajera.id, bool(prueba), desde_momento=inicio)
    crudo = D(acumulada - pagada)
    pendiente = D(max(D(0), crudo))
    exceso = D(max(D(0), D(-crudo)))
    sin_pct_ventas = D(0)
    sin_pct_tickets = 0
    for fila in calculo.get("desglose") or []:
        if D(fila.get("porcentaje") or 0) == 0:
            sin_pct_ventas += D(fila.get("ventas") or 0)
            sin_pct_tickets += int(fila.get("tickets") or 0)
    nota = None
    if sin_pct_ventas > 0 and pendiente == 0:
        nota = (
            f"Hay {sin_pct_tickets} venta(s) del ciclo ({sin_pct_ventas}) sin porcentaje "
            "registrado al momento de vender. El % vigente no se aplica retroactivo "
            "salvo autorización expresa (aplicar desde inicio del ciclo)."
        )
    return {
        "porcentaje_vigente": _pct_texto(_porcentaje_vigente(db, cajera.id, ahora_local())),
        "comision_acumulada": str(acumulada),
        "comision_pagada": str(pagada),
        "comision_pendiente": str(pendiente),
        "pagado_en_exceso": str(exceso),
        "ventas_validas": calculo["ventas_validas"],
        "ventas_sin_porcentaje": str(D(sin_pct_ventas)),
        "tickets_sin_porcentaje": sin_pct_tickets,
        "tickets_vendidos": calculo["tickets_vendidos"],
        "tickets_anulados": calculo["tickets_anulados"],
        "desglose": calculo["desglose"],
        "ciclo_desde": inicio.isoformat(sep=" ") if inicio else None,
        "nota_balance": nota,
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def listar_pagos_comision(db, sucursal_id=None, usuario_id=None, es_prueba=None):
    q = db.query(PagoComision)
    if sucursal_id is not None:
        q = q.filter(PagoComision.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(PagoComision.usuario_id == usuario_id)
    if es_prueba is not None:
        q = q.filter(PagoComision.es_prueba.is_(bool(es_prueba)))
    return [pago_comision_a_dict(db, fila) for fila in q.order_by(PagoComision.id.desc()).all()]


def listar_cierres_ciclo(db, sucursal_id=None, usuario_id=None, es_prueba=None):
    q = db.query(CierreCicloCajera)
    if sucursal_id is not None:
        q = q.filter(CierreCicloCajera.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(CierreCicloCajera.usuario_id == usuario_id)
    if es_prueba is not None:
        q = q.filter(CierreCicloCajera.es_prueba.is_(bool(es_prueba)))
    return [cierre_ciclo_a_dict(db, fila) for fila in q.order_by(CierreCicloCajera.id.desc()).all()]


def _condiciones_cierre_ciclo(db, cajera, prueba=False):
    caja = indicadores_caja(db, cajera)
    mi_caja = D(caja["mi_caja"])
    premios_pend = D(caja.get("premios_pendientes_mios") or 0)
    saldo = saldo_comision_cajera(db, cajera, prueba=bool(prueba))
    pendiente = D(saldo["comision_pendiente"])
    pct = D(saldo["porcentaje_vigente"] or 0)
    bloqueos = []
    if mi_caja != 0:
        bloqueos.append(
            f"MI CAJA tiene {mi_caja}. Concíliela con entregas/fondos antes de cerrar el ciclo."
        )
    if premios_pend > 0:
        bloqueos.append(
            f"Hay premios pendientes por pagar ({premios_pend}). Resuélvalos antes del cierre."
        )
    return {
        "puede_cerrar": len(bloqueos) == 0,
        "bloqueos": bloqueos,
        "mi_caja": str(mi_caja),
        "premios_pendientes": str(premios_pend),
        "comision_pendiente": str(pendiente),
        "porcentaje_vigente": saldo["porcentaje_vigente"],
        "requiere_pago": pendiente > 0,
        "permite_cierre_sin_comision": pendiente == 0,
        "caja": caja,
        "saldo": saldo,
    }


def registrar_pago_comision(db, admin, usuario_id, monto, operacion_id):
    """Pago parcial/total del ciclo abierto. No cierra el ciclo ni mueve cajas."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede pagar comisiones")
    if not operacion_id or not str(operacion_id).strip():
        raise ErrorServicio(400, "El pago necesita un identificador de operación")
    op = str(operacion_id).strip()[:40]
    previa_op = db.query(PagoComision).filter_by(operacion_id=op).first()
    if previa_op is not None:
        if previa_op.usuario_id != int(usuario_id):
            raise ErrorServicio(409, "Esa operación ya registró otro pago")
        return pago_comision_a_dict(db, previa_op)

    cajera = (
        db.query(Usuario)
        .filter(Usuario.id == int(usuario_id))
        .with_for_update()
        .first()
    )
    if cajera is None or cajera.rol != "operador" or not cajera.activo or not cajera.sucursal_id:
        raise ErrorServicio(400, "Seleccione una cajera activa")
    perm.assert_usuario_en_alcance(db, admin, cajera)

    importe = D(monto)
    if importe <= 0:
        raise ErrorServicio(400, "El monto a pagar debe ser mayor que cero")

    usar_prueba = bool(modo_desarrollo())
    inicio = _inicio_ciclo_perfil(db, cajera, usar_prueba)
    calculo = _comision_tickets(
        db, None, None, cajera.sucursal_id, cajera.id, usar_prueba, desde_momento=inicio,
    )
    acumulada = D(calculo["comision"])
    pagada = _total_pagos_comision(db, cajera.id, usar_prueba, desde_momento=inicio)
    pendiente = D(max(D(0), D(acumulada - pagada)))
    if importe > pendiente:
        raise ErrorServicio(400, f"El pago no puede superar la comisión pendiente ({pendiente})")

    sucursal = db.get(Sucursal, cajera.sucursal_id)
    general_antes = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    caja_antes = D(cajera.saldo_caja or 0)
    caja_prueba_antes = D(cajera.saldo_caja_prueba or 0)

    fila = PagoComision(
        operacion_id=op,
        usuario_id=cajera.id,
        sucursal_id=cajera.sucursal_id,
        monto=importe,
        comision_acumulada=acumulada,
        comision_pagada_antes=pagada,
        saldo_pendiente_antes=pendiente,
        saldo_pendiente_despues=D(pendiente - importe),
        es_prueba=usar_prueba,
        pagado_por=admin.id,
        creado_en=ahora_local(),
    )
    db.add(fila)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(PagoComision).filter_by(operacion_id=op).first()
        if previa is not None and previa.usuario_id == cajera.id:
            return pago_comision_a_dict(db, previa)
        raise ErrorServicio(409, "Ese pago ya fue registrado")

    if _total_pagos_comision(db, cajera.id, usar_prueba, desde_momento=inicio) > acumulada:
        db.rollback()
        raise ErrorServicio(409, "Otro pago concurrente consumió el saldo pendiente")

    if sucursal is not None and D(sucursal.saldo_actual) != general_antes:
        db.rollback()
        raise ErrorServicio(500, "Pagar la comisión no puede cambiar la caja general")
    if D(cajera.saldo_caja or 0) != caja_antes or D(cajera.saldo_caja_prueba or 0) != caja_prueba_antes:
        db.rollback()
        raise ErrorServicio(500, "Pagar la comisión no puede cambiar MI CAJA")

    auditar(
        db, "pago_comision", fila.id, "comision_pago", usuario_id=admin.id,
        detalle={
            "cajera_id": cajera.id,
            "monto": str(importe),
            "pendiente_antes": str(pendiente),
            "pendiente_despues": str(D(pendiente - importe)),
            "operacion_id": op,
            "cierra_ciclo": False,
        },
    )
    db.commit()
    db.refresh(fila)
    return pago_comision_a_dict(db, fila)


def cerrar_ciclo_cajera(db, admin, usuario_id, operacion_id, monto=None):
    """Paga el pendiente (si hay) y cierra el ciclo. Exige MI CAJA conciliada (=0)."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede cerrar el ciclo de una cajera")
    if not operacion_id or not str(operacion_id).strip():
        raise ErrorServicio(400, "El cierre necesita un identificador de operación")
    op = str(operacion_id).strip()[:40]
    previa = db.query(CierreCicloCajera).filter_by(operacion_id=op).first()
    if previa is not None:
        if previa.usuario_id != int(usuario_id):
            raise ErrorServicio(409, "Esa operación ya cerró el ciclo de otra cajera")
        return {
            "cierre": cierre_ciclo_a_dict(db, previa),
            "pago": None if not previa.pago_comision_id else pago_comision_a_dict(
                db, db.get(PagoComision, previa.pago_comision_id)
            ),
            "ciclo_nuevo": metricas_ciclo_perfil(db, db.get(Usuario, previa.usuario_id), previa.es_prueba),
        }

    cajera = (
        db.query(Usuario)
        .filter(Usuario.id == int(usuario_id))
        .with_for_update()
        .first()
    )
    if cajera is None or cajera.rol != "operador" or not cajera.activo or not cajera.sucursal_id:
        raise ErrorServicio(400, "Seleccione una cajera activa")
    perm.assert_usuario_en_alcance(db, admin, cajera)

    usar_prueba = bool(modo_desarrollo())
    cond = _condiciones_cierre_ciclo(db, cajera, prueba=usar_prueba)
    if not cond["puede_cerrar"]:
        raise ErrorServicio(409, " · ".join(cond["bloqueos"]))

    pendiente = D(cond["comision_pendiente"])
    if pendiente > 0:
        importe = D(pendiente if monto is None else monto)
        if importe != pendiente:
            raise ErrorServicio(
                400,
                f"Para cerrar el ciclo debe pagar el pendiente completo ({pendiente}). "
                "Use pago parcial sin cierre si no va a liquidar todo.",
            )
    else:
        importe = D(0)
        if monto is not None and D(monto) > 0:
            raise ErrorServicio(400, "No hay comisión pendiente; el cierre no admite un pago adicional")

    sucursal = db.get(Sucursal, cajera.sucursal_id)
    general_antes = D(sucursal.saldo_actual) if sucursal is not None else D(0)
    caja_antes = D(cajera.saldo_caja or 0)
    caja_prueba_antes = D(cajera.saldo_caja_prueba or 0)
    if (usar_prueba and caja_prueba_antes != 0) or ((not usar_prueba) and caja_antes != 0):
        raise ErrorServicio(409, "MI CAJA no está conciliada. No se puede cerrar el ciclo.")

    metricas = metricas_ciclo_perfil(db, cajera, prueba=usar_prueba)
    saldo = saldo_comision_cajera(db, cajera, prueba=usar_prueba)
    caja = cond["caja"]
    ahora = ahora_local()
    pago_fila = None

    if importe > 0:
        pago_op = (op + "-pago")[:40]
        previa_pago = db.query(PagoComision).filter_by(operacion_id=pago_op).first()
        if previa_pago is not None:
            pago_fila = previa_pago
        else:
            pago_fila = PagoComision(
                operacion_id=pago_op,
                usuario_id=cajera.id,
                sucursal_id=cajera.sucursal_id,
                monto=importe,
                comision_acumulada=D(saldo["comision_acumulada"]),
                comision_pagada_antes=D(saldo["comision_pagada"]),
                saldo_pendiente_antes=pendiente,
                saldo_pendiente_despues=D(0),
                es_prueba=usar_prueba,
                pagado_por=admin.id,
                creado_en=ahora,
            )
            db.add(pago_fila)
            db.flush()

    # Marca de caja del ciclo: último movimiento (MI CAJA ya es 0).
    ultimo_mov = (
        db.query(MovimientoCajera)
        .filter(MovimientoCajera.usuario_id == cajera.id)
        .order_by(MovimientoCajera.id.desc())
        .first()
    )
    marca_id = ultimo_mov.id if ultimo_mov is not None else None

    cierre = CierreCicloCajera(
        operacion_id=op,
        usuario_id=cajera.id,
        sucursal_id=cajera.sucursal_id,
        cerrado_en=ahora,
        cerrado_por=admin.id,
        ventas_ciclo=D(metricas["ventas_ciclo"]),
        premios_ciclo=D(metricas["premios_ciclo"]),
        comision_generada=D(saldo["comision_acumulada"]),
        comision_pagada_ciclo=D(saldo["comision_pagada"]) + importe,
        comision_pagada_en_cierre=importe,
        fondo_asignado=D(caja["fondo_asignado"]),
        entregas_ciclo=D(caja["entregas_ciclo"]),
        recaudacion_ciclo=D(caja["recaudacion_ciclo"]),
        mi_caja_al_cerrar=D(0),
        tickets_vendidos=int(metricas["tickets_vendidos"]),
        tickets_anulados=int(metricas["tickets_anulados"]),
        tickets_vigentes=int(metricas["tickets_vigentes"]),
        pago_comision_id=pago_fila.id if pago_fila is not None else None,
        marca_movimiento_id=marca_id,
        porcentaje_vigente=D(saldo["porcentaje_vigente"] or 0),
        es_prueba=usar_prueba,
        detalle=json.dumps({
            "bloqueos": [],
            "ciclo_desde": saldo.get("ciclo_desde"),
            "desglose_comision": saldo.get("desglose") or [],
        }, ensure_ascii=False),
        creado_en=ahora,
    )
    db.add(cierre)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        previa = db.query(CierreCicloCajera).filter_by(operacion_id=op).first()
        if previa is not None and previa.usuario_id == cajera.id:
            return {
                "cierre": cierre_ciclo_a_dict(db, previa),
                "pago": None,
                "ciclo_nuevo": metricas_ciclo_perfil(db, db.get(Usuario, previa.usuario_id), previa.es_prueba),
            }
        raise ErrorServicio(409, "Ese cierre ya fue registrado")

    if usar_prueba:
        cajera.ciclo_perfil_prueba_cierre_id = cierre.id
        if marca_id is not None:
            cajera.ciclo_caja_prueba_movimiento_id = marca_id
    else:
        cajera.ciclo_perfil_cierre_id = cierre.id
        if marca_id is not None:
            cajera.ciclo_caja_movimiento_id = marca_id

    if sucursal is not None and D(sucursal.saldo_actual) != general_antes:
        db.rollback()
        raise ErrorServicio(500, "Cerrar el ciclo no puede cambiar la caja general")
    if D(cajera.saldo_caja or 0) != caja_antes or D(cajera.saldo_caja_prueba or 0) != caja_prueba_antes:
        db.rollback()
        raise ErrorServicio(500, "Cerrar el ciclo no puede cambiar MI CAJA")

    auditar(
        db, "cierre_ciclo", cierre.id, "ciclo_cajera_cerrado", usuario_id=admin.id,
        detalle={
            "cajera_id": cajera.id,
            "operacion_id": op,
            "ventas_ciclo": str(D(metricas["ventas_ciclo"])),
            "comision_pagada_en_cierre": str(importe),
            "mi_caja": "0.00",
        },
    )
    db.commit()
    db.refresh(cierre)
    db.refresh(cajera)
    return {
        "cierre": cierre_ciclo_a_dict(db, cierre),
        "pago": pago_comision_a_dict(db, pago_fila) if pago_fila is not None else None,
        "ciclo_nuevo": metricas_ciclo_perfil(db, cajera, usar_prueba),
        "comision_nueva": saldo_comision_cajera(db, cajera, prueba=usar_prueba),
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
    }


def auditar_ventas_sin_porcentaje_comision(db, sucursal_id=None, usuario_id=None, limite=500):
    """Lista ventas válidas sin fila de % vigente al momento de la venta. Sin ajustes."""
    q = db.query(Ticket).filter(Ticket.estado != "anulado")
    if sucursal_id is not None:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    filas = []
    for ticket in q.order_by(Ticket.id.desc()).limit(int(limite) * 5).all():
        momento = ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time())
        if _tiene_porcentaje_registrado(db, ticket.usuario_id, momento):
            continue
        cajera = db.get(Usuario, ticket.usuario_id)
        filas.append({
            "ticket_id": ticket.id,
            "serial": ticket.serial,
            "usuario_id": ticket.usuario_id,
            "cajera": cajera.nombre if cajera else "",
            "usuario": cajera.usuario if cajera else "",
            "sucursal_id": ticket.sucursal_vendedora_id,
            "total": str(D(ticket.total)),
            "vendido_en": momento.isoformat(sep=" "),
            "estado": ticket.estado,
            "es_prueba": bool(ticket.es_prueba),
        })
        if len(filas) >= int(limite):
            break
    return {
        "total": len(filas),
        "limite": int(limite),
        "ajuste_automatico": False,
        "nota": "Ventas sin porcentaje registrado al momento de la venta. No se aplicó el % actual.",
        "tickets": filas,
    }


def resumen_comisiones(db, desde, hasta, sucursal_id=None, usuario_id=None):
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    q = db.query(Usuario).filter(Usuario.rol == "operador")
    if sucursal_id is not None:
        q = q.filter(Usuario.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Usuario.id == usuario_id)
    filas = []
    for cajera in q.order_by(Usuario.nombre).all():
        if cajera.sucursal_id is None:
            continue
        if sucursal_id is not None and cajera.sucursal_id != sucursal_id:
            continue
        calculo = comision_periodo(db, desde, hasta, cajera.sucursal_id, cajera.id)
        sucursal = db.get(Sucursal, cajera.sucursal_id)
        filas.append({
            "usuario_id": cajera.id,
            "cajera": cajera.nombre,
            "usuario": cajera.usuario,
            "sucursal_id": cajera.sucursal_id,
            "sucursal": sucursal.nombre if sucursal else "",
            "porcentaje_actual": _pct_texto(_porcentaje_vigente(db, cajera.id, ahora_local())),
            "real": calculo["real"],
            "prueba": calculo["prueba"],
            "liquidacion": calculo["liquidacion"],
        })
    return {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "cajeras": filas}


def comision_periodo(db, desde, hasta, sucursal_id, usuario_id=None):
    real = _comision_tickets(db, desde, hasta, sucursal_id, usuario_id, False)
    prueba = _comision_tickets(db, desde, hasta, sucursal_id, usuario_id, True) if modo_desarrollo() else None
    liquidacion = None
    if usuario_id is not None:
        fila = (
            db.query(LiquidacionComision)
            .filter_by(usuario_id=usuario_id, desde=desde, hasta=hasta)
            .first()
        )
        if fila is not None:
            liquidacion = liquidacion_a_dict(db, fila)
    return {"real": real, "prueba": prueba, "liquidacion": liquidacion}


def _lineas_comision(bloque, titulo):
    if bloque is None:
        return []
    lineas = ["", titulo]
    lineas.append(f"VENTAS VÁLIDAS: RD${bloque['ventas_validas']}")
    lineas.append(f"TICKETS VENDIDOS: {bloque['tickets_vendidos']}")
    lineas.append(f"TICKETS ANULADOS: {bloque['tickets_anulados']}")
    lineas.append(f"PREMIOS PAGADOS: RD${bloque['premios_pagados']}")
    if len(bloque["desglose"]) <= 1:
        lineas.append(f"PORCENTAJE DE COMISIÓN: {bloque['porcentaje'] or '0'}%")
    else:
        for fila in bloque["desglose"]:
            lineas.append(
                f"{fila['cajera']} {fila['porcentaje']}% SOBRE RD${fila['ventas']} = RD${fila['comision']}"
            )
    lineas.append(f"COMISIÓN A COBRAR: RD${bloque['comision']}")
    return lineas


def resumen_dia(db, desde, hasta, operador, sucursal, terminal, alcance="cajero"):
    """Resumen de lectura. No vende, no paga y no mueve la caja.

    El alcance de una cajera son sus tickets. Un supervisor puede ver la
    sucursal de su terminal. Nunca incluye tickets de otra banca.
    """
    if alcance not in ("cajero", "sucursal"):
        raise ErrorServicio(400, "El alcance debe ser cajero o sucursal")
    if alcance == "sucursal" and operador.rol not in ("admin", "supervisor"):
        raise ErrorServicio(403, "Su rol solo puede consultar su propio resumen")
    usuario_id = None if alcance == "sucursal" else operador.id
    real = _bloque_resumen(db, desde, hasta, sucursal.id, usuario_id, False)
    prueba = _bloque_resumen(db, desde, hasta, sucursal.id, usuario_id, True) if modo_desarrollo() else None
    ahora = ahora_local()
    datos = {
        "alcance": "sucursal" if usuario_id is None else "cajera autenticada",
        "puede_sucursal": operador.rol in ("admin", "supervisor"),
        "sucursal": sucursal.nombre if sucursal else "?",
        "banca": sucursal.nombre if sucursal else "BANCA MODERNA",
        "terminal": terminal.serial_sunmi if terminal else "?",
        "cajero": operador.nombre,
        "desde": desde.strftime("%d-%m-%Y"),
        "hasta": hasta.strftime("%d-%m-%Y"),
        "impreso": ahora.strftime("%d-%m-%Y %I:%M %p"),
        "real": real,
        "prueba": prueba,
        "comision": comision_periodo(db, desde, hasta, sucursal.id, usuario_id),
    }
    _aplicar_documento_resumen(
        datos, desde, hasta, sucursal, real, prueba, datos["comision"],
    )
    alcance_q = "sucursal" if usuario_id is None else "cajero"
    datos["impresion"] = {
        "modo": "imagen_servidor",
        "ancho_px": 384,
        "url": (
            "/terminal/reportes/dia/imagen"
            f"?desde={desde.isoformat()}&hasta={hasta.isoformat()}&alcance={alcance_q}"
        ),
        "fallback": "texto",
    }
    return datos


def _premios_pagados_sucursal(db, sucursal_id, desde, hasta, prueba):
    """Premios cobrados en la sucursal por fecha de pago (no por fecha de venta)."""
    total, _anteriores = _desglose_premios_pagados(
        db, desde, hasta, prueba, sucursal_id=sucursal_id, usuario_id=None,
    )
    return total


def _desglose_premios_pagados(db, desde, hasta, prueba, sucursal_id=None, usuario_id=None):
    """Pagos del rango por fecha de cobro. Cada pago cuenta una sola vez.

    Devuelve (total_pagado, anteriores_pagados) donde «anteriores» son pagos
    cuyo sorteo/ticket es anterior a ``desde``. ``total_pagado`` conserva el
    significado histórico de premios_pagados.
    """
    inicio = datetime.combine(desde, time.min)
    fin = datetime.combine(hasta, time.min) + timedelta(days=1)
    total = D(0)
    anteriores = D(0)
    q_jugadas = (
        db.query(Jugada)
        .join(Ticket, Jugada.ticket_id == Ticket.id)
        .filter(
            Ticket.es_prueba.is_(prueba),
            Jugada.pagada.is_(True),
            Jugada.pagado_en.isnot(None),
            Jugada.pagado_en >= inicio,
            Jugada.pagado_en < fin,
        )
    )
    if usuario_id is not None:
        q_jugadas = q_jugadas.filter(Jugada.pagado_por_usuario_id == usuario_id)
    else:
        q_jugadas = q_jugadas.filter(Ticket.pagado_en_sucursal_id == sucursal_id)
    vistos = set()
    for jugada in q_jugadas.all():
        vistos.add(jugada.id)
        monto = D(jugada.premio or 0)
        total += monto
        ticket = jugada.ticket
        fecha_sorteo = jugada.fecha or (ticket.fecha if ticket else None)
        if fecha_sorteo is not None and fecha_sorteo < desde:
            anteriores += monto
    q_tickets = db.query(Ticket).filter(
        Ticket.es_prueba.is_(prueba),
        Ticket.estado == "pagado",
        Ticket.pagado_en.isnot(None),
        Ticket.pagado_en >= inicio,
        Ticket.pagado_en < fin,
    )
    if usuario_id is not None:
        q_tickets = q_tickets.filter(Ticket.pagado_por_usuario_id == usuario_id)
    else:
        q_tickets = q_tickets.filter(Ticket.pagado_en_sucursal_id == sucursal_id)
    for ticket in q_tickets.all():
        if any(j.id in vistos for j in ticket.jugadas if j.pagada):
            continue
        monto = D(ticket.premio_total or 0)
        total += monto
        if ticket.fecha is not None and ticket.fecha < desde:
            anteriores += monto
    return total, anteriores


def _bloque_resumen(db, desde, hasta, sucursal_id, usuario_id, prueba):
    """Ventas por fecha de venta; premios pagados por fecha de cobro.

    Además separa premios de sorteos del período (fecha de sorteo/venta del
    ticket, incl. pendientes) y premios de sorteos anteriores pagados en el
    rango, para Resultado de ventas vs Efectivo de caja.
    """
    q = db.query(Ticket).filter(
        Ticket.fecha >= desde,
        Ticket.fecha <= hasta,
        Ticket.sucursal_vendedora_id == sucursal_id,
        Ticket.es_prueba.is_(prueba),
    )
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    tickets = q.order_by(Ticket.id).all()
    vigentes = [t for t in tickets if t.estado != "anulado"]
    nulos = [t for t in tickets if t.estado == "anulado"]
    # Informativo: tickets de este cajero/sucursal vendidos en el rango y pagados fuera.
    pagados_venta = [t for t in tickets if t.estado == "pagado"]
    otra = [t for t in pagados_venta if t.pagado_en_sucursal_id not in (None, sucursal_id)]
    pendientes = [
        t for t in tickets
        if t.estado in ("ganador", "parcial", "vendido") and _importe_sin_cobrar(t) > 0
    ]
    ventas = sum((D(t.total) for t in vigentes), D(0))
    if usuario_id is not None:
        premios_pagados, premios_anteriores = _desglose_premios_pagados(
            db, desde, hasta, prueba, usuario_id=usuario_id,
        )
    else:
        premios_pagados, premios_anteriores = _desglose_premios_pagados(
            db, desde, hasta, prueba, sucursal_id=sucursal_id,
        )
    premios_sorteos = _premios_ganadores_resumido(
        db, desde, hasta, prueba, sucursal_id=sucursal_id, usuario_id=usuario_id,
    )
    monto_pendiente = sum((_importe_sin_cobrar(t) for t in pendientes), D(0))
    pagado_otra = sum((D(t.premio_total) for t in otra), D(0))
    neto = D(ventas) - D(premios_pagados)
    return {
        "ventas": str(D(ventas)),
        "anulados_monto": str(D(sum((D(t.total) for t in nulos), D(0)))),
        "premios_pagados": str(D(premios_pagados)),
        "premios_sorteos_periodo": str(D(premios_sorteos)),
        "premios_anteriores_pagados": str(D(premios_anteriores)),
        "premios_pendientes": str(D(monto_pendiente)),
        "pagado_en_otra": str(D(pagado_otra)),
        "total_pagado": str(D(premios_pagados)),
        "neto": str(D(neto)),
        "quedo": str(D(neto)),
        "pendientes": [
            {"id": t.id, "premio": str(_importe_sin_cobrar(t)), "fecha": t.fecha.strftime("%d-%m-%Y")}
            for t in pendientes
        ],
    }


def _rd_informe(valor) -> str:
    """RD$ con miles y dos decimales. El signo negativo queda delante de RD$."""
    n = D(valor)
    cuerpo = f"{abs(n):,.2f}"
    return f"-RD${cuerpo}" if n < 0 else f"RD${cuerpo}"


def _recargas_informe():
    """Neto de recargas del informe.

    No hay producto de recargas: la misma regla del reporte de ventas deja
    su venta, comisión y neto en cero. Un fondeo de saldo de la sucursal
    no se suma aquí, porque mezclaría la caja operativa con este informe.
    Con neto cero, Total coincide con Balance. Si más adelante el neto
    tuviera movimiento, Total = Balance + ese neto.
    """
    return D(0)


def _etiqueta_premios_anteriores(desde, hasta) -> str:
    if desde == hasta:
        return "Premios de días anteriores pagados hoy"
    return "Premios de sorteos anteriores pagados en el período"


def _resumen_final(
    ventas,
    premios_pagados,
    comision,
    recargas,
    premios_sorteos_periodo=None,
    premios_anteriores_pagados=None,
    etiqueta_anteriores="Premios de días anteriores pagados hoy",
):
    """Arma el bloque del informe de caja de la terminal.

    - premios_pagados: por fecha de cobro (API; significado histórico).
    - Premios en pantalla/papel: premios de sorteos del período (afectan Balance).
    - Un pago de sorteo anterior solo aparece como referencia; no resta Balance/Total.
    - Balance = Total = Ventas − comisión − premios de sorteos del período (+ recargas en Total).
    """
    ventas = D(ventas)
    premios = D(premios_pagados)
    comision = D(comision)
    recargas = D(recargas)
    premios_sorteos = D(premios_sorteos_periodo if premios_sorteos_periodo is not None else 0)
    premios_anteriores = D(
        premios_anteriores_pagados if premios_anteriores_pagados is not None else 0
    )
    balance = D(ventas - comision - premios_sorteos)
    total = D(balance + recargas)
    numeros = {
        "ventas": str(ventas),
        "premios_pagados": str(premios),
        "premios_sorteos_periodo": str(premios_sorteos),
        "premios_anteriores_pagados": str(premios_anteriores),
        "comision": str(comision),
        "resultado_ventas": str(balance),
        "balance": str(balance),
        "recargas": str(recargas),
        "total": str(total),
    }
    # Los pagos de sorteos anteriores se conservan en premios_anteriores_pagados
    # (API) pero no se muestran en pantalla ni en el recibo.
    _ = etiqueta_anteriores
    orden = (
        ("Ventas", "ventas", False),
        ("Premios", "premios_sorteos_periodo", False),
        ("Comisión", "comision", False),
        ("Balance", "balance", False),
        ("Recargas", "recargas", False),
        ("Total", "total", True),
    )
    numeros["lineas"] = [
        {
            "concepto": etiqueta,
            "monto": _rd_informe(numeros[clave]),
            "destacar": destacar,
        }
        for etiqueta, clave, destacar in orden
    ]
    return numeros


def _comision_informe(paquete, prueba):
    if not paquete:
        return D(0)
    bloque = paquete.get("prueba") if prueba else paquete.get("real")
    if not bloque:
        return D(0)
    return D(bloque.get("comision") or 0)


def _periodo_informe(desde, hasta) -> str:
    if desde == hasta:
        return desde.strftime("%d/%m/%Y")
    return f"{desde.strftime('%d/%m/%Y')} al {hasta.strftime('%d/%m/%Y')}"


def _fila_texto_58(concepto, monto, ancho=32) -> str:
    """Una línea de 32 columnas, o el monto entero en la siguiente si no cabe."""
    concepto = str(concepto)
    monto = str(monto)
    if len(concepto) + 1 + len(monto) <= ancho:
        return concepto + (" " * (ancho - len(concepto) - len(monto))) + monto
    return concepto + "\n" + monto.rjust(ancho)


def _aplicar_documento_resumen(datos, desde, hasta, sucursal, real, prueba, comision):
    """Arma el documento que comparten la pantalla y el papel.

    Origen de cada bolsa (sin mezclar ni inventar):
    - oficial/real → tickets con es_prueba=False
    - prueba → tickets con es_prueba=True (bolsa de MODO_DESARROLLO)

    La pantalla muestra un solo RESUMEN FINAL. Si solo una bolsa tiene
    movimiento, esa pasa a oficial (sin rótulo PRUEBA). Si las dos tienen
    movimiento, no se elige ni se suman: se conservan ambas para no
    presentar ceros como si fueran el total del período.
    """
    from .recibos_imagen import seleccion_recibo

    recargas = _recargas_informe()
    etiqueta_ant = _etiqueta_premios_anteriores(desde, hasta)
    oficial = _resumen_final(
        real["ventas"],
        real["premios_pagados"],
        _comision_informe(comision, False),
        recargas,
        premios_sorteos_periodo=real.get("premios_sorteos_periodo"),
        premios_anteriores_pagados=real.get("premios_anteriores_pagados"),
        etiqueta_anteriores=etiqueta_ant,
    )
    prueba_final = None
    if prueba is not None:
        prueba_final = _resumen_final(
            prueba["ventas"],
            prueba["premios_pagados"],
            _comision_informe(comision, True),
            recargas,
            premios_sorteos_periodo=prueba.get("premios_sorteos_periodo"),
            premios_anteriores_pagados=prueba.get("premios_anteriores_pagados"),
            etiqueta_anteriores=etiqueta_ant,
        )
    elegido = seleccion_recibo(oficial, prueba_final)
    if elegido is not None:
        # Una sola bolsa activa: pantalla e impresión usan ese bloque.
        pantalla_oficial, pantalla_prueba = elegido, None
    else:
        # Dos bolsas con movimiento: no se asume cuál es el resumen del período.
        pantalla_oficial, pantalla_prueba = oficial, prueba_final
    datos["informe"] = {
        "banca": sucursal.nombre if sucursal else "BANCA MODERNA",
        "codigo": sucursal.codigo if sucursal else "",
        "cajera": datos.get("cajero") or "",
        "terminal": datos.get("terminal") or "",
        "periodo": _periodo_informe(desde, hasta),
        "oficial": pantalla_oficial,
        "prueba": pantalla_prueba,
    }
    datos["texto"] = _texto_resumen(datos)


def _texto_resumen(datos):
    """Texto de respaldo del papel. La pantalla usa informe y omite Impreso."""
    inf = datos["informe"]
    lineas = [
        str(inf["banca"]).upper(),
        "RESUMEN DE CAJA",
        f"Código: {inf['codigo']}",
        f"Cajera: {inf['cajera']}",
        f"Terminal: {inf['terminal']}",
        f"Período: {inf['periodo']}",
    ]
    if datos.get("impreso"):
        lineas.append(f"Impreso: {datos['impreso']}")
    from .recibos_imagen import AVISO_RECIBO_DOS_GRUPOS, concepto_papel, seleccion_recibo

    bloque = seleccion_recibo(inf.get("oficial"), inf.get("prueba"))
    if bloque is None:
        lineas.extend(["", AVISO_RECIBO_DOS_GRUPOS])
        return "\n".join(lineas)
    for fila in bloque.get("lineas") or []:
        lineas.append(_fila_texto_58(concepto_papel(fila["concepto"]), fila["monto"]))
    return "\n".join(lineas)


def resumen_mes(db, anio, mes, operador, sucursal, terminal, alcance="cajero"):
    """Historial diario del mes completo. No escribe ni borra historial."""
    if alcance not in ("cajero", "sucursal"):
        raise ErrorServicio(400, "El alcance debe ser cajero o sucursal")
    if alcance == "sucursal" and operador.rol not in ("admin", "supervisor"):
        raise ErrorServicio(403, "Su rol solo puede consultar su propio resumen")
    if mes < 1 or mes > 12:
        raise ErrorServicio(400, "Mes inválido")
    ultimo = calendar.monthrange(anio, mes)[1]
    usuario_id = None if alcance == "sucursal" else operador.id
    dias = []
    tot_ventas = D(0)
    tot_premios = D(0)
    for dia in range(1, ultimo + 1):
        fecha = datetime(anio, mes, dia).date()
        real = _bloque_resumen(db, fecha, fecha, sucursal.id, usuario_id, False)
        prueba = (
            _bloque_resumen(db, fecha, fecha, sucursal.id, usuario_id, True)
            if modo_desarrollo() else None
        )
        # En desarrollo la terminal opera con la bolsa de prueba.
        bloque = prueba if prueba is not None else real
        ventas = D(bloque["ventas"])
        premios = D(bloque["premios_pagados"])
        quedo = D(bloque["quedo"])
        tot_ventas += ventas
        tot_premios += premios
        dias.append({
            "dia": dia,
            "fecha": fecha.isoformat(),
            "ventas": str(ventas),
            "premios_pagados": str(premios),
            "quedo": str(quedo),
            "real": real,
            "prueba": prueba,
        })
    tot_quedo = tot_ventas - tot_premios
    desde_mes = datetime(anio, mes, 1).date()
    hasta_mes = datetime(anio, mes, ultimo).date()
    real_mes = _bloque_resumen(db, desde_mes, hasta_mes, sucursal.id, usuario_id, False)
    prueba_mes = (
        _bloque_resumen(db, desde_mes, hasta_mes, sucursal.id, usuario_id, True)
        if modo_desarrollo() else None
    )
    comision_mes = comision_periodo(db, desde_mes, hasta_mes, sucursal.id, usuario_id)
    ahora = ahora_local()
    datos = {
        "alcance": "sucursal" if usuario_id is None else "cajera autenticada",
        "puede_sucursal": operador.rol in ("admin", "supervisor"),
        "sucursal": sucursal.nombre if sucursal else "?",
        "terminal": terminal.serial_sunmi if terminal else "?",
        "cajero": operador.nombre,
        "anio": anio,
        "mes": mes,
        "mes_etiqueta": f"{mes:02d}/{anio}",
        "dias_en_mes": ultimo,
        "dias": dias,
        "totales": {
            "ventas": str(tot_ventas),
            "premios_pagados": str(tot_premios),
            "quedo": str(tot_quedo),
        },
        "desde": desde_mes.strftime("%d-%m-%Y"),
        "hasta": hasta_mes.strftime("%d-%m-%Y"),
        "banca": sucursal.nombre if sucursal else "BANCA MODERNA",
        "impreso": ahora.strftime("%d-%m-%Y %I:%M %p"),
    }
    _aplicar_documento_resumen(
        datos, desde_mes, hasta_mes, sucursal, real_mes, prueba_mes, comision_mes,
    )
    alcance_q = "sucursal" if usuario_id is None else "cajero"
    datos["impresion"] = {
        "modo": "imagen_servidor",
        "ancho_px": 384,
        "url": (
            "/terminal/reportes/mes/imagen"
            f"?anio={anio}&mes={mes}&alcance={alcance_q}"
        ),
        "fallback": "texto",
    }
    return datos


def _dia_guardado(momento):
    """La hora guardada es la de República Dominicana. Si viniera con zona, se convierte."""
    if momento is None:
        return None
    if momento.tzinfo is not None:
        return momento.astimezone(ZONA).date()
    return momento.date()


def _importe_sin_cobrar(ticket):
    """Lo que todavía no salió de caja, según jugadas ganadoras confirmadas."""
    pendiente = sum(
        (D(j.premio) for j in ticket.jugadas
         if j.evaluada and j.premio is not None and D(j.premio) > 0 and not j.pagada),
        D(0),
    )
    if pendiente > 0:
        return pendiente
    if ticket.estado == "ganador":
        return D(ticket.premio_total)
    return D(0)


def _premio_pendiente_valido(db, ticket):
    """Un pendiente es un ganador sin pagar cuyo resultado sigue respaldando el premio.

    Un resultado simulado solo respalda un ticket de prueba. Un ticket real
    exige un resultado confirmado o liquidado, y nunca uno simulado.
    Acepta cabeceras ganador/parcial y también vendido con premios ya
    evaluados (tickets multi-sorteo a media jornada).
    """
    if ticket.estado in ("anulado", "vencido", "pagado", "no_ganador"):
        return False
    if _importe_sin_cobrar(ticket) <= 0:
        return False
    jugadas = [
        j for j in ticket.jugadas
        if j.evaluada and j.premio is not None and D(j.premio) > 0 and not j.pagada
    ]
    if not jugadas:
        return False
    for jugada in jugadas:
        sorteos = [jugada.sorteo_id]
        if jugada.sorteo2_id:
            sorteos.append(jugada.sorteo2_id)
        for sorteo_id in sorteos:
            fila = db.query(Resultado).filter_by(sorteo_id=sorteo_id, fecha=jugada.fecha).first()
            if fila is None or fila.estado == "error_fuente":
                return False
            if fila.fuente == "simulado":
                if not ticket.es_prueba or fila.estado not in (
                    "propuesto", "en_verificacion", "confirmado", "liquidado",
                ):
                    return False
            elif not ticket.es_prueba and fila.estado not in ("confirmado", "liquidado"):
                return False
    return True


def _premios_dashboard_por_fecha_sorteo(db, desde, hasta, prueba, sucursal_id=None, usuario_id=None):
    """Dashboard RESUMEN: premios por fecha de sorteo (jugada.fecha), no por pagado_en.

    - pagados: jugadas cobradas con jugada.fecha en el rango (una sola vez).
    - pendientes: jugadas ganadoras sin cobrar con jugada.fecha en el rango.
    Multi-sorteo: cada jugada cae en su propia fecha. No escribe ni altera historial.
    """
    q = (
        db.query(Jugada)
        .join(Ticket, Jugada.ticket_id == Ticket.id)
        .filter(
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
            Jugada.fecha >= desde,
            Jugada.fecha <= hasta,
            Jugada.premio.isnot(None),
        )
    )
    if sucursal_id is not None:
        # Pagados: caja que cobró. Pendientes: banca vendedora (mismo criterio previo).
        q = q.filter(
            or_(
                and_(Jugada.pagada.is_(True), Ticket.pagado_en_sucursal_id == sucursal_id),
                and_(Jugada.pagada.is_(False), Ticket.sucursal_vendedora_id == sucursal_id),
            )
        )
    if usuario_id is not None:
        q = q.filter(
            or_(
                and_(Jugada.pagada.is_(True), Jugada.pagado_por_usuario_id == usuario_id),
                and_(Jugada.pagada.is_(False), Ticket.usuario_id == usuario_id),
            )
        )
    pagados = D(0)
    pendientes = D(0)
    vistos = set()
    for jugada in q.all():
        if jugada.id in vistos:
            continue
        ticket = jugada.ticket
        monto = D(jugada.premio or 0)
        if monto <= 0:
            continue
        if jugada.pagada:
            # Ya cobrada: cuenta en la fecha del sorteo; pagado_en solo queda en historial.
            vistos.add(jugada.id)
            pagados += monto
            continue
        if not _jugada_premio_completo_valido(db, ticket, jugada):
            continue
        vistos.add(jugada.id)
        pendientes += monto
    # Histórico: ticket pagado con premio en cabecera y sin jugadas marcadas pagadas.
    q_cab = db.query(Ticket).filter(
        Ticket.es_prueba.is_(prueba),
        Ticket.estado == "pagado",
        Ticket.fecha >= desde,
        Ticket.fecha <= hasta,
        Ticket.premio_total.isnot(None),
    )
    if sucursal_id is not None:
        q_cab = q_cab.filter(Ticket.pagado_en_sucursal_id == sucursal_id)
    if usuario_id is not None:
        q_cab = q_cab.filter(Ticket.pagado_por_usuario_id == usuario_id)
    for ticket in q_cab.all():
        if any(j.id in vistos for j in ticket.jugadas):
            continue
        if D(ticket.premio_total or 0) <= 0:
            continue
        pagados += D(ticket.premio_total)
    return pagados, pendientes


def _bloque_periodo(db, desde, hasta, prueba, sucursal_id=None, usuario_id=None):
    """Ventas por fecha de venta; premios del Dashboard por fecha de sorteo."""
    vendidos = (
        db.query(Ticket)
        .filter(
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
        )
        .order_by(Ticket.id)
        .all()
    )
    vistos = set()
    ventas = D(0)
    grupos = {}
    tickets = []
    for ticket in vendidos:
        if ticket.id in vistos:
            continue
        if sucursal_id is not None and ticket.sucursal_vendedora_id != sucursal_id:
            continue
        if usuario_id is not None and ticket.usuario_id != usuario_id:
            continue
        vistos.add(ticket.id)
        tickets.append(ticket)
        ventas += D(ticket.total)
        momento = ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time())
        pct = _porcentaje_vigente(db, ticket.usuario_id, momento)
        clave = (ticket.usuario_id, str(pct))
        grupos[clave] = grupos.get(clave, D(0)) + D(ticket.total)
    comision = D(0)
    for (_, pct), ventas_grupo in grupos.items():
        comision += D(ventas_grupo * D(pct) / D(100))
    # Dashboard: premios por jugada.fecha (sorteo). pagado_en solo en historial/auditoría.
    premios_pagados, premios_pendientes = _premios_dashboard_por_fecha_sorteo(
        db, desde, hasta, prueba, sucursal_id=sucursal_id, usuario_id=usuario_id,
    )
    return {
        "ventas": str(D(ventas)),
        "tickets": len(tickets),
        "premios_pagados": str(D(premios_pagados)),
        "premios_pendientes": str(D(premios_pendientes)),
        "neto": str(D(ventas - premios_pagados)),
        "comision": str(D(comision)),
    }


def resumen_inicio(db, desde, hasta, sucursal_id=None):
    """Resumen del panel. Reales y prueba viajan separados (auditoría); operativo es uno solo.

    Lectura pura: no escribe ni altera es_prueba / MODO_DESARROLLO / tickets.
    operativo = prueba si modo_desarrollo(), si no = reales. Nunca suma ambos.
    """
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    reales = _bloque_periodo(db, desde, hasta, False, sucursal_id)
    prueba = _bloque_periodo(db, desde, hasta, True, sucursal_id)
    en_desarrollo = modo_desarrollo()
    operativo = prueba if en_desarrollo else reales
    return {
        "zona": "America/Santo_Domingo",
        "hoy": ahora_local().date().isoformat(),
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "sucursal_id": sucursal_id,
        "reales": reales,
        "prueba": prueba,
        "operativo": operativo,
        "ledger_operativo": "prueba" if en_desarrollo else "reales",
        "modo_desarrollo": en_desarrollo,
    }


def reporte_resumen(db, desde, hasta, vista, sucursal_id=None, usuario_id=None):
    tickets = _tickets_rango(db, desde, hasta, sucursal_id, usuario_id)
    base = {"vista": vista, "desde": desde.isoformat(), "hasta": hasta.isoformat()}
    if vista == "final":
        vigentes = [t for t in tickets if t.estado != "anulado"]
        nulos = [t for t in tickets if t.estado == "anulado"]
        ventas = sum((D(t.total) for t in vigentes), D(0))
        # Ventas/pendientes = vendedor; premios pagados = quien cobró (caja).
        if usuario_id is not None:
            premios_pagados = _premios_pagados_por_cajero(db, usuario_id, desde, hasta, False)
            if modo_desarrollo():
                premios_pagados += _premios_pagados_por_cajero(db, usuario_id, desde, hasta, True)
        elif sucursal_id is not None:
            premios_pagados = _premios_pagados_sucursal(db, sucursal_id, desde, hasta, False)
            if modo_desarrollo():
                premios_pagados += _premios_pagados_sucursal(db, sucursal_id, desde, hasta, True)
        else:
            premios_pagados = sum((D(t.premio_total) for t in tickets if t.estado == "pagado"), D(0))
        premios_pendientes = sum(
            (
                _importe_sin_cobrar(t)
                for t in tickets
                if t.estado in ("ganador", "parcial", "vendido") and _importe_sin_cobrar(t) > 0
            ),
            D(0),
        )
        comision = D(0)
        for t in vigentes:
            suc = t.sucursal_vendedora
            if suc is not None:
                comision += D(t.total) * D(suc.comision_porcentaje) / D(100)
        base.update(
            {
                "total_tickets": len(tickets),
                "ventas": str(D(ventas)),
                "anulados_cantidad": len(nulos),
                "anulados_monto": str(D(sum((D(t.total) for t in nulos), D(0)))),
                "premios_pagados": str(D(premios_pagados)),
                "premios_pendientes": str(D(premios_pendientes)),
                "neto": str(D(ventas - premios_pagados)),
                "comision_total": str(D(comision)),
            }
        )
        return base
    if vista == "por_loteria":
        filas = {}
        for t in tickets:
            if t.estado == "anulado":
                continue
            for j in t.jugadas:
                nombre = j.sorteo.nombre if j.sorteo else "?"
                fila = filas.setdefault(
                    nombre, {"sorteo": nombre, "jugadas": 0, "ventas": D(0), "premios": D(0)}
                )
                fila["jugadas"] += 1
                fila["ventas"] += D(j.monto)
                if j.evaluada and j.premio is not None:
                    fila["premios"] += D(j.premio)
        base["filas"] = [
            {"sorteo": f["sorteo"], "jugadas": f["jugadas"],
             "ventas": str(D(f["ventas"])), "premios": str(D(f["premios"]))}
            for f in sorted(filas.values(), key=lambda x: x["sorteo"])
        ]
        return base
    if vista == "premios":  # todos los que ganaron (pagados o no)
        elegidos = [t for t in tickets if t.estado in ("ganador", "parcial", "pagado")]
    elif vista == "ganadores":  # ganadores aún sin pagar
        elegidos = [
            t for t in tickets
            if t.estado in ("ganador", "parcial", "vendido") and _importe_sin_cobrar(t) > 0
        ]
    elif vista == "pagados":
        elegidos = [t for t in tickets if t.estado == "pagado"]
    elif vista == "nulos":
        elegidos = [t for t in tickets if t.estado == "anulado"]
    else:
        raise ErrorServicio(400, f"Vista de reporte no válida: {vista}")
    base["tickets"] = [_ticket_resumen(db, t) for t in elegidos]
    base["cantidad"] = len(elegidos)
    if vista == "ganadores":
        monto = sum((_importe_sin_cobrar(t) for t in elegidos), D(0))
    elif vista == "nulos":
        monto = sum((D(t.total) for t in elegidos), D(0))
    else:
        monto = sum((D(t.premio_total) for t in elegidos), D(0))
    base["monto_total"] = str(D(monto))
    return base


def reporte_pendientes(db, desde, hasta, sucursal_id, usuario_id=None, detalle_premios=False,
                       es_prueba=False):
    """Pendientes de pago. Si usuario_id viene, solo tickets vendidos por esa cajera.

    es_prueba=True lista el ámbito de desarrollo (alineado con MODO_DESARROLLO);
    el panel consorcio sigue usando el ámbito real por defecto.
    """
    tickets = _tickets_rango(db, desde, hasta, sucursal_id, usuario_id, es_prueba=es_prueba)
    pendientes = [
        t for t in tickets
        if t.estado in ("ganador", "parcial", "vendido") and _importe_sin_cobrar(t) > 0
    ]
    pagados_en_otra = [
        t for t in tickets
        if t.estado == "pagado" and t.pagado_en_sucursal_id not in (None, sucursal_id)
    ]
    pagados = [t for t in tickets if t.estado == "pagado"]
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "sucursal_id": sucursal_id,
        "usuario_id": usuario_id,
        "pendientes": [
            _ticket_resumen(db, t, detalle_premios=detalle_premios) for t in pendientes
        ],
        "monto_pendiente": str(D(sum((_importe_sin_cobrar(t) for t in pendientes), D(0)))),
        "pagados_en_otra": [_ticket_resumen(db, t) for t in pagados_en_otra],
        "pagado_en_otra_monto": str(D(sum((D(t.premio_total) for t in pagados_en_otra), D(0)))),
        "total_pagado": str(D(sum((D(t.premio_total) for t in pagados), D(0)))),
    }


def pendientes_texto(db, desde, hasta, sucursal_id, terminal=None, usuario_id=None,
                     es_prueba=False):
    """Formato de texto imprimible en la térmica, como el observado en video 3."""
    sucursal = db.get(Sucursal, sucursal_id)
    rep = reporte_pendientes(db, desde, hasta, sucursal_id, usuario_id, es_prueba=es_prueba)
    ahora = ahora_local()
    lineas = [
        (sucursal.nombre if sucursal else "SUCURSAL").upper(),
        f"DEL DIA => {desde.strftime('%d-%m-%Y')} A {hasta.strftime('%d-%m-%Y')}",
        f"IMPRESO => {ahora.strftime('%d-%m-%Y %I:%M %p')}",
        f"Sucursal=> {sucursal.codigo if sucursal else '?'} "
        f"Terminal: {terminal.numero_terminal if terminal else '-'}",
        "Ticket Pendiente Pago",
        "Ticket | Ganado | Fecha",
    ]
    for t in rep["pendientes"]:
        lineas.append(f"{t['id']} | ${D(t['premio_total']):.2f} | {t['fecha']}")
    total = D(rep["monto_pendiente"]) + D(rep["total_pagado"])
    lineas += [
        f"Monto Pendiente: ${D(rep['monto_pendiente']):.2f}",
        f"Pagado En Otra Suc: ${D(rep['pagado_en_otra_monto']):.2f}",
        f"Total Pagado: ${D(rep['total_pagado']):.2f}",
        f"Total: ${total:.2f}",
    ]
    return "\n".join(lineas)


def _alcance_admin(db, usuario, sucursal_id):
    from . import permisos as perm

    if usuario is None or not (perm.es_admin_panel(usuario) or usuario.rol == "supervisor"):
        raise ErrorServicio(403, "Su rol no puede consultar la administración")
    return perm.resolver_filtro_sucursal(db, usuario, sucursal_id)


def _ultima_actividad(db, usuario_id):
    venta = db.query(func.max(Ticket.vendido_en)).filter(Ticket.usuario_id == usuario_id).scalar()
    movimiento = db.query(func.max(MovimientoCajera.creado_en)).filter(MovimientoCajera.usuario_id == usuario_id).scalar()
    momentos = [m for m in (venta, movimiento) if m is not None]
    if not momentos:
        return None
    return max(momentos).isoformat(sep=" ")


def _lineas_periodo(bloque):
    return [
        f"Vendido RD${bloque['ventas']}",
        f"Tickets {bloque['tickets']}",
        f"Premios pagados RD${bloque['premios_pagados']}",
        f"Premios pendientes RD${bloque['premios_pendientes']}",
        f"Neto RD${bloque['neto']}",
        f"Comisión RD${bloque['comision']}",
    ]


def panel_movil(db, usuario, seccion, desde, hasta, sucursal_id=None, usuario_id=None, texto=""):
    """Lectura del administrador en el teléfono. No vende, no paga y no mezcla las cajas."""
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    sucursal_id = _alcance_admin(db, usuario, sucursal_id)
    seccion = (seccion or "inicio").strip().lower()
    if seccion not in ("inicio", "ventas", "cajeras", "tickets", "premios", "caja", "reportes", "resultados"):
        raise ErrorServicio(400, "Sección desconocida")
    reales = _bloque_periodo(db, desde, hasta, False, sucursal_id, usuario_id)
    prueba = _bloque_periodo(db, desde, hasta, True, sucursal_id, usuario_id)
    base = {
        "seccion": seccion,
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "reales": reales,
        "prueba": prueba,
    }
    if seccion in ("inicio", "ventas", "reportes"):
        jugadas_reales = _contar_jugadas(db, desde, hasta, False, sucursal_id, usuario_id)
        jugadas_prueba = _contar_jugadas(db, desde, hasta, True, sucursal_id, usuario_id)
        base["jugadas_reales"] = jugadas_reales
        base["jugadas_prueba"] = jugadas_prueba
        base["por_cajera"] = _ventas_por_cajera(db, desde, hasta, sucursal_id)
        base["por_sucursal"] = _ventas_por_sucursal(db, desde, hasta, sucursal_id)
        base["lineas"] = (
            [f"{desde.isoformat()} a {hasta.isoformat()}", "REALES"]
            + _lineas_periodo(reales)
            + [f"Jugadas {jugadas_reales}", "PRUEBA"]
            + _lineas_periodo(prueba)
            + [f"Jugadas {jugadas_prueba}"]
        )
        return base
    if seccion == "resultados":
        from . import estabilizacion, resultados_auto
        from .models import Ticket

        from datetime import timedelta
        from .models import Resultado

        observaciones = estabilizacion.resumen_observaciones(db, hasta)
        momento = ahora_local()
        proceso = resultados_auto.estado_reloj(db, momento)
        pendientes = sum(
            1
            for t in db.query(Ticket).filter(Ticket.premio_total > 0).all()
            if t.estado in ("ganador", "parcial", "vendido") and _importe_sin_cobrar(t) > 0
        )
        recientes = (
            db.query(Resultado)
            .filter(
                Resultado.fuente == "conectate",
                Resultado.fecha.in_([momento.date(), momento.date() - timedelta(days=1)]),
            )
            .all()
        )
        provisionales = sum(1 for fila in recientes if fila.estado not in ("confirmado", "liquidado"))
        confirmados = sum(1 for fila in recientes if fila.estado in ("confirmado", "liquidado"))
        sin_resultado = sum(1 for fila in observaciones if fila["estado"] == "PENDIENTE")
        errores = proceso.get("errores_recientes") or []
        lineas = [
            f"Reloj {proceso['reloj']}",
            f"Última ejecución {proceso.get('ultima_ejecucion') or '—'}",
            f"Última consulta exitosa {proceso.get('ultima_consulta_ok') or '—'}",
            f"Próxima estimada {proceso.get('proxima_estimada') or '—'}",
            f"Recibidos {len(recientes)} · provisionales {provisionales} · confirmados {confirmados}",
            f"Sin resultado {sin_resultado}",
            f"Errores {errores[0] if errores else 'ninguno'}",
            f"Premios pendientes {pendientes}",
        ]
        for fila in observaciones:
            numero = fila["confirmado"] or fila["provisional"] or "—"
            lineas.append(
                f"{fila['sorteo']} · {fila['estado']} · {numero} · "
                f"lecturas {fila['lecturas']} · {fila['fuente'] or 'sin fuente'}"
            )
        base["observaciones"] = observaciones
        base["proceso"] = proceso
        base["premios_detectados"] = pendientes
        base["lineas"] = lineas
        return base
    if seccion == "cajeras":
        gente = []
        consulta = db.query(Usuario).filter(Usuario.rol == "operador").order_by(Usuario.nombre)
        if sucursal_id is not None:
            consulta = consulta.filter(Usuario.sucursal_id == sucursal_id)
        if usuario_id is not None:
            consulta = consulta.filter(Usuario.id == usuario_id)
        for cajera in consulta.all():
            sucursal = db.get(Sucursal, cajera.sucursal_id) if cajera.sucursal_id else None
            propios_reales = _bloque_periodo(db, desde, hasta, False, cajera.sucursal_id, cajera.id)
            propios_prueba = _bloque_periodo(db, desde, hasta, True, cajera.sucursal_id, cajera.id)
            gente.append({
                "id": cajera.id,
                "nombre": cajera.nombre,
                "usuario": cajera.usuario,
                "sucursal": sucursal.nombre if sucursal else "",
                "activo": bool(cajera.activo),
                "vendido_real": propios_reales["ventas"],
                "tickets_reales": propios_reales["tickets"],
                "premios_pagados_reales": propios_reales["premios_pagados"],
                "saldo_caja": str(D(cajera.saldo_caja or 0)),
                "saldo_caja_prueba": str(D(cajera.saldo_caja_prueba or 0)),
                "vendido_prueba": propios_prueba["ventas"],
                "tickets_prueba": propios_prueba["tickets"],
                "ultima_actividad": _ultima_actividad(db, cajera.id),
            })
        base["cajeras"] = gente
        base["lineas"] = [
            f"{c['nombre']} · {c['sucursal']} · {'activa' if c['activo'] else 'inactiva'} · "
            f"real RD${c['vendido_real']} · prueba RD${c['vendido_prueba']} · "
            f"caja RD${c['saldo_caja']} · prueba RD${c['saldo_caja_prueba']}"
            for c in gente
        ]
        return base
    if seccion == "tickets":
        filas = _buscar_tickets(db, desde, hasta, sucursal_id, usuario_id, texto)
        base["tickets"] = filas
        base["lineas"] = [
            f"#{t['id']} {t['serial']} {t['cajera']} {t['sucursal']} {t['estado']} RD${t['total']}"
            + (" PRUEBA" if t["es_prueba"] else "")
            for t in filas
        ]
        return base
    if seccion == "premios":
        premios = listar_ganadores(db, sucursal_id=sucursal_id, usuario_id=usuario_id)
        base["premios"] = premios
        base["lineas"] = [
            "REALES pendientes RD$" + premios["premios_pendientes"],
            "REALES pagados RD$" + premios["premios_pagados"],
            "PRUEBA " + str(len(premios["prueba"])) + " tickets",
        ]
        return base
    fondos = listar_fondos(db, sucursal_id, usuario_id)
    entregas = listar_entregas(db, usuario, sucursal_id)
    comisiones = resumen_comisiones(db, desde, hasta, sucursal_id, usuario_id)
    cuadres = db.query(Cuadre).order_by(Cuadre.id.desc())
    if sucursal_id is not None:
        cuadres = cuadres.filter(Cuadre.sucursal_id == sucursal_id)
    cuadres = [cuadre_a_dict(c) for c in cuadres.limit(20).all()]
    sucursales = []
    consulta_suc = db.query(Sucursal).order_by(Sucursal.codigo)
    if sucursal_id is not None:
        consulta_suc = consulta_suc.filter(Sucursal.id == sucursal_id)
    for sucursal in consulta_suc.all():
        cajas = consolidado_cajas(db, sucursal.id)
        sucursales.append({
            "id": sucursal.id,
            "nombre": sucursal.nombre,
            "caja_general": str(D(sucursal.saldo_actual)),
            "cajas_reales": cajas["cajas_reales"],
            "cajas_prueba": cajas["cajas_prueba"],
        })
    base["sucursales"] = sucursales
    base["fondos"] = fondos
    base["entregas"] = entregas
    base["comisiones"] = comisiones
    base["cuadres"] = cuadres
    lineas = []
    for sucursal in sucursales:
        lineas.append(
            f"{sucursal['nombre']} general RD${sucursal['caja_general']} · "
            f"cajeras RD${sucursal['cajas_reales']} · prueba RD${sucursal['cajas_prueba']}"
        )
    lineas.append(f"Fondos {len(fondos)}")
    lineas.append(f"Entregas {len(entregas['reales']) + len(entregas['prueba'])}")
    for cuadre in cuadres:
        if cuadre["diferencia"] is not None:
            lineas.append(f"Cuadre {cuadre['fecha']} diferencia RD${cuadre['diferencia']}")
    base["lineas"] = lineas
    return base


def _contar_jugadas(db, desde, hasta, prueba, sucursal_id, usuario_id):
    consulta = (
        db.query(Jugada)
        .join(Ticket, Jugada.ticket_id == Ticket.id)
        .filter(
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
        )
    )
    if sucursal_id is not None:
        consulta = consulta.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        consulta = consulta.filter(Ticket.usuario_id == usuario_id)
    return consulta.count()


def _estado_usuario_panel(u):
    if getattr(u, "eliminado", False):
        return "ELIMINADO"
    return "ACTIVO" if u.activo else "BLOQUEADO"


def _premios_pagados_por_cajero(db, usuario_id, desde, hasta, prueba):
    """Premios cobrados por este cajero (no por el vendedor del ticket)."""
    total, _anteriores = _desglose_premios_pagados(
        db, desde, hasta, prueba, usuario_id=usuario_id,
    )
    return total


def _periodo_ventas_cajero(db, cajero, desde, hasta, prueba):
    tickets = (
        db.query(Ticket)
        .filter(
            Ticket.usuario_id == cajero.id,
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
        )
        .all()
    )
    brutas = sum((D(t.total) for t in tickets), D(0))
    anulados = [t for t in tickets if t.estado == "anulado"]
    anulaciones = sum((D(t.total) for t in anulados), D(0))
    vigentes = [t for t in tickets if t.estado != "anulado"]
    netas = sum((D(t.total) for t in vigentes), D(0))
    premios = _premios_pagados_por_cajero(db, cajero.id, desde, hasta, prueba)
    return {
        "ventas_brutas": str(D(brutas)),
        "anulaciones": str(D(anulaciones)),
        "ventas_netas": str(D(netas)),
        "premios_pagados": str(D(premios)),
        "recaudacion": str(D(netas - premios)),
        "tickets_vendidos": len(tickets),
        "tickets_anulados": len(anulados),
        "tickets_vigentes": len(vigentes),
    }


def _ultima_operacion_cajero(db, usuario_id):
    momentos = []
    t = (
        db.query(Ticket.vendido_en)
        .filter(Ticket.usuario_id == usuario_id, Ticket.vendido_en.isnot(None))
        .order_by(Ticket.vendido_en.desc())
        .first()
    )
    if t and t[0]:
        momentos.append(t[0])
    p = (
        db.query(Ticket.pagado_en)
        .filter(Ticket.pagado_por_usuario_id == usuario_id, Ticket.pagado_en.isnot(None))
        .order_by(Ticket.pagado_en.desc())
        .first()
    )
    if p and p[0]:
        momentos.append(p[0])
    j = (
        db.query(Jugada.pagado_en)
        .filter(Jugada.pagado_por_usuario_id == usuario_id, Jugada.pagado_en.isnot(None))
        .order_by(Jugada.pagado_en.desc())
        .first()
    )
    if j and j[0]:
        momentos.append(j[0])
    m = (
        db.query(MovimientoCajera.creado_en)
        .filter(MovimientoCajera.usuario_id == usuario_id, MovimientoCajera.creado_en.isnot(None))
        .order_by(MovimientoCajera.creado_en.desc())
        .first()
    )
    if m and m[0]:
        momentos.append(m[0])
    if not momentos:
        return None
    return max(momentos).isoformat(sep=" ")


def resumen_ventas_cajeros(db, admin, desde, hasta, sucursal_id=None, usuario_id=None):
    """Listado admin: un bloque por cajero, premios atribuidos a quien pagó."""
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede consultar las ventas por cajero")
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    sucursal_id = perm.resolver_filtro_sucursal(db, admin, sucursal_id)
    q = db.query(Usuario).filter(Usuario.rol == "operador").order_by(Usuario.nombre)
    if sucursal_id is not None:
        q = q.filter(Usuario.sucursal_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Usuario.id == usuario_id)
    # Operativos + eliminados con historial en el período.
    cajeros = q.all()
    prueba = modo_desarrollo()
    filas = []
    for cajero in cajeros:
        periodo = _periodo_ventas_cajero(db, cajero, desde, hasta, prueba)
        if getattr(cajero, "eliminado", False):
            if float(periodo["tickets_vigentes"]) == 0 and float(periodo["premios_pagados"]) == 0:
                continue
        caja = indicadores_caja(db, cajero)
        ciclo = metricas_ciclo_perfil(db, cajero, prueba=prueba)
        suc = db.get(Sucursal, cajero.sucursal_id) if cajero.sucursal_id else None
        # Ventas/tickets/premios = período DESDE/HASTA (anulados fuera del conteo).
        # ventas_ciclo / MI CAJA / entregas siguen siendo del ciclo abierto (no se pisan).
        filas.append({
            "usuario_id": cajero.id,
            "nombre": cajero.nombre,
            "usuario": cajero.usuario,
            "sucursal_id": cajero.sucursal_id,
            "sucursal": suc.nombre if suc else "—",
            "estado": _estado_usuario_panel(cajero),
            "activo": bool(cajero.activo),
            "eliminado": bool(getattr(cajero, "eliminado", False)),
            **periodo,
            "tickets_vendidos": int(periodo["tickets_vigentes"]),
            "ventas_ciclo": ciclo["ventas_ciclo"],
            "ciclo_desde": ciclo["ciclo_desde"],
            "fondo_asignado": caja["fondo_asignado"],
            "entregas": caja["entregas_ciclo"],
            "mi_caja": caja["mi_caja"],
            "recaudacion_ciclo": caja["recaudacion_ciclo"],
            "ultima_operacion": _ultima_operacion_cajero(db, cajero.id),
            "es_prueba": prueba,
        })
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "zona": "America/Santo_Domingo",
        "hoy": ahora_local().date().isoformat(),
        "es_prueba": prueba,
        "cajeros": filas,
        "total_cajeros": len(filas),
    }


def _resultado_periodo_cajera(db, cajero, desde, hasta, prueba):
    """Ventas válidas, premios pagados y comisión ganada del rango. No toca el ciclo ni MI CAJA.

    Usa el mismo desglose de Ventas Resumidas: la comisión es la del porcentaje
    vigente en cada venta, una sola vez, esté pagada o pendiente.
    """
    periodo = _periodo_ventas_cajero(db, cajero, desde, hasta, prueba)
    venta = D(0)
    premios = D(0)
    comision = D(0)
    sucursal = db.get(Sucursal, cajero.sucursal_id) if cajero.sucursal_id else None
    if sucursal is not None:
        filas, _total = _desglose_cajeros_resumido(db, sucursal, desde, hasta, prueba)
        mia = next((fila for fila in filas if fila["usuario_id"] == cajero.id), None)
        if mia is not None:
            venta = D(mia["venta"])
            premios = D(mia["premios"])
            comision = D(mia["comision"])
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "ventas_validas": str(D(venta)),
        "premios_pagados": str(D(premios)),
        "comision": str(D(comision)),
        "tickets_anulados": int(periodo["tickets_anulados"]),
        "quedo": str(D(venta - premios - comision)),
    }


def detalle_ventas_cajero(db, admin, usuario_id, desde, hasta):
    from . import permisos as perm

    if admin is None or not perm.es_admin_panel(admin):
        raise ErrorServicio(403, "Solo un administrador puede consultar el detalle de un cajero")
    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")
    cajero = db.get(Usuario, usuario_id)
    if cajero is None or cajero.rol != "operador":
        raise ErrorServicio(404, "Cajero no encontrado")
    perm.assert_usuario_en_alcance(db, admin, cajero)
    prueba = modo_desarrollo()
    resumen = resumen_ventas_cajeros(db, admin, desde, hasta, None, usuario_id)
    fila = next((f for f in resumen["cajeros"] if f["usuario_id"] == usuario_id), None)
    ciclo = metricas_ciclo_perfil(db, cajero, prueba=prueba)
    caja = indicadores_caja(db, cajero)
    if fila is None:
        suc = db.get(Sucursal, cajero.sucursal_id) if cajero.sucursal_id else None
        periodo = _periodo_ventas_cajero(db, cajero, desde, hasta, prueba)
        fila = {
            "usuario_id": cajero.id, "nombre": cajero.nombre, "usuario": cajero.usuario,
            "sucursal_id": cajero.sucursal_id, "sucursal": suc.nombre if suc else "—",
            "estado": _estado_usuario_panel(cajero), **periodo,
            "tickets_vendidos": int(periodo["tickets_vigentes"]),
            "ventas_ciclo": ciclo["ventas_ciclo"],
            "ciclo_desde": ciclo["ciclo_desde"],
            "fondo_asignado": caja["fondo_asignado"], "entregas": caja["entregas_ciclo"],
            "mi_caja": caja["mi_caja"], "recaudacion_ciclo": caja["recaudacion_ciclo"],
            "ultima_operacion": _ultima_operacion_cajero(db, cajero.id), "es_prueba": prueba,
        }
    # Período (DESDE/HASTA) manda en ventas/tickets/premios del módulo.
    # MI CAJA, entregas, fondo y ventas_ciclo (ciclo abierto) no se alteran aquí.
    fila = dict(fila)
    fila["ventas_ciclo"] = ciclo["ventas_ciclo"]
    fila["ciclo_desde"] = ciclo["ciclo_desde"]
    fila["fondo_asignado"] = caja["fondo_asignado"]
    fila["entregas"] = caja["entregas_ciclo"]
    fila["mi_caja"] = caja["mi_caja"]
    fila["recaudacion_ciclo"] = caja["recaudacion_ciclo"]
    # Misma fuente que el bloqueo de cierre de ciclo (premios_pendientes_mios).
    fila["premios_pendientes"] = caja.get("premios_pendientes_mios") or "0.00"

    # Historial de tickets/premios del rango de fechas (independiente del ciclo).
    inicio_pagos = datetime.combine(desde, time.min)
    fin_pagos = datetime.combine(hasta, time.min) + timedelta(days=1)
    q_tickets = db.query(Ticket).filter(
        Ticket.usuario_id == cajero.id,
        Ticket.es_prueba.is_(prueba),
        Ticket.fecha >= desde,
        Ticket.fecha <= hasta,
        Ticket.estado != "anulado",
    )
    tickets = q_tickets.order_by(Ticket.id.desc()).limit(200).all()
    q_pagos = (
        db.query(Jugada)
        .join(Ticket, Jugada.ticket_id == Ticket.id)
        .filter(
            Ticket.es_prueba.is_(prueba),
            Jugada.pagada.is_(True),
            Jugada.pagado_por_usuario_id == cajero.id,
            Jugada.pagado_en.isnot(None),
            Jugada.pagado_en >= inicio_pagos,
            Jugada.pagado_en < fin_pagos,
        )
    )
    pagos = q_pagos.order_by(Jugada.pagado_en.desc()).limit(200).all()
    # Movimientos de caja: siguen el ciclo abierto (MI CAJA / entregas).
    q_movs = db.query(MovimientoCajera).filter(MovimientoCajera.usuario_id == cajero.id)
    marca = cajero.ciclo_caja_prueba_movimiento_id if prueba else cajero.ciclo_caja_movimiento_id
    if marca:
        q_movs = q_movs.filter(MovimientoCajera.id > marca)
    movs = q_movs.order_by(MovimientoCajera.id.desc()).limit(300).all()
    fondos = (
        db.query(FondoAsignado)
        .filter(FondoAsignado.usuario_id == cajero.id)
        .order_by(FondoAsignado.id.desc())
        .limit(50)
        .all()
    )
    historial_ventas = []
    for t in tickets:
        historial_ventas.append({
            "id": t.id, "serial": t.serial, "fecha": t.fecha.isoformat(),
            "vendido_en": t.vendido_en.isoformat(sep=" ") if t.vendido_en else None,
            "total": str(D(t.total)), "estado": t.estado,
            "premio_total": str(D(t.premio_total or 0)),
            "rol": "vendedor",
        })
    historial_pagos = []
    for j in pagos:
        ticket = j.ticket
        vendedor = db.get(Usuario, ticket.usuario_id) if ticket and ticket.usuario_id else None
        historial_pagos.append({
            "ticket_id": ticket.id if ticket else None,
            "serial": ticket.serial if ticket else "",
            "jugada_id": j.id,
            "numeros": j.numeros,
            "premio": str(D(j.premio or 0)),
            "pagado_en": j.pagado_en.isoformat(sep=" ") if j.pagado_en else None,
            "vendedor": vendedor.nombre if vendedor else "",
            "vendedor_usuario": vendedor.usuario if vendedor else "",
            "rol": "pagador",
        })
    movimientos = [{
        "id": m.id, "tipo": m.tipo, "monto": str(D(m.monto)),
        "referencia": m.referencia or "", "motivo": m.motivo or "",
        "creado_en": m.creado_en.isoformat(sep=" ") if m.creado_en else None,
        "saldo_resultante": str(D(m.saldo_resultante)) if m.saldo_resultante is not None else None,
    } for m in movs]
    saldo = saldo_comision_cajera(db, cajero, prueba=bool(prueba))
    cond_cierre = _condiciones_cierre_ciclo(db, cajero, prueba=bool(prueba))
    historial_pagos_comision = listar_pagos_comision(
        db, sucursal_id=cajero.sucursal_id, usuario_id=cajero.id, es_prueba=bool(prueba),
    )
    historial_cierres = listar_cierres_ciclo(
        db, sucursal_id=cajero.sucursal_id, usuario_id=cajero.id, es_prueba=bool(prueba),
    )
    comision = {
        "porcentaje_vigente": saldo["porcentaje_vigente"],
        "porcentaje_periodo": None,
        "comision": saldo["comision_acumulada"],
        "comision_periodo": saldo["comision_acumulada"],
        "comision_acumulada": saldo["comision_acumulada"],
        "comision_pagada": saldo["comision_pagada"],
        "comision_pendiente": saldo["comision_pendiente"],
        "pagado_en_exceso": saldo["pagado_en_exceso"],
        "ventas_validas": saldo["ventas_validas"],
        "ventas_sin_porcentaje": saldo.get("ventas_sin_porcentaje") or "0.00",
        "tickets_sin_porcentaje": int(saldo.get("tickets_sin_porcentaje") or 0),
        "tickets_vendidos": int(saldo["tickets_vendidos"] or 0),
        "tickets_anulados": int(saldo["tickets_anulados"] or 0),
        "desglose": saldo.get("desglose") or [],
        "ciclo_desde": saldo.get("ciclo_desde"),
        "nota_balance": saldo.get("nota_balance"),
        "historial_pagos": historial_pagos_comision,
        "historial_cierres": historial_cierres,
        "puede_cerrar_ciclo": cond_cierre["puede_cerrar"],
        "bloqueos_cierre": cond_cierre["bloqueos"],
        "requiere_pago_para_cerrar": cond_cierre["requiere_pago"],
        "premios_pendientes": cond_cierre["premios_pendientes"],
        "descuenta_mi_caja": False,
        "descuenta_caja_general": False,
        "informativa": True,
    }
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "resumen": fila,
        "resultado_periodo": _resultado_periodo_cajera(db, cajero, desde, hasta, prueba),
        "comision": comision,
        "ventas": historial_ventas,
        "premios_pagados": historial_pagos,
        "movimientos": movimientos,
        "fondos": [fondo_a_dict(db, f) for f in fondos],
        "es_prueba": prueba,
    }


def _ventas_por_cajera(db, desde, hasta, sucursal_id):
    consulta = db.query(Usuario).filter(Usuario.rol == "operador").order_by(Usuario.nombre)
    if sucursal_id is not None:
        consulta = consulta.filter(Usuario.sucursal_id == sucursal_id)
    filas = []
    for cajera in consulta.all():
        if getattr(cajera, "eliminado", False):
            continue
        reales = _bloque_periodo(db, desde, hasta, False, cajera.sucursal_id, cajera.id)
        prueba = _bloque_periodo(db, desde, hasta, True, cajera.sucursal_id, cajera.id)
        filas.append({
            "usuario_id": cajera.id,
            "nombre": cajera.nombre,
            "real": reales["ventas"],
            "prueba": prueba["ventas"],
            "tickets_reales": reales["tickets"],
            "tickets_prueba": prueba["tickets"],
        })
    return filas


def _ventas_por_sucursal(db, desde, hasta, sucursal_id):
    consulta = db.query(Sucursal).order_by(Sucursal.codigo)
    if sucursal_id is not None:
        consulta = consulta.filter(Sucursal.id == sucursal_id)
    filas = []
    for sucursal in consulta.all():
        reales = _bloque_periodo(db, desde, hasta, False, sucursal.id, None)
        prueba = _bloque_periodo(db, desde, hasta, True, sucursal.id, None)
        filas.append({
            "sucursal_id": sucursal.id,
            "nombre": sucursal.nombre,
            "real": reales["ventas"],
            "prueba": prueba["ventas"],
        })
    return filas


def _buscar_tickets(db, desde, hasta, sucursal_id, usuario_id, texto):
    consulta = db.query(Ticket).filter(Ticket.fecha >= desde, Ticket.fecha <= hasta)
    if sucursal_id is not None:
        consulta = consulta.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        consulta = consulta.filter(Ticket.usuario_id == usuario_id)
    texto = (texto or "").strip()
    if texto.isdigit():
        consulta = consulta.filter(Ticket.id == int(texto))
    elif texto:
        like = f"%{texto.lower()}%"
        consulta = (
            consulta.outerjoin(Usuario, Ticket.usuario_id == Usuario.id)
            .outerjoin(Sucursal, Ticket.sucursal_vendedora_id == Sucursal.id)
            .filter(or_(
                func.lower(Ticket.serial).like(like),
                func.lower(Usuario.nombre).like(like),
                func.lower(Sucursal.nombre).like(like),
            ))
        )
    filas = []
    for ticket in consulta.order_by(Ticket.id.desc()).limit(80).all():
        cajera = db.get(Usuario, ticket.usuario_id) if ticket.usuario_id else None
        sucursal = ticket.sucursal_vendedora
        jugadas = []
        for jugada in ticket.jugadas:
            loterias = [jugada.sorteo.nombre] if jugada.sorteo else []
            if jugada.sorteo2 is not None:
                loterias.append(jugada.sorteo2.nombre)
            jugadas.append({
                "tipo": jugada.tipo.codigo if jugada.tipo else "",
                "numeros": jugada.numeros,
                "monto": str(D(jugada.monto)),
                "loterias": loterias,
                "premio": str(D(jugada.premio or 0)),
            })
        filas.append({
            "id": ticket.id,
            "serial": ticket.serial,
            "cajera": cajera.nombre if cajera else "",
            "sucursal": sucursal.nombre if sucursal else "",
            "vendido_en": ticket.vendido_en.isoformat(sep=" ") if ticket.vendido_en else "",
            "fecha": ticket.fecha.isoformat(),
            "total": str(D(ticket.total)),
            "estado": ticket.estado,
            "premio_total": str(D(ticket.premio_total)),
            "es_prueba": bool(ticket.es_prueba),
            "jugadas": jugadas,
        })
    return filas


# ------------------------------------------------------ reporte ventas resumido
GRUPO_PRINCIPAL_ID = "principal"
GRUPO_PRINCIPAL_NOMBRE = "GRUPO PRINCIPAL"


def _grupo_de_sucursal(sucursal):
    """Agrupación virtual hasta existir modelo de grupos. Una sola empresa local."""
    return GRUPO_PRINCIPAL_ID, GRUPO_PRINCIPAL_NOMBRE


def _ruta_de_sucursal(sucursal):
    """Sin modelo de rutas: None = sin ruta asignada."""
    return None


def filtros_ventas_resumido(db, admin):
    """Opciones de filtro autorizadas para el reporte (alcance del actor)."""
    from . import permisos as perm

    q = db.query(Sucursal).order_by(Sucursal.codigo)
    q = perm.filtrar_query_sucursal(q, Sucursal.id, db, admin)
    bancas = []
    for s in q.all():
        gid, gnom = _grupo_de_sucursal(s)
        bancas.append({
            "id": s.id,
            "codigo": s.codigo,
            "nombre": s.nombre,
            "grupo_id": gid,
            "grupo_nombre": gnom,
            "ruta_id": _ruta_de_sucursal(s),
            "comision_porcentaje": str(D(s.comision_porcentaje)),
            "activa": bool(s.activa),
        })
    grupos = [{"id": GRUPO_PRINCIPAL_ID, "nombre": GRUPO_PRINCIPAL_NOMBRE}]
    # Sin rutas en el esquema actual; el selector queda con TODAS.
    rutas = []
    return {
        "grupos": grupos,
        "bancas": bancas,
        "rutas": rutas,
        "incluye_recargas": False,
        "empresa": "BANCA MODERNA",
    }


def _jugada_premio_completo_valido(db, ticket, jugada, resultados=None):
    """Premio ganador válido para Ventas Resumido: importe completo, una sola vez.

    Entra pagado, parcial o pendiente. El pendiente exige resultado que lo respalde.
    Si ``resultados`` es un dict {(sorteo_id, fecha): Resultado}, no consulta la BD.
    """
    if ticket.estado == "anulado":
        return False
    if not jugada.evaluada or jugada.premio is None or D(jugada.premio) <= 0:
        return False
    if jugada.pagada:
        return True
    sorteos = [jugada.sorteo_id]
    if jugada.sorteo2_id:
        sorteos.append(jugada.sorteo2_id)
    for sorteo_id in sorteos:
        if not sorteo_id:
            continue
        if resultados is not None:
            fila = resultados.get((sorteo_id, jugada.fecha))
        else:
            fila = db.query(Resultado).filter_by(sorteo_id=sorteo_id, fecha=jugada.fecha).first()
        if fila is None or fila.estado == "error_fuente":
            return False
        if fila.fuente == "simulado":
            if not ticket.es_prueba or fila.estado not in (
                "propuesto", "en_verificacion", "confirmado", "liquidado",
            ):
                return False
        elif not ticket.es_prueba and fila.estado not in ("confirmado", "liquidado"):
            return False
    return True


def _cargar_resultados_resumido(db, tickets):
    """Una sola consulta de Resultado para las jugadas pendientes del lote."""
    pares = set()
    for ticket in tickets:
        for jugada in ticket.jugadas:
            if jugada.pagada:
                continue
            if not jugada.evaluada or jugada.premio is None or D(jugada.premio) <= 0:
                continue
            if jugada.sorteo_id:
                pares.add((jugada.sorteo_id, jugada.fecha))
            if jugada.sorteo2_id:
                pares.add((jugada.sorteo2_id, jugada.fecha))
    if not pares:
        return {}
    fechas = {fecha for _, fecha in pares}
    sorteos = {sorteo_id for sorteo_id, _ in pares}
    salida = {}
    for fila in (
        db.query(Resultado)
        .filter(Resultado.fecha.in_(list(fechas)), Resultado.sorteo_id.in_(list(sorteos)))
        .all()
    ):
        clave = (fila.sorteo_id, fila.fecha)
        if clave in pares:
            salida[clave] = fila
    return salida


def _porcentajes_resumido_cache(db, usuario_ids):
    """usuario_id -> comisiones ordenadas (vigente_desde DESC, id DESC)."""
    cache = {uid: [] for uid in usuario_ids}
    if not usuario_ids:
        return cache
    filas = (
        db.query(ComisionCajera)
        .filter(ComisionCajera.usuario_id.in_(list(usuario_ids)))
        .order_by(ComisionCajera.vigente_desde.desc(), ComisionCajera.id.desc())
        .all()
    )
    for fila in filas:
        cache.setdefault(fila.usuario_id, []).append(fila)
    return cache


def _porcentaje_desde_cache(cache, usuario_id, momento):
    for fila in cache.get(usuario_id, []):
        if fila.vigente_desde <= momento:
            return D(fila.porcentaje)
    return D(0)


def _premio_ticket_resumido(db, ticket, resultados):
    """Premio completo de un ticket (jugadas válidas o cabecera histórica)."""
    premio_ticket = D(0)
    hubo = False
    for jugada in ticket.jugadas:
        if not _jugada_premio_completo_valido(db, ticket, jugada, resultados=resultados):
            continue
        premio_ticket += D(jugada.premio)
        hubo = True
    if not hubo and ticket.estado == "pagado" and D(ticket.premio_total or 0) > 0:
        premio_ticket = D(ticket.premio_total)
    return D(premio_ticket)


def _desglose_desde_tickets(tickets, usuarios, pct_cache, resultados, db):
    """Arma cajeros + comisión + premios totales a partir de un lote ya cargado."""
    ventas = {}
    premios = {}
    venta_total = D(0)
    premios_total = D(0)
    for ticket in tickets:
        venta_total += D(ticket.total)
        uid = ticket.usuario_id
        usuario = usuarios.get(uid) if uid else None
        item = ventas.setdefault(uid, {
            "nombre": usuario.nombre if usuario else None,
            "venta": D(0),
            "grupos": {},
        })
        item["venta"] += D(ticket.total)
        momento = ticket.vendido_en or datetime.combine(ticket.fecha, datetime.min.time())
        pct = _porcentaje_desde_cache(pct_cache, uid, momento) if uid else D(0)
        clave = str(pct)
        item["grupos"][clave] = item["grupos"].get(clave, D(0)) + D(ticket.total)

        premio_ticket = _premio_ticket_resumido(db, ticket, resultados)
        if premio_ticket > 0:
            premios_total += premio_ticket
            if uid:
                fila_p = premios.setdefault(uid, {
                    "nombre": usuario.nombre if usuario else None,
                    "monto": D(0),
                })
                fila_p["monto"] += premio_ticket

    salida = []
    total_comision = D(0)
    for uid in set(ventas) | set(premios):
        venta_fila = ventas.get(uid)
        premio_fila = premios.get(uid)
        venta = venta_fila["venta"] if venta_fila else D(0)
        comision = D(0)
        if venta_fila:
            for clave, monto in venta_fila["grupos"].items():
                comision += D(D(monto) * D(clave) / D(100))
        premio = premio_fila["monto"] if premio_fila else D(0)
        if venta == 0 and premio == 0:
            continue
        nombre = (
            (venta_fila or {}).get("nombre")
            or (premio_fila or {}).get("nombre")
            or "Sin cajero asignado"
        )
        neto = D(venta - comision)
        total_comision += comision
        salida.append({
            "usuario_id": uid,
            "nombre": nombre,
            "venta": str(D(venta)),
            "comision": str(D(comision)),
            "neto": str(neto),
            "premios": str(D(premio)),
            "resultado": str(D(neto - premio)),
        })
    salida.sort(key=lambda fila: ((fila["nombre"] or "").lower(), fila["usuario_id"] or 0))
    return salida, D(total_comision), D(venta_total), D(premios_total)


def _premios_ganadores_resumido(db, desde, hasta, prueba, sucursal_id=None, usuario_id=None):
    """Suma el premio completo de cada jugada ganadora válida de tickets del rango.

    Fecha = venta del ticket (no la de pago). Cada jugada cuenta una sola vez,
    esté pagada, parcial o pendiente. No escribe datos.
    """
    q = (
        db.query(Ticket)
        .options(selectinload(Ticket.jugadas))
        .filter(
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
        )
        .order_by(Ticket.id)
    )
    if sucursal_id is not None:
        q = q.filter(Ticket.sucursal_vendedora_id == sucursal_id)
    if usuario_id is not None:
        q = q.filter(Ticket.usuario_id == usuario_id)
    tickets = q.all()
    resultados = _cargar_resultados_resumido(db, tickets)
    total = D(0)
    for ticket in tickets:
        total += _premio_ticket_resumido(db, ticket, resultados)
    return D(total)


def _desglose_cajeros_resumido(db, sucursal, desde, hasta, prueba):
    """Cajeros bajo una banca. Su comisión suma a la fila de la banca.

    Venta y comisión: tickets no anulados del rango, con el % del perfil
    vigente al momento de cada venta. Premios: importe completo de cada
    premio ganador válido de los tickets que vendió (pagado, parcial o
    pendiente), una sola vez. Resultado = Neto − Premios.
    """
    tickets = (
        db.query(Ticket)
        .options(selectinload(Ticket.jugadas))
        .filter(
            Ticket.sucursal_vendedora_id == sucursal.id,
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
        )
        .order_by(Ticket.id)
        .all()
    )
    resultados = _cargar_resultados_resumido(db, tickets)
    uids = {t.usuario_id for t in tickets if t.usuario_id}
    usuarios = {}
    if uids:
        usuarios = {
            u.id: u for u in db.query(Usuario).filter(Usuario.id.in_(list(uids))).all()
        }
    pct_cache = _porcentajes_resumido_cache(db, uids)
    cajeros, total_comision, _, _ = _desglose_desde_tickets(
        tickets, usuarios, pct_cache, resultados, db,
    )
    return cajeros, total_comision


def _fila_banca_resumido(db, sucursal, desde, hasta, prueba):
    """Una fila contable por banca. Fórmulas del reporte Ventas Resumido:

    Comisión = suma de comisiones de sus cajeras en el rango (también sin desglose)
    Neto = Venta − Comisión
    Premios = importe completo de cada premio ganador válido del rango (una vez)
    Resultado lotería = Neto − Premios
    Recargas: no hay producto; columnas en 0 / omitidas en UI si incluye_recargas=false
    Resultado total = resultado lotería + neto de recargas

    Una sola carga de tickets (+ jugadas), resultados y comisiones: evita el
    triple recorrido y las consultas N+1 a Resultado / ComisionCajera / Usuario.
    """
    tickets = (
        db.query(Ticket)
        .options(selectinload(Ticket.jugadas))
        .filter(
            Ticket.sucursal_vendedora_id == sucursal.id,
            Ticket.fecha >= desde,
            Ticket.fecha <= hasta,
            Ticket.es_prueba.is_(prueba),
            Ticket.estado != "anulado",
        )
        .order_by(Ticket.id)
        .all()
    )
    resultados = _cargar_resultados_resumido(db, tickets)
    uids = {t.usuario_id for t in tickets if t.usuario_id}
    usuarios = {}
    if uids:
        usuarios = {
            u.id: u for u in db.query(Usuario).filter(Usuario.id.in_(list(uids))).all()
        }
    pct_cache = _porcentajes_resumido_cache(db, uids)
    cajeros, total_comision_cajeras, venta, premios = _desglose_desde_tickets(
        tickets, usuarios, pct_cache, resultados, db,
    )
    pct = D(sucursal.comision_porcentaje)
    gid, gnom = _grupo_de_sucursal(sucursal)
    comision = D(total_comision_cajeras)
    neto = D(venta - comision)
    resultado_lot = D(neto - premios)
    venta_rec = D(0)
    comision_rec = D(0)
    neto_rec = D(0)
    resultado_total = D(resultado_lot + neto_rec)
    return {
        "sucursal_id": sucursal.id,
        "codigo": sucursal.codigo,
        "banca": sucursal.nombre,
        "grupo_id": gid,
        "grupo_nombre": gnom,
        "ruta_id": _ruta_de_sucursal(sucursal),
        "comision_porcentaje": str(pct),
        "tickets": len(tickets),
        "cajeros": cajeros,
        "total_comision_cajeras": str(total_comision_cajeras),
        "loteria": {
            "venta": str(venta),
            "comision": str(comision),
            "neto": str(neto),
            "premios": str(premios),
            "resultado": str(resultado_lot),
        },
        "recargas": {
            "venta": str(venta_rec),
            "comision": str(comision_rec),
            "neto": str(neto_rec),
        },
        "resultado_total": str(resultado_total),
    }


def reporte_ventas_resumido(
    db, admin, desde, hasta, sucursal_id=None, grupo_id=None, ruta_id=None,
):
    """Reporte de ventas resumido por grupo/banca (estilo LotoBet).

    - Alcance: solo sucursales autorizadas al actor (sin mezclar empresas).
    - Ventas: tickets no anulados por fecha de venta.
    - Premios: importe completo de cada premio ganador válido del rango (una vez),
      pagado, parcial o pendiente; Resultado = Neto − Premios.
    - Comisión de la banca: suma de comisiones de sus cajeras en el rango (una vez).
    - Anulados no suman venta.
    """
    from . import permisos as perm

    if hasta < desde:
        raise ErrorServicio(400, "La fecha hasta no puede ser anterior a la fecha desde")

    sid = perm.resolver_filtro_sucursal(db, admin, sucursal_id)
    # Admin de una banca: siempre su sucursal (una fila Total). Compat global
    # puede listar el consorcio en otras pantallas; este reporte no mezcla.
    if (
        getattr(admin, "rol", None) == "admin"
        and getattr(admin, "sucursal_id", None)
        and not perm.es_super_admin(admin)
    ):
        sid = int(admin.sucursal_id)
    gid = (grupo_id or "").strip().lower() or None
    if gid in ("todos", "todas", "*"):
        gid = None
    if gid is not None and gid != GRUPO_PRINCIPAL_ID:
        raise ErrorServicio(400, "Grupo no reconocido")

    rid = (ruta_id or "").strip().lower() or None
    if rid in ("todos", "todas", "*"):
        rid = None
    if rid is not None:
        # Sin rutas reales: filtro vacío a propósito (no inventar datos).
        raise ErrorServicio(400, "No hay rutas configuradas en este entorno")

    q = db.query(Sucursal).order_by(Sucursal.nombre, Sucursal.codigo)
    q = perm.filtrar_query_sucursal(q, Sucursal.id, db, admin)
    if sid is not None:
        q = q.filter(Sucursal.id == sid)
    sucursales = q.all()
    if gid is not None:
        sucursales = [s for s in sucursales if _grupo_de_sucursal(s)[0] == gid]

    prueba = modo_desarrollo()
    por_grupo = {}
    for suc in sucursales:
        fila = _fila_banca_resumido(db, suc, desde, hasta, prueba)
        clave = fila["grupo_id"]
        if clave not in por_grupo:
            por_grupo[clave] = {
                "grupo_id": fila["grupo_id"],
                "grupo_nombre": fila["grupo_nombre"],
                "bancas": [],
                "subtotal": None,
            }
        por_grupo[clave]["bancas"].append(fila)

    grupos = []
    tot_venta = D(0)
    tot_comision = D(0)
    tot_neto = D(0)
    tot_premios = D(0)
    tot_resultado = D(0)
    tot_venta_rec = D(0)
    tot_comision_rec = D(0)
    tot_neto_rec = D(0)
    tot_resultado_total = D(0)
    n_bancas = 0

    for clave in sorted(por_grupo.keys(), key=lambda k: por_grupo[k]["grupo_nombre"]):
        g = por_grupo[clave]
        sv = sc = sn = sp = sr = D(0)
        svr = scr = snr = srt = D(0)
        for f in g["bancas"]:
            sv += D(f["loteria"]["venta"])
            sc += D(f["loteria"]["comision"])
            sn += D(f["loteria"]["neto"])
            sp += D(f["loteria"]["premios"])
            sr += D(f["loteria"]["resultado"])
            svr += D(f["recargas"]["venta"])
            scr += D(f["recargas"]["comision"])
            snr += D(f["recargas"]["neto"])
            srt += D(f["resultado_total"])
        g["subtotal"] = {
            "bancas": len(g["bancas"]),
            "loteria": {
                "venta": str(sv), "comision": str(sc), "neto": str(sn),
                "premios": str(sp), "resultado": str(sr),
            },
            "recargas": {"venta": str(svr), "comision": str(scr), "neto": str(snr)},
            "resultado_total": str(srt),
        }
        grupos.append(g)
        tot_venta += sv
        tot_comision += sc
        tot_neto += sn
        tot_premios += sp
        tot_resultado += sr
        tot_venta_rec += svr
        tot_comision_rec += scr
        tot_neto_rec += snr
        tot_resultado_total += srt
        n_bancas += len(g["bancas"])

    promedio = D(tot_venta / n_bancas) if n_bancas else D(0)
    ahora = ahora_local()
    return {
        "empresa": "BANCA MODERNA",
        "titulo": "REPORTE DE VENTAS RESUMIDO",
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "impreso": ahora.strftime("%d/%m/%Y %I:%M %p"),
        "ledger": "prueba" if prueba else "reales",
        "incluye_recargas": False,
        "filtros": {
            "sucursal_id": sid,
            "grupo_id": gid or "todos",
            "ruta_id": "todas",
        },
        "grupos": grupos,
        "total": {
            "bancas": n_bancas,
            "promedio_venta": str(promedio),
            "loteria": {
                "venta": str(tot_venta),
                "comision": str(tot_comision),
                "neto": str(tot_neto),
                "premios": str(tot_premios),
                "resultado": str(tot_resultado),
            },
            "recargas": {
                "venta": str(tot_venta_rec),
                "comision": str(tot_comision_rec),
                "neto": str(tot_neto_rec),
            },
            "resultado_total": str(tot_resultado_total),
        },
    }
