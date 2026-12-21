"""Conciliación diferida de reservas históricas por stock y conteo físico."""
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from compras_oil.models import PurchaseRequest
from .cierre_historico import _validar_admin
from .models import (
    InventoryHistoricalReservationHold as Hold, InventoryReservation,
    InventoryStock, InventoryMovement,
)

CERO = Decimal("0")


def pendientes():
    return Hold.objects.filter(resuelto_en__isnull=True, cierre__reabierto_en__isnull=True)


def _saldo(r):
    return r.cantidad - r.cantidad_consumida


def _reservas_activas(stock):
    return InventoryReservation.objects.filter(stock=stock, estado=InventoryReservation.Estado.ACTIVA,
        cantidad__gt=F("cantidad_consumida"))


def _total_activo(stock):
    return _reservas_activas(stock).aggregate(total=Sum(F("cantidad") - F("cantidad_consumida")))["total"] or CERO


def _huella(stock, retenciones):
    datos = [str(stock.pk), format(stock.cantidad_fisica, ".3f"), format(stock.cantidad_reservada, ".3f"),
             format(stock.costo_promedio, ".4f"), str(stock.actualizado_en)]
    for h in retenciones:
        r = h.reserva
        datos.extend([str(h.pk), format(h.cantidad_retenida, ".3f"), str(r.pk), str(r.stock_id),
                      format(r.cantidad, ".3f"), format(r.cantidad_consumida, ".3f"), r.estado,
                      str(r.purchase_request_id), str(r.purchase_line_id)])
    return sha256("|".join(datos).encode()).hexdigest()


def _validar_retenciones(stock, retenciones):
    if not retenciones:
        raise ValueError("No hay retenciones históricas pendientes para este stock.")
    for h in retenciones:
        r = h.reserva
        compra_id = h.cierre.purchase_request_id
        if (
            r.stock_id != stock.pk or r.estado != InventoryReservation.Estado.ACTIVA
            or _saldo(r) != h.cantidad_retenida or h.cantidad_retenida <= 0
            or (not r.purchase_request_id and not r.purchase_line_id)
            or (r.purchase_request_id and r.purchase_request_id != compra_id)
            or (r.purchase_line_id and r.purchase_line.request_id != compra_id)
        ):
            raise ValueError(f"La reserva {r.pk} cambió o tiene vínculos inconsistentes. Revise el histórico antes de conciliar.")
    total_activo = _total_activo(stock)
    total_retenido = sum((h.cantidad_retenida for h in retenciones), CERO)
    # No asumir que el contador global corresponde al histórico: si no cuadra,
    # detener antes de liberar reservas de otros PAW o fabricar disponibilidad.
    if stock.cantidad_reservada != total_activo:
        raise ValueError(f"El contador de reservas ({stock.cantidad_reservada}) no coincide con las reservas activas ({total_activo}). Requiere auditoría antes del reinventario.")
    if total_retenido > total_activo:
        raise ValueError("La retención histórica supera el saldo reservado. Requiere auditoría.")
    return total_retenido, total_activo - total_retenido


def preparar_conteo(stock):
    retenciones = list(pendientes().filter(stock=stock)
        .select_related("reserva", "cierre__purchase_request").order_by("pk"))
    bloqueos = ""
    try:
        retenida, otras = _validar_retenciones(stock, retenciones)
    except ValueError as exc:
        bloqueos = str(exc)
        retenida = sum((h.cantidad_retenida for h in retenciones), CERO)
        otras = None
    return {
        "stock": stock, "retenciones": retenciones, "total_retenido": retenida,
        "otras_reservas": otras, "bloqueo": bloqueos, "huella": _huella(stock, retenciones),
    }


def _cantidad_conteo(raw):
    try:
        cantidad = Decimal(str("" if raw is None else raw).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        raise ValueError("Ingrese la existencia física realmente contada.")
    if not cantidad.is_finite() or cantidad < 0 or cantidad.as_tuple().exponent < -3 or cantidad >= Decimal("100000000000"):
        raise ValueError("El conteo debe ser positivo o cero, con hasta tres decimales y dentro del rango del stock.")
    return cantidad


@transaction.atomic
def conciliar_por_conteo(stock_id, contado, motivo, usuario, *, huella):
    motivo = _validar_admin(usuario, motivo)
    contado = _cantidad_conteo(contado)
    # Bloquear primero las solicitudes de las retenciones; el cierre y la
    # reapertura usan el mismo padre. Luego stock y las reservas inmovilizadas.
    inicialmente = list(pendientes().filter(stock_id=stock_id).values_list("pk", "cierre__purchase_request_id"))
    if not inicialmente:
        raise ValueError("No hay retenciones pendientes. Actualice la pantalla.")
    compra_ids = {compra_id for _, compra_id in inicialmente}
    list(PurchaseRequest.objects.select_for_update().filter(pk__in=compra_ids).order_by("pk"))
    stock = InventoryStock.objects.select_for_update().get(pk=stock_id)
    retenciones = list(pendientes().filter(stock=stock).select_for_update(of=("self",))
        .select_related("reserva", "cierre__purchase_request").order_by("pk"))
    if {h.pk for h in retenciones} != {pk for pk, _ in inicialmente}:
        raise ValueError("Las retenciones cambiaron. Actualice la pantalla y vuelva a comprobar el conteo.")
    reservas = {r.pk: r for r in InventoryReservation.objects.select_for_update()
        .filter(pk__in=[h.reserva_id for h in retenciones]).order_by("pk")}
    for h in retenciones:
        h.reserva = reservas[h.reserva_id]
    if not huella or huella != _huella(stock, retenciones):
        raise ValueError("Las cantidades o retenciones cambiaron desde que abrió la pantalla. Actualice y verifique el conteo.")
    retenida, otras = _validar_retenciones(stock, retenciones)
    if contado < otras:
        raise ValueError(f"El conteo ({contado}) es inferior a las reservas de otros procesos ({otras}). Primero concilie esas obligaciones; no se efectuó ningún cambio.")

    fisico_anterior = stock.cantidad_fisica
    reservado_anterior = stock.cantidad_reservada
    delta = contado - fisico_anterior
    # Una sola transacción conserva las reservas de PAW no conciliados, aplica
    # la diferencia REAL del conteo y libera solo retenciones seleccionadas.
    stock.cantidad_fisica = contado
    stock.cantidad_reservada = otras
    stock.save(update_fields=["cantidad_fisica", "cantidad_reservada", "actualizado_en"])
    tipo = (InventoryMovement.Tipo.AJUSTE_ENTRADA if delta > 0 else
            InventoryMovement.Tipo.AJUSTE_SALIDA if delta < 0 else
            InventoryMovement.Tipo.LIBERACION_RESERVA)
    mov = InventoryMovement.objects.create(
        stock=stock, tipo=tipo, cantidad=delta, costo_unitario=stock.costo_promedio,
        saldo_anterior=fisico_anterior, saldo_nuevo=contado,
        costo_promedio_anterior=stock.costo_promedio, costo_promedio_nuevo=stock.costo_promedio,
        referencia=f"REINVENTARIO-HIST-{stock.pk}",
        motivo=f"Conteo físico confirmado. Reserva histórica conciliada: {retenida}. Reservado total: {reservado_anterior} → {otras}. {motivo}",
        creado_por=usuario,
    )
    ahora = timezone.now()
    for h in retenciones:
        r = h.reserva
        r.estado = InventoryReservation.Estado.LIBERADA
        r.cerrado_en = ahora
        r.save(update_fields=["estado", "cerrado_en"])
        h.resuelto_en = ahora
        h.resuelto_por = usuario
        h.resultado = Hold.Resultado.CONCILIADA
        h.motivo_resolucion = motivo
        h.movimiento = mov
        h.save(update_fields=["resuelto_en", "resuelto_por", "resultado", "motivo_resolucion", "movimiento"])
    return mov
