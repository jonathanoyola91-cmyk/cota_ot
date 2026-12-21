"""Cierre documental de PAW históricos; nunca registra movimientos físicos."""
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from compras_oil.models import PurchaseRequest
from .models import InventoryAdministrativeClosure, InventoryReservation, InventoryHistoricalReservationHold

ESTADOS_FINALES = {"EN_FACTURACION", "FACTURADO", "RADICADO"}
ESTADOS_AVANZADOS = ESTADOS_FINALES | {"ENTREGADO_TALLER", "PRODUCTO_OK"}


def estado_paw(compra):
    return getattr(compra.bom.workorder.paw, "estado_operativo", "") if compra.bom_id else ""


def ids_cerrados():
    return InventoryAdministrativeClosure.objects.filter(
        reabierto_en__isnull=True
    ).values("purchase_request_id")


def cierre_activo(compra):
    return InventoryAdministrativeClosure.objects.filter(
        purchase_request=compra, reabierto_en__isnull=True
    ).first()


def proceso_finalizado(compra):
    return compra.estado == "CERRADA" or estado_paw(compra) in ESTADOS_FINALES


def reservas_pendientes(compra):
    # Incluye las reservas de transición sin línea y enlaces antiguos a PurchaseLine.
    return InventoryReservation.objects.filter(
        Q(purchase_request=compra) | Q(purchase_line__request=compra),
        estado=InventoryReservation.Estado.ACTIVA,
        cantidad__gt=F("cantidad_consumida"),
    )


def motivo_bloqueo(compra):
    if cierre_activo(compra):
        return "Este PAW tiene cierre administrativo de Inventario. Es necesario reabrirlo expresamente antes de operar."
    if proceso_finalizado(compra):
        return "El PAW está cerrado o en facturación. No se permiten nuevos movimientos desde este flujo."
    return ""


def _validar_admin(usuario, motivo):
    if not usuario.is_superuser:
        raise ValueError("Solo el administrador puede realizar esta operación.")
    motivo = (motivo or "").strip()
    if not motivo:
        raise ValueError("La justificación es obligatoria.")
    return motivo


@transaction.atomic
def cerrar_historico(compra_id, motivo, usuario, *, retener_reservas=False):
    motivo = _validar_admin(usuario, motivo)
    compra = PurchaseRequest.objects.select_for_update().get(pk=compra_id)
    if compra.origen != PurchaseRequest.Origen.PAW:
        raise ValueError("El cierre histórico solo está disponible para solicitudes de PAW.")
    if cierre_activo(compra):
        raise ValueError("Este PAW ya tiene un cierre administrativo activo.")
    reservas = list(reservas_pendientes(compra).select_for_update(of=("self",)).order_by("pk"))
    if reservas and not retener_reservas:
        raise ValueError("El PAW aún tiene reservas activas con saldo. Seleccione el cierre con retención para reinventario; no se liberarán automáticamente.")
    if retener_reservas and not reservas:
        raise ValueError("No hay reservas pendientes por retener. Actualice la pantalla y utilice el cierre normal.")

    for r in reservas:
        if (r.purchase_request_id and r.purchase_request_id != compra.pk) or (r.purchase_line_id and r.purchase_line.request_id != compra.pk):
            raise ValueError(f"Reserva {r.pk} vinculada a solicitudes distintas. Debe verificarse el vínculo antes de archivar.")
        if InventoryHistoricalReservationHold.objects.filter(reserva=r, resuelto_en__isnull=True).exists():
            raise ValueError(f"La reserva {r.pk} ya tiene retención activa. Revise el historial.")

    cierre = InventoryAdministrativeClosure.objects.create(
        purchase_request=compra, motivo=motivo, creado_por=usuario,
    )
    # No cambiar estado/cantidad de la reserva: el saldo sigue inmovilizado
    # en la misma bodega y jamás se vuelve disponible por el mero cierre.
    InventoryHistoricalReservationHold.objects.bulk_create([
        InventoryHistoricalReservationHold(cierre=cierre, reserva=r, stock_id=r.stock_id,
            cantidad_retenida=r.cantidad - r.cantidad_consumida)
        for r in reservas
    ])
    return cierre


@transaction.atomic
def reabrir_historico(compra_id, motivo, usuario):
    motivo = _validar_admin(usuario, motivo)
    compra = PurchaseRequest.objects.select_for_update().get(pk=compra_id)
    if proceso_finalizado(compra):
        raise ValueError("No puede reabrirse Inventario para una solicitud cerrada o en facturación.")
    cierre = cierre_activo(compra)
    if cierre is None:
        raise ValueError("No existe un cierre activo.")
    # Reapertura explícita devuelve la retención administrativa al PAW.
    # Las reservas mantienen sus cantidades y estados. Un conteo ya realizado no se deshace.
    ahora = timezone.now()
    cierre.retenciones.filter(resuelto_en__isnull=True).update(
        resuelto_en=ahora, resuelto_por=usuario,
        resultado=InventoryHistoricalReservationHold.Resultado.REABIERTA,
        motivo_resolucion=motivo,
    )
    cierre.reabierto_en = ahora
    cierre.reabierto_por = usuario
    cierre.motivo_reapertura = motivo
    cierre.save(update_fields=["reabierto_en", "reabierto_por", "motivo_reapertura"])
    return cierre


def reserva_por_linea(compra):
    from collections import defaultdict
    from decimal import Decimal
    saldos = defaultdict(lambda: Decimal("0"))
    for reserva in reservas_pendientes(compra):
        if reserva.purchase_request_id in (None, compra.pk):
            saldos[reserva.purchase_line_id] += reserva.cantidad - reserva.cantidad_consumida
    return saldos


def materiales_entregables(compra):
    """No generar una entrega física que el sistema ya sabe que no puede descontar."""
    from collections import defaultdict
    from decimal import Decimal
    saldos = defaultdict(lambda: Decimal("0"))
    for reserva in reservas_pendientes(compra).filter(purchase_request=compra):
        saldos[reserva.purchase_line_id] += reserva.cantidad - reserva.cantidad_consumida
    lineas = list(compra.lineas.filter(cantidad_requerida__gt=0))
    from django.db.models import Sum
    from .models import ReceptionWarehouseTransfer
    return any(
        saldos[linea.pk] > 0 and linea.cantidad_requerida > (
            ReceptionWarehouseTransfer.objects.filter(reception_line__purchase_line=linea)
            .aggregate(total=Sum("cantidad"))["total"] or 0
        ) for linea in lineas
    )
