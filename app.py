import os
from datetime import timedelta
from dotenv import load_dotenv
load_dotenv()  # Carga variables desde .env (incluye OPENAI_API_KEY)
from flask import Flask, redirect, url_for, send_from_directory, session, request, jsonify, flash
from flask_migrate import Migrate
from flask_login import LoginManager, current_user
from flask_wtf.csrf import CSRFProtect, CSRFError, generate_csrf

# Importar la instancia de db y modelos desde models
from models import (
    db, User, Branch, BranchStock,
    Product, Sale, ArqueoCaja, StockAdjustment, Maneo, Expense, Warranty, Retoma,
    ServerPayment, ZenicDataAgreementAudit, obtener_hora_bogota
)

def create_app():
    app = Flask(__name__)
    
    # Configuración mediante variables de entorno (con fallback inteligente a SQLite si Postgres no está activo)
    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-key-super-secreta')
    app.config['VALOR_MENSUALIDAD_SERVIDOR'] = os.environ.get('VALOR_MENSUALIDAD_SERVIDOR', '100.000')
    app.config['PIN_CONFIRMACION_SERVIDOR'] = os.environ.get('PIN_CONFIRMACION_SERVIDOR', '9876')
    
    raw_db_url = os.environ.get('DATABASE_URL') or os.environ.get('SQLALCHEMY_DATABASE_URI') or 'postgresql://postgres:admin123@localhost:5432/RC'
    
    # Verificar si PostgreSQL está disponible
    if raw_db_url and raw_db_url.startswith('postgresql'):
        try:
            from sqlalchemy import create_engine
            engine = create_engine(raw_db_url, connect_args={'connect_timeout': 2})
            with engine.connect():
                pass
            app.config['SQLALCHEMY_DATABASE_URI'] = raw_db_url
        except Exception:
            os.makedirs(app.instance_path, exist_ok=True)
            instance_db = os.path.join(app.instance_path, 'crm_inventory.db')
            root_db = os.path.join(app.root_path, 'crm_inventory.db')
            if os.path.exists(root_db):
                app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{root_db}'
            else:
                app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{instance_db}'
            print(f"[INFO] PostgreSQL no disponible localmente. Usando SQLite: {app.config['SQLALCHEMY_DATABASE_URI']}")
    else:
        if raw_db_url and 'sqlite' in raw_db_url:
            os.makedirs(app.instance_path, exist_ok=True)
        app.config['SQLALCHEMY_DATABASE_URI'] = raw_db_url
    
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'uploads')
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

    # Optimización CSRF & Sesión para PWA / Mac / Móvil (evita "The CSRF token has expired" tras 1h o reposo)
    app.config['WTF_CSRF_TIME_LIMIT'] = None
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)

    # Inicializar Extensiones
    db.init_app(app)
    Migrate(app, db)
    CSRFProtect(app)

    @app.before_request
    def _keep_session_permanent():
        if current_user.is_authenticated:
            session.permanent = True

    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        wants_json = (
            request.is_json
            or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or request.accept_mimetypes.best == 'application/json'
        )
        if wants_json:
            return jsonify({
                'success': False,
                'error': 'El token de seguridad se renovó por inactividad. Por favor intenta de nuevo.',
                'csrf_token': generate_csrf()
            }), 400
        flash('La pantalla llevaba tiempo abierta o en reposo y se renovó la seguridad automáticamente. Por favor vuelve a confirmar la acción.', 'warning')
        return redirect(request.referrer or url_for('index'))
    
    login_manager = LoginManager()
    login_manager.login_view = 'auth_bp.login'
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    # Importar y Registrar Blueprints
    from routes.sales import sales_bp
    from routes.inventory import inventory_bp
    from routes.auth import auth_bp
    from routes.arqueo import arqueo_bp
    from routes.gastos import gastos_bp
    
    app.register_blueprint(sales_bp, url_prefix='/sales')
    app.register_blueprint(inventory_bp, url_prefix='/inventory')
    app.register_blueprint(auth_bp, url_prefix='/auth')
    app.register_blueprint(arqueo_bp, url_prefix='/arqueo')
    app.register_blueprint(gastos_bp, url_prefix='/gastos')
    
    # Registro de Blueprint Admin
    from routes.admin import admin_bp
    app.register_blueprint(admin_bp, url_prefix='/admin')

    # Registro de Blueprint Bodega
    from routes.bodega import bodega_bp
    app.register_blueprint(bodega_bp, url_prefix='/bodega')

    # Registro de Blueprint Celulares
    from routes.celulares import celulares_bp
    app.register_blueprint(celulares_bp, url_prefix='/celulares')

    # Registro de Blueprint Externos
    from routes.externos import externos_bp
    app.register_blueprint(externos_bp, url_prefix='/externos')

    # Registro de Blueprint Retomas
    from routes.retomas import retomas_bp
    app.register_blueprint(retomas_bp, url_prefix='/retomas')

    # Registro de Blueprint Proveedores
    from routes.providers import providers_bp
    app.register_blueprint(providers_bp, url_prefix='/proveedores')

    # Registro de Blueprint Garantías
    from routes.warranties import warranties_bp
    app.register_blueprint(warranties_bp, url_prefix='/garantias')

    @app.route('/warranties', defaults={'subpath': ''}, methods=['GET', 'POST'])
    @app.route('/warranties/<path:subpath>', methods=['GET', 'POST'])
    def redirect_warranties_alias(subpath):
        target = f"/garantias/{subpath}" if subpath else "/garantias/"
        return redirect(target, code=307)

    # Registro de Blueprint Aprobaciones
    from routes.approvals import approvals_bp
    app.register_blueprint(approvals_bp)

    # Registro de Blueprint ZENIC (Asistente IA)
    from routes.zenic import zenic_bp
    app.register_blueprint(zenic_bp, url_prefix='/zenic')

    # Registro de Blueprint Compras
    from routes.purchases import purchases_bp
    app.register_blueprint(purchases_bp, url_prefix='/compras')

    # Registro de Blueprint Bancos
    from routes.bancos import bancos_bp
    app.register_blueprint(bancos_bp, url_prefix='/bancos')

    # Registro de Blueprint Traslados entre Sucursales
    from routes.transfers import transfers_bp
    app.register_blueprint(transfers_bp, url_prefix='/transfers')

    # Registro de Blueprint Vales de Asesores
    from routes.vales import vales_bp
    app.register_blueprint(vales_bp, url_prefix='/vales')

    # Registro de Blueprint Soporte Técnico
    from routes.support import support_bp
    app.register_blueprint(support_bp, url_prefix='/soporte')

    @app.route('/support', defaults={'subpath': ''}, methods=['GET', 'POST'])
    @app.route('/support/<path:subpath>', methods=['GET', 'POST'])
    def redirect_support(subpath):
        target = f"/soporte/{subpath}" if subpath else "/soporte"
        return redirect(target, code=307)

    # Registro de Blueprint Cambios de Celulares
    from routes.exchanges import exchanges_bp
    app.register_blueprint(exchanges_bp, url_prefix='/cambios-celulares')

    # Registro de Blueprint Pérdidas / Mermas de Accesorios
    from routes.losses import losses_bp
    app.register_blueprint(losses_bp, url_prefix='/perdidas')

    # Registro de Blueprint Mensualidad Servidor Zenic
    from routes.servidor import servidor_bp
    app.register_blueprint(servidor_bp, url_prefix='/servidor')

    # Registro de Blueprint Legal & SIC
    from routes.legal import legal_bp
    app.register_blueprint(legal_bp, url_prefix='/legal')


    @app.template_filter('cop')
    def cop_filter(value):
        if value is None:
            return "0"
        try:
            # Formateo a moneda colombiana con puntos de mil (ej. 100.000)
            return "{:,.0f}".format(float(value)).replace(",", ".")
        except (ValueError, TypeError):
            return value

    @app.template_filter('humanizar_error')
    def humanizar_error_filter(message, category='danger'):
        """Traduce excepciones técnicas de PostgreSQL/SQLAlchemy a explicaciones claras en español para los avisos rojos."""
        texto = str(message or '')
        if not texto or category == 'success':
            return texto

        import re as _re
        indicadores_sql = (
            'psycopg2', 'sqlalchemy', 'ForeignKeyViolation', 'UniqueViolation',
            'NotNullViolation', 'IntegrityError', 'DataError', 'OperationalError',
            'FOREIGN KEY constraint failed', 'UNIQUE constraint failed',
            '[SQL:', '(Background on this error'
        )
        if not any(tok in texto for tok in indicadores_sql):
            return texto

        # Extraer prefijo legible antes del primer ':' si existe (ej. "Error al eliminar el modelo")
        prefijo = ''
        if ':' in texto:
            posible = texto.split(':', 1)[0].strip()
            if len(posible) <= 60 and not any(tok in posible for tok in ('psycopg2', 'sqlalchemy', '(')):
                prefijo = posible + ': '

        tablas_amigables = {
            'stock_transfer_items': 'Traslados entre sedes',
            'stock_transfers': 'Traslados entre sedes',
            'sale_details': 'Ventas / Facturas registradas',
            'sales': 'Ventas registradas',
            'technical_services': 'Órdenes de Soporte Técnico',
            'maneos': 'Máneos / Préstamos de equipos',
            'warranties': 'Garantías',
            'retomas': 'Retomas',
            'device_exchanges': 'Cambios con Aliados',
            'factura_bodega_detalles': 'Facturas de Bodega',
            'facturas_bodega': 'Facturas de Bodega',
            'purchase_order_items': 'Órdenes de Compra',
            'price_approvals': 'Aprobaciones de Precio',
            'branch_stocks': 'Inventario por Sedes',
            'stock_adjustments': 'Historial de Ajustes de Inventario',
            'provider_invoices': 'Facturas de Proveedor',
            'cash_shifts': 'Turnos de Caja',
            'arqueo_caja': 'Arqueos de Caja',
            'accessory_losses': 'Pérdidas de Accesorios',
            'gift_combo_items': 'Combos / Obsequios',
            'product_variants': 'Variantes del Producto',
        }

        lower_txt = texto.lower()
        if 'foreignkeyviolation' in lower_txt or 'foreign key constraint' in lower_txt:
            if 'is not present in table' in lower_txt:
                m_tbl = _re.search(r'is not present in table\s+"?([a-z0-9_]+)"?', lower_txt)
                tbl_parent = m_tbl.group(1) if m_tbl else ''
                if tbl_parent == 'branches':
                    return f"{prefijo}No existe una sucursal/bodega válida registrada para asignar este registro. Crea o selecciona una sede primero."
                return f"{prefijo}La referencia seleccionada ({tbl_parent or 'registro asociado'}) no existe en el sistema."
            modulo = None
            for tbl, desc in tablas_amigables.items():
                if tbl in lower_txt:
                    modulo = desc
                    break
            if not modulo:
                m_ref = _re.search(r'from table\s+"?([a-z0-9_]+)"?|on table\s+"?([a-z0-9_]+)"?', lower_txt)
                if m_ref:
                    tbl_raw = m_ref.group(1) or m_ref.group(2)
                    modulo = tablas_amigables.get(tbl_raw, f'el módulo "{tbl_raw}"')
            if modulo:
                return f"{prefijo}No se puede eliminar ni modificar porque este registro tiene historial o movimientos asociados en {modulo}."
            return f"{prefijo}No se puede eliminar ni modificar porque está asociado a otros registros del sistema."

        if 'uniqueviolation' in lower_txt or 'unique constraint' in lower_txt or 'duplicate key' in lower_txt:
            if 'imei' in lower_txt:
                return f"{prefijo}Ya existe otro equipo registrado con ese mismo IMEI."
            if 'email' in lower_txt or 'correo' in lower_txt:
                return f"{prefijo}Ya existe un usuario o registro con ese mismo correo electrónico."
            if 'codigo' in lower_txt or 'sku' in lower_txt:
                return f"{prefijo}Ya existe un registro con ese mismo código o SKU."
            if 'documento' in lower_txt:
                return f"{prefijo}Ya existe un registro con ese mismo número de documento."
            return f"{prefijo}Ya existe un registro con ese dato único (no se permiten duplicados)."

        if 'notnullviolation' in lower_txt or 'not-null constraint' in lower_txt or 'not null constraint' in lower_txt:
            return f"{prefijo}Falta completar un campo obligatorio para guardar esta operación."

        if 'numericvalueoutofrange' in lower_txt or 'invalid input syntax' in lower_txt or 'dataerror' in lower_txt:
            return f"{prefijo}Uno de los valores numéricos o de fecha ingresados tiene un formato inválido o excede el límite permitido."

        limpio = _re.split(r'\[SQL:|\(Background on this error', texto)[0].strip()
        return limpio or f"{prefijo}Ocurrió un error interno al procesar los datos en la base de datos."

    def get_active_branch_id():
        """Helper global para obtener el branch_id activo según rol y sesión."""
        if not current_user.is_authenticated:
            return None
        if current_user.rol in ['admin', 'coordinador']:
            return session.get('active_branch_id')
        if current_user.rol in ['vendedor', 'bodega', 'vendedor_bodega']:
            return current_user.branch_id
        return None

    # Caché ligero en memoria para contadores de notificaciones del sidebar (evita 8 consultas SQL en cada clic)
    _sidebar_context_cache = {}

    @app.context_processor
    def inject_branch_context():
        """Inyecta el helper de sucursal activa, las sucursales y traslados pendientes en todas las plantillas."""
        import time as _time
        active_id = get_active_branch_id()

        if not current_user.is_authenticated:
            return {
                'get_active_branch_id': get_active_branch_id,
                'active_branch_id': None,
                'active_branch': None,
                'all_branches': [],
                'pending_transfers_count': 0,
                'pending_vales_count': 0,
                'pending_support_count': 0,
                'pending_exchanges_count': 0,
                'equipos_estancados_count': 0
            }

        cache_key = (current_user.id, current_user.rol, current_user.branch_id, active_id)
        now_ts = _time.time()
        cached_entry = _sidebar_context_cache.get(cache_key)
        if cached_entry and (now_ts - cached_entry['ts'] < 12.0):
            all_b = Branch.query.filter_by(activa=True).all()
            act_b = next((b for b in all_b if b.id == active_id), None) if active_id else None
            return {
                'get_active_branch_id': get_active_branch_id,
                'active_branch_id': active_id,
                'active_branch': act_b,
                'all_branches': all_b,
                **cached_entry['counts']
            }

        all_branches_list = Branch.query.filter_by(activa=True).all()
        active_branch = next((b for b in all_branches_list if b.id == active_id), None) if active_id else None

        # Conteo de traslados pendientes por recibir para la sucursal activa o usuario
        from models import StockTransfer, Vale, TechnicalService, DeviceExchange, SystemSetting, Product, BranchStock
        from datetime import datetime, timedelta

        q_pend = StockTransfer.query.filter_by(status='PENDIENTE')
        if current_user.rol not in ['admin', 'coordinador']:
            if current_user.branch_id:
                q_pend = q_pend.filter(StockTransfer.destination_branch_id == current_user.branch_id)
        elif active_id:
            q_pend = q_pend.filter(StockTransfer.destination_branch_id == active_id)
        pending_transfers_count = q_pend.count()

        q_vales = Vale.query.filter_by(estado='PENDIENTE')
        if current_user.rol not in ['admin', 'coordinador']:
            if current_user.branch_id:
                q_vales = q_vales.filter(
                    (Vale.branch_id == current_user.branch_id) | (Vale.solicitado_por_id == current_user.id)
                )
            else:
                q_vales = q_vales.filter(Vale.solicitado_por_id == current_user.id)
        elif active_id:
            q_vales = q_vales.filter(Vale.branch_id == active_id)
        pending_vales_count = q_vales.count()

        q_sup = TechnicalService.query.filter(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION']))
        if current_user.rol not in ['admin', 'coordinador']:
            if current_user.branch_id:
                q_sup = q_sup.filter(TechnicalService.branch_id == current_user.branch_id)
        elif active_id:
            q_sup = q_sup.filter(TechnicalService.branch_id == active_id)
        pending_support_count = q_sup.count()

        q_ex = DeviceExchange.query.filter_by(estado='PENDIENTE')
        if current_user.rol not in ['admin', 'coordinador']:
            if current_user.branch_id:
                q_ex = q_ex.filter(DeviceExchange.branch_id == current_user.branch_id)
        elif active_id:
            q_ex = q_ex.filter(DeviceExchange.branch_id == active_id)
        pending_exchanges_count = q_ex.count()

        try:
            meses_alert = int(SystemSetting.get_value('meses_alerta_estancados', '3'))
        except Exception:
            meses_alert = 3
        fecha_umbral_estancado = datetime.now() - timedelta(days=int(meses_alert * 30.4375))
        q_estancados = Product.query.filter(
            Product.tipo_inventario == 'celulares',
            Product.cantidad_stock > 0,
            Product.fecha_creacion <= fecha_umbral_estancado
        )
        if current_user.rol not in ['admin', 'coordinador'] and current_user.branch_id:
            q_estancados = q_estancados.join(BranchStock).filter(
                BranchStock.branch_id == current_user.branch_id,
                BranchStock.cantidad > 0
            )
        elif active_id:
            q_estancados = q_estancados.join(BranchStock).filter(
                BranchStock.branch_id == active_id,
                BranchStock.cantidad > 0
            )
        equipos_estancados_count = q_estancados.count()

        counts_dict = {
            'pending_transfers_count': pending_transfers_count,
            'pending_vales_count': pending_vales_count,
            'pending_support_count': pending_support_count,
            'pending_exchanges_count': pending_exchanges_count,
            'equipos_estancados_count': equipos_estancados_count
        }
        _sidebar_context_cache[cache_key] = {'ts': now_ts, 'counts': counts_dict}

        return {
            'get_active_branch_id': get_active_branch_id,
            'active_branch_id': active_id,
            'active_branch': active_branch,
            'all_branches': all_branches_list,
            **counts_dict
        }

    @app.context_processor
    def inject_pago_servidor():
        """Calcula el estado de pago mensual del Servidor Zenic (corte los días 15 de cada mes empezando el 15/01/2027)."""
        import calendar
        import urllib.parse
        from datetime import date
        from itsdangerous import URLSafeTimedSerializer

        MESES_ES = {
            1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril',
            5: 'Mayo', 6: 'Junio', 7: 'Julio', 8: 'Agosto',
            9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre'
        }

        monto = app.config.get('VALOR_MENSUALIDAD_SERVIDOR', '100.000')
        dia_vencimiento = 15
        dia_preventivo = 8
        nu_llave = '@QEI910'
        nequi_num = '3505422186'
        whatsapp_phone = '573115643557'

        ahora = obtener_hora_bogota()
        hoy = ahora.date()
        anio_actual = hoy.year
        mes_actual = hoy.month
        dia_actual = hoy.day

        anio_cobro = anio_actual
        mes_cobro = mes_actual
        dias_restantes = 0
        dias_gabela = 0
        estado = 'al_dia'

        fecha_inicio_cobros = date(2027, 1, 15)

        if hoy < fecha_inicio_cobros:
            # Antes del primer corte oficial (15/01/2027): proyectar al periodo inicial
            anio_cobro = fecha_inicio_cobros.year
            mes_cobro = fecha_inicio_cobros.month
            dias_restantes = max(0, (fecha_inicio_cobros - hoy).days)
            pago_inicial = ServerPayment.query.filter_by(anio=anio_cobro, mes=mes_cobro, estado='pagado').first()
            if pago_inicial:
                estado = 'pagado'
            elif dias_restantes <= 7:
                estado = 'preventivo'
            else:
                estado = 'al_dia'
        else:
            # Verificar si el mes anterior (a partir del 15/01/2027) venció el día 15 y aún sigue pendiente de pago
            # (permite evaluar si sigue vencido al iniciar el mes siguiente antes del día preventivo)
            if mes_actual == 1:
                anio_prev, mes_prev = anio_actual - 1, 12
            else:
                anio_prev, mes_prev = anio_actual, mes_actual - 1

            ultimo_dia_prev = calendar.monthrange(anio_prev, mes_prev)[1]
            fecha_venc_prev = date(anio_prev, mes_prev, min(dia_vencimiento, ultimo_dia_prev))
            pago_prev = None
            if fecha_venc_prev >= fecha_inicio_cobros and dia_actual < dia_preventivo:
                pago_prev = ServerPayment.query.filter_by(anio=anio_prev, mes=mes_prev, estado='pagado').first()

            if fecha_venc_prev >= fecha_inicio_cobros and dia_actual < dia_preventivo and not pago_prev:
                # El corte del día 15 del mes anterior aún no ha sido pagado: evaluar gabela de 5 días o vencido
                anio_cobro, mes_cobro = anio_prev, mes_prev
                dias_transcurridos = (hoy - fecha_venc_prev).days
                if 1 <= dias_transcurridos <= 5:
                    estado = 'gabela'
                    dias_gabela = 5 - dias_transcurridos + 1
                else:
                    estado = 'vencido'
                    dias_gabela = 0
            else:
                # Evaluar el período del mes actual
                pago_actual = ServerPayment.query.filter_by(anio=anio_cobro, mes=mes_cobro, estado='pagado').first()
                if pago_actual:
                    if dia_actual > dia_vencimiento:
                        # Proyectar próximo cobro al mes siguiente en estado 'al_dia'
                        if mes_cobro == 12:
                            anio_cobro += 1
                            mes_cobro = 1
                        else:
                            mes_cobro += 1
                        estado = 'al_dia'
                        dias_restantes = dia_vencimiento
                    else:
                        estado = 'pagado'
                        dias_restantes = max(0, dia_vencimiento - dia_actual)
                else:
                    if 1 <= dia_actual < dia_preventivo:
                        estado = 'al_dia'
                        dias_restantes = dia_vencimiento - dia_actual
                    elif dia_preventivo <= dia_actual < dia_vencimiento:
                        estado = 'preventivo'
                        dias_restantes = dia_vencimiento - dia_actual
                    elif dia_actual == dia_vencimiento:
                        estado = 'hoy'
                        dias_restantes = 0
                    elif dia_vencimiento < dia_actual <= (dia_vencimiento + 5):
                        estado = 'gabela'
                        dias_gabela = (dia_vencimiento + 5) - dia_actual + 1
                    else:
                        estado = 'vencido'
                        dias_gabela = 0

        mes_nombre = MESES_ES.get(mes_cobro, str(mes_cobro))

        try:
            serializer = URLSafeTimedSerializer(app.config['SECRET_KEY'])
            token = serializer.dumps({'anio': anio_cobro, 'mes': mes_cobro}, salt='server-payment-salt')
            url_confirmacion = url_for('servidor_bp.confirmar_pago', token=token, _external=True)
        except Exception:
            url_confirmacion = ''

        mensaje_wa = (
            "Hola, adjunto el comprobante de pago de la mensualidad del servidor Zenic ($"
            + str(monto)
            + " COP) para "
            + str(mes_nombre)
            + " "
            + str(anio_cobro)
            + ".\n\nPara confirmar mi pago en el sistema con 1 solo clic, toca aquí:\n"
            + str(url_confirmacion)
        )
        whatsapp_url = f"https://wa.me/{whatsapp_phone}?text={urllib.parse.quote(mensaje_wa)}"

        pago_servidor = {
            'estado': estado,
            'mes_nombre': mes_nombre,
            'mes': mes_cobro,
            'anio': anio_cobro,
            'dia_vencimiento': dia_vencimiento,
            'monto': monto,
            'dias_restantes': dias_restantes,
            'dias_gabela': dias_gabela,
            'whatsapp_url': whatsapp_url,
            'nu_llave': nu_llave,
            'nequi_num': nequi_num
        }
        return dict(pago_servidor=pago_servidor)

    @app.context_processor
    def inject_legal_agreement():
        """Inyecta el estado de formalización del Acuerdo Legal SIC / Zenic S.A.S."""
        try:
            acuerdo = ZenicDataAgreementAudit.query.order_by(ZenicDataAgreementAudit.id.desc()).first()
            return {
                'acuerdo_sic_firmado': (acuerdo is not None),
                'acuerdo_sic_data': acuerdo
            }
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                pass
            return {
                'acuerdo_sic_firmado': False,
                'acuerdo_sic_data': None
            }

    @app.before_request
    def enforce_open_shift_for_vendedor():
        from flask import request, flash
        if not current_user.is_authenticated or current_user.rol != 'vendedor':
            return None
        endpoint = request.endpoint or ''
        if (
            endpoint in (
                'arqueo_bp.abrir_turno',
                'arqueo_bp.nuevo',
                'arqueo_bp.comprobante_arqueo',
                'arqueo_bp.imprimir_ticket_arqueo',
                'arqueo_bp.reporte',
                'servidor_bp.confirmar_pago',
                'auth_bp.logout',
                'auth_bp.login',
                'static',
                'service_worker',
                'manifest',
                'api_csrf_token'
            )
            or request.path.startswith('/static/')
        ):
            return None
        branch_id = current_user.branch_id
        if not branch_id:
            b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
            branch_id = b_def.id if b_def else None
        if branch_id:
            sucursal = Branch.query.get(branch_id)
            if sucursal and sucursal.tipo != 'bodega':
                from routes.arqueo import sincronizar_y_validar_turnos
                turno_hoy, turno_pendiente_cierre, arqueo_hoy_cerrado = sincronizar_y_validar_turnos(branch_id)
                if turno_pendiente_cierre:
                    fecha_pend_str = turno_pendiente_cierre.fecha_apertura.strftime('%Y-%m-%d')
                    fecha_pend_hum = turno_pendiente_cierre.fecha_apertura.strftime('%d/%m/%Y')
                    flash(
                        f"⚠️ El turno del día {fecha_pend_hum} quedó abierto sin cierre de caja. "
                        f"Debes realizar primero el Cierre / Arqueo de ese día antes de abrir el turno de hoy.",
                        'warning'
                    )
                    return redirect(url_for('arqueo_bp.nuevo', fecha=fecha_pend_str))
                if arqueo_hoy_cerrado:
                    flash(
                        f"🔒 La caja de '{sucursal.nombre}' ya realizó su Cierre / Arqueo del día de hoy ({arqueo_hoy_cerrado.fecha_arqueo.strftime('%d/%m/%Y')}). "
                        f"Solo un Administrador puede reabrir el cierre si necesitas registrar más operaciones hoy.",
                        'info'
                    )
                    return redirect(url_for('arqueo_bp.nuevo', fecha=arqueo_hoy_cerrado.fecha_arqueo.strftime('%Y-%m-%d')))
                if not turno_hoy:
                    flash('Debes realizar la apertura de turno de caja del día de hoy antes de ingresar al sistema.', 'warning')
                    return redirect(url_for('arqueo_bp.abrir_turno'))
        return None

    @app.route('/')
    def index():
        # Redirección de sesión y rol de usuario
        if not current_user.is_authenticated:
            return redirect(url_for('auth_bp.login'))
            
        if current_user.rol == 'admin':
            return redirect(url_for('admin_bp.dashboard'))
            
        if current_user.rol == 'bodega':
            return redirect(url_for('inventory_bp.index'))

        if current_user.rol == 'coordinador':
            return redirect(url_for('celulares_bp.inventario'))

        # Por defecto, Vendedores van directo a Caja Visual
        return redirect(url_for('sales_bp.caja_visual'))

    @app.route('/api/csrf-token', methods=['GET'])
    def api_csrf_token():
        resp = jsonify({'csrf_token': generate_csrf()})
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        return resp

    @app.route('/sw.js')
    def service_worker():
        response = send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js', mimetype='application/javascript')
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Service-Worker-Allowed'] = '/'
        return response

    @app.route('/manifest.json')
    def manifest():
        return send_from_directory(os.path.join(app.root_path, 'static'), 'manifest.json', mimetype='application/manifest+json')

    @app.route('/apple-touch-icon.png')
    @app.route('/apple-touch-icon-precomposed.png')
    def apple_touch_icon():
        return send_from_directory(os.path.join(app.root_path, 'static', 'img', 'icons'), 'apple-touch-icon.png', mimetype='image/png')

    # Auto-parcheador de esquema de base de datos para prevenir errores 500 en producción por columnas faltantes
    with app.app_context():
        try:
            db.create_all()
        except Exception:
            db.session.rollback()
        queries = [
            "ALTER TABLE provider_invoices ADD COLUMN sale_id INTEGER REFERENCES sales(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN provider_id INTEGER REFERENCES providers(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN asesor_id INTEGER REFERENCES asesores(id) ON DELETE SET NULL;",
            "ALTER TABLE retomas ADD COLUMN arreglos NUMERIC(10, 2) DEFAULT 0.0;",
            "ALTER TABLE retomas ALTER COLUMN sale_id DROP NOT NULL;",
            "ALTER TABLE sale_details ADD COLUMN ok_inventario BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE arqueo_caja ADD COLUMN efectivo_fisico NUMERIC(14, 2) DEFAULT 0.0;",
            "ALTER TABLE arqueo_caja ADD COLUMN diferencia NUMERIC(14, 2) DEFAULT 0.0;",
            "ALTER TABLE arqueo_caja ADD COLUMN observacion_diferencia TEXT;",
            "ALTER TABLE users ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE arqueo_caja ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE stock_adjustments ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE maneos ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE expenses ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE warranties ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE retomas ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE asesores ADD COLUMN salario_base NUMERIC(14, 2) DEFAULT 0.0;",
            "ALTER TABLE retomas ADD COLUMN asesor_retoma_id INTEGER REFERENCES asesores(id) ON DELETE SET NULL;",
            "ALTER TABLE warranties ADD COLUMN asesor_id INTEGER REFERENCES asesores(id) ON DELETE SET NULL;",
            "ALTER TABLE technical_services ADD COLUMN retoma_id INTEGER REFERENCES retomas(id) ON DELETE SET NULL;",
            "ALTER TABLE technical_services ADD COLUMN asesor_id INTEGER REFERENCES asesores(id) ON DELETE SET NULL;",
            "ALTER TABLE device_exchanges ADD COLUMN asesor_id INTEGER REFERENCES asesores(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN shift_id INTEGER REFERENCES cash_shifts(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN tiene_obsequio BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE sales ADD COLUMN costo_total_obsequios NUMERIC(12, 2) DEFAULT 0.0;",
            "ALTER TABLE sales ADD COLUMN ingreso_neto_real NUMERIC(12, 2) DEFAULT 0.0;",
            "ALTER TABLE sale_details ADD COLUMN es_obsequio BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE sale_details ADD COLUMN costo_unitario NUMERIC(12, 2) DEFAULT 0.0;",
            "ALTER TABLE sale_payments ADD COLUMN provider_id INTEGER REFERENCES providers(id) ON DELETE SET NULL;",
            "ALTER TABLE sale_payments ADD COLUMN comprobante VARCHAR(255);",
            "ALTER TABLE provider_payments ADD COLUMN comprobante VARCHAR(255);",
            "ALTER TABLE asesores ADD COLUMN codigo VARCHAR(50);",
            "ALTER TABLE vales ADD COLUMN comprobante VARCHAR(255);",
            "ALTER TABLE arqueo_caja ADD COLUMN shift_id INTEGER REFERENCES cash_shifts(id) ON DELETE SET NULL;",
            "ALTER TABLE arqueo_caja ADD COLUMN tiene_obsequio BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE arqueo_caja ADD COLUMN costo_total_obsequios NUMERIC(12, 2) DEFAULT 0.0;",
            "ALTER TABLE arqueo_caja ADD COLUMN ingreso_neto_real NUMERIC(12, 2) DEFAULT 0.0;",
            "ALTER TABLE arqueo_caja ADD COLUMN closed_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL;",
            "ALTER TABLE retomas ADD COLUMN asesores_recepcion_ids TEXT;",
            "ALTER TABLE retomas ADD COLUMN serial VARCHAR(100);",
            "ALTER TABLE retomas ADD COLUMN modalidad_pago VARCHAR(80);",
            "ALTER TABLE retomas ADD COLUMN vendedor_nombre VARCHAR(150);",
            "ALTER TABLE retomas ADD COLUMN vendedor_tipo_doc VARCHAR(20) DEFAULT 'CC';",
            "ALTER TABLE retomas ADD COLUMN vendedor_documento VARCHAR(50);",
            "ALTER TABLE retomas ADD COLUMN vendedor_telefono VARCHAR(50);",
            "ALTER TABLE retomas ADD COLUMN lugar_expedicion_doc VARCHAR(120);",
            "ALTER TABLE retomas ADD COLUMN direccion VARCHAR(200);",
            "ALTER TABLE retomas ADD COLUMN correo VARCHAR(150);",
            "ALTER TABLE retomas ADD COLUMN imei_verificado BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE retomas ADD COLUMN fecha_consulta_imei TIMESTAMP;",
            "ALTER TABLE retomas ADD COLUMN evidencia_imei_path VARCHAR(255);",
            "ALTER TABLE retomas ADD COLUMN cedula_frente_path VARCHAR(255);",
            "ALTER TABLE retomas ADD COLUMN cedula_reverso_path VARCHAR(255);",
            "ALTER TABLE activos ADD COLUMN foto_path VARCHAR(255);",
            "ALTER TABLE retomas ADD COLUMN firma_vendedor TEXT;",
            "ALTER TABLE retomas ADD COLUMN contrato_hash_sha256 VARCHAR(64);",
            "ALTER TABLE device_exchanges ALTER COLUMN product_salida_id DROP NOT NULL;",
            "ALTER TABLE device_exchanges ADD COLUMN tipo_flujo VARCHAR(30) DEFAULT 'SALIDA_PRIMERO';",
            "UPDATE device_exchanges SET tipo_flujo = 'SALIDA_PRIMERO' WHERE tipo_flujo IS NULL;",
            "UPDATE products SET memoria = UPPER(REPLACE(TRIM(memoria), ' ', '')) WHERE memoria IS NOT NULL AND TRIM(memoria) != '' AND UPPER(TRIM(memoria)) != 'N/A';",
            "ALTER TABLE provider_payments ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE provider_payments ADD COLUMN expense_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL;",
            "ALTER TABLE warranties ADD COLUMN variant_id INTEGER REFERENCES product_variants(id) ON DELETE SET NULL;",
            "ALTER TABLE vales ADD COLUMN metodo_pago VARCHAR(50) DEFAULT 'efectivo';",
            "ALTER TABLE vales ADD COLUMN expense_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL;",
            "ALTER TABLE commission_payments ADD COLUMN branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL;",
            "ALTER TABLE commission_payments ADD COLUMN expense_id INTEGER REFERENCES expenses(id) ON DELETE SET NULL;",
            "ALTER TABLE cash_shifts ADD COLUMN ingresos_asesores_json TEXT;",
            "ALTER TABLE warranties ADD COLUMN replacement_product_id INTEGER REFERENCES products(id) ON DELETE SET NULL;",
            "ALTER TABLE warranties ADD COLUMN cambio_sale_id INTEGER REFERENCES sales(id) ON DELETE SET NULL;",
            "ALTER TABLE warranties ADD COLUMN excedente_cobrado NUMERIC(12, 2) DEFAULT 0.00;",
            "ALTER TABLE warranties ALTER COLUMN sale_id DROP NOT NULL;",
            "ALTER TABLE warranties ADD COLUMN tipo_articulo_manual VARCHAR(30) DEFAULT 'celulares';",
            "ALTER TABLE warranties ADD COLUMN imei_manual VARCHAR(50);",
            "ALTER TABLE warranties ADD COLUMN factura_referencia_manual VARCHAR(100);",
            "ALTER TABLE warranties ADD COLUMN cliente_nombre_manual VARCHAR(150);",
            "ALTER TABLE warranties ADD COLUMN cliente_documento_manual VARCHAR(50);",
            "ALTER TABLE warranties ADD COLUMN cliente_telefono_manual VARCHAR(50);",
            "ALTER TABLE users ADD COLUMN permisos_json TEXT;",
            "ALTER TABLE sale_details ADD COLUMN es_servicio BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE sale_details ADD COLUMN service_catalog_id INTEGER REFERENCES support_service_catalog(id) ON DELETE SET NULL;",
            "ALTER TABLE sale_details ADD COLUMN technical_service_id INTEGER REFERENCES technical_services(id) ON DELETE SET NULL;",
            "ALTER TABLE technical_services ADD COLUMN service_catalog_id INTEGER REFERENCES support_service_catalog(id) ON DELETE SET NULL;",
            "ALTER TABLE technical_services ADD COLUMN sale_id INTEGER REFERENCES sales(id) ON DELETE SET NULL;",
            "ALTER TABLE technical_services ADD COLUMN cliente_nombre VARCHAR(150);",
            "ALTER TABLE technical_services ADD COLUMN cliente_documento VARCHAR(50);",
            "ALTER TABLE technical_services ADD COLUMN cliente_telefono VARCHAR(50);",
            "ALTER TABLE technical_services ADD COLUMN capacidad VARCHAR(50);",
            "ALTER TABLE technical_services ADD COLUMN precio_cliente NUMERIC(12, 2) DEFAULT 0.00;",
            "ALTER TABLE warranties ADD COLUMN estado_equipo_recibido VARCHAR(30) DEFAULT 'PENDIENTE';",
            "ALTER TABLE warranties ADD COLUMN reingresado_product_id INTEGER REFERENCES products(id) ON DELETE SET NULL;",
            "ALTER TABLE sales ADD COLUMN comision_metodo_pago NUMERIC(12, 2) DEFAULT 0.00;",
            "ALTER TABLE sale_payments ADD COLUMN comision_porcentaje NUMERIC(6, 2) DEFAULT 0.00;",
            "ALTER TABLE sale_payments ADD COLUMN comision_monto NUMERIC(12, 2) DEFAULT 0.00;",
            "ALTER TABLE sale_details ALTER COLUMN ok_contabilidad SET DEFAULT FALSE;",
            "ALTER TABLE sale_details ALTER COLUMN ok_contabilidad DROP NOT NULL;",
            "ALTER TABLE retomas ALTER COLUMN ok_contabilidad SET DEFAULT FALSE;",
            "ALTER TABLE retomas ALTER COLUMN ok_contabilidad DROP NOT NULL;",
            "ALTER TABLE retomas ALTER COLUMN ok_venta SET DEFAULT FALSE;",
            "ALTER TABLE retomas ALTER COLUMN ok_venta DROP NOT NULL;",
            "ALTER TABLE payment_commission_configs ADD COLUMN cuenta_destino_id INTEGER REFERENCES bank_accounts(id) ON DELETE SET NULL;",
            "ALTER TABLE sale_payments ADD COLUMN estado_consignacion VARCHAR(20) DEFAULT 'PENDIENTE';",
            "ALTER TABLE sale_payments ADD COLUMN estado_consignacion_manual BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE sale_payments ADD COLUMN cuenta_destino_id INTEGER REFERENCES bank_accounts(id) ON DELETE SET NULL;",
            "ALTER TABLE sale_payments ADD COLUMN fecha_consignacion TIMESTAMP;",
            "ALTER TABLE sale_payments ADD COLUMN consignado_en_banco BOOLEAN DEFAULT FALSE;",
            "ALTER TABLE payment_commission_configs ADD COLUMN IF NOT EXISTS tipo_plazo VARCHAR(30) NOT NULL DEFAULT 'dias_calendario';",
            "ALTER TABLE payment_commission_configs ADD COLUMN IF NOT EXISTS dia_semana_plazo INTEGER;",
            "ALTER TABLE products ADD COLUMN IF NOT EXISTS activo BOOLEAN NOT NULL DEFAULT TRUE;",
            "CREATE INDEX IF NOT EXISTS idx_products_activo ON products (activo);",
            "CREATE INDEX IF NOT EXISTS idx_products_tipo_nombre ON products (tipo_inventario, nombre);",
            "CREATE INDEX IF NOT EXISTS idx_products_tipo_creacion ON products (tipo_inventario, fecha_creacion DESC);",
            "CREATE INDEX IF NOT EXISTS idx_branch_stocks_branch_prod_cant ON branch_stocks (branch_id, product_id, cantidad);",
            "CREATE INDEX IF NOT EXISTS idx_product_variants_product_id ON product_variants (product_id);"
        ]
        for q in queries:
            try:
                db.session.execute(db.text(q))
                db.session.commit()
            except Exception:
                db.session.rollback()

        try:
            if Branch.query.count() == 0:
                db.session.add(Branch(
                    nombre='Principal',
                    codigo='PRIN',
                    tipo='tienda',
                    direccion='Sede Principal',
                    activa=True
                ))
                db.session.add(Branch(
                    nombre='Bodega Central',
                    codigo='BOD',
                    tipo='bodega',
                    direccion='Bodega Central',
                    activa=True
                ))
                db.session.commit()
        except Exception:
            db.session.rollback()

        try:
            from models import BankAccount, PaymentCommissionConfig, SystemSetting
            from decimal import Decimal
            metodos_bancos_default = [
                {'codigo': 'efectivo', 'nombre': 'Efectivo en Caja', 'tipo': 'efectivo', 'icono': 'fa-money-bill-wave'},
                {'codigo': 'nequi', 'nombre': 'Nequi', 'tipo': 'banco', 'icono': 'fa-mobile-screen'},
                {'codigo': 'bancolombia', 'nombre': 'Bancolombia', 'tipo': 'banco', 'icono': 'fa-building-columns'},
                {'codigo': 'daviplata', 'nombre': 'Daviplata', 'tipo': 'banco', 'icono': 'fa-wallet'},
                {'codigo': 'davivienda', 'nombre': 'Davivienda', 'tipo': 'banco', 'icono': 'fa-building-columns'},
                {'codigo': 'addi', 'nombre': 'Addi', 'tipo': 'credito_digital', 'icono': 'fa-bag-shopping'},
                {'codigo': 'sitecredito', 'nombre': 'Sistecrédito', 'tipo': 'credito_digital', 'icono': 'fa-id-card'},
                {'codigo': 'crediconvenio', 'nombre': 'Crediconvenio', 'tipo': 'credito_digital', 'icono': 'fa-file-contract'},
                {'codigo': 'tarjeta_credito', 'nombre': 'Tarjeta / Bold (Datáfono)', 'tipo': 'tarjeta', 'icono': 'fa-credit-card'},
                {'codigo': 'transferencia', 'nombre': 'Otras Transferencias', 'tipo': 'banco', 'icono': 'fa-money-bill-transfer'},
            ]
            bancos_changed = False
            for mb in metodos_bancos_default:
                if not BankAccount.query.filter_by(codigo=mb['codigo']).first():
                    db.session.add(BankAccount(
                        codigo=mb['codigo'],
                        nombre=mb['nombre'],
                        tipo=mb['tipo'],
                        icono=mb['icono'],
                        saldo_actual=Decimal('0.00'),
                        activo=True
                    ))
                    bancos_changed = True
            if bancos_changed:
                db.session.commit()
            PaymentCommissionConfig.ensure_defaults()
            if SystemSetting.get_value('plazos_v2_migrados', '0') != '1':
                for d in PaymentCommissionConfig.DEFAULTS:
                    row = PaymentCommissionConfig.query.filter_by(codigo=d['codigo']).first()
                    if row:
                        row.plazo_dias = d['plazo_dias']
                        row.tipo_plazo = d['tipo_plazo']
                        row.dia_semana_plazo = d['dia_semana_plazo']
                        row.plazo_descripcion = d['plazo_descripcion']
                SystemSetting.set_value(
                    'plazos_v2_migrados',
                    '1',
                    'Reglas actualizadas: Tarjeta inmediato (0d), Addi +7d calendario, Sistecrédito siguiente martes, Crediconvenio validación manual.'
                )
                db.session.commit()
            if SystemSetting.get_value('plazos_tipo_v3_migrados', '0') != '1':
                for row in PaymentCommissionConfig.query.all():
                    cod = PaymentCommissionConfig.normalize_codigo(row.codigo)
                    dias = int(row.plazo_dias or 0)
                    if cod == 'crediconvenio' and dias == 0:
                        row.tipo_plazo = 'manual'
                        row.dia_semana_plazo = None
                    elif cod == 'sistecredito' and dias == 7:
                        row.tipo_plazo = 'dia_semana'
                        row.dia_semana_plazo = 1
                    elif dias == 0:
                        row.tipo_plazo = 'inmediato'
                        row.dia_semana_plazo = None
                    else:
                        row.tipo_plazo = 'dias_calendario'
                        row.dia_semana_plazo = None
                    row.plazo_descripcion = row.regla_plazo_texto
                SystemSetting.set_value('plazos_tipo_v3_migrados', '1', 'Migración de selector tipo_plazo y dia_semana_plazo')
                db.session.commit()
            if SystemSetting.get_value('reconciliar_arqueos_por_ingresar_v1', '0') != '1':
                import datetime as _dt
                from models import ArqueoCaja, BankTransaction, Sale, SalePayment
                from services.bank_service import normalizar_codigo_metodo, registrar_movimiento_banco
                arqueos_gen = ArqueoCaja.query.filter_by(tipo_arqueo='general').order_by(ArqueoCaja.id.asc()).all()
                for arq in arqueos_gen:
                    ini_d = _dt.datetime.combine(arq.fecha_arqueo, _dt.datetime.min.time())
                    fin_d = ini_d + _dt.timedelta(days=1)
                    ventas_d = Sale.query.filter(
                        Sale.fecha_venta >= ini_d,
                        Sale.fecha_venta < fin_d,
                        Sale.branch_id == arq.branch_id
                    ).all()
                    esperado_por_cta = {}
                    for v_d in ventas_d:
                        for sp_d in (v_d.pagos or []):
                            if getattr(sp_d, 'consignado_en_banco', False):
                                continue
                            met_l = (sp_d.metodo_pago or '').strip().lower()
                            if met_l in ('efectivo', 'retoma'):
                                continue
                            cod_cta = normalizar_codigo_metodo(met_l)
                            neto_d = max(Decimal('0.00'), Decimal(str(sp_d.monto or 0)) - Decimal(str(sp_d.comision_monto or 0)))
                            esperado_por_cta[cod_cta] = esperado_por_cta.get(cod_cta, Decimal('0.00')) + neto_d
                    txs_arq = BankTransaction.query.filter_by(origen='ARQUEO_CIERRE', referencia_id=arq.id).all()
                    registrado_por_cta = {}
                    for tx_a in txs_arq:
                        if tx_a.cuenta and tx_a.tipo_movimiento == 'INGRESO':
                            registrado_por_cta[tx_a.cuenta.codigo] = registrado_por_cta.get(tx_a.cuenta.codigo, Decimal('0.00')) + Decimal(str(tx_a.monto or 0))
                    for cod_cta, monto_esp in esperado_por_cta.items():
                        diff_arq = monto_esp - registrado_por_cta.get(cod_cta, Decimal('0.00'))
                        if diff_arq > Decimal('0.01'):
                            registrar_movimiento_banco(
                                codigo_metodo=cod_cta,
                                monto=diff_arq,
                                tipo_movimiento='INGRESO',
                                origen='ARQUEO_CIERRE',
                                descripcion=f'Reconciliación Cierre Arqueo #{arq.id} ({arq.sucursal or "Principal"} - {arq.fecha_arqueo})',
                                referencia_id=arq.id,
                                usuario_id=arq.vendedor_id
                            )
                SystemSetting.set_value('reconciliar_arqueos_por_ingresar_v1', '1', 'Reconciliación única de saldos faltantes en ARQUEO_CIERRE para métodos por ingresar')
                db.session.commit()
        except Exception:
            db.session.rollback()

    @app.cli.command('init-branches')
    def init_branches_command():
        """Inicializa sucursales base (Principal y Bodega Central), migra registros existentes y puebla BranchStock."""
        print("[INIT-BRANCHES] Iniciando proceso de migración de sucursales...")
        
        # 1. Asegurar existencia de tablas
        db.create_all()

        # 2. Crear o recuperar sucursales por defecto
        principal = Branch.query.filter_by(codigo='PRIN').first()
        if not principal:
            principal = Branch(
                nombre='Principal',
                codigo='PRIN',
                tipo='tienda',
                direccion='Sede Principal',
                activa=True
            )
            db.session.add(principal)
            db.session.flush()
            print(f"[INIT-BRANCHES] Creada sucursal 'Principal' (ID={principal.id}, Código=PRIN).")
        else:
            print(f"[INIT-BRANCHES] Sucursal 'Principal' ya existe (ID={principal.id}).")

        bodega = Branch.query.filter_by(codigo='BOD').first()
        if not bodega:
            bodega = Branch(
                nombre='Bodega Central',
                codigo='BOD',
                tipo='bodega',
                direccion='Bodega Central',
                activa=True
            )
            db.session.add(bodega)
            db.session.flush()
            print(f"[INIT-BRANCHES] Creada sucursal 'Bodega Central' (ID={bodega.id}, Código=BOD).")
        else:
            print(f"[INIT-BRANCHES] Sucursal 'Bodega Central' ya existe (ID={bodega.id}).")

        # 3. Asignar branch_id a Users existentes
        users_updated = 0
        for u in User.query.filter(User.branch_id.is_(None)).all():
            if u.rol == 'admin':
                # Para admin puede ser NULL o Principal por conveniencia
                u.branch_id = None
            elif u.rol in ['bodega', 'vendedor_bodega']:
                u.branch_id = bodega.id
            else:
                u.branch_id = principal.id
            users_updated += 1
        print(f"[INIT-BRANCHES] Usuarios actualizados con branch_id: {users_updated}")

        # 4. Asignar branch_id a registros históricos existentes con branch_id == None
        def migrate_records(model_class, model_name):
            count = 0
            if hasattr(model_class, 'branch_id'):
                records = model_class.query.filter(model_class.branch_id.is_(None)).all()
                for r in records:
                    r.branch_id = principal.id
                    count += 1
            print(f"[INIT-BRANCHES] Registros actualizados en {model_name}: {count}")
            return count

        migrate_records(Sale, 'Sale')
        migrate_records(ArqueoCaja, 'ArqueoCaja')
        migrate_records(StockAdjustment, 'StockAdjustment')
        migrate_records(Maneo, 'Maneo')
        migrate_records(Expense, 'Expense')
        migrate_records(Warranty, 'Warranty')
        migrate_records(Retoma, 'Retoma')

        # 5. Poblar BranchStock a partir de Product y ProductVariant
        stocks_created = 0
        stocks_updated = 0

        # Primero productos sin variantes
        productos = Product.query.all()
        for p in productos:
            target_branch = bodega if p.tipo_inventario == 'bodega' else principal
            
            if not p.variantes:
                # Producto simple
                bs = BranchStock.query.filter_by(
                    branch_id=target_branch.id,
                    product_id=p.id,
                    variant_id=None
                ).first()
                if not bs:
                    bs = BranchStock(
                        branch_id=target_branch.id,
                        product_id=p.id,
                        variant_id=None,
                        cantidad=p.cantidad_stock or 0
                    )
                    db.session.add(bs)
                    stocks_created += 1
                else:
                    if bs.cantidad == 0 and (p.cantidad_stock or 0) > 0:
                        bs.cantidad = p.cantidad_stock
                        stocks_updated += 1
            else:
                # Producto con variantes
                for v in p.variantes:
                    bs = BranchStock.query.filter_by(
                        branch_id=target_branch.id,
                        product_id=p.id,
                        variant_id=v.id
                    ).first()
                    if not bs:
                        bs = BranchStock(
                            branch_id=target_branch.id,
                            product_id=p.id,
                            variant_id=v.id,
                            cantidad=v.cantidad_stock or 0
                        )
                        db.session.add(bs)
                        stocks_created += 1
                    else:
                        if bs.cantidad == 0 and (v.cantidad_stock or 0) > 0:
                            bs.cantidad = v.cantidad_stock
                            stocks_updated += 1

        db.session.commit()
        print(f"[INIT-BRANCHES] BranchStock completado: {stocks_created} creados, {stocks_updated} actualizados.")
        print("[INIT-BRANCHES] ¡Migración de sucursales completada exitosamente!")

    @app.cli.command('test-multisucursal')
    def test_multisucursal_command():
        """Genera datos de prueba limpios y ejecuta el flujo multisucursal de extremo a extremo."""
        from test_multisucursal import run_multisucursal_test
        run_multisucursal_test()

    @app.cli.command('seed-demo-completa')
    def seed_demo_completa_command():
        """Genera escenario integral para revisión visual de alertas de horario, comisiones y abono a proveedor."""
        from seed_demo_completa import run_seed_demo_completa
        run_seed_demo_completa()

    return app

if __name__ == '__main__':
    app = create_app()
    
    # ---------------- LÓGICA DE INICIALIZACIÓN ----------------
    with app.app_context():
        from models import db, User
        from werkzeug.security import generate_password_hash
        
        # Aseguramos que las tablas existan sin romper migraciones
        db.create_all()
        
        # Crear la carpeta de imágenes si no existe
        os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
        
        # Verificamos e instanciamos al Administrador si no existe
        if not User.query.filter_by(email='admin@phonestoredc.com').first():
            master_admin = User(
                nombre='Administrador Phone Store DC',
                email='admin@phonestoredc.com',
                password_hash=generate_password_hash('Admin123'),
                rol='admin'
            )
            db.session.add(master_admin)
            db.session.commit()
            print("[INFO] Usuario maestro 'admin@phonestoredc.com' verificado/creado con éxito.")
            
    port = int(os.environ.get('PORT', 5001))
    print(f"\n[INFO] Servidor iniciado correctamente en puerto {port}.")
    print(f"[INFO] Abre tu navegador en: http://localhost:{port} o http://127.0.0.1:{port}\n")
    app.run(host='0.0.0.0', port=port, debug=True)
