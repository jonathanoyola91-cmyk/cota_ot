"""Fuente común de los reportes de bonos por corte y por empleado.

Los registros individuales reemplazan, no se suman a, el cálculo histórico
del mismo PAW/técnico/fecha. Solo los aprobados entran a liquidación.
"""
from decimal import Decimal
from .models import (
    BONO_MOVILIZACION_PERSONA,
    FieldServiceBonusClaim, FieldServiceDailyExpense,
)

CERO = Decimal("0.00")


def _nombre(user):
    return (user.get_full_name() or user.username).strip()


def _clave(servicio_id, fecha, nombre):
    return servicio_id, fecha, nombre.strip().casefold()


def _fila(servicio, fecha, dia, tecnico, rol, clasificacion, campo, movilizacion, conductor, fuente, movilizacion_nocturna=CERO, nocturno=CERO):
    paw = servicio.paw
    return {
        "fecha": fecha, "dia": dia, "paw": paw.numero_paw,
        "nombre": paw.nombre_paw, "campo": paw.campo,
        "tecnico": tecnico, "rol": rol, "clasificacion": clasificacion,
        "bono_campo": campo, "bono_movilizacion": movilizacion,
        "bono_movilizacion_nocturna": movilizacion_nocturna, "bono_nocturno": nocturno,
        "bono_conductor": conductor,
        "total_dia": campo + movilizacion + movilizacion_nocturna + nocturno + conductor,
        "fuente": fuente,
    }


def filas_bonos(fecha_inicio=None, fecha_fin=None, servicio_id=None):
    gastos = FieldServiceDailyExpense.objects.select_related(
        "servicio__paw"
    ).prefetch_related("detalle_personas").order_by("fecha", "dia_numero", "id")
    claims = FieldServiceBonusClaim.objects.select_related(
        "servicio__paw", "tecnico"
    ).order_by("fecha", "id")
    if fecha_inicio:
        gastos = gastos.filter(fecha__gte=fecha_inicio)
        claims = claims.filter(fecha__gte=fecha_inicio)
    if fecha_fin:
        gastos = gastos.filter(fecha__lte=fecha_fin)
        claims = claims.filter(fecha__lte=fecha_fin)
    if servicio_id is not None:
        gastos = gastos.filter(servicio_id=servicio_id)
        claims = claims.filter(servicio_id=servicio_id)

    gastos = list(gastos)
    claims = list(claims)
    dias = {}
    for gasto in gastos:
        dias.setdefault((gasto.servicio_id, gasto.fecha), gasto.dia_numero)

    # Se usa el nombre registrado y el nombre actual por compatibilidad con
    # el detalle histórico, que guardaba nombres en texto y no usuarios.
    individuales = set()
    for claim in claims:
        individuales.add(_clave(claim.servicio_id, claim.fecha, claim.tecnico_nombre))
        individuales.add(_clave(claim.servicio_id, claim.fecha, _nombre(claim.tecnico)))

    filas = []
    for claim in claims:
        if claim.estado != FieldServiceBonusClaim.Estado.APROBADO or not claim.total_bono:
            continue
        filas.append(_fila(
            claim.servicio, claim.fecha, dias.get((claim.servicio_id, claim.fecha), "—"),
            claim.tecnico_nombre, claim.get_rol_display(), claim.clasificacion_texto,
            claim.bono_campo, claim.bono_movilizacion, claim.bono_conductor, "Aprobado",
            movilizacion_nocturna=claim.bono_movilizacion_nocturna, nocturno=claim.bono_nocturno,
        ))

    for gasto in gastos:
        # Los nuevos reportes del líder son solo de actividades/gastos generales.
        if gasto.bonos_individuales:
            continue
        servicio = gasto.servicio
        lineas = list(gasto.detalle_personas.all())
        if lineas:
            candidatos = [
                (linea.persona,
                 "Especialista líder" if linea.es_lider else "Especialista apoyo" if linea.es_apoyo else "Técnico",
                 linea.clasificacion_texto, linea.bono_campo, linea.bono_movilizacion)
                for linea in lineas if linea.persona
            ]
        else:
            candidatos = [
                (servicio.especialista_lider, "Especialista líder", "Registro anterior", gasto.bono_lider,
                 BONO_MOVILIZACION_PERSONA if gasto.aplica_bono_movilizacion else CERO),
                (servicio.especialista_apoyo, "Especialista apoyo", "Registro anterior", gasto.bono_apoyo,
                 BONO_MOVILIZACION_PERSONA if gasto.aplica_bono_movilizacion else CERO),
            ]
        for tecnico, rol, clasificacion, campo, movilizacion in candidatos:
            if not tecnico or not (campo or movilizacion):
                continue
            if _clave(servicio.id, gasto.fecha, tecnico) in individuales:
                continue
            filas.append(_fila(
                servicio, gasto.fecha, gasto.dia_numero, tecnico, rol, clasificacion,
                campo, movilizacion, CERO, "Histórico",
            ))

    return sorted(filas, key=lambda fila: (fila["fecha"], str(fila["paw"]), fila["tecnico"]))


def resumen_tecnico(filas):
    return {
        "dias_lider": sum(bool(f["bono_campo"]) and f["rol"] == "Especialista líder" for f in filas),
        "dias_apoyo": sum(bool(f["bono_campo"]) and f["rol"] == "Especialista apoyo" for f in filas),
        "dias_movilizacion": sum(bool(f["bono_movilizacion"]) for f in filas),
        "dias_movilizacion_nocturna": sum(bool(f.get("bono_movilizacion_nocturna", CERO)) for f in filas),
        "dias_nocturno": sum(bool(f.get("bono_nocturno", CERO)) for f in filas),
        "dias_conductor": sum(bool(f["bono_conductor"]) for f in filas),
        "total": sum((f["total_dia"] for f in filas), CERO),
        "detalle": filas,
    }
