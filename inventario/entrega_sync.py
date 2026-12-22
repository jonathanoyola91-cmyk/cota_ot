"""Incorpora requerimientos revisados a una entrega existente, sin mover stock."""
from decimal import Decimal

from django.db import transaction

from compras_oil.models import PurchaseRequest
from .models import InventoryReservation, WorkshopDelivery, WorkshopDeliveryLine


@transaction.atomic
def sincronizar_entrega_existente(compra_id):
    # Mismo orden que la revisión: solicitud, entrega y líneas.
    compra = PurchaseRequest.objects.select_for_update().get(pk=compra_id)
    from .cierre_historico import motivo_bloqueo
    if motivo_bloqueo(compra):
        return 0, 0
    entrega = WorkshopDelivery.objects.select_for_update().filter(purchase_request=compra).first()
    if entrega is None:
        return 0, 0  # Inventario sigue eligiendo el destino al generar la entrega.
    creadas = actualizadas = 0
    for linea in compra.lineas.select_for_update().filter(cantidad_requerida__gt=0).order_by("pk"):
        # Admite reservas históricas vinculadas al PAW aunque no tengan marcador de revisión.
        reservas = InventoryReservation.objects.filter(purchase_request=compra, purchase_line=linea)
        cubierta = Decimal("0")
        for reserva in reservas:
            consumida = Decimal(reserva.cantidad_consumida or 0)
            cubierta += consumida
            if reserva.estado == InventoryReservation.Estado.ACTIVA:
                cubierta += max(Decimal(reserva.cantidad or 0) - consumida, Decimal("0"))
        revisada = max(Decimal(linea.cantidad_revisada_inventario or 0), cubierta)
        requerida = min(Decimal(linea.cantidad_requerida or 0), revisada)
        if requerida <= 0:
            continue
        fila, nueva = WorkshopDeliveryLine.objects.get_or_create(
            delivery=entrega, purchase_line=linea,
            defaults={"codigo": linea.codigo or "", "descripcion": linea.descripcion or "",
                      "unidad": linea.unidad or "", "cantidad_requerida": requerida},
        )
        if nueva:
            creadas += 1
        elif requerida > Decimal(fila.cantidad_requerida or 0):
            # Solo incorpora incrementos revisados. No reduce cantidades ni toca entregas/liberaciones.
            fila.cantidad_requerida = requerida
            fila.save(update_fields=["cantidad_requerida"])
            actualizadas += 1
    return creadas, actualizadas


def recepcion_pendiente(compra):
    """Faltan cantidades físicas o líneas por enviar desde Compras."""
    from compras_oil.flujo import resumen_recepcion

    resumen = resumen_recepcion(compra)
    return bool(resumen["total"] and not resumen["completa"])


def saldos_reservados_entrega(compra):
    """Únicamente reservas que la entrega física de esta solicitud puede consumir."""
    saldos = {}
    for reserva in InventoryReservation.objects.filter(
        purchase_request=compra,
        purchase_line__request=compra,
        estado=InventoryReservation.Estado.ACTIVA,
    ):
        saldo = max(reserva.cantidad - reserva.cantidad_consumida, Decimal("0"))
        saldos[reserva.purchase_line_id] = saldos.get(reserva.purchase_line_id, Decimal("0")) + saldo
    return saldos


def resumen_entrega(entrega, lineas=None):
    """El avance se calcula sobre todo el PAW, no solo sobre lo disponible hoy.

    Incluye ampliaciones del BOM aún sin incorporar a la entrega para impedir
    que una tanda parcial se marque como entrega completa.
    """
    compra = entrega.purchase_request
    lineas = list(entrega.lineas.all()) if lineas is None else list(lineas)
    requerimientos = {
        linea.pk: Decimal(linea.cantidad_requerida or 0)
        for linea in compra.lineas.filter(cantidad_requerida__gt=0)
    }
    reservas = saldos_reservados_entrega(compra)
    total_requerido = total_entregado = Decimal("0")
    completas = disponibles = 0
    for linea in lineas:
        actual = requerimientos.pop(linea.purchase_line_id, Decimal("0"))
        neta = max(
            max(Decimal(linea.cantidad_requerida or 0), actual)
            - Decimal(linea.cantidad_liberada_bodega)
            - Decimal(linea.cantidad_cancelada),
            Decimal("0"),
        )
        entregada = Decimal(linea.cantidad_entregada or 0)
        total_requerido += neta
        total_entregado += min(entregada, neta)
        completas += int(entregada >= neta)
        # La línea solo admite salida hasta la cantidad ya incorporada/revisada.
        disponibles += int(
            linea.cantidad_requerida_neta > entregada
            and reservas.get(linea.purchase_line_id, Decimal("0")) > 0
        )
    total_lineas = len(lineas) + len(requerimientos)
    total_requerido += sum(requerimientos.values(), Decimal("0"))
    pendiente_recepcion = recepcion_pendiente(compra)
    completa = bool(total_lineas and completas == total_lineas and not pendiente_recepcion)
    porcentaje = round(100 * total_entregado / total_requerido) if total_requerido else (100 if completa else 0)
    return {
        "total_lineas": total_lineas,
        "lineas_completas": completas,
        "lineas_disponibles": disponibles,
        "completa": completa,
        "pendiente_recepcion": pendiente_recepcion,
        "porcentaje": 100 if completa else min(99, porcentaje),
        "reservas": reservas,
        "lineas_por_incorporar": len(requerimientos),
    }
