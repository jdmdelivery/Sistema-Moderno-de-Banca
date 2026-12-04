"""Regularización QN cuando el mismo número sale en 2.ª y 3.ª (y se omitió 3.ª).

No publica ni escribe en producción por sí solo. `aplicar_ajuste` exige
`dry_run=False` y usa un `operacion_id` determinístico por jugada para no
duplicar el desembolso del saldo.
"""
from __future__ import annotations

import json

from .comun import D, ErrorServicio
from .models import Auditoria, Jugada, Resultado, Ticket
from . import motor
from . import servicios

ACCION_AJUSTE = "pago_ajuste_qn_acum"


def operacion_ajuste(ticket_id: int, jugada_id: int) -> str:
    return f"ajuste-qn-acum-t{int(ticket_id)}-j{int(jugada_id)}"


def _resultado_de(db, jugada):
    return (
        db.query(Resultado)
        .filter_by(sorteo_id=jugada.sorteo_id, fecha=jugada.fecha)
        .first()
    )


def _ajuste_existente(db, ticket_id: int, operacion_id: str):
    filas = (
        db.query(Auditoria)
        .filter(
            Auditoria.entidad == "ticket",
            Auditoria.entidad_id == str(ticket_id),
            Auditoria.accion == ACCION_AJUSTE,
        )
        .all()
    )
    for fila in filas:
        try:
            det = json.loads(fila.detalle_json or "{}")
        except json.JSONDecodeError:
            continue
        if det.get("operacion_id") == operacion_id:
            return fila
    return None


def plan_ajuste_jugada(db, jugada: Jugada) -> dict:
    """Calcula premio correcto vs pagado para una jugada QN ya liquidada."""
    ticket = jugada.ticket or db.get(Ticket, jugada.ticket_id)
    if ticket is None:
        raise ErrorServicio(404, "Ticket no encontrado")
    if jugada.tipo.codigo != "QN":
        raise ErrorServicio(400, "Solo aplica a jugadas QN")
    resultado = _resultado_de(db, jugada)
    if resultado is None:
        raise ErrorServicio(409, "No hay resultado guardado para esa jugada")
    if not motor._resultado_coincide(jugada, resultado, jugada.sorteo_id):
        raise ErrorServicio(409, "El resultado no coincide con la jugada")

    premio_correcto, detalle = motor.evaluar_jugada(jugada, resultado)
    premio_guardado = D(jugada.premio or 0)
    # Si ya está pagada, el desembolso registrado es el premio que tenía al cobrar.
    pago_registrado = premio_guardado if jugada.pagada else D(0)
    diferencia = D(premio_correcto) - D(pago_registrado)
    op = operacion_ajuste(ticket.id, jugada.id)
    ya = _ajuste_existente(db, ticket.id, op)
    factores = {k: str(v) for k, v in motor.factores_de(jugada).items()}

    return {
        "ticket_id": ticket.id,
        "serial": ticket.serial,
        "es_prueba": bool(ticket.es_prueba),
        "tipo_ticket": "prueba" if ticket.es_prueba else "real",
        "estado_ticket": ticket.estado,
        "jugada_id": jugada.id,
        "sorteo_id": jugada.sorteo_id,
        "sorteo": jugada.sorteo.nombre if jugada.sorteo else None,
        "fecha": str(jugada.fecha),
        "numeros": jugada.numeros,
        "monto_apostado": str(D(jugada.monto)),
        "factores": factores,
        "resultado_oficial": {
            "premio1": resultado.premio1,
            "premio2": resultado.premio2,
            "premio3": resultado.premio3,
            "estado": resultado.estado,
            "fuente": resultado.fuente,
        },
        "detalle_eval_actual": jugada.detalle_eval,
        "detalle_eval_correcto": detalle,
        "premio_guardado": str(premio_guardado),
        "premio_correcto": str(D(premio_correcto)),
        "pago_registrado": str(pago_registrado),
        "diferencia": str(diferencia),
        "jugada_pagada": bool(jugada.pagada),
        "pago_operacion_id_original": jugada.pago_operacion_id,
        "conservar_pago_original": True,
        "conservar_jugada_pagada": True,
        "operacion_ajuste": op,
        "ajuste_ya_aplicado": ya is not None,
        "requiere_ajuste": bool(diferencia > 0 and ya is None),
    }


def plan_tickets(db, ticket_ids: list[int]) -> list[dict]:
    """Vista previa por ticket con jugadas QN cuyo premio el motor corregiría."""
    planes = []
    for tid in ticket_ids:
        ticket = db.get(Ticket, tid)
        if ticket is None:
            planes.append({"ticket_id": tid, "error": "no encontrado"})
            continue

        filas = []
        total_correcto = D(0)
        total_pagado_registrado = D(0)

        for j in ticket.jugadas:
            if not j.evaluada:
                continue
            if j.tipo.codigo == "QN":
                r = _resultado_de(db, j)
                if r is None:
                    total_correcto += D(j.premio or 0)
                    if j.pagada:
                        total_pagado_registrado += D(j.premio or 0)
                    continue
                premio_ok, detalle = motor.evaluar_jugada(j, r)
                total_correcto += D(premio_ok)
                if j.pagada:
                    total_pagado_registrado += D(j.premio or 0)
                if D(premio_ok) != D(j.premio or 0) or (detalle and "+" in str(detalle)):
                    filas.append(plan_ajuste_jugada(db, j))
            else:
                total_correcto += D(j.premio or 0)
                if j.pagada:
                    total_pagado_registrado += D(j.premio or 0)

        planes.append({
            "ticket_id": ticket.id,
            "serial": ticket.serial,
            "es_prueba": bool(ticket.es_prueba),
            "tipo_ticket": "prueba" if ticket.es_prueba else "real",
            "estado": ticket.estado,
            "premio_total_actual": str(D(ticket.premio_total or 0)),
            "premio_total_correcto": str(total_correcto),
            "pago_ya_registrado": str(total_pagado_registrado),
            "diferencia_total": str(total_correcto - total_pagado_registrado),
            "jugadas_a_ajustar": filas,
        })
    return planes


def aplicar_ajuste(db, jugada_id: int, usuario_id=None, dry_run: bool = True) -> dict:
    """Actualiza premio/detalle, conserva pagada y registra solo la diferencia.

    Con dry_run=True no escribe. Con dry_run=False:
    - No borra el pago original ni cambia pago_operacion_id de la jugada.
    - Deja jugada.pagada = True.
    - Desembolsa solo la diferencia (MI CAJA prueba o real según el ticket).
    - Idempotente vía operacion_id en auditoría.
    """
    jugada = db.get(Jugada, jugada_id)
    if jugada is None:
        raise ErrorServicio(404, "Jugada no encontrada")
    plan = plan_ajuste_jugada(db, jugada)
    plan["dry_run"] = dry_run

    if plan["ajuste_ya_aplicado"]:
        plan["resultado"] = "ya_aplicado"
        return plan
    if D(plan["diferencia"]) <= 0:
        plan["resultado"] = "sin_diferencia"
        return plan
    if not jugada.pagada:
        raise ErrorServicio(
            409,
            "Esta regularización asume jugada ya pagada; use el flujo de pago normal si aún no cobró",
        )

    if dry_run:
        plan["resultado"] = "preview"
        plan["escrituras_planificadas"] = [
            f"jugadas.premio {plan['premio_guardado']} → {plan['premio_correcto']}",
            f"jugadas.detalle_eval {plan['detalle_eval_actual']} → {plan['detalle_eval_correcto']}",
            "jugadas.pagada permanece True",
            f"jugadas.pago_operacion_id permanece {plan['pago_operacion_id_original']}",
            "tickets.premio_total recalculado",
            f"auditoria {ACCION_AJUSTE} operacion_id={plan['operacion_ajuste']}",
            f"movimientos_cajera tipo={ACCION_AJUSTE} monto={plan['diferencia']} (signo -1)",
        ]
        return plan

    ticket = db.get(Ticket, jugada.ticket_id)
    diferencia = D(plan["diferencia"])
    op = plan["operacion_ajuste"]
    if _ajuste_existente(db, ticket.id, op) is not None:
        plan["resultado"] = "ya_aplicado"
        return plan

    pago_op_antes = jugada.pago_operacion_id
    jugada.premio = D(plan["premio_correcto"])
    jugada.detalle_eval = plan["detalle_eval_correcto"]
    if not jugada.pagada or jugada.pago_operacion_id != pago_op_antes:
        raise ErrorServicio(500, "La jugada debía conservar pagada y el pago original")

    motor.recomputar_ticket(db, ticket)

    bolsa = "prueba" if ticket.es_prueba else "real"
    pagador_id = jugada.pagado_por_usuario_id or ticket.pagado_por_usuario_id
    sucursal_id = ticket.pagado_en_sucursal_id or ticket.sucursal_vendedora_id
    if pagador_id and sucursal_id:
        servicios.mover_caja_cajera(
            db,
            pagador_id,
            sucursal_id,
            ACCION_AJUSTE,
            diferencia,
            f"Ticket {ticket.id} {op}",
            -1,
            motivo=f"Saldo QN posiciones omitidas (jugada {jugada.id})",
            bolsa=bolsa,
        )
    servicios.auditar(
        db,
        "ticket",
        ticket.id,
        ACCION_AJUSTE,
        usuario_id=usuario_id or pagador_id,
        detalle={
            "operacion_id": op,
            "jugada_id": jugada.id,
            "monto": str(diferencia),
            "premio_antes": plan["premio_guardado"],
            "premio_despues": plan["premio_correcto"],
            "pago_original_conservado": plan["pago_operacion_id_original"],
            "detalle_eval": plan["detalle_eval_correcto"],
            "es_prueba": bool(ticket.es_prueba),
            "bolsa": bolsa,
            "no_oficial": bool(ticket.es_prueba),
        },
    )
    db.commit()
    plan["resultado"] = "aplicado"
    plan["premio_total_ticket"] = str(D(ticket.premio_total or 0))
    plan["ajuste_ya_aplicado"] = True
    plan["requiere_ajuste"] = False
    return plan


def preview_desde_ids(db, ticket_ids: list[int]) -> dict:
    return {
        "modo": "solo_lectura_preview",
        "publicacion_render": "pendiente_autorizacion",
        "cambios_produccion": "pendiente_autorizacion",
        "tickets": plan_tickets(db, ticket_ids),
    }
