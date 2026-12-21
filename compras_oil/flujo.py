"""Reglas comunes de Compras, recepción y cierre operativo."""
from decimal import Decimal
from django.db.models import F


def lineas_reales(compra):
    return compra.lineas.filter(cantidad_requerida__gt=0, cantidad_a_comprar__gt=0)


def revision_pendiente(compra):
    if compra.origen != "PAW":
        return False
    return (not compra.inventario_revisado_en or compra.revision_reservas_pendiente
            or compra.lineas.filter(cantidad_requerida__gt=F("cantidad_revisada_inventario")).exists())


def resumen_recepcion(compra):
    """Indicador físico independiente de banderas administrativas de revisión."""
    from inventario.models import InventoryReceptionLine
    lineas = list(lineas_reales(compra))
    recibidas = {r.purchase_line_id: r for r in InventoryReceptionLine.objects.filter(
        recepcion__purchase_request=compra, purchase_line_id__in=[l.pk for l in lineas],
    )}
    listas = parciales = sin_enviar = 0
    for linea in lineas:
        r = recibidas.get(linea.pk)
        if r is None or (r.cantidad_esperada <= 0 and r.cantidad_recibida <= 0):
            sin_enviar += 1
            continue
        esperada = max(Decimal(linea.cantidad_a_comprar or 0), Decimal(r.cantidad_esperada or 0))
        recibida = Decimal(r.cantidad_recibida or 0)
        if recibida >= esperada:
            listas += 1
        elif recibida > 0:
            parciales += 1
    return {"total": len(lineas), "listas": listas, "parciales": parciales,
            "sin_enviar": sin_enviar, "completa": bool(lineas) and listas == len(lineas)}


def recepcion_completa(compra):
    """Disponibilidad para el flujo completo: recepción física y revisión del BOM."""
    if revision_pendiente(compra):
        return False
    resumen = resumen_recepcion(compra)
    if not resumen["total"]:
        return compra.origen == "PAW"
    return resumen["completa"]
