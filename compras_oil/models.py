# compras_oil/models.py
from decimal import Decimal

from django.conf import settings
from django.db import models


# ---------------- PROVEEDORES ----------------

class Supplier(models.Model):
    class TipoCuenta(models.TextChoices):
        AHORROS = "AHORROS", "Ahorros"
        CORRIENTE = "CORRIENTE", "Corriente"

    nombre = models.CharField(max_length=150, unique=True)
    contacto = models.CharField(max_length=150, blank=True)
    telefono = models.CharField(max_length=60, blank=True)
    email = models.EmailField(blank=True)

    nit = models.CharField(max_length=50, blank=True)
    banco = models.CharField(max_length=120, blank=True)
    cuenta_bancaria = models.CharField(max_length=60, blank=True)
    tipo_cuenta = models.CharField(max_length=20, choices=TipoCuenta.choices, blank=True)

    def __str__(self):
        return self.nombre


# ---------------- SOLICITUD DE COMPRA ----------------

class PurchaseRequest(models.Model):
    class Estado(models.TextChoices):
        BORRADOR = "BORRADOR", "Borrador"
        EN_REVISION = "EN_REVISION", "En revisión"
        CERRADA = "CERRADA", "Cerrada"

    class TipoPago(models.TextChoices):
        NA = "NA", "N/A"
        CREDITO = "CREDITO", "Crédito"
        CONTADO = "CONTADO", "Contado"

    class Origen(models.TextChoices):
        PAW = "PAW", "PAW / servicio"
        STOCK = "STOCK", "Reposición de stock / bodega"
        HSE = "HSE", "HSE / dotación y elementos de protección"

    class EmpresaDestino(models.TextChoices):
        IMPETUS = "IMPETUS", "IMPETUS HPS"
        OIL_GAS = "OIL_GAS", "OIL & GAS SUPPORT"

    # Para una compra de stock no existe BOM ni PAW.  Se deja nullable para
    # conservar el flujo actual de compras originadas en una reparación.
    bom = models.OneToOneField(
        "bom.Bom",
        on_delete=models.PROTECT,
        related_name="compra",
        null=True,
        blank=True,
    )

    origen = models.CharField(max_length=12, choices=Origen.choices, default=Origen.PAW)
    empresa_destino = models.CharField(
        max_length=12, choices=EmpresaDestino.choices, default=EmpresaDestino.IMPETUS
    )
    motivo_stock = models.TextField(blank=True, default="")

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.BORRADOR
    )

    # Tipo de pago a nivel encabezado (opcional / referencia)
    tipo_pago = models.CharField(
        max_length=20,
        choices=TipoPago.choices,
        blank=True
    )

    # Encabezado PAW (IDENTIFICADOR)
    paw_numero = models.CharField(max_length=50, blank=True)
    paw_nombre = models.CharField(max_length=120, blank=True)

    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="solicitudes_compra",
        null=True,
        blank=True,
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    # Revisión previa obligatoria de Inventario.
    # Mientras esté vacío, la solicitud todavía no debe ser gestionada por Compras.
    inventario_revisado_en = models.DateTimeField(null=True, blank=True)
    revision_reservas_pendiente = models.BooleanField(default=False)
    inventario_revisado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="solicitudes_compra_revisadas_inventario",
    )

    def __str__(self):
        """
        IMPORTANTE:
        Esto es lo que se ve en el selector/autocomplete del admin.
        Debe mostrar PAW (no OT) porque PAW es el identificador del proceso.
        """
        if self.origen == self.Origen.STOCK:
            return f"STOCK #{self.pk or '-'} - {(self.motivo_stock or 'Reposición de bodega')[:80]}"
        if self.origen == self.Origen.HSE:
            return f"{self.codigo_hse} - {(self.motivo_stock or 'Solicitud HSE')[:80]}"
        paw = self.paw_numero or "-"
        nombre = (self.paw_nombre or "").strip()
        nombre = nombre[:80]
        return f"PAW #{paw} - {nombre}"

    @property
    def codigo_hse(self):
        """Consecutivo independiente para compras originadas en HSE."""
        if self.origen != self.Origen.HSE or not self.pk:
            return "HSE-PENDIENTE"
        consecutivo = type(self).objects.filter(
            origen=self.Origen.HSE,
            pk__lte=self.pk,
        ).count()
        return f"HSE{consecutivo:03d}"


# ---------------- LINEAS DE COMPRA ----------------

class PurchaseLine(models.Model):
    request = models.ForeignKey(
        PurchaseRequest,
        on_delete=models.CASCADE,
        related_name="lineas"
    )

    # ✅ NUEVO: vínculo directo al ítem del BOM para “arrastrar” plano/código/etc sin riesgo
    bom_item = models.ForeignKey(
        "bom.BomItem",
        on_delete=models.PROTECT,
        related_name="purchase_lines",
        null=True,
        blank=True
    )

    # Datos visibles en compras
    plano = models.CharField(max_length=120, blank=True)
    codigo = models.CharField(max_length=80, blank=True)
    descripcion = models.CharField(max_length=200)
    unidad = models.CharField(max_length=20, blank=True)

    # Viene del BOM (solo lectura para compras)
    observaciones_bom = models.TextField(blank=True)

    cantidad_requerida = models.DecimalField(max_digits=12, decimal_places=3, default=0)
    cantidad_disponible = models.DecimalField(max_digits=12, decimal_places=3, default=0)

    # Cantidad acumulada de esta línea que ya fue revisada por Inventario.
    # Permite reenviar un BOM y procesar únicamente líneas/cantidades nuevas.
    cantidad_revisada_inventario = models.DecimalField(max_digits=12, decimal_places=3, default=0)

    # Calculado automáticamente
    cantidad_a_comprar = models.DecimalField(max_digits=12, decimal_places=3, default=0)

    proveedor = models.ForeignKey(
        Supplier,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )
    precio_unitario = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True
    )

    porcentaje_pago = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="0 para N/A, 50 para anticipo, 100 para pago completo"
    )

    # Notas de compras
    observaciones_compras = models.TextField(blank=True)

    # tipo de pago por ítem
    tipo_pago = models.CharField(
        max_length=20,
        choices=PurchaseRequest.TipoPago.choices,
        default=PurchaseRequest.TipoPago.NA,
    )

    def save(self, *args, **kwargs):
        """
        - Hereda tipo_pago desde encabezado al crear.
        - ✅ Arrastra plano/código/desc/unidad/observaciones y cantidad_requerida desde BomItem si existe.
        - Calcula cantidad_a_comprar = max(cantidad_requerida - cantidad_disponible, 0)
        - Normaliza porcentaje_pago según tipo_pago:
          N/A => 0%, Crédito => 100%, Contado => 50% o 100%.
        """

        # Si la línea es nueva y el encabezado tiene tipo_pago, heredarlo
        if not self.pk and self.request and self.request.tipo_pago:
            self.tipo_pago = self.request.tipo_pago

        # ✅ Arrastrar datos desde BOM ITEM (si está enlazado)
        if self.bom_item_id:
            bi = self.bom_item
            if bi.cancelado_en:
                self.cantidad_requerida = self.cantidad_disponible = self.cantidad_revisada_inventario = Decimal("0")

            # Si están vacíos, se rellenan desde BOM Item
            if not self.plano:
                self.plano = (bi.plano or "")[:120]
            if not self.codigo:
                self.codigo = (bi.codigo or "")[:80]
            if not self.descripcion:
                self.descripcion = bi.descripcion  # este campo no permite blank, así que es importante
            if not self.unidad:
                self.unidad = (bi.unidad or "")[:20]

            # Observaciones del BOM
            if not self.observaciones_bom:
                self.observaciones_bom = bi.observaciones or ""

            # Cantidad requerida en compras viene de BOM Item: cantidad_solicitada
            # Solo la forzamos si está en 0 (para no sobreescribir ediciones manuales si ustedes las hacen)
            if (self.cantidad_requerida is None) or (Decimal(self.cantidad_requerida) <= Decimal("0")):
                self.cantidad_requerida = bi.cantidad_solicitada or Decimal("0")

        # Normalizar cantidades: los formularios/BOM pueden entregar strings.
        req = Decimal(str(self.cantidad_requerida or "0"))
        disp = Decimal(str(self.cantidad_disponible or "0"))
        x = req - disp
        self.cantidad_a_comprar = x if x > Decimal("0") else Decimal("0")

        # Normalización de pago
        porcentaje = Decimal(str(self.porcentaje_pago or "0"))

        if self.tipo_pago == PurchaseRequest.TipoPago.NA:
            self.porcentaje_pago = Decimal("0.00")
        elif self.tipo_pago == PurchaseRequest.TipoPago.CREDITO:
            self.porcentaje_pago = Decimal("100.00")
        elif self.tipo_pago == PurchaseRequest.TipoPago.CONTADO:
            if porcentaje not in [Decimal("50.00"), Decimal("100.00")]:
                self.porcentaje_pago = Decimal("100.00")

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.codigo} - {self.descripcion}"
