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

def recepcion_completa(compra):
    """Toda obligación real debe tener recepción; las líneas de stock no cuentan."""
    if revision_pendiente(compra):
        return False
    lineas = list(lineas_reales(compra))
    if not lineas:
        return compra.origen == "PAW"
    from inventario.models import InventoryReceptionLine
    recibidas = {r.purchase_line_id: r for r in InventoryReceptionLine.objects.filter(
        recepcion__purchase_request=compra, purchase_line_id__in=[l.pk for l in lineas],
    )}
    for linea in lineas:
        r = recibidas.get(linea.pk)
        if not r or Decimal(r.cantidad_recibida or 0) < Decimal(linea.cantidad_a_comprar or 0):
            return False
        if Decimal(r.cantidad_recibida or 0) < Decimal(r.cantidad_esperada or 0):
            return False
    return True
