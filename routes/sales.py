from flask import Blueprint, request, jsonify, flash, redirect, render_template, abort, url_for, send_file, session, current_app
from flask_login import login_required, current_user
from models import db, Product, ProductVariant, Sale, SaleDetail, SalePayment, SaleClient, Expense, Retoma, obtener_hora_bogota, PriceApproval, Asesor, Provider, Branch, BranchStock, SupportServiceCatalog, TechnicalService
from decorators import admin_required
from decimal import Decimal
from datetime import datetime, timedelta
from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.utils import secure_filename
import os

sales_bp = Blueprint('sales_bp', __name__)

def obtener_turno_sucursal(branch_id):
    """Verifica si existe un turno de caja abierto en la sucursal para el día de hoy (y cierra automáticamente turnos olvidados de días anteriores)."""
    from routes.arqueo import obtener_turno_abierto
    return obtener_turno_abierto(branch_id)

@sales_bp.route('/nueva', methods=['GET', 'POST'])
@login_required # Importante: Te bloqueará el acceso si no hay current_user logeado (Flask-Login)
def procesar_venta():
    if not current_user.tiene_permiso('punto_pago'):
        flash('Tu perfil no tiene permiso habilitado para acceder al Punto de Pago.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    if request.method == 'GET':
        # Validar turno de caja abierto ÚNICAMENTE si la sucursal es de tipo 'tienda'
        # Las sucursales con tipo == 'bodega' quedan completamente exentas
        user_branch_id = current_user.branch_id if current_user.rol in ['vendedor', 'bodega'] else (session.get('active_branch_id') or 1)
        user_branch = Branch.query.get(user_branch_id)
        es_tienda = bool(user_branch and user_branch.tipo == 'tienda')
        if es_tienda:
            from routes.arqueo import sincronizar_y_validar_turnos
            turno_activo, turno_pendiente_cierre, arqueo_hoy_cerrado = sincronizar_y_validar_turnos(user_branch_id)
            if turno_pendiente_cierre and current_user.rol == 'vendedor':
                f_pend_str = turno_pendiente_cierre.fecha_apertura.strftime('%Y-%m-%d')
                f_pend_hum = turno_pendiente_cierre.fecha_apertura.strftime('%d/%m/%Y')
                flash(f"⚠️ El turno del día {f_pend_hum} en '{user_branch.nombre}' quedó abierto sin Cierre de Caja. Debes realizar primero el cierre de ese día antes de abrir el turno de hoy.", "warning")
                return redirect(url_for('arqueo_bp.nuevo', fecha=f_pend_str))
            if arqueo_hoy_cerrado and current_user.rol == 'vendedor':
                flash(f"🔒 La tienda '{user_branch.nombre}' ya realizó su Cierre de Caja del día de hoy. Solo un Administrador puede reabrir el cierre.", "info")
                return redirect(url_for('arqueo_bp.nuevo', fecha=arqueo_hoy_cerrado.fecha_arqueo.strftime('%Y-%m-%d')))
        else:
            turno_activo = None

        if es_tienda and not turno_activo and current_user.rol == 'vendedor':
            flash(f"Atención: La tienda '{user_branch.nombre}' requiere la Apertura de Caja de tu turno antes de comenzar a registrar ventas.", "warning")
            return redirect(url_for('arqueo_bp.abrir_turno'))

        asesores = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre).all()
        providers = Provider.query.order_by(Provider.nombre).all()
        from models import PaymentCommissionConfig
        comisiones_pago_map = PaymentCommissionConfig.get_config_map()
        return render_template('sales/nueva.html', asesores=asesores, providers=providers, turno_activo=turno_activo, sucursal_actual=user_branch, comisiones_pago_map=comisiones_pago_map)

    """
    Se espera que los datos vengan en el cuerpo de la petición (JSON)
    Ej: {'items': [{ 'product_id': 1, 'cantidad': 2, 'precio_final': 15.50}, ...], 'metodo_pago': 'transferencia'}
    """
    data = request.get_json()
    items = data.get('items', [])
    pagos_data = data.get('pagos', [])  # Nuevo: array de pagos mixtos
    metodo_pago_legacy = data.get('metodo_pago', 'efectivo')  # Retrocompatibilidad
    asesor_id = data.get('asesor_id')
    provider_id = data.get('provider_id')

    if not items:
        return jsonify({'error': 'No se enviaron productos para la venta'}), 400

    # Validación obligatoria de datos del cliente en TODA factura
    cliente_req = data.get('cliente')
    if (
        not isinstance(cliente_req, dict)
        or not (cliente_req.get('nombre') or '').strip()
        or not (cliente_req.get('documento') or '').strip()
        or not (cliente_req.get('telefono') or '').strip()
    ):
        return jsonify({
            'error': 'Los datos del cliente (Cédula/Documento, Nombre Completo y Teléfono) son obligatorios para cualquier factura.'
        }), 400

    # Si no se envían pagos en el nuevo formato, crear uno único con el método legacy
    if not pagos_data:
        pagos_data = [{'metodo_pago': metodo_pago_legacy, 'monto': None}]  # monto=None se llenará con el total

    try:
        # Determinar el método de pago principal (para la columna legacy de retrocompatibilidad)
        if len(pagos_data) == 1:
            metodo_pago_principal = pagos_data[0].get('metodo_pago', 'efectivo')
            if metodo_pago_principal == 'bolt':
                metodo_pago_principal = 'bold'
        else:
            metodo_pago_principal = 'mixto'

        # Manejar Fecha de Venta para registros de fechas anteriores
        fecha_venta_str = data.get('fecha_venta')
        fecha_venta_obj = obtener_hora_bogota()
        if fecha_venta_str:
            try:
                fecha_seleccionada = datetime.strptime(fecha_venta_str, '%Y-%m-%d').date()
                if fecha_seleccionada != fecha_venta_obj.date():
                    # Si no es hoy, combinamos la fecha seleccionada con la hora actual para conservar secuencialidad de hora de registro
                    fecha_venta_obj = datetime.combine(fecha_seleccionada, fecha_venta_obj.time())
            except ValueError:
                pass # Fallback silencioso a la hora actual si el formato falla

        # Validar tipo de venta (Celulares vs General) y evitar mezcla
        tipo_venta_detectado = None
        aprobaciones_remotas_autorizadas = {}
        for item in items:
            es_manual = item.get('es_manual', False)
            es_servicio = bool(item.get('es_servicio', False))
            es_obsequio_chk = item.get('es_obsequio', False)
            precio_venta_final = Decimal(str(item.get('precio_final', '0.00')))
            variant_id = item.get('variant_id')

            if es_manual or es_servicio:
                tipo_item = 'general'
            else:
                prod_id = item.get('product_id')
                producto_check = Product.query.get(prod_id)
                if not producto_check:
                    return jsonify({'error': f"El producto con ID {prod_id} no existe."}), 400

                if not getattr(producto_check, 'activo', True):
                    return jsonify({
                        'error': f"Operación cancelada: El producto '{producto_check.modelo_celular or producto_check.nombre}' se encuentra inactivo/archivado y no puede venderse."
                    }), 400

                if producto_check.soporte_activo:
                    return jsonify({
                        'error': f"Operación cancelada: El equipo '{producto_check.modelo_celular or producto_check.nombre}' (IMEI: {producto_check.imei}) está en SOPORTE TÉCNICO. No puede ser vendido."
                    }), 400

                if producto_check.maneo_activo:
                    return jsonify({
                        'error': f"Operación cancelada: El equipo '{producto_check.modelo_celular or producto_check.nombre}' (IMEI: {producto_check.imei}) está en MANEO ({producto_check.maneo_activo.local_vecino}). No puede ser vendido."
                    }), 400

                if producto_check.cambio_activo:
                    partner_n = producto_check.cambio_activo.partner.nombre if producto_check.cambio_activo.partner else 'Tercero'
                    return jsonify({
                        'error': f"Operación cancelada: El equipo '{producto_check.modelo_celular or producto_check.nombre}' (IMEI: {producto_check.imei}) está en proceso de CAMBIO con {partner_n}. No puede ser vendido."
                    }), 400
                
                # Validar precio mínimo y consultar aprobaciones remotas si es menor
                precio_min_referencia = producto_check.precio_minimo
                if variant_id:
                    var_chk = ProductVariant.query.get(variant_id)
                    if var_chk and var_chk.precio_minimo is not None:
                        precio_min_referencia = var_chk.precio_minimo

                if not es_obsequio_chk and current_user.rol != 'admin' and precio_venta_final < precio_min_referencia:
                    aprobacion = PriceApproval.query.filter_by(
                        vendedor_id=current_user.id,
                        product_id=prod_id,
                        variant_id=variant_id,
                        estado='aprobado'
                    ).filter(PriceApproval.precio_aprobado <= precio_venta_final).first()
                    
                    if not aprobacion:
                        return jsonify({'error': f'El precio de {producto_check.nombre} (${precio_venta_final}) es inferior al mínimo permitido y no tiene aprobación remota válida.'}), 400
                    else:
                        # Registrar autorización y marcar la aprobación como 'completada'
                        aprobaciones_remotas_autorizadas[(prod_id, variant_id)] = Decimal(str(aprobacion.precio_aprobado))
                        aprobacion.estado = 'completada'
                
                tipo_item = 'celulares' if producto_check.tipo_inventario == 'celulares' else 'general'
            
            if tipo_venta_detectado is None:
                tipo_venta_detectado = tipo_item
            elif tipo_item == 'celulares':
                tipo_venta_detectado = 'celulares'
        
        tipo_venta_detectado = tipo_venta_detectado or 'general'

        # Determinar la Sucursal de la Venta (sale_branch_id)
        if current_user.rol in ['vendedor', 'bodega']:
            sale_branch_id = current_user.branch_id
            if not sale_branch_id:
                branch_defecto = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
                sale_branch_id = branch_defecto.id if branch_defecto else 1
        else:
            # Para administradores: usa sucursal activa seleccionada si existe
            active_b = session.get('active_branch_id')
            if active_b:
                sale_branch_id = int(active_b)
            else:
                # "Todas las Sedes (Global)":
                # Detectar automáticamente la sucursal de destino según dónde esté el stock de los productos
                detected_branch_id = None
                for it in items:
                    p_id = it.get('product_id')
                    v_id = it.get('variant_id')
                    cant = int(it.get('cantidad', 1))
                    if p_id:
                        query_bs = BranchStock.query.filter(
                            BranchStock.product_id == p_id,
                            BranchStock.cantidad >= cant
                        )
                        if v_id:
                            query_bs = query_bs.filter(BranchStock.variant_id == v_id)
                        else:
                            query_bs = query_bs.filter(BranchStock.variant_id.is_(None))
                        
                        stocks = query_bs.all()
                        stocks_tienda = [s for s in stocks if s.branch and s.branch.tipo == 'tienda' and s.branch.activa]
                        cands = stocks_tienda if stocks_tienda else [s for s in stocks if s.branch and s.branch.activa]
                        if cands:
                            detected_branch_id = cands[0].branch_id
                            break
                
                if detected_branch_id:
                    sale_branch_id = detected_branch_id
                else:
                    branch_princ = Branch.query.filter((Branch.nombre.ilike('%principal%')) | (Branch.codigo == 'LOC1')).first()
                    if not branch_princ:
                        branch_princ = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
                    sale_branch_id = branch_princ.id if branch_princ else 1

        sale_branch = Branch.query.with_for_update().get(sale_branch_id)
        if not sale_branch:
            return jsonify({'error': 'La sucursal asignada a la venta no existe.'}), 400
        sale_branch_nombre = sale_branch.nombre

        # Validar turno de caja abierto ÚNICAMENTE si la sucursal es de tipo 'tienda'
        # Las bodegas quedan completamente exentas de turnos, bases iniciales y asignación de asesores
        if sale_branch.tipo == 'tienda':
            turno_activo = obtener_turno_sucursal(sale_branch_id)
            if not turno_activo and current_user.rol == 'vendedor':
                return jsonify({'error': f"Caja cerrada: La tienda '{sale_branch_nombre}' requiere un turno de caja abierto hoy para registrar ventas. Debe abrir turno primero."}), 403
        else:
            turno_activo = None

        # Consecutivo por Sede seguro y atómico con with_for_update
        sale_branch.ultimo_consecutivo = (sale_branch.ultimo_consecutivo or 0) + 1
        prefijo_sede = sale_branch.prefijo_factura or 'FAC'
        numero_factura_generado = f"{prefijo_sede}-{sale_branch.ultimo_consecutivo}"

        nueva_venta = Sale(
            vendedor_id=current_user.id,
            asesor_id=asesor_id,
            provider_id=provider_id,
            monto_total=Decimal('0.00'),
            metodo_pago=metodo_pago_principal,
            fecha_venta=fecha_venta_obj,
            tipo_venta=tipo_venta_detectado,
            sucursal=sale_branch_nombre,
            branch_id=sale_branch_id,
            numero_factura=numero_factura_generado,
            shift_id=turno_activo.id if turno_activo else None
        )
        db.session.add(nueva_venta)
        db.session.flush()

        monto_total = Decimal('0.00')
        costo_total_obsequios = Decimal('0.00')
        tiene_obsequio = False

        from services.stock_service import get_or_create_branch_stock, sync_global_product_stock

        for item in items:
            product_id = item.get('product_id')
            variant_id = item.get('variant_id') # Posible variante
            cantidad_vendida = int(item.get('cantidad', 0))
            precio_venta_final = Decimal(str(item.get('precio_final', '0.00')))
            es_manual = item.get('es_manual', False)
            es_servicio = bool(item.get('es_servicio', False))
            es_obsequio = bool(item.get('es_obsequio', False)) or (precio_venta_final == Decimal('0.00'))

            if es_obsequio:
                tiene_obsequio = True
                precio_venta_final = Decimal('0.00')

            if cantidad_vendida <= 0:
                raise ValueError("La cantidad vendida debe ser mayor a 0.")

            if es_servicio:
                nombre_servicio = (item.get('nombre_manual') or item.get('nombre') or 'Servicio Técnico').strip()
                costo_srv = Decimal(str(item.get('costo_unitario', item.get('precio_costo', '0.00')) or '0.00'))
                svc_cat_id = item.get('service_catalog_id')
                tech_svc_id = item.get('technical_service_id')

                if es_obsequio:
                    costo_total_obsequios += (costo_srv * Decimal(str(cantidad_vendida)))

                detalle = SaleDetail(
                    sale_id=nueva_venta.id,
                    product_id=None,
                    variant_id=None,
                    cantidad_vendida=cantidad_vendida,
                    precio_venta_final=precio_venta_final,
                    nombre_manual=nombre_servicio,
                    precio_costo_manual=costo_srv,
                    es_obsequio=es_obsequio,
                    costo_unitario=costo_srv,
                    es_servicio=True,
                    service_catalog_id=int(svc_cat_id) if svc_cat_id else None,
                    technical_service_id=int(tech_svc_id) if tech_svc_id else None
                )
                db.session.add(detalle)
                monto_total += (precio_venta_final * cantidad_vendida)

                if tech_svc_id:
                    tech_ord = TechnicalService.query.get(int(tech_svc_id))
                    if tech_ord:
                        tech_ord.sale_id = nueva_venta.id
                        tech_ord.precio_cliente = precio_venta_final
                        tech_ord.costo_reparacion = costo_srv
                        if not tech_ord.cliente_nombre and (cliente_req.get('nombre') or '').strip():
                            tech_ord.cliente_nombre = (cliente_req.get('nombre') or '').strip()
                        if not tech_ord.cliente_documento and (cliente_req.get('documento') or '').strip():
                            tech_ord.cliente_documento = (cliente_req.get('documento') or '').strip()
                        if not tech_ord.cliente_telefono and (cliente_req.get('telefono') or '').strip():
                            tech_ord.cliente_telefono = (cliente_req.get('telefono') or '').strip()
                        if tech_ord.estado != 'ENTREGADO':
                            tech_ord.estado = 'ENTREGADO'
                            tech_ord.fecha_salida = fecha_venta_obj
                            tech_ord.resolved_by_id = current_user.id
                else:
                    # Registrar automáticamente el servicio facturado desde Caja en Soporte Técnico para mantener trazabilidad completa
                    nuevo_ts = TechnicalService(
                        origen='EXTERNO',
                        branch_id=sale_branch_id,
                        service_catalog_id=int(svc_cat_id) if svc_cat_id else None,
                        sale_id=nueva_venta.id,
                        asesor_id=asesor_id,
                        created_by_id=current_user.id,
                        resolved_by_id=current_user.id,
                        cliente_nombre=(cliente_req.get('nombre') or '').strip(),
                        cliente_documento=(cliente_req.get('documento') or '').strip(),
                        cliente_telefono=(cliente_req.get('telefono') or '').strip(),
                        modelo='Servicio en Caja',
                        motivo_falla=nombre_servicio,
                        tipo_arreglo=nombre_servicio,
                        estado='ENTREGADO',
                        costo_reparacion=costo_srv,
                        precio_cliente=precio_venta_final,
                        fecha_ingreso=fecha_venta_obj,
                        fecha_salida=fecha_venta_obj
                    )
                    db.session.add(nuevo_ts)
                    db.session.flush()
                    detalle.technical_service_id = nuevo_ts.id

            elif es_manual:
                # Producto manual (prestado) — no descuenta stock
                nombre_manual = item.get('nombre_manual', 'Producto Externo')
                precio_costo_manual = Decimal(str(item.get('precio_costo', '0.00')))
                costo_u = precio_costo_manual or Decimal('0.00')

                if es_obsequio:
                    costo_total_obsequios += (costo_u * Decimal(str(cantidad_vendida)))

                detalle = SaleDetail(
                    sale_id=nueva_venta.id,
                    product_id=None,
                    variant_id=None,
                    cantidad_vendida=cantidad_vendida,
                    precio_venta_final=precio_venta_final,
                    nombre_manual=nombre_manual,
                    precio_costo_manual=precio_costo_manual,
                    es_obsequio=es_obsequio,
                    costo_unitario=costo_u
                )
                db.session.add(detalle)
                monto_total += (precio_venta_final * cantidad_vendida)

                # Crear el gasto automático para descontar el ingreso prestado del balance final
                if precio_costo_manual > 0:
                    gasto_externo = Expense(
                        usuario_id=current_user.id,
                        tipo_gasto='Gasto Diario',
                        categoria='Pago Prod. Externo',
                        descripcion=f"Pago por producto manual prestado: {nombre_manual}",
                        monto=(precio_costo_manual * cantidad_vendida),
                        fecha_gasto=fecha_venta_obj,
                        sucursal=sale_branch_nombre,
                        branch_id=sale_branch_id
                    )
                    db.session.add(gasto_externo)
            else:
                # Producto del inventario propio con bloqueo a nivel de sucursal
                producto = Product.query.with_for_update().get(product_id)
                
                if not producto:
                    raise ValueError(f"El producto con ID {product_id} no existe.")
                if not getattr(producto, 'activo', True):
                    raise ValueError(f"El producto '{producto.nombre}' está inactivo/archivado y no puede venderse.")

                # Restricción de categoría: Bloqueo de celulares como obsequio
                if es_obsequio and producto.tipo_inventario == 'celulares':
                    raise ValueError("Restricción de seguridad: Los equipos celulares no pueden entregarse como obsequio.")

                # Bloqueo y validación de stock local en BranchStock
                target_item_branch_id = sale_branch_id
                target_item_branch_nombre = sale_branch_nombre
                branch_stock = get_or_create_branch_stock(target_item_branch_id, producto.id, variant_id, for_update=True)
                
                # Si es un producto externo registrado en caja y no tenía BranchStock inicializado:
                if producto.tipo_inventario == 'externos' and branch_stock.cantidad < cantidad_vendida:
                    branch_stock.cantidad = max(cantidad_vendida, producto.cantidad_stock or 1)
                    sync_global_product_stock(producto.id, variant_id)
                    db.session.flush()
                
                # Si en target_item_branch_id no hay suficiente stock pero el admin está en "Todas las Sedes",
                # buscar automáticamente la sucursal donde sí existe el stock
                if current_user.rol == 'admin' and not session.get('active_branch_id') and branch_stock.cantidad < cantidad_vendida:
                    query_alt = BranchStock.query.filter(
                        BranchStock.product_id == producto.id,
                        BranchStock.cantidad >= cantidad_vendida
                    )
                    if variant_id:
                        query_alt = query_alt.filter(BranchStock.variant_id == variant_id)
                    else:
                        query_alt = query_alt.filter(BranchStock.variant_id.is_(None))
                    
                    alt_bs = query_alt.first()
                    if alt_bs and alt_bs.branch:
                        target_item_branch_id = alt_bs.branch_id
                        target_item_branch_nombre = alt_bs.branch.nombre
                        branch_stock = get_or_create_branch_stock(target_item_branch_id, producto.id, variant_id, for_update=True)
                
                if variant_id:
                    variante = ProductVariant.query.with_for_update().get(variant_id)
                    if not variante:
                        raise ValueError(f"La variante con ID {variant_id} no existe.")
                    
                    if branch_stock.cantidad < cantidad_vendida:
                        raise ValueError(
                            f"Stock insuficiente en la sucursal '{target_item_branch_nombre}' para '{producto.nombre} ({variante.nombre_variante})'. "
                            f"Disponible local: {branch_stock.cantidad}, Solicitado: {cantidad_vendida}."
                        )
                    
                    stock_anterior_local = branch_stock.cantidad
                    branch_stock.cantidad -= cantidad_vendida
                    sync_global_product_stock(producto.id, variant_id)

                    precio_limite_autorizado = variante.precio_costo if current_user.rol == 'admin' else (variante.precio_minimo or producto.precio_minimo)
                    if (producto.id, variant_id) in aprobaciones_remotas_autorizadas:
                        precio_limite_autorizado = aprobaciones_remotas_autorizadas[(producto.id, variant_id)]
                    
                    from models import StockAdjustment
                    ajuste = StockAdjustment(
                        product_id=producto.id,
                        admin_id=current_user.id,
                        branch_id=target_item_branch_id,
                        tipo_movimiento=f"Venta Tienda (Subcat: {variante.nombre_variante}) #{nueva_venta.id}",
                        stock_anterior=stock_anterior_local,
                        stock_nuevo=branch_stock.cantidad
                    )
                    db.session.add(ajuste)
                else:
                    # Si el producto tiene variantes con stock en esta sede o existe homónimo en la sede (ej. combos de obsequio)
                    if branch_stock.cantidad < cantidad_vendida:
                        bs_var = BranchStock.query.filter(
                            BranchStock.branch_id == target_item_branch_id,
                            BranchStock.product_id == producto.id,
                            BranchStock.variant_id.isnot(None),
                            BranchStock.cantidad >= cantidad_vendida
                        ).first()
                        if bs_var:
                            branch_stock = bs_var
                            var_obj = ProductVariant.query.get(bs_var.variant_id)
                            if var_obj and var_obj.cantidad_stock >= cantidad_vendida:
                                var_obj.cantidad_stock -= cantidad_vendida
                        else:
                            from sqlalchemy import func as sql_func
                            homonimo_bs = db.session.query(BranchStock).join(
                                Product, BranchStock.product_id == Product.id
                            ).filter(
                                BranchStock.branch_id == target_item_branch_id,
                                sql_func.lower(sql_func.trim(Product.nombre)) == sql_func.lower(sql_func.trim(producto.nombre)),
                                BranchStock.cantidad >= cantidad_vendida
                            ).first()
                            if homonimo_bs:
                                producto = Product.query.get(homonimo_bs.product_id) or producto
                                branch_stock = homonimo_bs
                            elif producto.cantidad_stock >= cantidad_vendida:
                                branch_stock.cantidad = producto.cantidad_stock

                    if branch_stock.cantidad < cantidad_vendida:
                        raise ValueError(
                            f"Stock insuficiente en la sucursal '{target_item_branch_nombre}' para '{producto.nombre}'. "
                            f"Disponible local: {branch_stock.cantidad}, Solicitado: {cantidad_vendida}."
                        )
                    
                    stock_anterior_local = branch_stock.cantidad
                    branch_stock.cantidad -= cantidad_vendida
                    sync_global_product_stock(producto.id, None)

                    precio_limite_autorizado = producto.precio_costo if current_user.rol == 'admin' else producto.precio_minimo
                    if (producto.id, variant_id) in aprobaciones_remotas_autorizadas:
                        precio_limite_autorizado = aprobaciones_remotas_autorizadas[(producto.id, variant_id)]
                    
                    from models import StockAdjustment
                    ajuste = StockAdjustment(
                        product_id=producto.id,
                        admin_id=current_user.id,
                        branch_id=target_item_branch_id,
                        tipo_movimiento=f"Venta Tienda #{nueva_venta.id}",
                        stock_anterior=stock_anterior_local,
                        stock_nuevo=branch_stock.cantidad
                    )
                    db.session.add(ajuste)

                costo_u = Decimal('0.00')
                if variant_id:
                    variante = ProductVariant.query.with_for_update().get(variant_id)
                    if variante and variante.precio_costo is not None:
                        costo_u = Decimal(str(variante.precio_costo))
                    elif producto and producto.precio_costo is not None:
                        costo_u = Decimal(str(producto.precio_costo))
                else:
                    if producto and producto.precio_costo is not None:
                        costo_u = Decimal(str(producto.precio_costo))

                if es_obsequio:
                    costo_total_obsequios += (costo_u * Decimal(str(cantidad_vendida)))

                if not es_obsequio and precio_venta_final < precio_limite_autorizado:
                    raise ValueError(f"No autorizado: El precio ({precio_venta_final}) del producto '{producto.nombre}' está por debajo del límite permitido ({precio_limite_autorizado}).")

                detalle = SaleDetail(
                    sale_id=nueva_venta.id,
                    product_id=producto.id,
                    variant_id=variant_id,
                    cantidad_vendida=cantidad_vendida,
                    precio_venta_final=precio_venta_final,
                    es_obsequio=es_obsequio,
                    costo_unitario=costo_u
                )
                db.session.add(detalle)
                db.session.flush()
                
                # Facturación automática al proveedor para productos asociados a un proveedor
                if producto.proveedor and producto.tipo_inventario in ['celulares', 'externos']:
                    provider_obj = Provider.query.filter(Provider.nombre.ilike(producto.proveedor.strip())).first()
                    if provider_obj and producto.precio_costo and producto.precio_costo > 0:
                        from models import ProviderInvoice
                        ref_factura = producto.modelo_celular if producto.modelo_celular else producto.nombre
                        if producto.imei:
                            ref_factura = f"{ref_factura} (IMEI: {producto.imei})"
                        # Crear la factura de deuda al proveedor
                        factura_prov = ProviderInvoice(
                            provider_id=provider_obj.id,
                            sale_id=nueva_venta.id,
                            monto_total=(producto.precio_costo * cantidad_vendida),
                            numero_factura=ref_factura,
                            descripcion=f"Venta #{nueva_venta.id}"
                        )
                        db.session.add(factura_prov)
                
                monto_total += (precio_venta_final * cantidad_vendida)

        # Manejar información de Retoma (soporta 1 o múltiples retomas)
        retoma_data_input = data.get('retoma_data')
        retomas_list = []
        if retoma_data_input:
            if isinstance(retoma_data_input, list):
                retomas_list = retoma_data_input
            elif isinstance(retoma_data_input, dict):
                retomas_list = [retoma_data_input]

        monto_retomas_total = Decimal('0.00')
        for r_item in retomas_list:
            v_retoma = Decimal(str(r_item.get('valor_retoma', 0)))
            if v_retoma <= 0:
                raise ValueError("El monto acreditado por cada retoma debe ser mayor a 0.")
            monto_retomas_total += v_retoma

        base_venta = max(Decimal('0.00'), monto_total - monto_retomas_total)

        nueva_venta.tiene_obsequio = tiene_obsequio
        nueva_venta.costo_total_obsequios = costo_total_obsequios

        # Registrar los pagos mixtos en la tabla sale_payments (con soporte de comisión por método de pago)
        from models import PaymentCommissionConfig
        from decimal import ROUND_HALF_UP
        configs_comision = PaymentCommissionConfig.get_config_map()
        total_comision_metodos = Decimal('0.00')
        total_pagos = Decimal('0.00')
        nombres_metodos = {
            'efectivo': 'Efectivo',
            'nequi': 'Nequi',
            'bancolombia': 'Bancolombia',
            'davivienda': 'Davivienda',
            'daviplata': 'Daviplata',
            'bold': 'Bold (Datáfono)',
            'bolt': 'Bold (Datáfono)',
            'addi': 'Addi',
            'sistecredito': 'Sistecrédito',
            'sitecredito': 'Sistecrédito',
            'crediconvenio': 'Crediconvenio',
            'abono_tercero': 'Abono a Terceros / Proveedor'
        }
        for pago_info in pagos_data:
            metodo = pago_info.get('metodo_pago', 'efectivo')
            if metodo == 'bolt':
                metodo = 'bold'
            monto_pago = pago_info.get('monto')
            p_provider_id = pago_info.get('provider_id') or provider_id
            p_comprobante = pago_info.get('comprobante', '').strip() if pago_info.get('comprobante') else None
            aplicar_comision = bool(pago_info.get('aplicar_comision', False))
            cfg_com = configs_comision.get(PaymentCommissionConfig.normalize_codigo(metodo))

            com_pct = Decimal('0.00')
            com_monto = Decimal('0.00')

            if aplicar_comision and cfg_com and cfg_com.get('activo') and Decimal(str(cfg_com.get('porcentaje', 0))) > 0:
                com_pct = Decimal(str(cfg_com['porcentaje']))
                if len(pagos_data) == 1:
                    base_pago = base_venta
                else:
                    base_pago_raw = pago_info.get('base_monto')
                    if base_pago_raw is not None:
                        base_pago = Decimal(str(base_pago_raw))
                    else:
                        base_pago = PaymentCommissionConfig.calcular_base_desde_total(metodo, monto_pago, com_pct)

                com_esperada, total_esperado = PaymentCommissionConfig.calcular_comision(metodo, base_pago, com_pct)
                if monto_pago is None:
                    com_monto = com_esperada
                    monto_pago = total_esperado
                else:
                    monto_pago = Decimal(str(monto_pago))
                    if abs(monto_pago - total_esperado) > Decimal('2'):
                        modo_lbl = f"÷ {com_pct}" if cfg_com.get('modo_calculo') == 'divisor' else f"{com_pct}%"
                        raise ValueError(f"El monto con comisión para '{metodo}' no coincide con la configuración ({modo_lbl}).")
                    com_monto = max(Decimal('0.00'), monto_pago - base_pago)
                total_comision_metodos += com_monto
            else:
                if monto_pago is None:
                    # Si solo hay un pago sin monto explícito, asignar la base completa
                    monto_pago = base_venta
                else:
                    monto_pago = Decimal(str(monto_pago))

            if monto_pago <= 0:
                if base_venta == 0 and total_comision_metodos == 0:
                    continue # Salto el pago si el total a pagar es 0 (ej. cubierto 100% por retoma)
                raise ValueError(f"El monto del pago por '{metodo}' debe ser mayor a 0.")
            
            # Validación obligatoria de comprobante para cualquier método de pago diferente a efectivo
            if metodo not in ['efectivo', 'retoma'] and not p_comprobante:
                nombre_legible = nombres_metodos.get(metodo, metodo.capitalize())
                raise ValueError(f"El método de pago '{nombre_legible}' exige obligatoriamente adjuntar la imagen del comprobante de pago antes de efectuar la venta.")

            # Validación y contabilidad para Método de Pago: Abono a Terceros / Proveedor
            if metodo == 'abono_tercero':
                if not p_provider_id:
                    raise ValueError("El método 'Abono a Terceros / Proveedor' exige obligatoriamente seleccionar el Proveedor destinatario.")
                if not p_comprobante:
                    raise ValueError("El método 'Abono a Terceros / Proveedor' exige obligatoriamente adjuntar el número o foto de soporte/comprobante.")
                
                prov_dest = Provider.query.get(p_provider_id)
                if not prov_dest:
                    raise ValueError(f"El proveedor seleccionado (ID {p_provider_id}) no existe en el sistema.")
                
                from models import ProviderPayment
                nuevo_abono_prov = ProviderPayment(
                    provider_id=prov_dest.id,
                    monto_abonado=monto_pago,
                    metodo_pago='abono_tercero',
                    observacion=f"Abono directo por Venta #{nueva_venta.id}",
                    comprobante=p_comprobante,
                    fecha_pago=fecha_venta_obj
                )
                db.session.add(nuevo_abono_prov)

            pago = SalePayment(
                sale_id=nueva_venta.id,
                metodo_pago=metodo,
                monto=monto_pago,
                provider_id=p_provider_id if metodo == 'abono_tercero' else None,
                comprobante=p_comprobante if metodo != 'efectivo' else None,
                comision_porcentaje=com_pct,
                comision_monto=com_monto
            )
            db.session.add(pago)
            total_pagos += monto_pago

        monto_total = base_venta + total_comision_metodos
        nueva_venta.monto_total = monto_total
        nueva_venta.comision_metodo_pago = total_comision_metodos
        nueva_venta.ingreso_neto_real = max(Decimal('0.00'), monto_total - costo_total_obsequios)

        # Si el total a pagar es 0 (cubierto 100% por retoma) y no hay pagos guardados:
        if monto_total == 0 and not nueva_venta.pagos:
            pago_retoma = SalePayment(
                sale_id=nueva_venta.id,
                metodo_pago='retoma',
                monto=Decimal('0.00')
            )
            db.session.add(pago_retoma)

        # Validar que la suma de pagos cubra el total de la venta
        if abs(total_pagos - monto_total) > Decimal('1'):
            raise ValueError(f"La suma de los pagos (${total_pagos}) no coincide con el total de la venta (${monto_total}). Diferencia: ${monto_total - total_pagos}.")

        # Crear los registros de Retoma si aplican (con validaciones de IMEI único)
        imeis_procesados = set()
        for r_item in retomas_list:
            modelo_val = r_item.get('modelo', '').strip()
            imei1_val = r_item.get('imei1', '').strip()
            v_retoma = Decimal(str(r_item.get('valor_retoma', 0)))

            if not modelo_val or not imei1_val:
                raise ValueError("El modelo y el IMEI 1 son obligatorios para cada retoma.")

            if imei1_val in imeis_procesados:
                raise ValueError(f"El IMEI '{imei1_val}' está repetido en la lista de retomas de esta factura.")
            imeis_procesados.add(imei1_val)

            # 1. Verificar si hay una retoma PENDIENTE por evaluar con el mismo IMEI
            retoma_pendiente = Retoma.query.filter_by(imei1=imei1_val, estado='en_evaluacion').first()
            if retoma_pendiente:
                raise ValueError(f"El IMEI 1 '{imei1_val}' ya se encuentra registrado en la retoma #{retoma_pendiente.id} (pendiente en cuarentena).")

            # 2. Verificar si el IMEI pertenece a un celular actualmente disponible en stock
            producto_activo = Product.query.filter(
                ((Product.imei == imei1_val) | (Product.imei2 == imei1_val)),
                Product.cantidad_stock > 0
            ).first()
            if producto_activo:
                raise ValueError(f"El IMEI '{imei1_val}' pertenece a un equipo disponible en el inventario activo ({producto_activo.nombre}).")

            from routes.retomas import _calcular_hash_contrato
            cliente_req_pos = data.get('cliente') if isinstance(data.get('cliente'), dict) else {}
            v_nombre = (r_item.get('vendedor_nombre') or cliente_req_pos.get('nombre') or 'Cliente').strip()
            v_doc = (r_item.get('vendedor_documento') or cliente_req_pos.get('documento') or '').strip() or None
            v_tel = (r_item.get('vendedor_telefono') or cliente_req_pos.get('telefono') or '').strip() or None
            v_dir = (r_item.get('direccion') or cliente_req_pos.get('direccion') or '').strip() or None
            v_email = (r_item.get('correo') or cliente_req_pos.get('email') or '').strip() or None
            imei_verif = bool(r_item.get('imei_verificado'))

            retoma_registro = Retoma(
                sale_id=nueva_venta.id,
                branch_id=sale_branch_id,
                modelo=modelo_val,
                marca=r_item.get('marca', '').strip(),
                proveedor=v_nombre,
                valor_retoma=v_retoma,
                imei1=imei1_val,
                imei2=r_item.get('imei2', '').strip(),
                serial=(r_item.get('serial') or '').strip() or None,
                color=r_item.get('color', '').strip(),
                bateria=r_item.get('bateria', '').strip(),
                memoria=r_item.get('memoria', '').strip(),
                modalidad_pago=(r_item.get('modalidad_pago') or 'Retoma / Parte de pago').strip(),
                observaciones=r_item.get('observaciones', '').strip(),
                vendedor_nombre=v_nombre,
                vendedor_tipo_doc=(r_item.get('vendedor_tipo_doc') or 'CC').strip(),
                vendedor_documento=v_doc,
                vendedor_telefono=v_tel,
                lugar_expedicion_doc=(r_item.get('lugar_expedicion_doc') or '').strip() or None,
                direccion=v_dir,
                correo=v_email,
                imei_verificado=imei_verif,
                fecha_consulta_imei=obtener_hora_bogota() if imei_verif else None,
                evidencia_imei_path=(r_item.get('evidencia_imei_path') or '').strip() or None,
                cedula_frente_path=(r_item.get('cedula_frente_path') or '').strip() or None,
                cedula_reverso_path=(r_item.get('cedula_reverso_path') or '').strip() or None,
                firma_vendedor=(r_item.get('firma_vendedor') or '').strip() or None,
                vendedor_id=current_user.id,
                asesor_retoma_id=asesor_id
            )
            db.session.add(retoma_registro)
            db.session.flush()
            retoma_registro.contrato_hash_sha256 = _calcular_hash_contrato(retoma_registro)

        cliente_data = data.get('cliente')
        if cliente_data and isinstance(cliente_data, dict) and (cliente_data.get('nombre') or '').strip():
            cliente = SaleClient(
                sale_id=nueva_venta.id,
                nombre=(cliente_data.get('nombre') or 'Cliente Mostrador').strip(),
                documento=(cliente_data.get('documento') or 'N/A').strip() or 'N/A',
                telefono=(cliente_data.get('telefono') or 'N/A').strip() or 'N/A',
                email=cliente_data.get('email', '').strip() if cliente_data.get('email') else None,
                direccion=cliente_data.get('direccion', '').strip() if cliente_data.get('direccion') else None
            )
            db.session.add(cliente)

        db.session.commit()
        
        return jsonify({
            'success': True, 
            'message': 'Venta registrada e inventario descontado con éxito.',
            'sale_id': nueva_venta.id,
            'numero_factura': nueva_venta.numero_factura,
            'total': str(monto_total)
        }), 201

    except ValueError as val_err:
        db.session.rollback()
        return jsonify({'error': str(val_err)}), 400
        
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error procesando venta: {str(e)}", exc_info=True)
        return jsonify({'error': f'Error en el servidor al procesar la venta: {str(e)}'}), 500

# Endpoint API asíncrono para el escáner del Punto de Venta
@sales_bp.route('/api/producto/<path:sku>', methods=['GET'])
@login_required
def api_buscar_producto(sku):
    producto = Product.query.filter(
        Product.tipo_inventario.in_(['tienda', 'celulares', 'externos']),
        or_(
            Product.sku == sku,
            Product.imei == sku,
            Product.imei2 == sku
        )
    ).first()
    auto_select_variant = None
    
    if not producto:
        # Búsqueda por IMEI en variantes de celulares
        variante = ProductVariant.query.join(Product).filter(
            Product.tipo_inventario == 'celulares',
            Product.activo == True,
            ProductVariant.nombre_variante.like(f"%{sku}%")
        ).first()
        
        if variante:
            producto = variante.producto
            auto_select_variant = variante.id
        else:
            return jsonify({'error': 'Código SKU o IMEI no encontrado en el sistema'}), 404

    if not getattr(producto, 'activo', True):
        return jsonify({
            'error': f"El equipo/producto '{producto.modelo_celular or producto.nombre}' se encuentra inactivo/archivado y no está disponible en el POS."
        }), 400

    # Validación Estricta: Celulares en Soporte Técnico o Maneo no se pueden facturar en caja
    if producto.soporte_activo:
        tec_nom = producto.soporte_activo.technician.nombre if producto.soporte_activo.technician else 'en revisión'
        return jsonify({
            'error': f"El celular '{producto.modelo_celular or producto.nombre}' (IMEI: {producto.imei}) se encuentra actualmente en SOPORTE TÉCNICO ({producto.soporte_activo.tipo_arreglo} con {tec_nom}). No está disponible para facturar."
        }), 400

    if producto.maneo_activo:
        return jsonify({
            'error': f"El celular '{producto.modelo_celular or producto.nombre}' (IMEI: {producto.imei}) se encuentra prestado a '{producto.maneo_activo.local_vecino}' (Maneo). No está disponible para facturar."
        }), 400

    if producto.cambio_activo:
        partner_n = producto.cambio_activo.partner.nombre if producto.cambio_activo.partner else 'Tercero'
        return jsonify({
            'error': f"El celular '{producto.modelo_celular or producto.nombre}' (IMEI: {producto.imei}) se encuentra en proceso de CAMBIO con {partner_n}. No está disponible para facturar."
        }), 400
        
    # Determinar sucursal para consulta de stock
    active_b_id = current_user.branch_id if current_user.rol in ['vendedor', 'bodega'] else session.get('active_branch_id')
    
    if active_b_id:
        from services.stock_service import get_or_create_branch_stock
        stock_prod_local = get_or_create_branch_stock(int(active_b_id), producto.id, None).cantidad
        variantes_data = []
        for v in producto.variantes:
            v_stock_local = get_or_create_branch_stock(int(active_b_id), producto.id, v.id).cantidad
            variantes_data.append({
                "id": v.id,
                "nombre": v.nombre_variante,
                "stock": v_stock_local,
                "precio_minimo": float(v.precio_minimo or producto.precio_minimo),
                "precio_limite": float(v.precio_costo or producto.precio_costo) if current_user.rol == 'admin' else float(v.precio_minimo or producto.precio_minimo),
                "precio_sugerido": float(v.precio_sugerido or producto.precio_sugerido)
            })
        stock_disponible = stock_prod_local if not producto.variantes else sum(vd['stock'] for vd in variantes_data)
    else:
        stock_disponible = producto.total_stock
        variantes_data = [
            {
                "id": v.id,
                "nombre": v.nombre_variante,
                "stock": v.cantidad_stock,
                "precio_minimo": float(v.precio_minimo or producto.precio_minimo),
                "precio_limite": float(v.precio_costo or producto.precio_costo) if current_user.rol == 'admin' else float(v.precio_minimo or producto.precio_minimo),
                "precio_sugerido": float(v.precio_sugerido or producto.precio_sugerido)
            }
            for v in producto.variantes
        ]

    return jsonify({
        'id': producto.id,
        'nombre': producto.nombre,
        'sku': producto.sku,
        'tipo_inventario': producto.tipo_inventario,
        'cantidad_stock': stock_disponible,
        'precio_minimo': float(producto.precio_minimo),
        'precio_limite': float(producto.precio_costo) if current_user.rol == 'admin' else float(producto.precio_minimo),
        'precio_sugerido': float(producto.precio_sugerido),
        'imei': producto.imei,
        'imei2': producto.imei2,
        'variantes': variantes_data,
        'auto_select_variant': auto_select_variant
    })

@sales_bp.route('/upload_comprobante_abono', methods=['POST'])
@login_required
def upload_comprobante_abono():
    """Sube la imagen del comprobante de un pago por abono a terceros."""
    if 'comprobante_file' not in request.files:
        return jsonify({'success': False, 'error': 'No se seleccionó ningún archivo de imagen.'}), 400
    file = request.files['comprobante_file']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Archivo no válido.'}), 400

    allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.pdf'}
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in allowed_exts:
        return jsonify({'success': False, 'error': 'Formato no permitido. Solo imágenes (.jpg, .jpeg, .png, .webp) o PDF.'}), 400

    upload_folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'comprobantes_abonos')
    os.makedirs(upload_folder, exist_ok=True)

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    clean_name = secure_filename(file.filename)
    filename = f"abono_{timestamp}_{clean_name}"
    file_path = os.path.join(upload_folder, filename)
    file.save(file_path)

    # Retornar identificador o ruta relativa accesible
    relative_path = f"uploads/comprobantes_abonos/{filename}"
    return jsonify({
        'success': True,
        'filename': filename,
        'relative_path': relative_path,
        'url': f"/static/{relative_path}"
    })

# Ruta para la Impresión del formato de Factura/Recibo POS y Garantía Multisede (accesible para enlace enviado al cliente)
@sales_bp.route('/recibo/<int:sale_id>', methods=['GET'])
def imprimir_ticket(sale_id):
    from services.public_links import generar_token_documento

    # Regla: Retorna 404 si alguien ingresa un ID falso
    venta = Sale.query.get_or_404(sale_id)
    formato = request.args.get('format', 'factura')
    public_token = generar_token_documento('sale', venta.id)
    public_url = url_for(
        'sales_bp.imprimir_ticket',
        sale_id=venta.id,
        format=('ticket' if formato == 'ticket' else None),
        t=public_token,
        _external=True
    )
    if formato == 'ticket':
        return render_template('sales/ticket.html', venta=venta, public_url=public_url, public_token=public_token)
    return render_template('sales/factura_impresion.html', venta=venta, public_url=public_url, public_token=public_token)

@sales_bp.route('/factura/<int:sale_id>', methods=['GET'])
def imprimir_factura(sale_id):
    from services.public_links import generar_token_documento

    venta = Sale.query.get_or_404(sale_id)
    public_token = generar_token_documento('sale', venta.id)
    public_url = url_for('sales_bp.imprimir_factura', sale_id=venta.id, t=public_token, _external=True)
    return render_template('sales/factura_impresion.html', venta=venta, public_url=public_url, public_token=public_token)


@sales_bp.route('/recibo/<int:sale_id>/pdf', methods=['GET'])
def descargar_factura_pdf(sale_id):
    """Genera el comprobante tamaño Carta directamente en PDF (100% compatible con Mac/Windows/iOS)."""
    import io
    from flask import send_file
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    from reportlab.lib.units import mm

    venta = Sale.query.get_or_404(sale_id)
    sede = venta.branch
    razon_social = (sede.nombre_comercial if (sede and sede.nombre_comercial) else (sede.nombre if sede else 'PHONE STORE DC')).upper()

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    w, h = letter
    y = h - 18 * mm

    c.setFont('Helvetica-Bold', 14)
    c.drawString(16 * mm, y, razon_social)
    c.setFont('Helvetica-Bold', 12)
    c.drawRightString(w - 16 * mm, y, f"FACTURA / REMISION {venta.numero_factura or f'#{venta.id}'}")
    y -= 5 * mm
    c.setFont('Helvetica', 8.5)
    c.drawString(16 * mm, y, "TECNOLOGIA, CELULARES Y ACCESORIOS")
    c.drawRightString(w - 16 * mm, y, f"Fecha: {venta.fecha_venta.strftime('%d/%m/%Y %I:%M %p') if venta.fecha_venta else ''}")
    y -= 4.5 * mm
    if sede and sede.nit:
        c.drawString(16 * mm, y, f"NIT / CC: {sede.nit}")
        y -= 4.2 * mm
    if sede and sede.direccion:
        c.drawString(16 * mm, y, f"Dir: {sede.direccion}  Tel: {sede.telefono or ''}")
    c.drawRightString(w - 16 * mm, y, f"Sede: {sede.nombre if sede else (venta.sucursal or 'Principal')}")
    y -= 4 * mm
    c.line(16 * mm, y, w - 16 * mm, y)
    y -= 7 * mm

    c.setFont('Helvetica-Bold', 9)
    c.drawString(16 * mm, y, "DATOS DEL CLIENTE")
    c.drawString(w / 2 + 5 * mm, y, "RESPONSABLES DE ATENCION")
    y -= 4.5 * mm
    c.setFont('Helvetica', 8.5)
    cli_nom = venta.cliente.nombre if venta.cliente else 'Consumidor Final'
    cli_doc = venta.cliente.documento if venta.cliente else 'N/A'
    cli_tel = venta.cliente.telefono if venta.cliente else 'N/A'
    c.drawString(16 * mm, y, f"Cliente: {cli_nom}")
    c.drawString(w / 2 + 5 * mm, y, f"Cajero: {venta.vendedor.nombre if venta.vendedor else 'Tienda'}")
    y -= 4.2 * mm
    c.drawString(16 * mm, y, f"CC / NIT: {cli_doc}  |  Tel: {cli_tel}")
    asesor_txt = venta.asesor.nombre if venta.asesor else 'Mostrador'
    c.drawString(w / 2 + 5 * mm, y, f"Asesor: {asesor_txt}")
    y -= 7 * mm

    c.setFont('Helvetica-Bold', 8.5)
    c.line(16 * mm, y + 3 * mm, w - 16 * mm, y + 3 * mm)
    c.drawString(16 * mm, y, "CANT")
    c.drawString(30 * mm, y, "DESCRIPCION / IMEI")
    c.drawRightString(w - 42 * mm, y, "UNITARIO")
    c.drawRightString(w - 16 * mm, y, "IMPORTE")
    y -= 2.5 * mm
    c.line(16 * mm, y, w - 16 * mm, y)
    y -= 5 * mm

    c.setFont('Helvetica', 8.5)
    for det in venta.detalles:
        prod_nom = det.producto.nombre if det.producto else (det.nombre_manual or 'Producto')
        cant = det.cantidad_vendida or 1
        unit_val = float(det.precio_venta_final or 0)
        imp_val = unit_val * cant
        c.setFont('Helvetica-Bold', 8.5)
        c.drawString(18 * mm, y, str(cant))
        c.drawString(30 * mm, y, prod_nom[:68])
        c.setFont('Helvetica', 8.5)
        c.drawRightString(w - 42 * mm, y, f"${unit_val:,.0f}".replace(',', '.'))
        c.drawRightString(w - 16 * mm, y, f"${imp_val:,.0f}".replace(',', '.'))
        y -= 4.2 * mm
        if det.producto and det.producto.imei:
            c.setFont('Helvetica', 7.5)
            c.drawString(30 * mm, y, f"IMEI: {det.producto.imei}" + (f" | IMEI2: {det.producto.imei2}" if det.producto.imei2 else ""))
            y -= 4.2 * mm
            c.setFont('Helvetica', 8.5)

    y -= 3 * mm
    c.line(16 * mm, y, w - 16 * mm, y)
    y -= 6 * mm
    total_val = float(venta.monto_total or 0)
    c.setFont('Helvetica-Bold', 11)
    c.drawRightString(w - 16 * mm, y, f"TOTAL A PAGAR: ${total_val:,.0f} COP".replace(',', '.'))
    y -= 10 * mm

    c.setFont('Helvetica-Bold', 8)
    c.drawString(16 * mm, y, "CERTIFICADO Y TERMINOS DE GARANTIA LEGAL (LEY 1480 DE 2011)")
    y -= 4 * mm
    c.setFont('Helvetica', 7.5)
    garantia_txt = (
        "Equipos nuevos: Garantia legal de 1 ano. Equipos de exhibicion o seminuevos: Garantia de 8 meses. "
        "La remocion, rotura o alteracion de los sellos/stickers de seguridad de la tienda anula de manera inmediata e irrevocable la garantia. "
        "La garantia NO cubre: danos ocasionados por golpes, caidas, fisuras, humedad, inmersion en liquidos, polvo, manipulacion indebida, "
        "pantallas rotas/manchadas/con lineas verticales o display despegado, sobrecargas electricas, ni software modificado (jailbreak, root o instalaciones no autorizadas). "
        "Para radicacion es indispensable la presentacion de este documento. Diagnostico en 2 a 3 dias habiles; reposicion o reparacion conforme a la Ley 1480 de 2011 (Estatuto del Consumidor)."
    )
    import textwrap
    for linea in textwrap.wrap(garantia_txt, width=108):
        c.drawString(16 * mm, y, linea)
        y -= 3.6 * mm

    y -= 18 * mm
    c.line(22 * mm, y, 88 * mm, y)
    c.line(w - 88 * mm, y, w - 22 * mm, y)
    y -= 4 * mm
    c.setFont('Helvetica', 8)
    c.drawCentredString(55 * mm, y, f"Entregado por: {venta.vendedor.nombre if venta.vendedor else 'Tienda'}")
    c.drawCentredString(w - 55 * mm, y, "Recibido a conformidad (Firma y Cedula)")

    c.showPage()
    c.save()
    buf.seek(0)
    num_fac = (venta.numero_factura or f"FAC-{venta.id}").replace(' ', '_')
    return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name=f"Factura_{num_fac}.pdf")

# Endpoint Historial de Ventas (Administradores, Coordinadores y perfiles con permiso historial_ventas)
@sales_bp.route('/historial', methods=['GET'])
@login_required
def historial():
    if not current_user.tiene_permiso('historial_ventas'):
        abort(403)
    # Calcular el valor exacto de 'HOY' en Bogotá
    page = request.args.get('page', 1, type=int)
    hoy_bogota = obtener_hora_bogota().strftime('%Y-%m-%d')
    
    # Si existen los args, los usa, de lo contrario colapsa a HOY por defecto
    fecha_inicio = request.args.get('fecha_inicio', hoy_bogota)
    fecha_fin = request.args.get('fecha_fin', hoy_bogota)
    filtro_metodo = (request.args.get('metodo_pago') or '').strip().lower()
    filtro_retoma = (request.args.get('con_retoma') or '').strip().lower()
    
    # Optimización: eager loading (evita N+1 con joinedload / selectinload)
    query = Sale.query.options(
        joinedload(Sale.vendedor),
        joinedload(Sale.cliente),
        joinedload(Sale.branch),
        joinedload(Sale.pagos),
        selectinload(Sale.retomas_asociadas)
    )

    if current_user.rol == 'vendedor' and current_user.branch_id:
        query = query.filter(Sale.branch_id == current_user.branch_id)
    elif current_user.rol in ['admin', 'coordinador'] and session.get('active_branch_id'):
        query = query.filter(Sale.branch_id == int(session['active_branch_id']))
    
    # Motor de búsqueda por Rango Restricto
    if fecha_inicio:
        inicio_dt = datetime.strptime(fecha_inicio, '%Y-%m-%d')
        query = query.filter(Sale.fecha_venta >= inicio_dt)
        
    if fecha_fin:
        fin_dt = datetime.strptime(fecha_fin, '%Y-%m-%d')
        # Sumar 1 día matemáticamente para incluir los registros hasta las 23:59:59 del último día
        query = query.filter(Sale.fecha_venta < fin_dt + timedelta(days=1))

    if filtro_metodo:
        if filtro_metodo == 'con_retoma':
            query = query.filter(Sale.retomas_asociadas.any())
        elif filtro_metodo == 'mixto':
            query = query.filter(Sale.metodo_pago == 'mixto')
        elif filtro_metodo == 'bold':
            query = query.outerjoin(SalePayment).filter(
                or_(
                    Sale.metodo_pago.in_(['bold', 'bolt', 'tarjeta_credito']),
                    SalePayment.metodo_pago.in_(['bold', 'bolt', 'tarjeta_credito'])
                )
            ).distinct()
        elif filtro_metodo == 'sistecredito':
            query = query.outerjoin(SalePayment).filter(
                or_(
                    Sale.metodo_pago.in_(['sistecredito', 'sitecredito']),
                    SalePayment.metodo_pago.in_(['sistecredito', 'sitecredito'])
                )
            ).distinct()
        else:
            query = query.outerjoin(SalePayment).filter(
                or_(
                    Sale.metodo_pago == filtro_metodo,
                    SalePayment.metodo_pago == filtro_metodo
                )
            ).distinct()

    if filtro_retoma in ('1', 'si', 'true', 'con_retoma'):
        query = query.filter(Sale.retomas_asociadas.any())
        
    # Todas las ventas para cálculo de totales
    todas_las_ventas = query.order_by(Sale.fecha_venta.desc()).all()
    
    # Paginación a 30 registros por página
    paginacion = query.order_by(Sale.fecha_venta.desc()).paginate(page=page, per_page=30, error_out=False)
    ventas = paginacion.items
    
    # Cargar sucursales activas
    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).all()

    # Configuración de Métodos de Pago con Estructura Enriquecida por Sede
    METODOS_CONFIG = [
        ('efectivo', 'Efectivo', '#059669', '#ecfdf5', 'fa-solid fa-money-bills'),
        ('nequi', 'Nequi', '#9333ea', '#faf5ff', 'fa-solid fa-mobile-screen-button'),
        ('bancolombia', 'Bancolombia', '#ea580c', '#fff7ed', 'fa-solid fa-building-columns'),
        ('davivienda', 'Davivienda', '#dc2626', '#fef2f2', 'fa-solid fa-building-columns'),
        ('daviplata', 'Daviplata', '#e11d48', '#fff1f2', 'fa-solid fa-mobile-retro'),
        ('bold', 'Bold (Datáfono)', '#0d9488', '#f0fdfa', 'fa-solid fa-bolt'),
        ('addi', 'Addi', '#7c3aed', '#f5f3ff', 'fa-solid fa-bag-shopping'),
        ('sistecredito', 'Sistecrédito', '#2563eb', '#eff6ff', 'fa-solid fa-id-card'),
        ('crediconvenio', 'Crediconvenio', '#0891b2', '#ecfeff', 'fa-solid fa-file-contract'),
    ]

    # Configuración de Comisiones por Método (desde módulo Comisiones y Plazos)
    from models import PaymentCommissionConfig
    comisiones_cfg_rows = PaymentCommissionConfig.query.order_by(
        PaymentCommissionConfig.orden.asc(), PaymentCommissionConfig.id.asc()
    ).all()
    COMISION_STYLES = {
        'bold': ('#0d9488', '#f0fdfa', 'fa-solid fa-credit-card'),
        'crediconvenio': ('#0891b2', '#ecfeff', 'fa-solid fa-file-contract'),
        'addi': ('#7c3aed', '#f5f3ff', 'fa-solid fa-bag-shopping'),
        'sistecredito': ('#2563eb', '#eff6ff', 'fa-solid fa-id-card'),
    }

    def _crear_estructura_comisiones():
        mapa = {}
        for cfg in comisiones_cfg_rows:
            col, bg, ico = COMISION_STYLES.get(cfg.codigo, ('#6366f1', '#eef2ff', 'fa-solid fa-percent'))
            mapa[cfg.codigo] = {
                'clave': cfg.codigo,
                'nombre': cfg.nombre,
                'porcentaje': float(cfg.porcentaje_comision or 0),
                'color': col,
                'bg_subtle': bg,
                'icono': ico,
                'total': Decimal('0'),
                'conteo': 0
            }
        return mapa

    # Estructura por SUCURSAL con tarjetas de pago totalmente independientes por cada local
    desglose_sucursales = {}
    for b in sucursales_activas:
        desglose_sucursales[b.nombre] = {
            'nombre': b.nombre,
            'id': b.id,
            'total_recaudado': Decimal('0'),
            'total_ventas_netas': Decimal('0'),
            'total_comisiones': Decimal('0'),
            'total_operaciones': 0,
            'metodos': {
                m_key: {
                    'clave': m_key,
                    'nombre': m_nombre,
                    'color': m_color,
                    'bg_subtle': m_bg,
                    'icono': m_icono,
                    'total': Decimal('0'),
                    'conteo': 0
                }
                for m_key, m_nombre, m_color, m_bg, m_icono in METODOS_CONFIG
            },
            'comisiones': _crear_estructura_comisiones()
        }

    desglose_metodos = {}
    for m_key, m_nombre, m_color, m_bg, m_icono in METODOS_CONFIG:
        desglose_metodos[m_key] = {
            'clave': m_key,
            'nombre': m_nombre,
            'color': m_color,
            'bg_subtle': m_bg,
            'icono': m_icono,
            'total': Decimal('0'),
            'sucursales': {b.nombre: Decimal('0') for b in sucursales_activas}
        }

    # Auditar y cruzar sumatorios de métricas de pago
    # Sistema híbrido: usa SalePayment si existe, caso contrario cae al metodo_pago legacy
    total_efectivo = Decimal('0')
    total_nequi = Decimal('0')
    total_bancolombia = Decimal('0')
    total_davivienda = Decimal('0')
    total_daviplata = Decimal('0')
    total_bold = Decimal('0')
    total_addi = Decimal('0')
    total_sistecredito = Decimal('0')
    total_crediconvenio = Decimal('0')
    total_abono_tercero = Decimal('0')
    total_otros = Decimal('0')
    total_retomas = Decimal('0')
    total_comisiones_periodo = Decimal('0')
    total_mixto = 0  # Contador de ventas con pago mixto

    def registrar_pago_metodo(metodo_raw, monto, branch_nom, comision_monto=Decimal('0')):
        nonlocal total_efectivo, total_nequi, total_bancolombia, total_davivienda
        nonlocal total_daviplata, total_bold, total_addi, total_sistecredito, total_crediconvenio
        nonlocal total_abono_tercero, total_retomas, total_otros, total_comisiones_periodo

        monto_bruto = Decimal(str(monto or 0))
        com_dec = max(Decimal('0'), Decimal(str(comision_monto or 0)))
        monto_dec = max(Decimal('0'), monto_bruto - com_dec)
        m = (metodo_raw or '').lower().strip()
        m_key = None

        if m == 'efectivo':
            total_efectivo += monto_dec
            m_key = 'efectivo'
        elif m == 'nequi':
            total_nequi += monto_dec
            m_key = 'nequi'
        elif m == 'bancolombia':
            total_bancolombia += monto_dec
            m_key = 'bancolombia'
        elif m == 'davivienda':
            total_davivienda += monto_dec
            m_key = 'davivienda'
        elif m == 'daviplata':
            total_daviplata += monto_dec
            m_key = 'daviplata'
        elif m in ['bold', 'bolt', 'tarjeta_credito']:
            total_bold += monto_dec
            m_key = 'bold'
        elif m == 'addi':
            total_addi += monto_dec
            m_key = 'addi'
        elif m in ['sistecredito', 'sitecredito']:
            total_sistecredito += monto_dec
            m_key = 'sistecredito'
        elif m == 'crediconvenio':
            total_crediconvenio += monto_dec
            m_key = 'crediconvenio'
        elif m == 'abono_tercero':
            total_abono_tercero += monto_dec
        elif m == 'retoma':
            total_retomas += monto_dec
        else:
            total_otros += monto_dec

        # Registro en desglose por sucursal
        if branch_nom not in desglose_sucursales:
            desglose_sucursales[branch_nom] = {
                'nombre': branch_nom,
                'id': None,
                'total_recaudado': Decimal('0'),
                'total_ventas_netas': Decimal('0'),
                'total_comisiones': Decimal('0'),
                'total_operaciones': 0,
                'metodos': {
                    k: {
                        'clave': k,
                        'nombre': nom,
                        'color': col,
                        'bg_subtle': bg,
                        'icono': ico,
                        'total': Decimal('0'),
                        'conteo': 0
                    }
                    for k, nom, col, bg, ico in METODOS_CONFIG
                },
                'comisiones': _crear_estructura_comisiones()
            }

        desglose_sucursales[branch_nom]['total_recaudado'] += monto_dec
        desglose_sucursales[branch_nom]['total_ventas_netas'] += monto_dec
        desglose_sucursales[branch_nom]['total_comisiones'] += com_dec
        total_comisiones_periodo += com_dec

        if m_key and m_key in desglose_sucursales[branch_nom]['metodos']:
            desglose_sucursales[branch_nom]['metodos'][m_key]['total'] += monto_dec
            desglose_sucursales[branch_nom]['metodos'][m_key]['conteo'] += 1

        if com_dec > 0:
            com_key = PaymentCommissionConfig.normalize_codigo(m)
            if com_key not in desglose_sucursales[branch_nom]['comisiones']:
                col, bg, ico = COMISION_STYLES.get(com_key, ('#6366f1', '#eef2ff', 'fa-solid fa-percent'))
                desglose_sucursales[branch_nom]['comisiones'][com_key] = {
                    'clave': com_key,
                    'nombre': com_key.capitalize(),
                    'porcentaje': 0.0,
                    'color': col,
                    'bg_subtle': bg,
                    'icono': ico,
                    'total': Decimal('0'),
                    'conteo': 0
                }
            desglose_sucursales[branch_nom]['comisiones'][com_key]['total'] += com_dec
            desglose_sucursales[branch_nom]['comisiones'][com_key]['conteo'] += 1

        if m_key and m_key in desglose_metodos:
            desglose_metodos[m_key]['total'] += monto_dec
            if branch_nom not in desglose_metodos[m_key]['sucursales']:
                desglose_metodos[m_key]['sucursales'][branch_nom] = Decimal('0')
            desglose_metodos[m_key]['sucursales'][branch_nom] += monto_dec

    for v in todas_las_ventas:
        b_nom = v.branch.nombre if v.branch else (v.sucursal or 'Principal')
        if b_nom in desglose_sucursales:
            desglose_sucursales[b_nom]['total_operaciones'] += 1
        elif b_nom:
            desglose_sucursales[b_nom] = {
                'nombre': b_nom,
                'id': v.branch_id,
                'total_recaudado': Decimal('0'),
                'total_ventas_netas': Decimal('0'),
                'total_comisiones': Decimal('0'),
                'total_operaciones': 1,
                'metodos': {
                    k: {
                        'clave': k,
                        'nombre': nom,
                        'color': col,
                        'bg_subtle': bg,
                        'icono': ico,
                        'total': Decimal('0'),
                        'conteo': 0
                    }
                    for k, nom, col, bg, ico in METODOS_CONFIG
                },
                'comisiones': _crear_estructura_comisiones()
            }

        if v.pagos:  # Pagos nuevos con tabla sale_payments
            for pago in v.pagos:
                registrar_pago_metodo(pago.metodo_pago, pago.monto, b_nom, comision_monto=Decimal(str(getattr(pago, 'comision_monto', 0) or 0)))
            if len(v.pagos) > 1:
                total_mixto += 1
        else:  # Retrocompatibilidad con ventas antiguas sin SalePayment
            registrar_pago_metodo(v.metodo_pago, v.monto_total, b_nom, comision_monto=Decimal(str(getattr(v, 'comision_metodo_pago', 0) or 0)))

    # Gran total de ventas del periodo consultado
    gran_total_periodo = sum(s['total_recaudado'] for s in desglose_sucursales.values())

    # Filtrar solo sucursales que tengan ventas en el período consultado (si no tiene ventas no se muestra)
    desglose_sucursales = {
        k: v for k, v in desglose_sucursales.items() if v['total_recaudado'] > 0
    }

    # Ordenar sucursales por total recaudado descendente
    desglose_sucursales = dict(sorted(desglose_sucursales.items(), key=lambda item: item[1]['total_recaudado'], reverse=True))

    # Calcular porcentajes y listas ordenadas por sucursal
    for m_key, m_info in desglose_metodos.items():
        tot = m_info['total']
        lista_sucursales = []
        for s_nom, s_monto in m_info['sucursales'].items():
            pct = round(float(s_monto / tot * 100), 1) if tot > 0 else 0
            lista_sucursales.append({
                'nombre': s_nom,
                'monto': s_monto,
                'porcentaje': pct
            })
        lista_sucursales.sort(key=lambda x: x['monto'], reverse=True)
        m_info['lista_sucursales'] = lista_sucursales
        m_info['tiene_ventas'] = tot > 0

    # Envío al Engine de HTML
    return render_template('sales/historial.html', 
                           ventas=ventas, 
                           paginacion=paginacion,
                           desglose_sucursales=desglose_sucursales,
                           gran_total_periodo=gran_total_periodo,
                           desglose_metodos=desglose_metodos,
                           sucursales_activas=sucursales_activas,
                           total_efectivo=total_efectivo,
                           total_nequi=total_nequi,
                           total_bancolombia=total_bancolombia,
                           total_davivienda=total_davivienda,
                           total_daviplata=total_daviplata,
                           total_bold=total_bold,
                           total_tarjeta_credito=total_bold,
                           total_addi=total_addi,
                           total_sistecredito=total_sistecredito,
                           total_sitecredito=total_sistecredito,
                           total_crediconvenio=total_crediconvenio,
                           total_comisiones_periodo=total_comisiones_periodo,
                           total_abono_tercero=total_abono_tercero,
                           total_otros=total_otros,
                           total_mixto=total_mixto,
                           fecha_inicio=fecha_inicio,
                           fecha_fin=fecha_fin,
                           filtro_metodo=filtro_metodo,
                           filtro_retoma=filtro_retoma)


@sales_bp.route('/exportar-excel', methods=['GET'])
@login_required
@admin_required
def exportar_excel():
    import io
    import pandas as pd
    from decimal import Decimal
    from datetime import datetime, timedelta

    hoy_bogota = obtener_hora_bogota().strftime('%Y-%m-%d')
    fecha_inicio = request.args.get('fecha_inicio', hoy_bogota)
    fecha_fin = request.args.get('fecha_fin', hoy_bogota)

    query = Sale.query.options(
        joinedload(Sale.vendedor),
        joinedload(Sale.asesor),
        joinedload(Sale.detalles).joinedload(SaleDetail.producto),
        joinedload(Sale.detalles).joinedload(SaleDetail.variante),
        joinedload(Sale.pagos),
        joinedload(Sale.retomas_asociadas)
    )

    if fecha_inicio:
        inicio_dt = datetime.strptime(fecha_inicio, '%Y-%m-%d')
        query = query.filter(Sale.fecha_venta >= inicio_dt)

    if fecha_fin:
        fin_dt = datetime.strptime(fecha_fin, '%Y-%m-%d')
        query = query.filter(Sale.fecha_venta < fin_dt + timedelta(days=1))

    ventas = query.order_by(Sale.fecha_venta.asc()).all()

    filas = []
    for v in ventas:
        ticket_str = f"#{v.id:05d}"
        fecha_str = v.fecha_venta.strftime('%Y-%m-%d %H:%M') if v.fecha_venta else ''
        vendedor_str = v.vendedor.nombre if v.vendedor else 'N/A'
        asesor_str = v.asesor.nombre if v.asesor else 'N/A'
        sucursal_str = v.sucursal or 'PRINCIPAL'
        metodo_pago_str = v.metodo_pago_display
        retomas_valor_total = sum(Decimal(str(r.valor_retoma or 0)) for r in v.retomas_asociadas)
        retomas_info_str = ", ".join(f"{r.modelo} (IMEI: {r.imei1})" for r in v.retomas_asociadas) if v.retomas_asociadas else ""
        
        # Detalle de vía de pago clarificado si incluye retoma
        if retomas_valor_total > 0 and 'retoma' not in metodo_pago_str.lower():
            if float(v.monto_total or 0) > 0:
                metodo_pago_str = f"{metodo_pago_str} + Retoma"
            else:
                metodo_pago_str = "Retoma (100%)"

        if not v.detalles:
            filas.append({
                'Ticket': ticket_str,
                'Fecha': fecha_str,
                'Vendedor': vendedor_str,
                'Asesor': asesor_str,
                'Sucursal': sucursal_str,
                'Producto / Artículo': 'Venta sin detalle específico',
                'Cant.': 1,
                'Costo Unitario ($)': 0.0,
                'Costo Total ($)': 0.0,
                'Precio Venta Unitario ($)': float(v.monto_total or 0),
                'Precio Venta Total ($)': float(v.monto_total or 0),
                'Utilidad Bruta ($)': float(v.monto_total or 0),
                'Margen (%)': 100.0,
                'Vía de Pago': metodo_pago_str,
                'Valor Retoma ($)': float(retomas_valor_total),
                'Equipo(s) Recibido en Retoma': retomas_info_str
            })
            continue

        for idx, d in enumerate(v.detalles):
            cant = d.cantidad_vendida or 1
            precio_venta_u = Decimal(str(d.precio_venta_final or 0))
            precio_venta_tot = precio_venta_u * cant

            # Determinar nombre del producto y costo
            if d.nombre_manual:
                prod_nombre = f"{d.nombre_manual} (Externo/Manual)"
                costo_u = Decimal(str(d.precio_costo_manual or 0))
            elif d.variant_id:
                vari = d.variante
                prod = d.producto or (vari.producto if vari else None)
                p_nombre = prod.nombre if prod else 'Producto'
                v_nombre = vari.nombre_variante if vari else ''
                prod_nombre = f"{p_nombre} [{v_nombre}]"
                costo_u = Decimal(str((vari.precio_costo if (vari and vari.precio_costo is not None) else (prod.precio_costo if prod else 0)) or 0))
            elif d.product_id:
                prod = d.producto
                if prod:
                    if prod.imei:
                        prod_nombre = f"{prod.nombre} (IMEI: {prod.imei})"
                    else:
                        prod_nombre = prod.nombre
                    costo_u = Decimal(str(prod.precio_costo or 0))
                else:
                    prod_nombre = f"Producto ID {d.product_id}"
                    costo_u = Decimal('0.00')
            else:
                prod_nombre = 'Artículo sin identificar'
                costo_u = Decimal('0.00')

            costo_tot = costo_u * cant
            utilidad_bruta = precio_venta_tot - costo_tot
            margen_pct = round(float((utilidad_bruta / precio_venta_tot * 100)), 1) if precio_venta_tot > 0 else 0.0

            # Si el ticket tiene varios productos, asignar el valor de la retoma solo a la primera fila
            # para evitar que una suma general de la columna en Excel duplique el valor de las retomas
            val_retoma_fila = float(retomas_valor_total) if idx == 0 else 0.0
            detalle_retoma_fila = retomas_info_str if idx == 0 else (f"(Retoma incluida en {ticket_str})" if retomas_info_str else "")

            filas.append({
                'Ticket': ticket_str,
                'Fecha': fecha_str,
                'Vendedor': vendedor_str,
                'Asesor': asesor_str,
                'Sucursal': sucursal_str,
                'Producto / Artículo': prod_nombre,
                'Cant.': cant,
                'Costo Unitario ($)': float(costo_u),
                'Costo Total ($)': float(costo_tot),
                'Precio Venta Unitario ($)': float(precio_venta_u),
                'Precio Venta Total ($)': float(precio_venta_tot),
                'Utilidad Bruta ($)': float(utilidad_bruta),
                'Margen (%)': margen_pct,
                'Vía de Pago': metodo_pago_str,
                'Valor Retoma ($)': val_retoma_fila,
                'Equipo(s) Recibido en Retoma': detalle_retoma_fila
            })

    df = pd.DataFrame(filas)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Reporte_Ventas_Costos')
        ws = writer.sheets['Reporte_Ventas_Costos']
        # Ajustar ancho de columnas
        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = col[0].column_letter
            ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    output.seek(0)
    filename = f"Reporte_Ventas_Costos_{fecha_inicio}_al_{fecha_fin}.xlsx"
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=filename
    )


# Endpoint Visor de Ventas del Día para Cajeros (Solo lectura, se resetea cada día)
@sales_bp.route('/ventas_hoy', methods=['GET'])
@login_required
def ventas_hoy():
    # Obtener la fecha de hoy
    hoy_bogota = obtener_hora_bogota().date()
    # Para la consulta requerimos abarcar desde las 00:00:00 hasta las 23:59:59
    inicio_dt = datetime.combine(hoy_bogota, datetime.min.time())
    fin_dt = datetime.combine(hoy_bogota, datetime.max.time())
    
    # Consultar todas las ventas de este día (sin importar si es admin o vendedor)
    query = Sale.query.options(joinedload(Sale.vendedor)).filter(
        Sale.fecha_venta >= inicio_dt,
        Sale.fecha_venta <= fin_dt
    )
    
    # Si no es admin, solo ve sus propias ventas
    if current_user.rol != 'admin':
        query = query.filter(Sale.vendedor_id == current_user.id)
        
    ventas = query.order_by(Sale.fecha_venta.desc()).all()
    
    # Acumuladores de las ventas de hoy
    total_efectivo = Decimal('0')
    total_transferencias = Decimal('0')
    total_mixto = 0
    
    for v in ventas:
        if v.pagos:
            for pago in v.pagos:
                monto_neto_p = max(Decimal('0'), Decimal(str(pago.monto or 0)) - Decimal(str(getattr(pago, 'comision_monto', 0) or 0)))
                if pago.metodo_pago == 'efectivo':
                    total_efectivo += monto_neto_p
                else: 
                    total_transferencias += monto_neto_p
            if len(v.pagos) > 1:
                total_mixto += 1
        else:
            monto_neto_v = max(Decimal('0'), Decimal(str(v.monto_total or 0)) - Decimal(str(getattr(v, 'comision_metodo_pago', 0) or 0)))
            if v.metodo_pago == 'efectivo':
                total_efectivo += monto_neto_v
            else:
                total_transferencias += monto_neto_v
                
    return render_template('sales/ventas_hoy.html',
                           ventas=ventas,
                           total_efectivo=total_efectivo,
                           total_transferencias=total_transferencias,
                           total_mixto=total_mixto,
                           hoy=hoy_bogota.strftime('%Y-%m-%d'))


# Endpoint para Anular/Eliminar Venta Histórica
@sales_bp.route('/eliminar/<int:sale_id>', methods=['POST'])
@login_required
@admin_required
def eliminar_venta(sale_id):
    # Validación estricta de Token Secreto de Administrador para anulación de ventas
    token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
    token_recibido = request.form.get('token_secreto', '').strip()

    if not token_recibido or token_recibido != token_esperado:
        flash('⚠️ Token secreto / código de confirmación incorrecto o no suministrado. Anulación de venta rechazada por seguridad.', 'danger')
        return redirect(url_for('sales_bp.historial'))

    venta = Sale.query.get_or_404(sale_id)
    folio_venta = venta.numero_factura or f"FAC-{venta.id}"

    try:
        from models import StockAdjustment, Branch, ProviderInvoice, ProviderPayment, AuditLog
        from services.stock_service import get_or_create_branch_stock, sync_global_product_stock

        # 1. Validar Retomas asociadas antes de modificar inventario/BD
        if hasattr(venta, 'retomas_asociadas') and venta.retomas_asociadas:
            for retoma in venta.retomas_asociadas:
                if retoma.estado == 'aprobado':
                    raise ValueError("No se puede anular la venta porque tiene una retoma asociada que ya fue aprobada e ingresada al inventario.")

        # 2. Localizar deudas de proveedores generadas por esta venta (equipos externos / celulares de proveedor)
        candidatos_prov_inv = ProviderInvoice.query.filter(
            or_(
                ProviderInvoice.sale_id == venta.id,
                ProviderInvoice.descripcion.ilike(f"%#{venta.id}%")
            )
        ).all()
        facturas_prov_venta = [
            inv for inv in candidatos_prov_inv
            if inv.sale_id == venta.id or (inv.sale_id is None and inv.sale_id_detected == venta.id)
        ]

        imeis_venta = {
            (d.producto.imei or '').strip().lower()
            for d in venta.detalles
            if d.producto and d.producto.imei
        }
        token_abono_venta = f"venta #{venta.id}".lower()
        folio_lower = (venta.numero_factura or '').strip().lower()

        # Bloquear anulación si existen abonos directos en la venta hacia proveedor (abono_tercero)
        abonos_directos_venta = [
            p for p in (venta.pagos or [])
            if (p.metodo_pago or '').strip().lower() == 'abono_tercero' and p.provider_id
        ]
        if abonos_directos_venta:
            raise ValueError(
                f"No se puede anular la venta {folio_venta} porque tiene un abono/pago directo registrado al proveedor; "
                f"primero reverse el pago en el módulo de Proveedores."
            )

        # Verificar por cada proveedor afectado si su deuda ya tiene abonos/pagos asociados
        facturas_por_prov = {}
        for fp in facturas_prov_venta:
            facturas_por_prov.setdefault(fp.provider_id, []).append(fp)

        for prov_id, invs_prov in facturas_por_prov.items():
            prov_obj = Provider.query.get(prov_id)
            if not prov_obj:
                continue

            pagos_prov = ProviderPayment.query.filter_by(provider_id=prov_id).all()
            if not pagos_prov:
                continue

            refs_inv = {
                (fp.numero_factura or '').strip().lower()
                for fp in invs_prov
                if fp.numero_factura and len(fp.numero_factura.strip()) >= 4
            }

            # 2a. Detectar si algún abono menciona explícitamente esta venta, factura o IMEI
            for pay in pagos_prov:
                obs_low = (pay.observacion or '').lower()
                menciona_venta = (
                    token_abono_venta in obs_low
                    or (folio_lower and folio_lower in obs_low)
                    or any(im in obs_low for im in imeis_venta if im)
                    or any(rf in obs_low for rf in refs_inv if rf)
                )
                if menciona_venta:
                    raise ValueError(
                        f"No se puede anular la venta {folio_venta} porque la deuda del proveedor '{prov_obj.nombre}' "
                        f"ya tiene abonos registrados; primero reverse el pago en Proveedores."
                    )

            # 2b. Detectar si al reversar la deuda el proveedor quedaría con más abonos que facturación (abono ya aplicado)
            monto_invs_venta = sum((Decimal(str(fp.monto_total or 0)) for fp in invs_prov), Decimal('0.00'))
            costo_directo_venta = Decimal('0.00')
            if venta.provider_id == prov_id:
                for d in venta.detalles:
                    if d.producto and d.producto.precio_costo:
                        costo_directo_venta += Decimal(str(d.producto.precio_costo)) * Decimal(str(d.cantidad_vendida or 1))

            total_fact_sin_venta = Decimal(str(prov_obj.total_facturado or 0)) - monto_invs_venta - costo_directo_venta
            total_abonado_prov = Decimal(str(prov_obj.total_abonado or 0))
            if total_fact_sin_venta < total_abonado_prov:
                raise ValueError(
                    f"No se puede anular la venta {folio_venta} porque la deuda del proveedor '{prov_obj.nombre}' "
                    f"ya tiene abonos registrados (${float(total_abonado_prov):,.0f}); primero reverse el pago en Proveedores."
                )

        # 3. Revertir Stock multi-sede (BranchStock + sincronización global)
        def _resolver_branch_reversion(product_id):
            ajuste_orig = StockAdjustment.query.filter(
                StockAdjustment.product_id == product_id,
                StockAdjustment.tipo_movimiento.ilike(f"%#{venta.id}%"),
                StockAdjustment.branch_id.isnot(None)
            ).order_by(StockAdjustment.id.desc()).first()
            if ajuste_orig and ajuste_orig.branch_id:
                return ajuste_orig.branch_id
            if venta.branch_id:
                return venta.branch_id
            if venta.sucursal:
                b_match = Branch.query.filter(Branch.nombre.ilike(venta.sucursal.strip())).first()
                if b_match:
                    return b_match.id
            b_def = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
            return b_def.id if b_def else 1

        for detalle in venta.detalles:
            if not detalle.product_id:
                continue
            producto = Product.query.with_for_update().get(detalle.product_id)
            if not producto:
                continue

            target_branch_id = _resolver_branch_reversion(producto.id)
            bs = get_or_create_branch_stock(target_branch_id, producto.id, detalle.variant_id, for_update=True)
            stock_anterior_local = bs.cantidad or 0
            bs.cantidad = stock_anterior_local + detalle.cantidad_vendida
            sync_global_product_stock(producto.id, detalle.variant_id)

            tipo_mov = f"Anulación Venta #{venta.id}"
            if detalle.variant_id:
                variante = ProductVariant.query.get(detalle.variant_id)
                if variante:
                    tipo_mov = f"Anulación Venta #{venta.id} (Subcat: {variante.nombre_variante})"

            db.session.add(StockAdjustment(
                product_id=producto.id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento=tipo_mov,
                stock_anterior=stock_anterior_local,
                stock_nuevo=bs.cantidad
            ))
                    
        # 4. Eliminar Retomas asociadas pendientes
        if hasattr(venta, 'retomas_asociadas') and venta.retomas_asociadas:
            for retoma in venta.retomas_asociadas:
                db.session.delete(retoma)

        # 5. Reversar automáticamente las deudas de proveedores sin abonos asociadas a esta venta
        total_deudas_reversadas = Decimal('0.00')
        conteo_deudas_reversadas = 0
        for fp in facturas_prov_venta:
            prov_nom = fp.provider.nombre if fp.provider else f"Proveedor #{fp.provider_id}"
            monto_inv = Decimal(str(fp.monto_total or 0))
            ref_inv = fp.numero_factura or f"Factura #{fp.id}"
            total_deudas_reversadas += monto_inv
            conteo_deudas_reversadas += 1

            AuditLog.registrar(
                action='REVERSION_DEUDA_PROVEEDOR',
                user_id=current_user.id,
                motivo=(
                    f"Reversión automática de deuda a proveedor '{prov_nom}' por ${float(monto_inv):,.2f} ({ref_inv}) "
                    f"como consecuencia de la anulación de la venta {folio_venta}."
                ),
                target_id=fp.provider_id,
                target_type='PROVIDER',
                detalles=f"ProviderInvoice #{fp.id} eliminada al anular venta {folio_venta} (ID #{venta.id})."
            )
            db.session.delete(fp)

        # 6. Registrar anulación en AuditLog y eliminar Venta y Detalles (Cascada)
        motivo_anulacion = request.form.get('motivo_anulacion', 'Cancelación y reversión de inventario por decisión administrativa')
        monto_anulado = float(venta.monto_total or 0)
        extra_deuda_msg = (
            f" · Reversadas {conteo_deudas_reversadas} deuda(s) de proveedor por ${float(total_deudas_reversadas):,.2f}"
            if conteo_deudas_reversadas > 0 else ""
        )
        
        AuditLog.registrar(
            action='CANCELACION_VENTA',
            user_id=current_user.id,
            motivo=f'Anulación total de Factura {folio_venta} (#{sale_id}) por ${monto_anulado:,.2f}{extra_deuda_msg}. Motivo: {motivo_anulacion}',
            target_id=sale_id,
            target_type='SALE'
        )

        db.session.delete(venta)
        db.session.commit()
        if conteo_deudas_reversadas > 0:
            flash(
                f'Venta {folio_venta} anulada, stock devuelto y {conteo_deudas_reversadas} deuda(s) a proveedor '
                f'(${float(total_deudas_reversadas):,.0f}) reversada(s) automáticamente.'.replace(',', '.'),
                'success'
            )
        else:
            flash('Venta anulada y stock devuelto exitosamente.', 'success')
        
    except ValueError as ve:
        db.session.rollback()
        flash(str(ve), 'warning')
    except Exception:
        db.session.rollback()
        flash('Ocurrió un error al anular la venta.', 'danger')
        
    return redirect(url_for('sales_bp.historial'))

# Endpoint Catálogo Masivo de Celulares Multi-Sede
@sales_bp.route('/catalogo', methods=['GET'])
@login_required 
def catalogo():
    from models import Maneo, TechnicalService, DeviceExchange
    from sqlalchemy.orm import selectinload

    query_str = request.args.get('q', '').strip()
    referencia_filtro = request.args.get('referencia', '').strip()
    branch_param_raw = request.args.get('branch_id', '').strip()
    if branch_param_raw in ('', 'all', '0'):
        branch_filtro = None
    elif branch_param_raw.isdigit():
        branch_filtro = int(branch_param_raw)
    else:
        branch_filtro = None
    estado_filtro = request.args.get('estado', 'todos').strip() # 'todos', 'disponible', 'maneo', 'soporte', 'cambio'
    page = request.args.get('page', 1, type=int)
    per_page = 24
    
    # 1. Base query: Celulares disponibles o en procesos operativos (incluye reingresos por retoma)
    base_query = Product.query.options(
        selectinload(Product.branch_stocks).joinedload(BranchStock.branch),
        selectinload(Product.maneos),
        selectinload(Product.servicios_tecnicos).joinedload(TechnicalService.technician),
        selectinload(Product.cambios_salida).joinedload(DeviceExchange.partner)
    ).filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True
    )

    # 2. Filtro por Estado Operativo
    if estado_filtro == 'disponible':
        base_query = base_query.filter(
            Product.cantidad_stock > 0,
            ~Product.maneos.any(Maneo.estado == 'PENDIENTE'),
            ~Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])),
            ~Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE')
        )
    elif estado_filtro == 'maneo':
        base_query = base_query.filter(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado_filtro == 'soporte':
        base_query = base_query.filter(Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])))
    elif estado_filtro == 'cambio':
        base_query = base_query.filter(Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE'))
    else:
        # 'todos': Disponibles para venta O en procesos operativos temporales (Maneo, Soporte o Cambio)
        base_query = base_query.filter(
            or_(
                Product.cantidad_stock > 0,
                Product.maneos.any(Maneo.estado == 'PENDIENTE'),
                Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])),
                Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE')
            )
        )

    # 3. Filtro por Referencia / Modelo exacto o seleccionado
    if referencia_filtro:
        base_query = base_query.filter(Product.modelo_celular == referencia_filtro)

    # 4. Filtro por Sucursal / Bodega
    if branch_filtro:
        base_query = base_query.join(
            BranchStock,
            (BranchStock.product_id == Product.id) & (BranchStock.branch_id == branch_filtro)
        ).filter(BranchStock.cantidad > 0)

    # 5. Búsqueda por texto (Marca, Modelo, IMEI, Color, Capacidad)
    if query_str:
        search_term = f"%{query_str}%"
        base_query = base_query.filter(
            or_(
                Product.nombre.ilike(search_term),
                Product.modelo_celular.ilike(search_term),
                Product.marca.ilike(search_term),
                Product.imei.ilike(search_term),
                Product.imei2.ilike(search_term),
                Product.color.ilike(search_term),
                Product.memoria.ilike(search_term)
            )
        )

    # 6. Lista de todas las referencias de celulares disponibles para el dropdown
    referencias_disponibles_raw = db.session.query(Product.modelo_celular).filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True,
        Product.modelo_celular != None,
        Product.modelo_celular != '',
        or_(
            Product.cantidad_stock > 0,
            Product.maneos.any(Maneo.estado == 'PENDIENTE'),
            Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])),
            Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE')
        )
    ).distinct().order_by(Product.modelo_celular.asc()).all()
    referencias_disponibles = [r[0] for r in referencias_disponibles_raw if r[0]]

    # 7. Lista de sucursales activas (Bodegas y Tiendas)
    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()

    # Paginación
    paginacion = base_query.order_by(Product.modelo_celular.asc(), Product.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    # Mapeo de ubicación física detallada para cada equipo
    celulares_con_info = []
    for c in paginacion.items:
        ubicacion = None
        for bs in c.branch_stocks:
            if bs.cantidad > 0 and bs.branch:
                ubicacion = {
                    'id': bs.branch.id,
                    'nombre': bs.branch.nombre,
                    'codigo': bs.branch.codigo,
                    'tipo': bs.branch.tipo
                }
                break
        
        # Estado operativo prioritario
        estado_op = 'DISPONIBLE'
        estado_label = 'Disponible para Venta'
        estado_badge = 'success'
        estado_detalle = ''
        
        if c.soporte_activo:
            estado_op = 'SOPORTE'
            estado_label = 'En Soporte Técnico'
            estado_badge = 'danger'
            tecnico_nom = c.soporte_activo.technician.nombre if c.soporte_activo.technician else 'Taller'
            estado_detalle = f"{tecnico_nom} ({c.soporte_activo.tipo_arreglo or 'Revisión'})"
        elif c.maneo_activo:
            estado_op = 'MANEO'
            estado_label = 'En Maneo / Préstamo'
            estado_badge = 'warning'
            estado_detalle = f"Prestado a: {c.maneo_activo.local_receptor or 'Local'}"
        elif c.cambio_activo:
            estado_op = 'CAMBIO'
            estado_label = 'En Trámite de Cambio'
            estado_badge = 'info'
            partner_nom = c.cambio_activo.partner.nombre if c.cambio_activo.partner else 'Aliado'
            estado_detalle = f"Aliado: {partner_nom}"

        celulares_con_info.append({
            'producto': c,
            'ubicacion': ubicacion,
            'estado_op': estado_op,
            'estado_label': estado_label,
            'estado_badge': estado_badge,
            'estado_detalle': estado_detalle
        })

    # Conteo rápido de KPIs del catálogo
    total_catalogo = base_query.count()
    from models import ReferenceImage
    ref_images_map = {r.modelo_celular: r.imagen for r in ReferenceImage.query.all()}

    user_branch_id = current_user.branch_id if current_user.rol in ['vendedor', 'bodega'] else session.get('active_branch_id')
    user_branch_id = int(user_branch_id) if user_branch_id else None

    return render_template(
        'sales/catalogo.html',
        celulares_con_info=celulares_con_info,
        paginacion=paginacion,
        q=query_str,
        referencia_filtro=referencia_filtro,
        referencias_disponibles=referencias_disponibles,
        branch_filtro=branch_filtro,
        sucursales_activas=sucursales_activas,
        estado_filtro=estado_filtro,
        total_catalogo=total_catalogo,
        ref_images_map=ref_images_map,
        user_branch_id=user_branch_id
    )

@sales_bp.route('/caja_visual', methods=['GET'])
@login_required
def caja_visual():
    if not current_user.tiene_permiso('punto_pago'):
        flash('Tu perfil no tiene permiso habilitado para acceder al Punto de Pago.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    from models import obtener_hora_bogota
    hoy_bogota = obtener_hora_bogota()
    
    # Determinar si hay una sucursal específica activa
    active_b_id = current_user.branch_id if current_user.rol in ['vendedor', 'bodega'] else session.get('active_branch_id')
    
    if active_b_id:
        user_branch_id = int(active_b_id)
        sucursal_obj = Branch.query.get(user_branch_id)
    else:
        user_branch_id = None
        sucursal_obj = None

    es_tienda = bool(sucursal_obj and sucursal_obj.tipo == 'tienda')
    if es_tienda and user_branch_id:
        from routes.arqueo import sincronizar_y_validar_turnos
        turno_activo, turno_pendiente_cierre, arqueo_hoy_cerrado = sincronizar_y_validar_turnos(user_branch_id)
        if turno_pendiente_cierre:
            f_pend_str = turno_pendiente_cierre.fecha_apertura.strftime('%Y-%m-%d')
            f_pend_hum = turno_pendiente_cierre.fecha_apertura.strftime('%d/%m/%Y')
            if current_user.rol == 'vendedor':
                flash(f"⚠️ El turno del día {f_pend_hum} en '{sucursal_obj.nombre}' quedó abierto sin Cierre de Caja. Debes realizar primero el cierre de ese día antes de abrir el turno de hoy.", "warning")
                return redirect(url_for('arqueo_bp.nuevo', fecha=f_pend_str))
            else:
                flash(f"⚠️ Aviso Admin: La tienda '{sucursal_obj.nombre}' tiene el turno del {f_pend_hum} pendiente de Cierre de Caja (Arqueo).", "warning")
        if arqueo_hoy_cerrado and current_user.rol == 'vendedor':
            flash(f"🔒 La tienda '{sucursal_obj.nombre}' ya realizó su Cierre de Caja del día de hoy ({arqueo_hoy_cerrado.fecha_arqueo.strftime('%d/%m/%Y')}). Solo un Administrador puede reabrir el cierre.", "info")
            return redirect(url_for('arqueo_bp.nuevo', fecha=arqueo_hoy_cerrado.fecha_arqueo.strftime('%Y-%m-%d')))
    else:
        turno_activo = None

    # Exigencia de apertura de caja y asesores aplica ÚNICAMENTE a sucursales de tipo 'tienda'
    if es_tienda and not turno_activo and current_user.rol == 'vendedor':
        flash(f"Debes abrir turno de caja antes de realizar ventas en la tienda '{sucursal_obj.nombre}'.", "warning")
        return redirect(url_for('arqueo_bp.abrir_turno'))

    from sqlalchemy.orm import selectinload, joinedload
    candidatos = Product.query.options(
        selectinload(Product.variantes)
    ).filter(
        Product.tipo_inventario.in_(['tienda', 'celulares']),
        Product.activo == True
    ).order_by(Product.nombre.asc()).all()

    productos = []

    if user_branch_id:
        # 1 sola consulta por lote para obtener todo el BranchStock de esta sede (evita 800+ consultas N+1)
        bs_rows = BranchStock.query.filter(
            BranchStock.branch_id == user_branch_id,
            BranchStock.cantidad > 0
        ).all()
        bs_map = {(b.product_id, b.variant_id): (b.cantidad or 0) for b in bs_rows}

        for p in candidatos:
            if p.variantes:
                stock_total_local = 0
                for v in p.variantes:
                    v.stock_local = bs_map.get((p.id, v.id), 0)
                    stock_total_local += v.stock_local
                p.stock_local = stock_total_local
                if stock_total_local > 0:
                    productos.append(p)
            else:
                p.stock_local = bs_map.get((p.id, None), 0)
                if p.stock_local > 0:
                    productos.append(p)
    else:
        # Modo Admin "Todas las Sedes (Global)": 1 sola consulta por lote de BranchStock con cantidad > 0
        bs_all_rows = BranchStock.query.options(
            joinedload(BranchStock.branch)
        ).filter(
            BranchStock.cantidad > 0
        ).all()
        sedes_por_prod = {}
        for b_row in bs_all_rows:
            if b_row.branch:
                sedes_por_prod.setdefault(b_row.product_id, set()).add(b_row.branch.nombre)

        for p in candidatos:
            t_stock = sum((v.cantidad_stock or 0) for v in p.variantes) if p.variantes else (p.cantidad_stock or 0)
            if t_stock > 0:
                p.stock_local = t_stock
                sedes_unicas = list(sedes_por_prod.get(p.id, set()))
                if len(sedes_unicas) == 1:
                    p.sede_nombre = sedes_unicas[0]
                elif len(sedes_unicas) > 1:
                    p.sede_nombre = "Múltiples Sedes"
                else:
                    p.sede_nombre = None

                if p.variantes:
                    for v in p.variantes:
                        v.stock_local = v.cantidad_stock
                productos.append(p)
    
    asesores = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre).all()
    providers = Provider.query.order_by(Provider.nombre).all()
    from models import GiftCombo
    combos_obsequio = GiftCombo.query.filter_by(activo=True).all()
    from models import ReferenceImage
    ref_images_map = {r.modelo_celular: r.imagen for r in ReferenceImage.query.all()}
    servicios_catalogo = SupportServiceCatalog.query.filter_by(activo=True).order_by(SupportServiceCatalog.nombre.asc()).all()

    prefill_support_orders = []
    support_ids_raw = []
    support_id_single = request.args.get('support_id', type=int)
    if support_id_single:
        support_ids_raw.append(support_id_single)
    support_ids_str = request.args.get('support_ids', '', type=str)
    for part in support_ids_str.split(','):
        part = part.strip()
        if part.isdigit():
            sid = int(part)
            if sid not in support_ids_raw:
                support_ids_raw.append(sid)

    for sid in support_ids_raw:
        ts_ord = TechnicalService.query.get(sid)
        if ts_ord and not ts_ord.sale_id:
            equipo_desc = f"{ts_ord.marca or ''} {ts_ord.modelo or ''}".strip()
            nombre_srv = f"Servicio Técnico: {ts_ord.tipo_arreglo}"
            if equipo_desc:
                nombre_srv += f" - {equipo_desc}"
            if ts_ord.imei:
                nombre_srv += f" (IMEI: {ts_ord.imei})"
            prefill_support_orders.append({
                'technical_service_id': ts_ord.id,
                'service_catalog_id': ts_ord.service_catalog_id,
                'nombre': nombre_srv,
                'precio_final': float(ts_ord.precio_cliente or 0),
                'costo_unitario': float(ts_ord.costo_reparacion or 0),
                'cliente_nombre': ts_ord.cliente_nombre or (ts_ord.garantia.cliente_nombre_display if ts_ord.garantia else ''),
                'cliente_documento': ts_ord.cliente_documento or (ts_ord.garantia.cliente_documento_display if ts_ord.garantia else ''),
                'cliente_telefono': ts_ord.cliente_telefono or (ts_ord.garantia.cliente_telefono_display if ts_ord.garantia else '')
            })

    if len(prefill_support_orders) > 1:
        ref_ord = prefill_support_orders[0]
        ref_doc = (ref_ord.get('cliente_documento') or '').strip().lower()
        ref_nom = (ref_ord.get('cliente_nombre') or '').strip().lower()
        ref_tel = (ref_ord.get('cliente_telefono') or '').strip().replace(' ', '').replace('-', '')
        for ord_chk in prefill_support_orders[1:]:
            o_doc = (ord_chk.get('cliente_documento') or '').strip().lower()
            o_nom = (ord_chk.get('cliente_nombre') or '').strip().lower()
            o_tel = (ord_chk.get('cliente_telefono') or '').strip().replace(' ', '').replace('-', '')
            if (not ref_nom and not ref_doc) or (not o_nom and not o_doc):
                flash('Solo puedes juntar en una factura órdenes de Soporte Técnico que tengan un cliente asociado.', 'warning')
                return redirect(url_for('support_bp.index'))
            if ref_doc and o_doc:
                mismo = (ref_doc == o_doc)
            elif ref_nom and o_nom and ref_nom == o_nom:
                mismo = (ref_tel == o_tel) if (ref_tel and o_tel) else True
            else:
                mismo = False
            if not mismo:
                flash('Solo puedes juntar en una sola factura órdenes de Soporte Técnico que pertenezcan al mismo cliente.', 'warning')
                return redirect(url_for('support_bp.index'))

    prefill_support_order = None
    if prefill_support_orders:
        merged_cli = dict(prefill_support_orders[0])
        for o in prefill_support_orders:
            if not merged_cli.get('cliente_nombre') and o.get('cliente_nombre'):
                merged_cli['cliente_nombre'] = o['cliente_nombre']
            if not merged_cli.get('cliente_documento') and o.get('cliente_documento'):
                merged_cli['cliente_documento'] = o['cliente_documento']
            if not merged_cli.get('cliente_telefono') and o.get('cliente_telefono'):
                merged_cli['cliente_telefono'] = o['cliente_telefono']
        prefill_support_order = merged_cli

    from models import PaymentCommissionConfig
    comisiones_pago_map = PaymentCommissionConfig.get_config_map()

    return render_template(
        'sales/caja_visual.html', 
        productos=productos, 
        ref_images_map=ref_images_map,
        asesores=asesores, 
        providers=providers, 
        combos_obsequio=combos_obsequio,
        servicios_catalogo=servicios_catalogo,
        prefill_support_order=prefill_support_order,
        prefill_support_orders=prefill_support_orders,
        hoy=hoy_bogota.strftime('%Y-%m-%d'),
        turno_activo=turno_activo,
        sucursal_actual=sucursal_obj,
        comisiones_pago_map=comisiones_pago_map
    )


@sales_bp.route('/api/gift-combos', methods=['GET'])
@login_required
def api_gift_combos():
    from models import GiftCombo, BranchStock
    combos = GiftCombo.query.filter_by(activo=True).all()
    active_b_id = current_user.branch_id if current_user.rol in ['vendedor', 'bodega'] else session.get('active_branch_id')
    
    combos_data = []
    for c in combos:
        items_data = []
        disponible = True
        for it in c.items:
            p = it.producto
            if not p or not getattr(p, 'activo', True):
                continue
            stock_local = 0
            if active_b_id:
                from sqlalchemy import func as sql_func
                stock_local = int(db.session.query(sql_func.coalesce(sql_func.sum(BranchStock.cantidad), 0)).filter(
                    BranchStock.branch_id == int(active_b_id),
                    BranchStock.product_id == p.id
                ).scalar() or 0)
                if stock_local < it.cantidad:
                    stock_local = int(db.session.query(sql_func.coalesce(sql_func.sum(BranchStock.cantidad), 0)).join(
                        Product, BranchStock.product_id == Product.id
                    ).filter(
                        BranchStock.branch_id == int(active_b_id),
                        sql_func.lower(sql_func.trim(Product.nombre)) == sql_func.lower(sql_func.trim(p.nombre))
                    ).scalar() or 0)
            else:
                stock_local = p.total_stock

            if stock_local < it.cantidad:
                disponible = False
            
            items_data.append({
                'product_id': p.id,
                'nombre': p.nombre,
                'sku': p.sku,
                'precio_sugerido': float(p.precio_sugerido or 0),
                'precio_costo': float(p.precio_costo or 0),
                'tipo_inventario': p.tipo_inventario,
                'imei': p.imei,
                'imei2': p.imei2,
                'cantidad': it.cantidad,
                'stock_local': stock_local
            })
        
        combos_data.append({
            'id': c.id,
            'nombre': c.nombre,
            'descripcion': c.descripcion or '',
            'items': items_data,
            'disponible': disponible
        })
        
    return jsonify({'success': True, 'combos': combos_data})


# Endpoint para Editar Métodos de Pago, Valor de Venta y Modificar/Eliminar Retomas (con PIN 1234)
@sales_bp.route('/editar_pago/<int:sale_id>', methods=['POST'])
@login_required
@admin_required
def editar_pago_venta(sale_id):
    venta = Sale.query.get_or_404(sale_id)

    try:
        from models import AuditLog, ArqueoCaja, BranchStock, StockAdjustment, TechnicalService

        # 0. Capturar desglose antiguo de pagos por método sin comisiones (para sincronizar Bancos si ya había cierre)
        pagos_antiguos_map = {}
        if venta.pagos:
            for p_old in venta.pagos:
                m_old = (p_old.metodo_pago or 'efectivo').lower().strip()
                if m_old == 'bolt':
                    m_old = 'bold'
                if m_old != 'retoma':
                    com_old = Decimal(str(getattr(p_old, 'comision_monto', 0) or 0))
                    monto_neto_old = max(Decimal('0'), Decimal(str(p_old.monto or 0)) - com_old)
                    pagos_antiguos_map[m_old] = pagos_antiguos_map.get(m_old, Decimal('0')) + monto_neto_old
        else:
            m_old = (venta.metodo_pago or 'efectivo').lower().strip()
            if m_old != 'retoma':
                com_old = Decimal(str(getattr(venta, 'comision_metodo_pago', 0) or 0))
                monto_neto_old = max(Decimal('0'), Decimal(str(venta.monto_total or 0)) - com_old)
                pagos_antiguos_map[m_old] = monto_neto_old

        # 1. Revisar si la venta tiene Retomas y si el usuario solicitó eliminar o cambiar el valor de alguna
        retomas_originales = list(venta.retomas_asociadas or [])
        hubo_cambio_retoma = False
        cambios_retoma_plan = []

        for r in retomas_originales:
            del_flag = request.form.get(f'retoma_delete_{r.id}') == '1'
            raw_amt = request.form.get(f'retoma_amount_{r.id}')
            nuevo_val_r = Decimal(str(r.valor_retoma or 0))
            if raw_amt is not None and str(raw_amt).strip() != '':
                limpio_r = str(raw_amt).replace('$', '').replace('.', '').replace(',', '').strip()
                if limpio_r.isdigit():
                    nuevo_val_r = Decimal(limpio_r)

            if del_flag or nuevo_val_r != Decimal(str(r.valor_retoma or 0)):
                hubo_cambio_retoma = True
            cambios_retoma_plan.append((r, del_flag, nuevo_val_r))

        if hubo_cambio_retoma:
            token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
            token_recibido = (request.form.get('token_secreto_retoma') or '').strip()
            if not token_recibido or token_recibido != token_esperado:
                flash('🚫 PIN de seguridad (1234) incorrecto o no suministrado. No se modificó ni eliminó la retoma.', 'danger')
                return redirect(url_for('sales_bp.historial'))

            for r_obj, del_flag, nuevo_val_r in cambios_retoma_plan:
                if del_flag:
                    # Si la retoma ya había generado o reactivado un producto en inventario, retirarlo siempre que no se haya vendido
                    prod_gen = r_obj.producto_generado
                    if prod_gen:
                        if prod_gen.detalles_venta and len(prod_gen.detalles_venta) > 0:
                            raise ValueError(
                                f"No se puede eliminar la retoma '{r_obj.modelo}' (IMEI: {r_obj.imei1}) porque el equipo retomado ya fue vendido en otra factura."
                            )
                        r_obj.producto_generado_id = None
                        db.session.flush()
                        BranchStock.query.filter_by(product_id=prod_gen.id).delete()
                        StockAdjustment.query.filter_by(product_id=prod_gen.id).delete()
                        TechnicalService.query.filter_by(product_id=prod_gen.id).delete()
                        db.session.delete(prod_gen)

                    TechnicalService.query.filter_by(retoma_id=r_obj.id).delete()
                    AuditLog.registrar(
                        action='ELIMINACION_RETOMA_FACTURA',
                        user_id=current_user.id,
                        motivo=f"Eliminación de retoma #{r_obj.id} ({r_obj.modelo} - IMEI: {r_obj.imei1}) por ${float(r_obj.valor_retoma or 0):,.0f} de la Factura #{venta.id} [PIN Autorizado].",
                        target_id=venta.id,
                        target_type='SALE'
                    )
                    db.session.delete(r_obj)
                else:
                    if nuevo_val_r <= 0:
                        raise ValueError(f"El valor de la retoma '{r_obj.modelo}' debe ser mayor a $0 (o selecciona 'Quitar Retoma').")
                    val_ant_r = Decimal(str(r_obj.valor_retoma or 0))
                    if nuevo_val_r != val_ant_r:
                        r_obj.valor_retoma = nuevo_val_r
                        if r_obj.producto_generado:
                            r_obj.producto_generado.precio_costo = nuevo_val_r + Decimal(str(r_obj.arreglos or 0))
                        AuditLog.registrar(
                            action='MODIFICACION_VALOR_RETOMA',
                            user_id=current_user.id,
                            motivo=f"Cambio de valor de retoma #{r_obj.id} ({r_obj.modelo} - IMEI: {r_obj.imei1}) en Factura #{venta.id}: de ${float(val_ant_r):,.0f} a ${float(nuevo_val_r):,.0f} [PIN Autorizado].",
                            target_id=venta.id,
                            target_type='SALE'
                        )
            db.session.flush()

        # 2. Extraer listas dinámicas de métodos y montos de pago
        metodos_lista = request.form.getlist('payment_method[]')
        montos_lista = request.form.getlist('payment_amount[]')

        pagos_procesados = []
        if metodos_lista and montos_lista:
            for met, mon in zip(metodos_lista, montos_lista):
                met = met.strip() if met else ''
                mon_str = str(mon).replace('$', '').replace(',', '').replace('.', '').strip() if mon else ''
                if met and mon_str:
                    try:
                        mon_val = Decimal(mon_str)
                        if mon_val > 0:
                            pagos_procesados.append((met, mon_val))
                    except Exception:
                        pass

        # Si no vino como lista (caso fallback o llamada legacy directa con IDs)
        if not pagos_procesados:
            if venta.pagos:
                for pago in venta.pagos:
                    nuevo_metodo = request.form.get(f'payment_method_{pago.id}') or pago.metodo_pago
                    monto_str = request.form.get(f'payment_amount_{pago.id}')
                    if monto_str is not None and monto_str.strip() != '':
                        monto_limpio = Decimal(str(monto_str).replace('$', '').replace(',', '').replace('.', '').strip())
                    else:
                        monto_limpio = pago.monto
                    if nuevo_metodo and monto_limpio > 0:
                        pagos_procesados.append((nuevo_metodo, monto_limpio))
            else:
                nuevo_metodo_legacy = request.form.get('sale_metodo_pago') or venta.metodo_pago
                monto_str = request.form.get('sale_monto_total')
                if monto_str is not None and monto_str.strip() != '':
                    nuevo_monto = Decimal(str(monto_str).replace('$', '').replace(',', '').replace('.', '').strip())
                else:
                    nuevo_monto = Decimal(str(venta.monto_total))
                if nuevo_metodo_legacy and nuevo_monto > 0:
                    pagos_procesados.append((nuevo_metodo_legacy, nuevo_monto))

        if not pagos_procesados:
            flash('Debes ingresar al menos un método de pago con monto mayor a 0.', 'warning')
            return redirect(url_for('sales_bp.historial'))

        # Preservar comprobantes existentes por método si los había
        comprobantes_previos = {}
        for p_old in (venta.pagos or []):
            if p_old.comprobante:
                comprobantes_previos[p_old.metodo_pago] = p_old.comprobante

        # Limpiar pagos antiguos de la venta y recrearlos con los nuevos datos
        SalePayment.query.filter_by(sale_id=venta.id).delete()

        nuevo_total = Decimal('0')
        pagos_nuevos_map = {}
        for met, mon_val in pagos_procesados:
            nuevo_pago = SalePayment(
                sale_id=venta.id,
                metodo_pago=met,
                monto=mon_val,
                comprobante=comprobantes_previos.get(met)
            )
            db.session.add(nuevo_pago)
            nuevo_total += mon_val
            m_norm = met.lower().strip()
            if m_norm == 'bolt':
                m_norm = 'bold'
            if m_norm != 'retoma':
                pagos_nuevos_map[m_norm] = pagos_nuevos_map.get(m_norm, Decimal('0')) + mon_val

        venta.monto_total = nuevo_total
        venta.metodo_pago = pagos_procesados[0][0] if len(pagos_procesados) == 1 else 'mixto'
        venta.ingreso_neto_real = max(Decimal('0.00'), nuevo_total - Decimal(str(venta.costo_total_obsequios or 0)))

        # Calcular el nuevo total de retomas activas después de la edición/eliminación
        retomas_activas = [r for r, del_flag, _ in cambios_retoma_plan if not del_flag] if hubo_cambio_retoma else retomas_originales
        nuevo_total_retomas = sum(Decimal(str(r.valor_retoma or 0)) for r in retomas_activas)

        # Ajustar precios de detalles de venta SOLO si cambió el valor total comercial (Pagos + Retomas != Subtotal Productos)
        subtotal_productos_actual = sum(
            Decimal(str(d.precio_venta_final or 0)) * Decimal(str(d.cantidad_vendida or 1))
            for d in (venta.detalles or [])
        )
        nuevo_valor_comercial = nuevo_total + nuevo_total_retomas

        if venta.detalles and nuevo_valor_comercial != subtotal_productos_actual and subtotal_productos_actual > 0:
            factor = nuevo_valor_comercial / subtotal_productos_actual
            for d in venta.detalles:
                if not getattr(d, 'es_obsequio', False) and Decimal(str(d.precio_venta_final or 0)) > 0:
                    d.precio_venta_final = (Decimal(str(d.precio_venta_final)) * factor).quantize(Decimal('1'))
        elif venta.detalles and len(venta.detalles) == 1 and nuevo_valor_comercial != subtotal_productos_actual:
            venta.detalles[0].precio_venta_final = nuevo_valor_comercial

        db.session.flush()

        # 3. Sincronización automática con Cierre de Caja (ArqueoCaja) y Bancos si la venta es de un día ya cerrado
        arqueo_actualizado = False
        if venta.fecha_venta and venta.branch_id:
            fecha_v = venta.fecha_venta.date()
            arqueo_cerrado = ArqueoCaja.query.filter_by(
                fecha_arqueo=fecha_v,
                branch_id=venta.branch_id,
                tipo_arqueo='general'
            ).first()
            if arqueo_cerrado:
                from routes.arqueo import calcular_totales_dia
                from services.bank_service import registrar_movimiento_banco
                ventas_dia_sede = Sale.query.filter(
                    db.func.date(Sale.fecha_venta) == fecha_v,
                    Sale.tipo_venta.in_(['general', 'celulares']),
                    Sale.branch_id == venta.branch_id
                ).all()
                t_efec, t_transf, t_ret = calcular_totales_dia(ventas_dia_sede)
                efec_ant = Decimal(str(arqueo_cerrado.total_efectivo_sistema or 0))
                delta_efec = t_efec - efec_ant

                arqueo_cerrado.total_efectivo_sistema = t_efec
                arqueo_cerrado.total_transferencia_sistema = t_transf
                arqueo_cerrado.total_retomas_sistema = t_ret

                # Si el cierre estaba cuadrado y se modificó el efectivo del ticket, actualizar efectivo_fisico y diferencia
                esperado_efec = float(arqueo_cerrado.base_inicial or 0) + float(t_efec) - float(arqueo_cerrado.gastos_del_dia or 0)
                if abs(float(arqueo_cerrado.diferencia or 0)) < 1.0 and delta_efec != 0:
                    arqueo_cerrado.efectivo_fisico = Decimal(str(round(max(0.0, float(arqueo_cerrado.efectivo_fisico or 0) + float(delta_efec)), 2)))
                arqueo_cerrado.diferencia = Decimal(str(round(float(arqueo_cerrado.efectivo_fisico or 0) - esperado_efec, 2)))

                # Ajustar diferencias en Bancos por cada método que haya cambiado
                todos_metodos = set(pagos_antiguos_map.keys()) | set(pagos_nuevos_map.keys())
                for m_cod in todos_metodos:
                    m_old_val = pagos_antiguos_map.get(m_cod, Decimal('0'))
                    m_new_val = pagos_nuevos_map.get(m_cod, Decimal('0'))
                    diff_m = m_new_val - m_old_val
                    if diff_m > 0:
                        registrar_movimiento_banco(
                            codigo_metodo=m_cod,
                            monto=diff_m,
                            tipo_movimiento='INGRESO',
                            origen='AJUSTE_MANUAL',
                            descripcion=f'Ajuste al editar Factura #{venta.id} (Arqueo #{arqueo_cerrado.id})',
                            referencia_id=venta.id,
                            usuario_id=current_user.id
                        )
                    elif diff_m < 0:
                        registrar_movimiento_banco(
                            codigo_metodo=m_cod,
                            monto=abs(diff_m),
                            tipo_movimiento='EGRESO',
                            origen='AJUSTE_MANUAL',
                            descripcion=f'Reversión/Ajuste al editar Factura #{venta.id} (Arqueo #{arqueo_cerrado.id})',
                            referencia_id=venta.id,
                            usuario_id=current_user.id
                        )
                arqueo_actualizado = True

        db.session.commit()
        if arqueo_actualizado:
            flash('✅ Venta, retoma y métodos de pago actualizados. El Cierre de Caja (Arqueo) y los saldos en Bancos de ese día se actualizaron automáticamente.', 'success')
        else:
            flash('✅ Venta, retoma y métodos de pago actualizados correctamente (reflejado en el cuadre del día).', 'success')

    except ValueError as ve:
        db.session.rollback()
        flash(str(ve), 'warning')
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error al actualizar la venta: {str(e)}', 'danger')

    return redirect(url_for('sales_bp.historial'))
