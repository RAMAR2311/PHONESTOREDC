from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from datetime import datetime
import pytz

db = SQLAlchemy()

def obtener_hora_bogota():
    """Inyecta el uso de red horario en Colombia a nivel de sistema operativo."""
    return datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

class Branch(db.Model):
    __tablename__ = 'branches'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False, unique=True)
    codigo = db.Column(db.String(20), nullable=False, unique=True)
    tipo = db.Column(db.String(20), nullable=False, default='tienda')  # 'tienda' o 'bodega'
    direccion = db.Column(db.String(200), nullable=True)
    telefono = db.Column(db.String(50), nullable=True)
    activa = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)

    # Campos comerciales independientes para facturación multisede
    nombre_comercial = db.Column(db.String(150), nullable=True)
    nit = db.Column(db.String(50), nullable=True)
    prefijo_factura = db.Column(db.String(10), default='FAC', nullable=False)
    ultimo_consecutivo = db.Column(db.Integer, default=0, nullable=False)
    logo_url = db.Column(db.String(255), nullable=True)
    resolucion_dian = db.Column(db.Text, nullable=True)

    # Relaciones inversas
    usuarios = db.relationship('User', backref='branch', lazy=True)
    ventas = db.relationship('Sale', backref='branch', lazy=True)
    arqueos = db.relationship('ArqueoCaja', backref='branch', lazy=True)
    turnos_caja = db.relationship('CashShift', backref='branch', lazy=True)
    ajustes_stock = db.relationship('StockAdjustment', backref='branch', lazy=True)
    maneos = db.relationship('Maneo', backref='branch', lazy=True)
    gastos = db.relationship('Expense', backref='branch', lazy=True)
    garantias = db.relationship('Warranty', backref='branch', lazy=True)
    retomas = db.relationship('Retoma', backref='branch', lazy=True)
    stocks = db.relationship('BranchStock', backref='branch', lazy=True, cascade='all, delete-orphan')

    def __init__(self, **kwargs):
        super(Branch, self).__init__(**kwargs)


class CashShift(db.Model):
    """Modelo para control de apertura y cierre de turno de caja por sucursal."""
    __tablename__ = 'cash_shifts'

    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False, index=True)
    opened_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    closed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    base_inicial_efectivo = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    asesores_ids = db.Column(db.Text, nullable=True) # JSON o lista separada por comas de IDs de asesores de turno
    ingresos_asesores_json = db.Column(db.Text, nullable=True) # JSON {"asesor_id": {"hora": "YYYY-MM-DD HH:MM:SS", "tarde": bool, "minutos_retraso": int}}
    estado = db.Column(db.String(20), nullable=False, default='ABIERTA', index=True) # 'ABIERTA', 'CERRADA'
    fecha_apertura = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)
    fecha_cierre = db.Column(db.DateTime, nullable=True)
    notas_apertura = db.Column(db.Text, nullable=True)
    arqueo_id = db.Column(db.Integer, db.ForeignKey('arqueo_caja.id'), nullable=True)
    apertura_tardia = db.Column(db.Boolean, default=False, nullable=False)
    minutos_retraso_apertura = db.Column(db.Integer, default=0, nullable=False)
    cierre_tardio = db.Column(db.Boolean, default=False, nullable=False)
    minutos_retraso_cierre = db.Column(db.Integer, default=0, nullable=False)

    opened_by = db.relationship('User', foreign_keys=[opened_by_id], backref='turnos_abiertos')
    closed_by = db.relationship('User', foreign_keys=[closed_by_id], backref='turnos_cerrados')
    arqueo = db.relationship('ArqueoCaja', foreign_keys=[arqueo_id], backref=db.backref('turno_rel', uselist=False))

    def __init__(self, **kwargs):
        super(CashShift, self).__init__(**kwargs)

    @property
    def lista_asesores_ids(self):
        if not self.asesores_ids:
            return []
        import json
        try:
            return [int(x) for x in json.loads(self.asesores_ids) if str(x).isdigit()]
        except Exception:
            return [int(x.strip()) for x in self.asesores_ids.split(',') if x.strip().isdigit()]

    @property
    def mapa_ingresos_asesores(self):
        """Retorna dict {int(asesor_id): {'hora': str, 'tarde': bool, 'minutos_retraso': int}}."""
        import json
        default_hora = self.fecha_apertura.strftime('%Y-%m-%d %H:%M:%S') if self.fecha_apertura else ''
        res = {}
        if self.ingresos_asesores_json:
            try:
                raw = json.loads(self.ingresos_asesores_json)
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if str(k).isdigit():
                            if isinstance(v, dict):
                                res[int(k)] = v
                            else:
                                res[int(k)] = {'hora': str(v), 'tarde': False, 'minutos_retraso': 0}
            except Exception:
                pass
        for aid in self.lista_asesores_ids:
            if aid not in res:
                res[aid] = {
                    'hora': default_hora,
                    'tarde': bool(self.apertura_tardia),
                    'minutos_retraso': int(self.minutos_retraso_apertura or 0)
                }
        return res

    def asesores_presentes_en_hora(self, fecha_evento):
        """
        Retorna la lista de IDs de asesores que YA se habían incorporado al turno
        en el momento de `fecha_evento` (evita asignar comisiones de ventas de la mañana
        a un asesor que llegó más tarde en el día).
        """
        todos_ids = self.lista_asesores_ids
        if not todos_ids or not fecha_evento or not self.ingresos_asesores_json:
            return todos_ids
        mapa = self.mapa_ingresos_asesores
        presentes = []
        for aid in todos_ids:
            info = mapa.get(aid)
            if not info or not info.get('hora'):
                presentes.append(aid)
                continue
            try:
                dt_ing = datetime.strptime(info['hora'], '%Y-%m-%d %H:%M:%S')
                # Tolerancia de 60 segundos por reloj
                if dt_ing <= fecha_evento:
                    presentes.append(aid)
            except Exception:
                presentes.append(aid)
        return presentes if presentes else todos_ids

    @property
    def asesores_obj(self):
        ids = self.lista_asesores_ids
        if not ids:
            return []
        return Asesor.query.filter(Asesor.id.in_(ids)).all()



class BranchStock(db.Model):
    __tablename__ = 'branch_stocks'

    id = db.Column(db.Integer, primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False, index=True)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True, index=True)
    cantidad = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    product = db.relationship('Product', backref=db.backref('branch_stocks', lazy=True, cascade='all, delete-orphan'))
    variant = db.relationship('ProductVariant', backref=db.backref('branch_stocks', lazy=True, cascade='all, delete-orphan'))

    __table_args__ = (
        db.UniqueConstraint('branch_id', 'product_id', 'variant_id', name='uq_branch_product_variant'),
    )

    def __init__(self, **kwargs):
        super(BranchStock, self).__init__(**kwargs)


class StockTransfer(db.Model):
    __tablename__ = 'stock_transfers'

    id = db.Column(db.Integer, primary_key=True)
    origin_branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False)
    destination_branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    received_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    
    # Responsables explícitos de custodia física
    enviado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    recibido_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    observaciones_entrega = db.Column(db.Text, nullable=True)
    observaciones_recepcion = db.Column(db.Text, nullable=True)

    status = db.Column(db.String(20), nullable=False, default='PENDIENTE')  # 'PENDIENTE', 'ACEPTADO', 'RECHAZADO'
    notas = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)
    resolved_at = db.Column(db.DateTime, nullable=True)

    origin_branch = db.relationship('Branch', foreign_keys=[origin_branch_id], backref=db.backref('transfers_sent', lazy=True))
    destination_branch = db.relationship('Branch', foreign_keys=[destination_branch_id], backref=db.backref('transfers_received', lazy=True))
    created_by = db.relationship('User', foreign_keys=[created_by_id], backref=db.backref('transfers_created', lazy=True))
    received_by = db.relationship('User', foreign_keys=[received_by_id], backref=db.backref('transfers_received_user', lazy=True))
    enviado_por = db.relationship('User', foreign_keys=[enviado_por_id], backref=db.backref('traslados_despachados', lazy=True))
    recibido_por = db.relationship('User', foreign_keys=[recibido_por_id], backref=db.backref('traslados_recibidos', lazy=True))
    items = db.relationship('StockTransferItem', backref='transfer', lazy=True, cascade='all, delete-orphan')

    def __init__(self, **kwargs):
        super(StockTransfer, self).__init__(**kwargs)

    @property
    def usuario_despacha(self):
        return self.enviado_por or self.created_by

    @property
    def usuario_recibe(self):
        return self.recibido_por or self.received_by


class StockTransferItem(db.Model):
    __tablename__ = 'stock_transfer_items'

    id = db.Column(db.Integer, primary_key=True)
    transfer_id = db.Column(db.Integer, db.ForeignKey('stock_transfers.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    cantidad = db.Column(db.Integer, nullable=False)

    product = db.relationship('Product')
    variant = db.relationship('ProductVariant')

    def __init__(self, **kwargs):
        super(StockTransferItem, self).__init__(**kwargs)


CATALOGO_PERMISOS_SISTEMA = [
    {
        'grupo': 'VENTAS & CAJA',
        'icono': 'fa-cash-register',
        'color': 'success',
        'permisos': [
            ('punto_pago', 'Punto de Pago'),
            ('catalogo_celulares', 'Catálogo Celulares'),
            ('historial_ventas', 'Historial de Ventas'),
            ('ventas_hoy', 'Ventas del Día'),
            ('directorio_clientes', 'Directorio Clientes'),
            ('abrir_turno', 'Abrir Turno Caja'),
            ('arqueo_cierre', 'Arqueo & Cierre'),
            ('log_sobrantes', 'Log de Sobrantes'),
            ('garantias', 'Garantías Clientes'),
            ('perdidas_accesorios', 'Pérdidas / Mermas Accesorios'),
            ('soporte_tecnico', 'Soporte Técnico'),
        ]
    },
    {
        'grupo': 'INVENTARIO & COMPRAS',
        'icono': 'fa-boxes-stacked',
        'color': 'warning',
        'permisos': [
            ('inventario_celulares', 'Inventario Celulares'),
            ('inventario_accesorios', 'Inventario Accesorios'),
            ('inventario_activos', 'Inventario de Activos (Solo lectura en locales)'),
            ('celulares_externos', 'Celulares Externos'),
            ('accesorios_externos', 'Accesorios Externos'),
            ('retomas', 'Retomas'),
            ('compras', 'Compras (Ingresos)'),
            ('proveedores', 'Directorio Proveedores'),
            ('traslados', 'Traslado de Stock'),
            ('cambio_celulares', 'Cambio Celulares'),
            ('maneos', 'Maneos'),
            ('trazabilidad_imei', 'Trazabilidad IMEI'),
            ('trazabilidad_kardex', 'Trazabilidad Kardex'),
            ('alerta_equipos', 'Alerta Equipos'),
            ('combos_obsequios', 'Combos Obsequios'),
        ]
    },
    {
        'grupo': 'ADMINISTRACIÓN & FINANZAS',
        'icono': 'fa-building-columns',
        'color': 'primary',
        'permisos': [
            ('dashboard_admin', 'Dashboard Principal'),
            ('sucursales', 'Sucursales & Bodegas'),
            ('asesores', 'Asesores de Venta'),
            ('nomina', 'Nómina Asesores'),
            ('rendimiento_asesores', 'Rendimiento Asesores'),
            ('vales', 'Vales'),
            ('gastos', 'Control de Gastos'),
            ('bancos', 'Bancos & Métodos de Pago'),
            ('aprobaciones', 'Aprobaciones Especiales'),
            ('auditoria', 'Bitácora de Auditoría'),
            ('zenic_ia', 'ZENIC Asistente IA'),
            ('bodega_mayorista', 'Operación Bodega Mayorista'),
        ]
    }
]

TODOS_CODIGOS_PERMISOS = [
    cod for grp in CATALOGO_PERMISOS_SISTEMA for cod, _lbl in grp['permisos']
]

PERMISOS_POR_DEFECTO_ROL = {
    'admin': list(TODOS_CODIGOS_PERMISOS),
    'coordinador': [
        # Todos los solicitados en la matriz de VENTAS & CAJA + INVENTARIO & COMPRAS
        'punto_pago',
        'catalogo_celulares',
        'historial_ventas',
        'directorio_clientes',
        'arqueo_cierre',
        'log_sobrantes',
        'garantias',
        'perdidas_accesorios',
        'soporte_tecnico',
        'inventario_celulares',
        'inventario_accesorios',
        'inventario_activos',
        'celulares_externos',
        'accesorios_externos',
        'compras',
        'proveedores',
        'traslados',
        'cambio_celulares',
        'maneos',
        'trazabilidad_imei',
        'trazabilidad_kardex',
        'alerta_equipos',
        'combos_obsequios',
    ],
    'vendedor': [
        'punto_pago',
        'catalogo_celulares',
        'historial_ventas',
        'ventas_hoy',
        'directorio_clientes',
        'abrir_turno',
        'arqueo_cierre',
        'bancos',
        'log_sobrantes',
        'garantias',
        'perdidas_accesorios',
        'soporte_tecnico',
        'traslados',
        'gastos',
        'vales',
        'cambio_celulares',
        'maneos',
        'inventario_activos',
    ],
    'bodega': [
        'inventario_accesorios',
        'inventario_celulares',
        'inventario_activos',
        'traslados',
        'trazabilidad_kardex',
    ],
    'vendedor_bodega': [
        'bodega_mayorista',
    ]
}


class User(UserMixin, db.Model):
    __tablename__ = 'users'
    
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    telefono = db.Column(db.String(20)) # Nuevo Campo de Contacto (Nullable por Defecto)
    password_hash = db.Column(db.String(256), nullable=False)
    rol = db.Column(db.String(50), nullable=False, default='vendedor')
    sucursal = db.Column(db.String(100), nullable=False, default='PRINCIPAL')
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    permisos_json = db.Column(db.Text, nullable=True)
    
    ventas = db.relationship('Sale', foreign_keys='Sale.vendedor_id', backref='vendedor', lazy=True)
    ajustes_stock = db.relationship('StockAdjustment', backref='admin', lazy=True)
    arqueos = db.relationship('ArqueoCaja', foreign_keys='ArqueoCaja.vendedor_id', backref='cajero', lazy=True, overlaps="arqueos_registrados,vendedor")

    def __init__(self, nombre=None, email=None, telefono=None, password_hash=None, rol=None, branch_id=None, permisos_json=None, **kwargs):
        if nombre is not None:
            kwargs['nombre'] = nombre
        if email is not None:
            kwargs['email'] = email
        if telefono is not None:
            kwargs['telefono'] = telefono
        if password_hash is not None:
            kwargs['password_hash'] = password_hash
        if rol is not None:
            kwargs['rol'] = rol
        if branch_id is not None:
            kwargs['branch_id'] = branch_id
        if permisos_json is not None:
            kwargs['permisos_json'] = permisos_json
        super(User, self).__init__(**kwargs)

    @property
    def lista_permisos(self):
        """Retorna la lista de códigos de permiso activos para este usuario.
        El Administrador siempre tiene absolutamente todos los permisos."""
        if self.rol == 'admin':
            return list(TODOS_CODIGOS_PERMISOS)
        if self.permisos_json and self.permisos_json.strip():
            try:
                import json
                parsed = json.loads(self.permisos_json)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
            except Exception:
                pass
        return list(PERMISOS_POR_DEFECTO_ROL.get(self.rol, []))

    def tiene_permiso(self, codigo_permiso):
        """Verifica si el usuario tiene acceso al módulo/subcategoría indicado."""
        if self.rol == 'admin':
            return True
        return codigo_permiso in self.lista_permisos

class Product(db.Model):
    __tablename__ = 'products'
    
    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(150), nullable=False)
    sku = db.Column(db.String(50), unique=True, nullable=False, index=True)
    tipo_inventario = db.Column(db.String(50), nullable=False, server_default='tienda') # 'tienda' o 'bodega'
    cantidad_stock = db.Column(db.Integer, nullable=False, default=0)
    precio_costo = db.Column(db.Numeric(10, 2), nullable=False, default=0.00) # El Costo de Bodega
    precio_minimo = db.Column(db.Numeric(10, 2), nullable=False)
    precio_sugerido = db.Column(db.Numeric(10, 2), nullable=False)
    imagen = db.Column(db.String(255), nullable=True) # Nombre de la foto subida
    observacion = db.Column(db.Text, nullable=True) # Nota descriptiva
    activo = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text('true'), index=True)
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota)
    
    # Campos específicos para módulo de celulares (tipo_inventario='celulares')
    imei = db.Column(db.String(50), unique=True, nullable=True, index=True)
    imei2 = db.Column(db.String(50), nullable=True)
    marca = db.Column(db.String(100), nullable=True)
    modelo_celular = db.Column(db.String(100), nullable=True)
    estado_celular = db.Column(db.String(50), nullable=True, default='Nuevo') # Nuevo, Usado
    color = db.Column(db.String(50), nullable=True)
    bateria = db.Column(db.String(20), nullable=True) # % o descripción
    memoria = db.Column(db.String(50), nullable=True) # Capacidad (Ej: 128GB)
    proveedor = db.Column(db.String(150), nullable=True)
    inventario = db.Column(db.String(100), nullable=True)
    
    detalles_venta = db.relationship('SaleDetail', backref='producto', lazy=True)
    ajustes_stock = db.relationship('StockAdjustment', backref='producto_rel', lazy=True, cascade="all, delete-orphan")
    variantes = db.relationship('ProductVariant', backref='producto', lazy=True, cascade="all, delete-orphan")

    def __init__(self, **kwargs):
        super(Product, self).__init__(**kwargs)

    @property
    def total_stock(self):
        if self.variantes:
            return sum(v.cantidad_stock for v in self.variantes)
        return self.cantidad_stock

    @property
    def rango_precios(self):
        if not self.variantes:
            return None
        precios = [v.precio_sugerido for v in self.variantes if v.precio_sugerido is not None]
        if not precios:
            return None
        min_p = min(precios)
        max_p = max(precios)
        if min_p == max_p:
            return min_p
        return (min_p, max_p)

    @property
    def rango_costos(self):
        if not self.variantes:
            return None
        precios = [v.precio_costo for v in self.variantes if v.precio_costo is not None]
        if not precios:
            return None
        min_p = min(precios)
        max_p = max(precios)
        if min_p == max_p:
            return min_p
        return (min_p, max_p)

    @property
    def rango_minimos(self):
        if not self.variantes:
            return None
        precios = [v.precio_minimo for v in self.variantes if v.precio_minimo is not None]
        if not precios:
            return None
        min_p = min(precios)
        max_p = max(precios)
        if min_p == max_p:
            return min_p
        return (min_p, max_p)

    @property
    def maneo_activo(self):
        if not self.maneos:
            return None
        for m in self.maneos:
            if m.estado == 'PENDIENTE':
                return m
        return None

    @property
    def soporte_activo(self):
        if not self.servicios_tecnicos:
            return None
        for s in self.servicios_tecnicos:
            if s.estado in ['EN_REVISION', 'EN_REPARACION']:
                return s
        return None

    @property
    def cambio_activo(self):
        if not self.cambios_salida:
            return None
        for c in self.cambios_salida:
            if c.estado == 'PENDIENTE':
                return c
        return None

    def obtener_modulos_con_historial(self):
        """Retorna lista ordenada de módulos donde el producto tiene registros vinculados que impiden borrado físico."""
        modulos = []
        checks = [
            ('Ventas', SaleDetail.query.filter_by(product_id=self.id).first()),
            ('Traslados', StockTransferItem.query.filter_by(product_id=self.id).first()),
            ('Maneos / Préstamos', Maneo.query.filter_by(product_id=self.id).first()),
            ('Soporte Técnico', TechnicalService.query.filter_by(product_id=self.id).first()),
            (
                'Cambios / Intercambios',
                DeviceExchange.query.filter(
                    db.or_(
                        DeviceExchange.product_salida_id == self.id,
                        DeviceExchange.product_entrada_id == self.id
                    )
                ).first()
            ),
            ('Retomas', Retoma.query.filter_by(producto_generado_id=self.id).first()),
            (
                'Garantías',
                Warranty.query.filter(
                    db.or_(
                        Warranty.product_id == self.id,
                        Warranty.replacement_product_id == self.id,
                        Warranty.reingresado_product_id == self.id
                    )
                ).first()
            ),
            ('Compras / Ingresos', PurchaseOrderItem.query.filter_by(product_id=self.id).first()),
            ('Facturas de Bodega', FacturaBodegaDetalle.query.filter_by(producto_id=self.id).first()),
            ('Aprobaciones de Precio', PriceApproval.query.filter_by(product_id=self.id).first()),
            ('Combos de Obsequio', GiftComboItem.query.filter_by(product_id=self.id).first()),
            ('Pérdidas / Mermas', AccessoryLoss.query.filter_by(product_id=self.id).first()),
        ]
        for nombre_modulo, existe in checks:
            if existe is not None:
                modulos.append(nombre_modulo)
        return modulos

class ProductVariant(db.Model):
    __tablename__ = 'product_variants'

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    nombre_variante = db.Column(db.String(100), nullable=False)
    cantidad_stock = db.Column(db.Integer, nullable=False, default=0)
    
    # Nuevos precios específicos para variantes
    precio_costo = db.Column(db.Numeric(10, 2), nullable=True) 
    precio_minimo = db.Column(db.Numeric(10, 2), nullable=True)
    precio_sugerido = db.Column(db.Numeric(10, 2), nullable=True)

    def __init__(self, **kwargs):
        super(ProductVariant, self).__init__(**kwargs)

class Sale(db.Model):
    __tablename__ = 'sales'
    
    id = db.Column(db.Integer, primary_key=True)
    vendedor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    fecha_venta = db.Column(db.DateTime, default=obtener_hora_bogota)
    monto_total = db.Column(db.Numeric(10, 2), nullable=False, default=0.0)
    metodo_pago = db.Column(db.String(50), nullable=False, default='efectivo')
    tipo_venta = db.Column(db.String(50), nullable=False, server_default='general') # 'general' o 'celulares'
    sucursal = db.Column(db.String(100), nullable=False, default='PRINCIPAL')
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    numero_factura = db.Column(db.String(50), nullable=True, index=True) # ej: "FAC-1", "SUR-102"
    shift_id = db.Column(db.Integer, db.ForeignKey('cash_shifts.id'), nullable=True, index=True)
    tiene_obsequio = db.Column(db.Boolean, default=False, nullable=False)
    costo_total_obsequios = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    ingreso_neto_real = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    comision_metodo_pago = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    
    detalles = db.relationship('SaleDetail', backref='venta', lazy=True, cascade="all, delete-orphan")
    pagos = db.relationship('SalePayment', backref='venta', lazy=True, cascade="all, delete-orphan")
    cliente = db.relationship('SaleClient', backref='venta', lazy=True, cascade="all, delete-orphan", uselist=False)
    turno = db.relationship('CashShift', backref=db.backref('ventas', lazy=True))
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True)
    asesor = db.relationship('Asesor', backref=db.backref('ventas', lazy=True))
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=True)
    provider = db.relationship('Provider', backref=db.backref('ventas', lazy=True))

    def __init__(self, **kwargs):
        super(Sale, self).__init__(**kwargs)

    @property
    def metodo_pago_display(self):
        """Retorna un resumen legible del método de pago.
        Si es pago único, retorna el nombre del método.
        Si es mixto, retorna 'Pago Mixto' con desglose."""
        nombres = {
            'efectivo': 'Efectivo',
            'nequi': 'Nequi',
            'bancolombia': 'Bancolombia',
            'davivienda': 'Davivienda',
            'daviplata': 'Daviplata',
            'bold': 'Bold',
            'bolt': 'Bold',
            'addi': 'Addi',
            'sistecredito': 'Sistecrédito',
            'sitecredito': 'Sistecrédito',
            'crediconvenio': 'Crediconvenio',
            'abono_tercero': 'Abono a Terceros',
            'tarjeta_credito': 'Tarjeta de Crédito'
        }
        if not self.pagos:
            # Retrocompatibilidad con ventas antiguas que solo tienen metodo_pago
            m = (self.metodo_pago or 'efectivo').lower()
            return nombres.get(m, m.capitalize())
        if len(self.pagos) == 1:
            m = (self.pagos[0].metodo_pago or 'efectivo').lower()
            return nombres.get(m, m.capitalize())
        return 'Pago Mixto'

    @property
    def metodo_pago_cliente(self):
        """Retorna el método de pago limpio y comercial para la factura o ticket del cliente.
        Evita mostrar términos internos como 'Abono a Terceros' mostrando 'Pago Electrónico'."""
        if not self.pagos:
            m = (self.metodo_pago or 'efectivo').lower()
            if m == 'abono_tercero':
                return 'Pago Electrónico'
            nombres = {
                'efectivo': 'Efectivo',
                'nequi': 'Nequi',
                'bancolombia': 'Bancolombia',
                'davivienda': 'Davivienda',
                'daviplata': 'Daviplata',
                'bold': 'Bold',
                'bolt': 'Bold',
                'addi': 'Addi',
                'sistecredito': 'Sistecrédito',
                'sitecredito': 'Sistecrédito',
                'crediconvenio': 'Crediconvenio',
                'tarjeta_credito': 'Tarjeta de Crédito'
            }
            return nombres.get(m, m.capitalize())
        if len(self.pagos) == 1:
            return self.pagos[0].metodo_pago_cliente
        return 'Pago Dividido'

class SalePayment(db.Model):
    """Modelo para soportar pagos mixtos/parciales por venta.
    Permite registrar múltiples métodos de pago en una sola venta.
    Ej: $50.000 en efectivo + $30.000 por Nequi = $80.000 total."""
    __tablename__ = 'sale_payments'

    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=False)
    metodo_pago = db.Column(db.String(50), nullable=False)  # efectivo, nequi, bancolombia, daviplata, abono_tercero
    monto = db.Column(db.Numeric(10, 2), nullable=False)
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=True)
    comprobante = db.Column(db.String(255), nullable=True)
    comision_porcentaje = db.Column(db.Numeric(6, 2), default=0.0, nullable=False)
    comision_monto = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    estado_consignacion = db.Column(db.String(20), nullable=False, default='PENDIENTE')
    estado_consignacion_manual = db.Column(db.Boolean, nullable=False, default=False)
    cuenta_destino_id = db.Column(db.Integer, db.ForeignKey('bank_accounts.id'), nullable=True)
    fecha_consignacion = db.Column(db.DateTime, nullable=True)
    consignado_en_banco = db.Column(db.Boolean, nullable=False, default=False)

    provider = db.relationship('Provider', backref=db.backref('sale_payments', lazy=True))
    cuenta_destino = db.relationship('BankAccount', foreign_keys=[cuenta_destino_id])

    @property
    def metodo_pago_cliente(self):
        """Nombre comercial del método de pago para el cliente en factura/ticket."""
        m = (self.metodo_pago or 'efectivo').lower()
        if m == 'abono_tercero':
            return 'Pago Electrónico'
        nombres = {
            'efectivo': 'Efectivo',
            'nequi': 'Nequi',
            'bancolombia': 'Bancolombia',
            'davivienda': 'Davivienda',
            'daviplata': 'Daviplata',
            'bold': 'Bold',
            'bolt': 'Bold',
            'addi': 'Addi',
            'sistecredito': 'Sistecrédito',
            'sitecredito': 'Sistecrédito',
            'crediconvenio': 'Crediconvenio',
            'tarjeta_credito': 'Tarjeta de Crédito'
        }
        return nombres.get(m, m.capitalize())

    def __init__(self, **kwargs):
        super(SalePayment, self).__init__(**kwargs)

class SaleClient(db.Model):
    """Modelo para almacenar los datos del cliente, especialmente requerido en ventas de celulares."""
    __tablename__ = 'sale_clients'
    
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=False, unique=True)
    nombre = db.Column(db.String(150), nullable=False)
    documento = db.Column(db.String(50), nullable=False, index=True)
    telefono = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(120), nullable=True)
    direccion = db.Column(db.String(200), nullable=True)
    
    # Relación configurada desde Sale

    def __init__(self, **kwargs):
        super(SaleClient, self).__init__(**kwargs)

class SaleDetail(db.Model):
    __tablename__ = 'sale_details'
    
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    cantidad_vendida = db.Column(db.Integer, nullable=False)
    precio_venta_final = db.Column(db.Numeric(10, 2), nullable=False)
    # Campos para productos manuales (prestados de otros locales)
    nombre_manual = db.Column(db.String(200), nullable=True)
    precio_costo_manual = db.Column(db.Numeric(10, 2), nullable=True)
    ok_inventario = db.Column(db.Boolean, default=False, nullable=False)
    es_obsequio = db.Column(db.Boolean, default=False, nullable=False)
    costo_unitario = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    es_servicio = db.Column(db.Boolean, default=False, nullable=False)
    service_catalog_id = db.Column(db.Integer, db.ForeignKey('support_service_catalog.id', ondelete='SET NULL'), nullable=True)
    technical_service_id = db.Column(db.Integer, db.ForeignKey('technical_services.id', ondelete='SET NULL'), nullable=True)

    variante = db.relationship('ProductVariant', backref='ventas_rel', lazy=True)
    servicio_catalogo = db.relationship('SupportServiceCatalog', foreign_keys=[service_catalog_id])
    servicio_tecnico = db.relationship('TechnicalService', foreign_keys=[technical_service_id])

    def __init__(self, **kwargs):
        super(SaleDetail, self).__init__(**kwargs)

class GiftCombo(db.Model):
    """Modelo para combos de obsequios/regalos promocionales para eventos."""
    __tablename__ = 'gift_combos'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(150), nullable=False)
    descripcion = db.Column(db.String(255), nullable=True)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota)

    items = db.relationship('GiftComboItem', backref='combo', lazy=True, cascade='all, delete-orphan')

    def __init__(self, **kwargs):
        super(GiftCombo, self).__init__(**kwargs)

class GiftComboItem(db.Model):
    """Detalle de productos y cantidades que componen un combo de regalos."""
    __tablename__ = 'gift_combo_items'

    id = db.Column(db.Integer, primary_key=True)
    combo_id = db.Column(db.Integer, db.ForeignKey('gift_combos.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    cantidad = db.Column(db.Integer, default=1, nullable=False)

    producto = db.relationship('Product', backref='combo_items', lazy=True)

    def __init__(self, **kwargs):
        super(GiftComboItem, self).__init__(**kwargs)

class StockAdjustment(db.Model):
    __tablename__ = 'stock_adjustments'
    
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    admin_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    tipo_movimiento = db.Column(db.String(100), nullable=True) # Ej: Creación Inicial, Ajuste Manual
    stock_anterior = db.Column(db.Integer, nullable=False)
    stock_nuevo = db.Column(db.Integer, nullable=False)
    fecha_ajuste = db.Column(db.DateTime, default=obtener_hora_bogota)

    def __init__(self, **kwargs):
        super(StockAdjustment, self).__init__(**kwargs)

class Retoma(db.Model):
    __tablename__ = 'retomas'
    
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=True)
    modelo = db.Column(db.String(150), nullable=False)
    marca = db.Column(db.String(100), nullable=True)
    proveedor = db.Column(db.String(150), nullable=True, default='Cliente')
    valor_retoma = db.Column(db.Numeric(10, 2), nullable=False)
    arreglos = db.Column(db.Numeric(10, 2), nullable=True, default=0.0)
    imei1 = db.Column(db.String(50), nullable=False, unique=True)
    imei2 = db.Column(db.String(50), nullable=True)
    color = db.Column(db.String(50), nullable=True)
    bateria = db.Column(db.String(50), nullable=True)
    memoria = db.Column(db.String(50), nullable=True)
    serial = db.Column(db.String(100), nullable=True)
    modalidad_pago = db.Column(db.String(80), nullable=True)
    observaciones = db.Column(db.Text, nullable=True)

    # Datos del vendedor (cliente que entrega el equipo)
    vendedor_nombre = db.Column(db.String(150), nullable=True)
    vendedor_tipo_doc = db.Column(db.String(20), nullable=True, default='CC')
    vendedor_documento = db.Column(db.String(50), nullable=True)
    vendedor_telefono = db.Column(db.String(50), nullable=True)
    lugar_expedicion_doc = db.Column(db.String(120), nullable=True)
    direccion = db.Column(db.String(200), nullable=True)
    correo = db.Column(db.String(150), nullable=True)

    # Trazabilidad legal, verificación IMEI y soportes privados (Ley 1581)
    imei_verificado = db.Column(db.Boolean, default=False, nullable=False)
    fecha_consulta_imei = db.Column(db.DateTime, nullable=True)
    evidencia_imei_path = db.Column(db.String(255), nullable=True)
    cedula_frente_path = db.Column(db.String(255), nullable=True)
    cedula_reverso_path = db.Column(db.String(255), nullable=True)
    firma_vendedor = db.Column(db.Text, nullable=True)
    contrato_hash_sha256 = db.Column(db.String(64), nullable=True)
    estado = db.Column(db.String(50), nullable=False, default='en_evaluacion') # en_evaluacion, aprobado
    producto_generado_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True)
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota)
    vendedor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    asesor_retoma_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True, index=True)
    asesores_recepcion_ids = db.Column(db.Text, nullable=True) # JSON con lista de IDs si recibieron varios asesores
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)

    venta = db.relationship('Sale', backref='retomas_asociadas', lazy=True)
    vendedor = db.relationship('User', backref='retomas_registradas', lazy=True)
    asesor_retoma = db.relationship('Asesor', foreign_keys=[asesor_retoma_id], backref='retomas_realizadas', lazy=True)
    producto_generado = db.relationship('Product', backref='retoma_origen', lazy=True)

    @property
    def lista_asesores_recepcion_ids(self):
        import json
        ids = []
        if self.asesores_recepcion_ids:
            try:
                parsed = json.loads(self.asesores_recepcion_ids)
                if isinstance(parsed, list):
                    ids = [int(x) for x in parsed if str(x).isdigit()]
            except Exception:
                ids = [int(x.strip()) for x in str(self.asesores_recepcion_ids).split(',') if x.strip().isdigit()]
        if self.asesor_retoma_id and self.asesor_retoma_id not in ids:
            ids.insert(0, self.asesor_retoma_id)
        return ids

    @property
    def asesores_recepcion_obj(self):
        ids = self.lista_asesores_recepcion_ids
        if not ids:
            return []
        asesores = Asesor.query.filter(Asesor.id.in_(ids)).all()
        mapa = {a.id: a for a in asesores}
        return [mapa[i] for i in ids if i in mapa]

    @property
    def soporte_activo(self):
        if not self.servicios_tecnicos:
            return None
        for s in self.servicios_tecnicos:
            if s.estado in ['EN_REVISION', 'EN_REPARACION']:
                return s
        return None

    @property
    def local_actual_obj(self):
        """Resuelve el local (Branch) donde se encuentra la retoma actualmente."""
        if self.producto_generado and self.producto_generado.branch_stocks:
            for bs in self.producto_generado.branch_stocks:
                if (bs.cantidad or 0) > 0 and bs.branch:
                    return bs.branch
        if self.imei1:
            prod_imei = Product.query.filter_by(imei=self.imei1).first()
            if prod_imei and prod_imei.branch_stocks:
                for bs in prod_imei.branch_stocks:
                    if (bs.cantidad or 0) > 0 and bs.branch:
                        return bs.branch
        if self.branch:
            return self.branch
        if self.venta and self.venta.branch:
            return self.venta.branch
        if self.vendedor and self.vendedor.branch:
            return self.vendedor.branch
        return None

    @property
    def local_actual_nombre(self):
        b = self.local_actual_obj
        if b:
            return b.nombre
        if self.venta and self.venta.sucursal:
            return self.venta.sucursal
        return 'Sin Asignar'

    def __init__(self, **kwargs):
        super(Retoma, self).__init__(**kwargs)

class RetomaImportBatch(db.Model):
    """Registro de lotes de importación masiva de retomas para trazabilidad y rollback."""
    __tablename__ = 'retoma_import_batches'

    id = db.Column(db.Integer, primary_key=True)
    batch_code = db.Column(db.String(50), unique=True, nullable=False, index=True) # ej. BATCH-RET-20261124-184530
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True)
    total_equipos = db.Column(db.Integer, default=0, nullable=False)
    total_costo = db.Column(db.Numeric(14, 2), default=0.0, nullable=False)
    estado = db.Column(db.String(20), default='COMPLETADO', nullable=False) # 'COMPLETADO', 'REVERTIDO'
    archivo_nombre = db.Column(db.String(200), nullable=True)
    detalles_json = db.Column(db.Text, nullable=True) # JSON con {'retoma_ids': [...], 'product_ids': [...], 'resumen_asesores': {...}}
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)
    fecha_reversion = db.Column(db.DateTime, nullable=True)

    user = db.relationship('User', foreign_keys=[user_id], lazy=True)
    branch = db.relationship('Branch', foreign_keys=[branch_id], lazy=True)

    def __init__(self, **kwargs):
        super(RetomaImportBatch, self).__init__(**kwargs)

class ArqueoCaja(db.Model):
    __tablename__ = 'arqueo_caja'
    
    id = db.Column(db.Integer, primary_key=True)
    vendedor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    fecha_arqueo = db.Column(db.Date, nullable=False)
    tipo_arqueo = db.Column(db.String(50), nullable=False, server_default='general') # 'general' o 'celulares'
    sucursal = db.Column(db.String(100), nullable=False, default='PRINCIPAL')
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    base_inicial = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    gastos_del_dia = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    observaciones_gastos = db.Column(db.String(255), nullable=True)
    total_efectivo_sistema = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    total_transferencia_sistema = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    total_unidades_ch = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    total_celulares = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    total_retomas_sistema = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    efectivo_fisico = db.Column(db.Numeric(14, 2), nullable=True, default=0.0)
    diferencia = db.Column(db.Numeric(14, 2), nullable=True, default=0.0)
    observacion_diferencia = db.Column(db.Text, nullable=True)
    shift_id = db.Column(db.Integer, db.ForeignKey('cash_shifts.id'), nullable=True, index=True)
    tiene_obsequio = db.Column(db.Boolean, default=False, nullable=False)
    costo_total_obsequios = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    ingreso_neto_real = db.Column(db.Numeric(12, 2), default=0.0, nullable=False)
    closed_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True) # Responsable específico de cierre y conteo
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota)

    vendedor = db.relationship('User', foreign_keys=[vendedor_id], backref=db.backref('arqueos_registrados', overlaps="arqueos,cajero"), lazy=True, overlaps="arqueos,cajero")
    closed_by = db.relationship('User', foreign_keys=[closed_by_id], backref=db.backref('arqueos_cerrados_custodia', lazy=True))

    def __init__(self, **kwargs):
        super(ArqueoCaja, self).__init__(**kwargs)

    @property
    def cajero_cierre(self):
        """Retorna el usuario responsable que contó el efectivo y ejecutó el arqueo."""
        return self.closed_by or self.vendedor


class SobranteLog(db.Model):
    __tablename__ = 'sobrantes_log'

    id = db.Column(db.Integer, primary_key=True)
    arqueo_id = db.Column(db.Integer, db.ForeignKey('arqueo_caja.id', ondelete='CASCADE'), nullable=True)
    vendedor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    sucursal = db.Column(db.String(100), nullable=False, default='PRINCIPAL')
    fecha_arqueo = db.Column(db.Date, nullable=False)
    monto_esperado = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    efectivo_fisico = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    monto_sobrante = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    justificacion = db.Column(db.Text, nullable=True)
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota)

    arqueo = db.relationship('ArqueoCaja', backref='sobrantes_rel', lazy=True)
    vendedor = db.relationship('User', backref='sobrantes_registrados', lazy=True)

    def __init__(self, **kwargs):
        super(SobranteLog, self).__init__(**kwargs)

class Maneo(db.Model):
    __tablename__ = 'maneos'

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    local_vecino = db.Column(db.String(150), nullable=False)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    cantidad = db.Column(db.Integer, nullable=False)
    estado = db.Column(db.String(50), nullable=False, default='PENDIENTE') # PENDIENTE, FACTURADO, DEVUELTO
    fecha_prestamo = db.Column(db.DateTime, default=obtener_hora_bogota)
    fecha_resolucion = db.Column(db.DateTime, nullable=True)

    producto = db.relationship('Product', backref='maneos', lazy=True)
    variante = db.relationship('ProductVariant', backref='maneos_rel', lazy=True)

    def __init__(self, **kwargs):
        super(Maneo, self).__init__(**kwargs)

class Expense(db.Model):
    __tablename__ = 'expenses'
    
    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    tipo_gasto = db.Column(db.String(50), nullable=False) # 'Gasto Diario' o 'Costo Indirecto'
    categoria = db.Column(db.String(100), nullable=False)
    descripcion = db.Column(db.String(255), nullable=True)
    monto = db.Column(db.Numeric(10, 2), nullable=False)
    metodo_pago = db.Column(db.String(50), nullable=False, default='efectivo')
    sucursal = db.Column(db.String(100), nullable=False, default='PRINCIPAL')
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    fecha_gasto = db.Column(db.DateTime, default=obtener_hora_bogota)

    usuario = db.relationship('User', backref='gastos', lazy=True)

    def __init__(self, **kwargs):
        super(Expense, self).__init__(**kwargs)

class Cliente(db.Model):
    __tablename__ = 'clientes'

    id = db.Column(db.Integer, primary_key=True)
    nombre_o_razon_social = db.Column(db.String(150), nullable=False)
    documento_o_nit = db.Column(db.String(50), unique=True, nullable=False, index=True)
    telefono = db.Column(db.String(50), nullable=False)
    email = db.Column(db.String(120), nullable=True)
    direccion = db.Column(db.String(255), nullable=True)
    creado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True) # ID del vendedor/admin que lo creó
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota)

    facturas = db.relationship('FacturaBodega', backref='cliente', lazy=True)
    abonos = db.relationship('AbonoBodega', backref='cliente', lazy=True)

    def __init__(self, **kwargs):
        super(Cliente, self).__init__(**kwargs)

    @property
    def total_contado(self):
        return sum(f.monto_total for f in self.facturas if f.modalidad == 'contado')

    @property
    def total_credito(self):
        return sum(f.monto_total for f in self.facturas if f.modalidad == 'credito')

    @property
    def total_abonado(self):
        # Solo sumamos abonos que NO son de facturas de contado (los de contado ya se reflejan en total_contado)
        return sum(a.monto for a in self.abonos if not (a.factura and a.factura.modalidad == 'contado'))

    @property
    def deuda_total(self):
        # La deuda es el total de crédito menos lo abonado a crédito o a cuenta global
        return self.total_credito - self.total_abonado

    @property
    def estado_global(self):
        return "Con Deuda" if self.deuda_total > 0 else "Al Día"

class FacturaBodega(db.Model):
    __tablename__ = 'facturas_bodega'

    id = db.Column(db.Integer, primary_key=True)
    cliente_id = db.Column(db.Integer, db.ForeignKey('clientes.id'), nullable=False)
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    numero_factura = db.Column(db.String(100), nullable=False)
    archivo_ruta = db.Column(db.String(255), nullable=True)
    monto_total = db.Column(db.Numeric(10, 2), nullable=False, default=0.0)
    modalidad = db.Column(db.String(50), nullable=False, default='credito') # contado o credito
    estado = db.Column(db.String(50), nullable=False, default='Pendiente') # Pendiente, Parcial, Pagado
    fecha_subida = db.Column(db.DateTime, default=obtener_hora_bogota)

    usuario = db.relationship('User', backref='facturas_subidas', lazy=True)
    abonos = db.relationship('AbonoBodega', backref='factura', lazy=True, cascade="all, delete-orphan")
    detalles = db.relationship('FacturaBodegaDetalle', backref='factura', lazy=True, cascade="all, delete-orphan")

    def __init__(self, **kwargs):
        super(FacturaBodega, self).__init__(**kwargs)

    @property
    def saldo_pendiente(self):
        # Esta propiedad se vuelve menos relevante con abonos globales, 
        # pero podemos mantenerla como una referencia teórica si no hay abonos.
        # Sin embargo, para no romper código existente, la dejamos así por ahora.
        total_abonado_factura = sum(abono.monto for abono in self.abonos) or 0
        return self.monto_total - total_abonado_factura

class FacturaBodegaDetalle(db.Model):
    __tablename__ = 'facturas_bodega_detalles'

    id = db.Column(db.Integer, primary_key=True)
    factura_id = db.Column(db.Integer, db.ForeignKey('facturas_bodega.id'), nullable=False)
    producto_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    cantidad = db.Column(db.Integer, nullable=False)
    precio_venta = db.Column(db.Numeric(10, 2), nullable=True) # Opcional para futuros análisis

    producto = db.relationship('Product', backref='detalles_factura_bodega', lazy=True)
    variante = db.relationship('ProductVariant', backref='detalles_factura_bodega_rel', lazy=True)

    def __init__(self, **kwargs):
        super(FacturaBodegaDetalle, self).__init__(**kwargs)

class AbonoBodega(db.Model):
    __tablename__ = 'abonos_bodega'

    id = db.Column(db.Integer, primary_key=True)
    cliente_id = db.Column(db.Integer, db.ForeignKey('clientes.id'), nullable=False)
    factura_id = db.Column(db.Integer, db.ForeignKey('facturas_bodega.id'), nullable=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    monto = db.Column(db.Numeric(10, 2), nullable=False)
    metodo_pago = db.Column(db.String(50), nullable=False, default='efectivo')
    observacion = db.Column(db.String(255), nullable=True)
    fecha_abono = db.Column(db.DateTime, default=obtener_hora_bogota)

    usuario = db.relationship('User', backref='abonos_registrados', lazy=True)

    def __init__(self, **kwargs):
        super(AbonoBodega, self).__init__(**kwargs)


class Provider(db.Model):
    __tablename__ = 'providers'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(150), nullable=False)
    empresa = db.Column(db.String(150), nullable=True)
    telefono = db.Column(db.String(50), nullable=True)
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota)

    # Relaciones en cascada
    facturas = db.relationship('ProviderInvoice', backref='provider', lazy=True, cascade='all, delete-orphan')
    pagos = db.relationship('ProviderPayment', backref='provider', lazy=True, cascade='all, delete-orphan')

    def __init__(self, **kwargs):
        super(Provider, self).__init__(**kwargs)

    @property
    def total_facturado(self):
        total_invoices = sum(f.monto_total for f in self.facturas)
        total_sales_cost = 0
        if self.ventas:
            for s in self.ventas:
                for d in s.detalles:
                    if d.producto and d.producto.precio_costo:
                        total_sales_cost += d.producto.precio_costo * d.cantidad_vendida
        from decimal import Decimal
        return Decimal(str(total_invoices or 0)) + Decimal(str(total_sales_cost or 0))
    
    @property
    def total_abonado(self):
        return sum(p.monto_abonado for p in self.pagos)
    
    @property
    def saldo_pendiente(self):
        return self.total_facturado - self.total_abonado

class ProviderInvoice(db.Model):
    __tablename__ = 'provider_invoices'

    id = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=False)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=True)
    monto_total = db.Column(db.Numeric(12, 2), nullable=False)
    numero_factura = db.Column(db.String(100), nullable=True)
    descripcion = db.Column(db.String(255), nullable=True)
    comprobante = db.Column(db.String(255), nullable=True)
    fecha_factura = db.Column(db.DateTime, default=obtener_hora_bogota)

    sale = db.relationship('Sale', backref=db.backref('provider_invoices', lazy=True))

    def __init__(self, **kwargs):
        super(ProviderInvoice, self).__init__(**kwargs)

    @property
    def sale_id_detected(self):
        if self.sale_id:
            return self.sale_id
        if self.descripcion:
            import re
            match = re.search(r'(?:Venta\s*#?|#)?(\d+)', str(self.descripcion), re.IGNORECASE)
            if match:
                try:
                    return int(match.group(1))
                except ValueError:
                    pass
        return None

    @property
    def producto_detectado(self):
        import re
        texto = f"{self.numero_factura or ''} {self.descripcion or ''}"
        match = re.search(r'\b(35\d{13,15}|\d{15})\b', texto)
        if match:
            imei_buscado = match.group(1)
            p = Product.query.filter((Product.imei == imei_buscado) | (Product.imei2 == imei_buscado)).first()
            if p:
                return p
        return None

class ProviderPayment(db.Model):
    __tablename__ = 'provider_payments'

    id = db.Column(db.Integer, primary_key=True)
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=False)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    expense_id = db.Column(db.Integer, db.ForeignKey('expenses.id', ondelete='SET NULL'), nullable=True)
    monto_abonado = db.Column(db.Numeric(12, 2), nullable=False)
    metodo_pago = db.Column(db.String(50), nullable=False, default='efectivo')
    observacion = db.Column(db.String(255), nullable=True)
    comprobante = db.Column(db.String(255), nullable=True)
    fecha_pago = db.Column(db.DateTime, default=obtener_hora_bogota)

    branch = db.relationship('Branch', backref=db.backref('abonos_proveedores', lazy=True))
    expense = db.relationship('Expense', foreign_keys=[expense_id])

    def __init__(self, **kwargs):
        super(ProviderPayment, self).__init__(**kwargs)

class Warranty(db.Model):
    __tablename__ = 'warranties'
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    nombre_manual = db.Column(db.String(200), nullable=True)
    tipo_articulo_manual = db.Column(db.String(30), nullable=True, default='celulares') # 'celulares' o 'accesorios'
    imei_manual = db.Column(db.String(50), nullable=True)
    factura_referencia_manual = db.Column(db.String(100), nullable=True)
    cliente_nombre_manual = db.Column(db.String(150), nullable=True)
    cliente_documento_manual = db.Column(db.String(50), nullable=True)
    cliente_telefono_manual = db.Column(db.String(50), nullable=True)
    quantity = db.Column(db.Integer, default=1)
    reason = db.Column(db.Text, nullable=False)
    resolution = db.Column(db.String(50), default='Pendiente')
    admin_notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)

    # Trazabilidad y Custodia: Recepción
    recibido_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True, index=True)
    estado_estetico = db.Column(db.String(100), nullable=True) # ej: 'Excelente', 'Buen Estado', 'Rayones Leves', 'Golpes Visibles'
    detalles_esteticos = db.Column(db.Text, nullable=True)
    porcentaje_bateria = db.Column(db.String(20), nullable=True)
    motivo_reportado = db.Column(db.Text, nullable=True)

    # Trazabilidad y Custodia: Entrega al Cliente
    entregado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    fecha_entrega = db.Column(db.DateTime, nullable=True)
    firma_o_soporte_entrega = db.Column(db.String(255), nullable=True)

    # Cambio / Reemplazo de Equipo y Gestión Financiera de Excedente (Upgrade)
    replacement_product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True, index=True)
    cambio_sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=True, index=True)
    excedente_cobrado = db.Column(db.Numeric(12, 2), nullable=True, default=0.00)
    # Custodia y destino del equipo defectuoso recibido por garantía ('PENDIENTE', 'EN_TALLER', 'EN_INVENTARIO', 'NO_REPARABLE')
    estado_equipo_recibido = db.Column(db.String(30), nullable=True, default='PENDIENTE')
    reingresado_product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True)

    # Relaciones
    sale = db.relationship('Sale', foreign_keys=[sale_id], backref=db.backref('warranties', lazy=True))
    cambio_sale = db.relationship('Sale', foreign_keys=[cambio_sale_id], backref=db.backref('warranties_cambio', lazy=True))
    product = db.relationship('Product', foreign_keys=[product_id], backref=db.backref('warranties', lazy=True))
    replacement_product = db.relationship('Product', foreign_keys=[replacement_product_id], backref=db.backref('warranties_reemplazo', lazy=True))
    variant = db.relationship('ProductVariant', backref=db.backref('warranties', lazy=True))
    recibido_por = db.relationship('User', foreign_keys=[recibido_por_id], backref=db.backref('garantias_recibidas', lazy=True))
    entregado_por = db.relationship('User', foreign_keys=[entregado_por_id], backref=db.backref('garantias_entregadas', lazy=True))
    asesor = db.relationship('Asesor', foreign_keys=[asesor_id], backref=db.backref('garantias_atendidas', lazy=True))

    @property
    def status(self):
        return self.resolution

    @status.setter
    def status(self, val):
        self.resolution = val

    @property
    def es_celular(self):
        if self.product and self.product.tipo_inventario == 'celulares':
            return True
        if not self.product and (self.tipo_articulo_manual == 'celulares' or bool(self.imei_manual and self.imei_manual.strip())):
            return True
        return False

    @property
    def imei_display(self):
        if self.product and self.product.imei:
            return self.product.imei
        return self.imei_manual or None

    @property
    def factura_origen_display(self):
        if self.sale and self.sale.numero_factura:
            return self.sale.numero_factura
        if self.sale_id:
            return f"Fac #{self.sale_id}"
        if self.factura_referencia_manual:
            return f"Previa: {self.factura_referencia_manual}"
        return "Venta Previa al Sistema"

    @property
    def cliente_nombre_display(self):
        if self.sale and self.sale.cliente and self.sale.cliente.nombre:
            return self.sale.cliente.nombre
        return self.cliente_nombre_manual or 'Consumidor Final'

    @property
    def cliente_documento_display(self):
        if self.sale and self.sale.cliente and self.sale.cliente.documento:
            return self.sale.cliente.documento
        return self.cliente_documento_manual or ''

    @property
    def cliente_telefono_display(self):
        if self.sale and self.sale.cliente and self.sale.cliente.telefono:
            return self.sale.cliente.telefono
        return self.cliente_telefono_manual or ''

    @property
    def es_accesorio(self):
        return not self.es_celular

    @property
    def tiempo_transcurrido(self):
        tz = pytz.timezone('America/Bogota')
        now = datetime.now(tz).replace(tzinfo=None)
        
        diff = now - self.created_at
        days = diff.days
        seconds = diff.seconds
        
        if days > 0:
            return f"Hace {days} día{'s' if days > 1 else ''}"
        elif seconds >= 3600:
            hours = seconds // 3600
            return f"Hace {hours} hora{'s' if hours > 1 else ''}"
        elif seconds >= 60:
            minutes = seconds // 60
            return f"Hace {minutes} minuto{'s' if minutes > 1 else ''}"
        else:
            return "Hace un momento"
    @property
    def estado_actual(self):
        tz = pytz.timezone('America/Bogota')
        now = datetime.now(tz).replace(tzinfo=None)
        diff = now - self.created_at
        
        # Si sigue pendiente y pasaron más de 5 días, está demorado
        if self.resolution.lower() == 'pendiente' and diff.days > 5:
            return 'Demorado'
        return self.resolution

class PriceApproval(db.Model):
    __tablename__ = 'price_approvals'
    id = db.Column(db.Integer, primary_key=True)
    vendedor_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    variant_id = db.Column(db.Integer, nullable=True) # opcional
    precio_original = db.Column(db.Numeric(10, 2), nullable=False)
    precio_solicitado = db.Column(db.Numeric(10, 2), nullable=False)
    precio_aprobado = db.Column(db.Numeric(10, 2), nullable=True)
    estado = db.Column(db.String(20), default='pendiente', index=True)
    admin_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    motivo_rechazo = db.Column(db.String(255), nullable=True)
    fecha_solicitud = db.Column(db.DateTime, default=obtener_hora_bogota)
    fecha_resolucion = db.Column(db.DateTime, nullable=True)

    # Relaciones
    vendedor = db.relationship('User', foreign_keys=[vendedor_id])
    admin = db.relationship('User', foreign_keys=[admin_id])
    product = db.relationship('Product')

    def __init__(self, **kwargs):
        super(PriceApproval, self).__init__(**kwargs)

class Asesor(db.Model):
    __tablename__ = 'asesores'
    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(50), unique=True, nullable=True, index=True)
    nombre = db.Column(db.String(100), nullable=False)
    salario_base = db.Column(db.Numeric(14, 2), default=0.0, nullable=False)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)

    def __init__(self, **kwargs):
        super(Asesor, self).__init__(**kwargs)


class PurchaseOrder(db.Model):
    __tablename__ = 'purchase_orders'

    id = db.Column(db.Integer, primary_key=True)
    tipo_inventario = db.Column(db.String(50), nullable=False, default='accesorios') # 'celulares' o 'accesorios'
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id'), nullable=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    numero_factura = db.Column(db.String(100), nullable=True)
    observaciones = db.Column(db.Text, nullable=True)
    total_costo = db.Column(db.Numeric(12, 2), nullable=False, default=0.00)
    fecha_compra = db.Column(db.DateTime, default=obtener_hora_bogota)

    # Relaciones
    proveedor = db.relationship('Provider', backref=db.backref('compras', lazy=True))
    usuario = db.relationship('User', foreign_keys=[usuario_id])
    items = db.relationship('PurchaseOrderItem', backref='compra', lazy=True, cascade='all, delete-orphan')

    def __init__(self, **kwargs):
        super(PurchaseOrder, self).__init__(**kwargs)


class PurchaseOrderItem(db.Model):
    __tablename__ = 'purchase_order_items'

    id = db.Column(db.Integer, primary_key=True)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey('purchase_orders.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True)
    cantidad = db.Column(db.Integer, nullable=False, default=1)
    costo_unitario = db.Column(db.Numeric(10, 2), nullable=False, default=0.00)
    subtotal = db.Column(db.Numeric(12, 2), nullable=False, default=0.00)

    # Para celulares con IMEI
    imei = db.Column(db.String(50), nullable=True)
    imei2 = db.Column(db.String(50), nullable=True)

    # Relaciones
    producto = db.relationship('Product')
    variante = db.relationship('ProductVariant')

    def __init__(self, **kwargs):
        super(PurchaseOrderItem, self).__init__(**kwargs)


class BankAccount(db.Model):
    """Modelo para representar los Métodos de Pago / Cuentas Bancarias y su saldo acumulado."""
    __tablename__ = 'bank_accounts'

    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(50), unique=True, nullable=False, index=True) # ej: efectivo, nequi, bancolombia, daviplata, addi, sitecredito, tarjeta_credito
    nombre = db.Column(db.String(100), nullable=False) # ej: Nequi, Bancolombia, Efectivo en Caja
    tipo = db.Column(db.String(50), nullable=False, default='banco') # 'efectivo', 'banco', 'credito_digital', 'tarjeta'
    icono = db.Column(db.String(50), nullable=True, default='fa-building-columns')
    saldo_actual = db.Column(db.Numeric(14, 2), nullable=False, default=0.00)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    fecha_actualizacion = db.Column(db.DateTime, default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    movimientos = db.relationship('BankTransaction', backref='cuenta', lazy=True, cascade='all, delete-orphan', order_by='desc(BankTransaction.fecha)')

    def __init__(self, **kwargs):
        super(BankAccount, self).__init__(**kwargs)


class BankTransaction(db.Model):
    """Historial completo de sumas (entradas) y descuentos (salidas) por cuenta bancaria/método de pago."""
    __tablename__ = 'bank_transactions'

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey('bank_accounts.id'), nullable=False)
    tipo_movimiento = db.Column(db.String(20), nullable=False) # 'INGRESO' o 'EGRESO' o 'AJUSTE'
    origen = db.Column(db.String(50), nullable=False) # 'ARQUEO_CIERRE', 'ABONO_PROVEEDOR', 'GASTO', 'AJUSTE_MANUAL'
    monto = db.Column(db.Numeric(14, 2), nullable=False)
    saldo_anterior = db.Column(db.Numeric(14, 2), nullable=False, default=0.00)
    saldo_nuevo = db.Column(db.Numeric(14, 2), nullable=False, default=0.00)
    descripcion = db.Column(db.String(255), nullable=True)
    referencia_id = db.Column(db.Integer, nullable=True) # ID de Arqueo, Abono o Gasto
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    fecha = db.Column(db.DateTime, default=obtener_hora_bogota, index=True)

    usuario = db.relationship('User', foreign_keys=[usuario_id])

    def __init__(self, **kwargs):
        super(BankTransaction, self).__init__(**kwargs)


class CommissionPayment(db.Model):
    """Modelo para registrar anticipos, pagos de comisiones y liquidaciones de nómina a asesores."""
    __tablename__ = 'commission_payments'

    id = db.Column(db.Integer, primary_key=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    expense_id = db.Column(db.Integer, db.ForeignKey('expenses.id', ondelete='SET NULL'), nullable=True)
    monto = db.Column(db.Numeric(14, 2), nullable=False)
    tipo_pago = db.Column(db.String(50), nullable=False)  # 'ANTICIPO', 'LIQUIDACION_TOTAL', 'LIQUIDACION_NOMINA'
    metodo_pago = db.Column(db.String(50), nullable=False, default='efectivo') # 'efectivo', 'nequi', 'bancolombia', 'daviplata', 'davivienda', 'bold'
    fecha_pago = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)
    registrado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    notas = db.Column(db.Text, nullable=True)

    asesor = db.relationship('Asesor', backref=db.backref('pagos_comisiones', lazy=True, cascade='all, delete-orphan'))
    registrado_por = db.relationship('User', backref='comisiones_registradas', lazy=True)
    branch = db.relationship('Branch', backref=db.backref('pagos_nomina_comisiones', lazy=True))
    expense = db.relationship('Expense', foreign_keys=[expense_id])

    def __init__(self, **kwargs):
        super(CommissionPayment, self).__init__(**kwargs)


class AuditLog(db.Model):
    """Bitácora y registro de decisiones administrativas de alto impacto y custodia."""
    __tablename__ = 'audit_logs'

    id = db.Column(db.Integer, primary_key=True)
    action = db.Column(db.String(100), nullable=False, index=True) # ej. 'APROBACION_PRECIO_MINIMO', 'CANCELACION_VENTA', 'REAPERTURA_TURNO', 'AUTORIZACION_CAMBIO'
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    target_id = db.Column(db.Integer, nullable=True) # ID del registro afectado (Venta, Turno, Garantía, etc.)
    target_type = db.Column(db.String(50), nullable=True) # 'SALE', 'CASH_SHIFT', 'DISCOUNT_APPROVAL', 'WARRANTY', 'TRANSFER', 'VALE'
    timestamp = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False, index=True)
    motivo = db.Column(db.Text, nullable=False) # Justificación obligatoria
    detalles = db.Column(db.Text, nullable=True) # Contexto o datos adicionales en JSON / texto

    user = db.relationship('User', foreign_keys=[user_id], backref=db.backref('auditorias_realizadas', lazy='dynamic'))

    def __init__(self, **kwargs):
        super(AuditLog, self).__init__(**kwargs)

    @classmethod
    def registrar(cls, action, user_id, motivo, target_id=None, target_type=None, detalles=None):
        """Helper para registrar rápidamente un evento de auditoría administrativa."""
        log = cls(
            action=action,
            user_id=user_id,
            target_id=target_id,
            target_type=target_type,
            motivo=motivo,
            detalles=detalles,
            timestamp=obtener_hora_bogota()
        )
        db.session.add(log)
        return log


class Vale(db.Model):
    """Modelo para gestionar solicitudes de vales de asesores y su trazabilidad de aprobación/rechazo."""
    __tablename__ = 'vales'

    id = db.Column(db.Integer, primary_key=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=False, index=True)
    solicitado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    expense_id = db.Column(db.Integer, db.ForeignKey('expenses.id', ondelete='SET NULL'), nullable=True)
    monto = db.Column(db.Numeric(14, 2), nullable=False)
    metodo_pago = db.Column(db.String(50), nullable=True, default='efectivo')
    concepto = db.Column(db.Text, nullable=True)
    comprobante = db.Column(db.String(255), nullable=True)
    estado = db.Column(db.String(20), nullable=False, default='PENDIENTE', index=True)  # 'PENDIENTE', 'APROBADO', 'RECHAZADO'
    resuelto_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    observacion_resolucion = db.Column(db.Text, nullable=True)
    fecha_solicitud = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False, index=True)
    fecha_resolucion = db.Column(db.DateTime, nullable=True)

    asesor = db.relationship('Asesor', backref=db.backref('vales', lazy=True, cascade='all, delete-orphan'))
    solicitado_por = db.relationship('User', foreign_keys=[solicitado_por_id], backref=db.backref('vales_solicitados', lazy=True))
    resuelto_por = db.relationship('User', foreign_keys=[resuelto_por_id], backref=db.backref('vales_resueltos', lazy=True))
    branch = db.relationship('Branch', backref=db.backref('vales', lazy=True))
    expense = db.relationship('Expense', foreign_keys=[expense_id])

    def __init__(self, **kwargs):
        super(Vale, self).__init__(**kwargs)

class Technician(db.Model):
    """Modelo de Tecnicos / Talleres encargados de reparaciones y soporte tecnico."""
    __tablename__ = 'technicians'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    telefono = db.Column(db.String(50), nullable=True)
    especialidad = db.Column(db.String(150), nullable=True)
    direccion_taller = db.Column(db.String(200), nullable=True)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)

    servicios = db.relationship('TechnicalService', backref='technician', lazy=True)

    def __init__(self, **kwargs):
        super(Technician, self).__init__(**kwargs)


class SupportServiceCatalog(db.Model):
    """Catálogo maestro de servicios de soporte técnico con costo base, precio sugerido y rentabilidad."""
    __tablename__ = 'support_service_catalog'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(150), nullable=False, index=True)
    categoria = db.Column(db.String(80), nullable=False, default='General')
    descripcion = db.Column(db.Text, nullable=True)
    costo_base = db.Column(db.Numeric(12, 2), nullable=False, default=0.00)
    precio_sugerido = db.Column(db.Numeric(12, 2), nullable=False, default=0.00)
    precio_minimo = db.Column(db.Numeric(12, 2), nullable=True, default=0.00)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)

    def __init__(self, **kwargs):
        super(SupportServiceCatalog, self).__init__(**kwargs)

    @property
    def ganancia_sugerida(self):
        return float(self.precio_sugerido or 0) - float(self.costo_base or 0)

    @property
    def rentabilidad_pct(self):
        precio = float(self.precio_sugerido or 0)
        if precio <= 0:
            return 0.0
        return round(((precio - float(self.costo_base or 0)) / precio) * 100.0, 1)


class TechnicalService(db.Model):
    """Ordenes de soporte tecnico / reparacion para celulares de Inventario, Garantias, Retomas o Clientes Externos."""
    __tablename__ = 'technical_services'

    id = db.Column(db.Integer, primary_key=True)
    origen = db.Column(db.String(20), nullable=False, default='INVENTARIO', index=True) # 'INVENTARIO', 'GARANTIA', 'RETOMA', 'EXTERNO'
    
    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True, index=True)
    warranty_id = db.Column(db.Integer, db.ForeignKey('warranties.id'), nullable=True, index=True)
    retoma_id = db.Column(db.Integer, db.ForeignKey('retomas.id'), nullable=True, index=True)
    service_catalog_id = db.Column(db.Integer, db.ForeignKey('support_service_catalog.id', ondelete='SET NULL'), nullable=True, index=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id', ondelete='SET NULL'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)
    technician_id = db.Column(db.Integer, db.ForeignKey('technicians.id'), nullable=True, index=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    marca = db.Column(db.String(100), nullable=True)
    modelo = db.Column(db.String(150), nullable=True)
    imei = db.Column(db.String(50), nullable=True, index=True)
    color = db.Column(db.String(50), nullable=True)
    capacidad = db.Column(db.String(50), nullable=True)

    cliente_nombre = db.Column(db.String(150), nullable=True)
    cliente_documento = db.Column(db.String(50), nullable=True)
    cliente_telefono = db.Column(db.String(50), nullable=True)

    motivo_falla = db.Column(db.Text, nullable=False)
    tipo_arreglo = db.Column(db.String(100), nullable=False, default='General', index=True)
    estado = db.Column(db.String(30), nullable=False, default='EN_REVISION', index=True) # EN_REVISION, EN_REPARACION, REPARADO, NO_REPARABLE, ENTREGADO
    
    costo_reparacion = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)
    precio_cliente = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)
    diagnostico_tecnico = db.Column(db.Text, nullable=True)
    solucion_aplicada = db.Column(db.Text, nullable=True)

    fecha_ingreso = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False, index=True)
    fecha_estimada = db.Column(db.Date, nullable=True)
    fecha_salida = db.Column(db.DateTime, nullable=True)

    producto = db.relationship('Product', backref=db.backref('servicios_tecnicos', lazy=True))
    garantia = db.relationship('Warranty', backref=db.backref('servicios_tecnicos', lazy=True))
    retoma = db.relationship('Retoma', backref=db.backref('servicios_tecnicos', lazy=True))
    servicio_catalogo = db.relationship('SupportServiceCatalog', foreign_keys=[service_catalog_id], backref=db.backref('ordenes', lazy=True))
    venta = db.relationship('Sale', foreign_keys=[sale_id], backref=db.backref('servicios_tecnicos_facturados', lazy=True))
    branch = db.relationship('Branch', backref=db.backref('servicios_tecnicos', lazy=True))
    asesor = db.relationship('Asesor', foreign_keys=[asesor_id], backref=db.backref('servicios_tecnicos_atendidos', lazy=True))
    created_by = db.relationship('User', foreign_keys=[created_by_id], backref=db.backref('servicios_creados', lazy=True))
    resolved_by = db.relationship('User', foreign_keys=[resolved_by_id], backref=db.backref('servicios_resueltos', lazy=True))

    def __init__(self, **kwargs):
        super(TechnicalService, self).__init__(**kwargs)

    @property
    def ganancia_neta(self):
        return float(self.precio_cliente or 0) - float(self.costo_reparacion or 0)

    @property
    def rentabilidad_pct(self):
        precio = float(self.precio_cliente or 0)
        if precio <= 0:
            return 0.0
        return round(((precio - float(self.costo_reparacion or 0)) / precio) * 100.0, 1)


class ExchangePartner(db.Model):
    """Aliados comerciales, empresas o personas con las que se realizan intercambios/cambios de mercancía."""
    __tablename__ = 'exchange_partners'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(150), nullable=False)
    contacto = db.Column(db.String(50), nullable=True) # Teléfono / WhatsApp
    documento_o_nit = db.Column(db.String(50), nullable=True)
    direccion = db.Column(db.String(200), nullable=True)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=obtener_hora_bogota)

    cambios = db.relationship('DeviceExchange', backref='partner', lazy=True)

    def __init__(self, **kwargs):
        super(ExchangePartner, self).__init__(**kwargs)


class DeviceExchange(db.Model):
    """Registro de intercambios de celulares con terceros (salida de un equipo a cambio de otro)."""
    __tablename__ = 'device_exchanges'

    id = db.Column(db.Integer, primary_key=True)
    partner_id = db.Column(db.Integer, db.ForeignKey('exchange_partners.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True, index=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=True, index=True)

    # Equipo que sale del inventario (nullable=True para soportar flujo ENTRADA_PRIMERO)
    product_salida_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True, index=True)
    imei_salida = db.Column(db.String(50), nullable=True, index=True)
    modelo_salida = db.Column(db.String(150), nullable=True)
    costo_salida = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)

    # Equipo que se recibe a cambio (cuando se completa o cuando entra primero)
    product_entrada_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=True, index=True)
    marca_entrada = db.Column(db.String(100), nullable=True)
    modelo_entrada = db.Column(db.String(150), nullable=True)
    color_entrada = db.Column(db.String(50), nullable=True)
    memoria_entrada = db.Column(db.String(50), nullable=True)
    imei1_entrada = db.Column(db.String(50), nullable=True, index=True)
    imei2_entrada = db.Column(db.String(50), nullable=True)
    costo_entrada = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)
    precio_minimo_entrada = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)
    precio_sugerido_entrada = db.Column(db.Numeric(12, 2), nullable=True, default=0.0)

    # Dirección del flujo: 'SALIDA_PRIMERO' | 'ENTRADA_PRIMERO'
    tipo_flujo = db.Column(db.String(30), nullable=False, default='SALIDA_PRIMERO')
    # Estado y Trazabilidad: 'PENDIENTE', 'COMPLETADO', 'DEVUELTO'
    estado = db.Column(db.String(20), nullable=False, default='PENDIENTE', index=True)
    motivo_salida = db.Column(db.Text, nullable=True)
    observacion_resolucion = db.Column(db.Text, nullable=True)
    fecha_salida = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False, index=True)
    fecha_resolucion = db.Column(db.DateTime, nullable=True)

    # Relaciones
    producto_salida = db.relationship('Product', foreign_keys=[product_salida_id], backref=db.backref('cambios_salida', lazy=True))
    producto_entrada = db.relationship('Product', foreign_keys=[product_entrada_id], backref=db.backref('cambios_entrada', lazy=True))
    usuario = db.relationship('User', foreign_keys=[user_id], backref=db.backref('cambios_registrados', lazy=True))
    asesor = db.relationship('Asesor', foreign_keys=[asesor_id], backref=db.backref('cambios_atendidos', lazy=True))
    resolved_by = db.relationship('User', foreign_keys=[resolved_by_id], backref=db.backref('cambios_resueltos', lazy=True))
    branch = db.relationship('Branch', backref=db.backref('cambios_mercancia', lazy=True))

    def __init__(self, **kwargs):
        super(DeviceExchange, self).__init__(**kwargs)


class SystemSetting(db.Model):
    """Configuración general del sistema (clave-valor persistente)."""
    __tablename__ = 'system_settings'

    id = db.Column(db.Integer, primary_key=True)
    clave = db.Column(db.String(50), unique=True, nullable=False, index=True)
    valor = db.Column(db.String(255), nullable=False)
    descripcion = db.Column(db.String(255), nullable=True)
    updated_at = db.Column(db.DateTime, default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    def __init__(self, **kwargs):
        super(SystemSetting, self).__init__(**kwargs)

    @classmethod
    def get_value(cls, clave, default=None):
        try:
            setting = cls.query.filter_by(clave=clave).first()
            return setting.valor if setting else default
        except Exception:
            return default

    @classmethod
    def set_value(cls, clave, valor, descripcion=None):
        setting = cls.query.filter_by(clave=clave).first()
        if not setting:
            setting = cls(clave=clave, valor=str(valor), descripcion=descripcion)
            db.session.add(setting)
        else:
            setting.valor = str(valor)
            if descripcion:
                setting.descripcion = descripcion
            setting.updated_at = obtener_hora_bogota()
        db.session.commit()
        return setting


class PaymentCommissionConfig(db.Model):
    """Configuración de comisiones y plazos por método de pago (Módulo Admin Comisiones y Plazos)."""
    __tablename__ = 'payment_commission_configs'

    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(50), unique=True, nullable=False, index=True)
    nombre = db.Column(db.String(100), nullable=False)
    porcentaje_comision = db.Column(db.Numeric(6, 2), nullable=False, default=0.00)
    plazo_dias = db.Column(db.Integer, nullable=False, default=0)
    tipo_plazo = db.Column(db.String(30), nullable=False, default='dias_calendario', server_default='dias_calendario')
    dia_semana_plazo = db.Column(db.Integer, nullable=True)  # 0=Lunes .. 6=Domingo cuando tipo_plazo=='dia_semana'
    plazo_descripcion = db.Column(db.String(120), nullable=True)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    orden = db.Column(db.Integer, nullable=False, default=10)
    cuenta_destino_id = db.Column(db.Integer, db.ForeignKey('bank_accounts.id'), nullable=True)
    updated_at = db.Column(db.DateTime, default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    cuenta_destino = db.relationship('BankAccount', foreign_keys=[cuenta_destino_id])

    def __init__(self, **kwargs):
        super(PaymentCommissionConfig, self).__init__(**kwargs)

    TIPOS_PLAZO_VALIDOS = ('inmediato', 'dias_calendario', 'dia_semana', 'manual')
    DIAS_SEMANA_OPCIONES = [
        (0, 'Lunes'),
        (1, 'Martes'),
        (2, 'Miércoles'),
        (3, 'Jueves'),
        (4, 'Viernes'),
        (5, 'Sábado'),
        (6, 'Domingo'),
    ]
    DIAS_SEMANA_MAP = dict(DIAS_SEMANA_OPCIONES)

    DEFAULTS = [
        {
            'codigo': 'bold',
            'nombre': 'Tarjeta',
            'porcentaje_comision': 6.00,
            'plazo_dias': 0,
            'tipo_plazo': 'inmediato',
            'dia_semana_plazo': None,
            'plazo_descripcion': 'Inmediato (0 días)',
            'activo': True,
            'orden': 1,
        },
        {
            'codigo': 'crediconvenio',
            'nombre': 'Crediconvenio',
            'porcentaje_comision': 4.00,
            'plazo_dias': 0,
            'tipo_plazo': 'manual',
            'dia_semana_plazo': None,
            'plazo_descripcion': 'Validación manual (sin fecha fija automática)',
            'activo': True,
            'orden': 2,
        },
        {
            'codigo': 'addi',
            'nombre': 'Addi',
            'porcentaje_comision': 0.87,
            'plazo_dias': 7,
            'tipo_plazo': 'dias_calendario',
            'dia_semana_plazo': None,
            'plazo_descripcion': 'Fecha de venta + 7 días calendario',
            'activo': True,
            'orden': 3,
        },
        {
            'codigo': 'sistecredito',
            'nombre': 'Sistecrédito',
            'porcentaje_comision': 0.87,
            'plazo_dias': 7,
            'tipo_plazo': 'dia_semana',
            'dia_semana_plazo': 1,
            'plazo_descripcion': 'Todos los Martes (día fijo semanal)',
            'activo': True,
            'orden': 4,
        },
    ]

    ALIASES = {
        'bolt': 'bold',
        'tarjeta': 'bold',
        'tarjeta_credito': 'bold',
        'sitecredito': 'sistecredito',
    }

    @classmethod
    def normalize_codigo(cls, metodo):
        cod = (metodo or '').strip().lower()
        return cls.ALIASES.get(cod, cod)

    @classmethod
    def es_divisor_codigo(cls, codigo):
        return cls.normalize_codigo(codigo) in ('addi', 'sistecredito')

    @property
    def es_modo_divisor(self):
        return self.es_divisor_codigo(self.codigo)

    @property
    def modo_calculo(self):
        return 'divisor' if self.es_modo_divisor else 'porcentaje'

    @classmethod
    def calcular_comision(cls, codigo, base_monto, valor_config):
        """Calcula (comision_esperada, total_esperado) según método:
        - Addi y Sistecrédito (modo divisor): Total = base / valor_config (ej. / 0.87), Comisión = Total - base.
        - Otros métodos (modo porcentaje): Comisión = base * (valor_config / 100), Total = base + Comisión.
        """
        from decimal import Decimal, ROUND_HALF_UP
        base = max(Decimal('0'), Decimal(str(base_monto or 0)))
        val = Decimal(str(valor_config or 0))
        if base <= 0 or val <= 0:
            return Decimal('0'), base
        if cls.es_divisor_codigo(codigo):
            total = (base / val).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
            com = max(Decimal('0'), total - base)
            return com, base + com
        com = (base * val / Decimal('100')).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        return com, base + com

    @classmethod
    def calcular_base_desde_total(cls, codigo, monto_total, valor_config):
        """Inverso de calcular_comision cuando solo se recibe el monto total con comisión."""
        from decimal import Decimal, ROUND_HALF_UP
        tot = max(Decimal('0'), Decimal(str(monto_total or 0)))
        val = Decimal(str(valor_config or 0))
        if tot <= 0 or val <= 0:
            return tot
        if cls.es_divisor_codigo(codigo):
            return (tot * val).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
        return (tot / (Decimal('1') + val / Decimal('100'))).quantize(Decimal('1'), rounding=ROUND_HALF_UP)

    @classmethod
    def normalize_tipo_plazo(cls, tipo_plazo):
        t = (tipo_plazo or '').strip().lower()
        return t if t in cls.TIPOS_PLAZO_VALIDOS else 'dias_calendario'

    @classmethod
    def describe_plazo(cls, codigo, plazo_dias, tipo_plazo=None, dia_semana_plazo=None):
        """Genera la descripción legible del plazo según el tipo elegido (inmediato, días calendario, día fijo semanal o manual)."""
        cod = cls.normalize_codigo(codigo)
        dias = max(0, int(plazo_dias or 0))
        if tipo_plazo:
            tipo = cls.normalize_tipo_plazo(tipo_plazo)
        elif cod == 'crediconvenio' and dias == 0:
            tipo = 'manual'
        elif cod == 'sistecredito' and dias == 7 and dia_semana_plazo is not None:
            tipo = 'dia_semana'
        elif dias == 0:
            tipo = 'inmediato'
        else:
            tipo = 'dias_calendario'

        if tipo == 'inmediato':
            return 'Inmediato (0 días)'
        if tipo == 'manual':
            return 'Validación manual (sin fecha fija automática)'
        if tipo == 'dia_semana':
            d_idx = int(dia_semana_plazo) if dia_semana_plazo is not None else 1
            d_nom = cls.DIAS_SEMANA_MAP.get(d_idx, 'Martes')
            return f'Todos los {d_nom} (día fijo semanal)'
        if dias == 0:
            return 'Inmediato (0 días)'
        if dias == 1:
            return 'Fecha de venta + 1 día calendario'
        return f'Fecha de venta + {dias} días calendario'

    def calcular_fecha_estimada(self, fecha_venta):
        """Calcula la fecha estimada de consignación según tipo_plazo, plazo_dias y dia_semana_plazo.
        Retorna None cuando es validación manual.
        """
        from datetime import timedelta
        tipo = self.normalize_tipo_plazo(getattr(self, 'tipo_plazo', None))
        plazo = max(0, int(self.plazo_dias or 0))
        if tipo == 'manual':
            return None
        if not fecha_venta:
            fecha_venta = obtener_hora_bogota()
        if tipo == 'inmediato':
            return fecha_venta
        if tipo == 'dia_semana':
            target_wd = int(self.dia_semana_plazo) if self.dia_semana_plazo is not None else 1
            dias_hasta = ((target_wd - fecha_venta.weekday()) % 7) or 7
            return fecha_venta + timedelta(days=dias_hasta)
        return fecha_venta + timedelta(days=plazo)

    @property
    def es_validacion_manual(self):
        return self.normalize_tipo_plazo(getattr(self, 'tipo_plazo', None)) == 'manual'

    @property
    def es_inmediato(self):
        tipo = self.normalize_tipo_plazo(getattr(self, 'tipo_plazo', None))
        return tipo == 'inmediato' or (tipo == 'dias_calendario' and int(self.plazo_dias or 0) == 0)

    @property
    def dia_semana_nombre(self):
        d_idx = int(self.dia_semana_plazo) if self.dia_semana_plazo is not None else 1
        return self.DIAS_SEMANA_MAP.get(d_idx, 'Martes')

    @property
    def regla_plazo_texto(self):
        return self.describe_plazo(
            self.codigo,
            self.plazo_dias,
            tipo_plazo=getattr(self, 'tipo_plazo', None),
            dia_semana_plazo=getattr(self, 'dia_semana_plazo', None),
        )

    @classmethod
    def ensure_defaults(cls):
        """Crea los 4 métodos de comisión iniciales si aún no existen en la base de datos."""
        from decimal import Decimal
        try:
            changed = False
            for d in cls.DEFAULTS:
                row = cls.query.filter_by(codigo=d['codigo']).first()
                if not row:
                    db.session.add(cls(
                        codigo=d['codigo'],
                        nombre=d['nombre'],
                        porcentaje_comision=Decimal(str(d['porcentaje_comision'])),
                        plazo_dias=d['plazo_dias'],
                        tipo_plazo=d['tipo_plazo'],
                        dia_semana_plazo=d['dia_semana_plazo'],
                        plazo_descripcion=d['plazo_descripcion'],
                        activo=d['activo'],
                        orden=d['orden'],
                    ))
                    changed = True
            if changed:
                db.session.commit()
        except Exception:
            db.session.rollback()

    @classmethod
    def get_config_map(cls):
        """Retorna un diccionario {codigo: {...}} listo para serializar al frontend y validar en backend."""
        cls.ensure_defaults()
        rows = cls.query.order_by(cls.orden.asc(), cls.id.asc()).all()
        mapa = {}
        for r in rows:
            item = {
                'id': r.id,
                'codigo': r.codigo,
                'nombre': r.nombre,
                'porcentaje': float(r.porcentaje_comision or 0),
                'modo_calculo': r.modo_calculo,
                'plazo_dias': int(r.plazo_dias or 0),
                'tipo_plazo': r.normalize_tipo_plazo(getattr(r, 'tipo_plazo', None)),
                'dia_semana_plazo': r.dia_semana_plazo,
                'plazo_descripcion': r.regla_plazo_texto,
                'activo': bool(r.activo),
            }
            mapa[r.codigo] = item
        for alias, target in cls.ALIASES.items():
            if target in mapa and alias not in mapa:
                mapa[alias] = mapa[target]
        return mapa


class ReferenceImage(db.Model):
    """Imagen fija asignada a una referencia/modelo de celular."""
    __tablename__ = 'reference_images'

    id = db.Column(db.Integer, primary_key=True)
    modelo_celular = db.Column(db.String(100), unique=True, nullable=False, index=True)
    imagen = db.Column(db.String(255), nullable=False)
    updated_at = db.Column(db.DateTime, default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    def __init__(self, **kwargs):
        super(ReferenceImage, self).__init__(**kwargs)


class AccessoryLoss(db.Model):
    """Registro de pérdidas / mermas de accesorios (por garantía con reposición o daño operativo en local).
    Candado estricto: Solo permite productos que NO sean de tipo_inventario == 'celulares'.
    """
    __tablename__ = 'accessory_losses'

    id = db.Column(db.Integer, primary_key=True)
    origen = db.Column(db.String(30), nullable=False, default='OPERACION', index=True)  # 'GARANTIA' o 'OPERACION'
    tipo_motivo = db.Column(db.String(100), nullable=False, default='Daño en operación / instalación')
    motivo_detalle = db.Column(db.Text, nullable=False)

    product_id = db.Column(db.Integer, db.ForeignKey('products.id'), nullable=False, index=True)
    variant_id = db.Column(db.Integer, db.ForeignKey('product_variants.id'), nullable=True, index=True)
    warranty_id = db.Column(db.Integer, db.ForeignKey('warranties.id'), nullable=True, index=True)
    sale_id = db.Column(db.Integer, db.ForeignKey('sales.id'), nullable=True, index=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False, index=True)
    asesor_id = db.Column(db.Integer, db.ForeignKey('asesores.id'), nullable=True, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)

    cantidad = db.Column(db.Integer, nullable=False, default=1)
    costo_unitario = db.Column(db.Numeric(12, 2), nullable=False, default=0.0)
    costo_total = db.Column(db.Numeric(14, 2), nullable=False, default=0.0)
    desconto_stock = db.Column(db.Boolean, nullable=False, default=True)
    estado = db.Column(db.String(20), nullable=False, default='ACTIVA', index=True)  # 'ACTIVA' o 'ANULADA'
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False, index=True)
    anulado_por_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    fecha_anulacion = db.Column(db.DateTime, nullable=True)
    motivo_anulacion = db.Column(db.String(255), nullable=True)

    producto = db.relationship('Product', backref=db.backref('perdidas_accesorios', lazy=True))
    variante = db.relationship('ProductVariant', backref=db.backref('perdidas_variantes', lazy=True))
    garantia = db.relationship('Warranty', backref=db.backref('perdidas_asociadas', lazy=True))
    venta = db.relationship('Sale', backref=db.backref('perdidas_asociadas', lazy=True))
    branch = db.relationship('Branch', backref=db.backref('perdidas_accesorios', lazy=True))
    asesor = db.relationship('Asesor', foreign_keys=[asesor_id], backref=db.backref('perdidas_reportadas', lazy=True))
    usuario = db.relationship('User', foreign_keys=[user_id], backref=db.backref('perdidas_registradas', lazy=True))
    anulado_por = db.relationship('User', foreign_keys=[anulado_por_id])

    def __init__(self, **kwargs):
        super(AccessoryLoss, self).__init__(**kwargs)


class ServerPayment(db.Model):
    """Control de pagos mensuales del Servidor Zenic."""
    __tablename__ = 'server_payments'

    id = db.Column(db.Integer, primary_key=True)
    anio = db.Column(db.Integer, nullable=False, index=True)
    mes = db.Column(db.Integer, nullable=False, index=True)
    estado = db.Column(db.String(20), nullable=False, default='pagado')
    fecha_pago = db.Column(db.DateTime, default=obtener_hora_bogota)
    observacion = db.Column(db.String(255), nullable=True)

    def __init__(self, **kwargs):
        super(ServerPayment, self).__init__(**kwargs)


class ZenicDataAgreementAudit(db.Model):
    """
    Módulo Legal de Tratamiento de Datos, Custodia Técnica (SIC / Ley 1581 de 2012)
    y Autorización Audiovisual de Redes Sociales de ZENIC S.A.S.
    Certificación de integridad y no repudio según Ley 527 de 1999.
    """
    __tablename__ = 'zenic_data_agreements_audit'

    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, nullable=False, default=1, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    business_name = db.Column(db.String(255), nullable=False)
    business_nit = db.Column(db.String(50), nullable=False, index=True)
    legal_representative = db.Column(db.String(255), nullable=False)
    legal_rep_id = db.Column(db.String(100), nullable=False)
    business_city = db.Column(db.String(150), nullable=False, default='Bogotá D.C., Colombia')
    business_email = db.Column(db.String(150), nullable=False)
    accepted_terms = db.Column(db.SmallInteger, nullable=False, default=1)
    accepted_dpa = db.Column(db.SmallInteger, nullable=False, default=1)
    accepted_media_release = db.Column(db.SmallInteger, nullable=False, default=1)
    terms_version = db.Column(db.String(20), nullable=False, default='v2026.1')
    document_sha256 = db.Column(db.String(64), nullable=False)
    ip_address = db.Column(db.String(45), nullable=True)
    user_agent = db.Column(db.Text, nullable=True)
    signature_data = db.Column(db.Text, nullable=False)
    timestamp_utc5 = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)

    usuario = db.relationship('User', backref='acuerdos_legales_firmados', lazy=True)

    def __init__(self, **kwargs):
        super(ZenicDataAgreementAudit, self).__init__(**kwargs)

    @classmethod
    def __declare_last__(cls):
        from sqlalchemy import event

        @event.listens_for(cls, 'before_delete')
        def impedir_eliminacion_acuerdo(mapper, connection, target):
            raise ValueError(
                "PROTECCIÓN LEGAL (Ley 527 de 1999): Los registros de acuerdos y consentimientos firmados son inmutables y no pueden ser eliminados."
            )


class ClientImportBatch(db.Model):
    """Registro de lotes de importación masiva de clientes históricos para trazabilidad y reversión."""
    __tablename__ = 'client_import_batches'

    id = db.Column(db.Integer, primary_key=True)
    archivo = db.Column(db.String(255), nullable=False)
    total_insertados = db.Column(db.Integer, nullable=False, default=0)
    total_omitidos = db.Column(db.Integer, nullable=False, default=0)
    estado = db.Column(db.String(20), nullable=False, default='activo')  # 'activo' o 'revertido'
    usuario_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    fecha_creacion = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)

    usuario = db.relationship('User', foreign_keys=[usuario_id], lazy=True)

    def __init__(self, **kwargs):
        super(ClientImportBatch, self).__init__(**kwargs)


class ClientDirectory(db.Model):
    """Directorio maestro de clientes históricos importados sin requerir una venta asociada."""
    __tablename__ = 'clients_directory'

    id = db.Column(db.Integer, primary_key=True)
    documento = db.Column(db.String(50), unique=True, nullable=False, index=True)
    nombre = db.Column(db.String(150), nullable=False)
    telefono = db.Column(db.String(50), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    direccion = db.Column(db.String(200), nullable=True)
    origen = db.Column(db.String(50), nullable=False, default='importacion')
    import_batch_id = db.Column(db.Integer, db.ForeignKey('client_import_batches.id'), nullable=True, index=True)
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)

    lote = db.relationship('ClientImportBatch', backref=db.backref('clientes', lazy=True))

    def __init__(self, **kwargs):
        super(ClientDirectory, self).__init__(**kwargs)


class Activo(db.Model):
    """Activos fijos asignados a cada local o bodega (solo el administrador crea/edita/elimina)."""
    __tablename__ = 'activos'

    id = db.Column(db.Integer, primary_key=True)
    codigo_interno = db.Column(db.String(50), unique=True, nullable=True, index=True)
    nombre = db.Column(db.String(150), nullable=False)
    categoria = db.Column(db.String(80), nullable=True, default='Mobiliario')
    serial = db.Column(db.String(100), nullable=True)
    cantidad = db.Column(db.Integer, default=1, nullable=False)
    estado = db.Column(db.String(50), default='Bueno', nullable=False)
    valor_estimado = db.Column(db.Numeric(12, 2), default=0.0, nullable=True)
    observaciones = db.Column(db.Text, nullable=True)
    foto_path = db.Column(db.String(255), nullable=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branches.id'), nullable=False, index=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    fecha_registro = db.Column(db.DateTime, default=obtener_hora_bogota, nullable=False)

    branch = db.relationship('Branch', backref=db.backref('activos', lazy=True))
    creado_por = db.relationship('User', foreign_keys=[created_by_id], lazy=True)

    def __init__(self, **kwargs):
        super(Activo, self).__init__(**kwargs)






