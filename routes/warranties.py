from flask import Blueprint, render_template, request, jsonify, redirect, url_for, flash, session
from flask_login import login_required, current_user
from models import (
    db, Sale, SaleDetail, SalePayment, Warranty, Product, ProductVariant, SaleClient, Branch,
    BranchStock, StockAdjustment, AuditLog, TechnicalService, ArqueoCaja, obtener_hora_bogota
)
from services.stock_service import get_or_create_branch_stock, sync_global_product_stock
from decorators import admin_required
from decimal import Decimal

warranties_bp = Blueprint('warranties_bp', __name__)

@warranties_bp.route('/')
@login_required
def index():
    if current_user.rol not in ['admin', 'vendedor', 'bodega', 'coordinador']:
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    # Auto-reconciliación segura: asegurar que ningún equipo ya entregado como reemplazo siga con stock > 0
    try:
        cambios_con_reemplazo = Warranty.query.filter(Warranty.replacement_product_id.isnot(None)).all()
        hubo_sync_w = False
        for wc in cambios_con_reemplazo:
            rep = Product.query.get(wc.replacement_product_id)
            if rep and rep.tipo_inventario == 'celulares':
                prods_mismo_imei = [rep]
                if rep.imei:
                    for p_dup in Product.query.filter(Product.imei == rep.imei, Product.id != rep.id).all():
                        prods_mismo_imei.append(p_dup)
                for p_chk in prods_mismo_imei:
                    bs_pos = BranchStock.query.filter(BranchStock.product_id == p_chk.id, BranchStock.cantidad > 0).all()
                    if (p_chk.cantidad_stock or 0) > 0 or bs_pos:
                        prev_st = int(p_chk.cantidad_stock or 1)
                        origin_b_id = bs_pos[0].branch_id if bs_pos else (wc.branch_id or 1)
                        for b_r in bs_pos:
                            b_r.cantidad = 0
                        for v_r in p_chk.variantes:
                            v_r.cantidad_stock = 0
                        p_chk.cantidad_stock = 0
                        p_chk.estado_celular = 'Vendido'
                        sync_global_product_stock(p_chk.id, None)
                        existe_kdx = StockAdjustment.query.filter(
                            StockAdjustment.product_id == p_chk.id,
                            StockAdjustment.tipo_movimiento.ilike(f"%Cambio por Garantía #{wc.id}%")
                        ).first()
                        if not existe_kdx:
                            db.session.add(StockAdjustment(
                                product_id=p_chk.id,
                                admin_id=wc.entregado_por_id or current_user.id,
                                branch_id=origin_b_id,
                                tipo_movimiento=f"Cambio por Garantía #{wc.id}",
                                stock_anterior=prev_st,
                                stock_nuevo=0
                            ))
                        hubo_sync_w = True
        if hubo_sync_w:
            db.session.commit()
    except Exception:
        db.session.rollback()
    
    query = Warranty.query
    
    # Restricción de Sucursales:
    # Vendedor solo ve las garantías radicadas en su sucursal
    if current_user.rol == 'vendedor':
        if current_user.branch_id:
            query = query.filter(Warranty.branch_id == current_user.branch_id)
    else:
        # Admin y Bodega: si seleccionaron una sucursal en el switcher global, filtrar por esa sucursal
        active_b_id = session.get('active_branch_id')
        if active_b_id:
            query = query.filter(Warranty.branch_id == int(active_b_id))

    from models import Technician, Asesor
    tecnicos_disponibles = Technician.query.filter_by(activo=True).order_by(Technician.nombre.asc()).all()
    asesores_disponibles = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    accesorios_disponibles = Product.query.filter(Product.tipo_inventario != 'celulares').order_by(Product.nombre.asc()).all()

    branch_names = {b.id: b.nombre for b in sucursales_activas}

    # Celulares disponibles en inventario para Entrega de Equipo de Cambio (Reemplazo / Upgrade)
    celulares_disponibles = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0
    ).order_by(Product.nombre.asc()).all()

    cel_ids = [c.id for c in celulares_disponibles]
    sede_celular_map = {}
    if cel_ids:
        bs_cels = BranchStock.query.filter(
            BranchStock.product_id.in_(cel_ids),
            BranchStock.cantidad > 0
        ).all()
        for bs in bs_cels:
            sede_celular_map[bs.product_id] = {
                'branch_id': bs.branch_id,
                'branch_nombre': branch_names.get(bs.branch_id, 'Sede Principal')
            }

    # Accesorios disponibles en inventario para Cambio por Garantía (stock > 0)
    acc_ids = [a.id for a in accesorios_disponibles]
    bs_acc_map = {}
    if acc_ids:
        bs_accs = BranchStock.query.filter(
            BranchStock.product_id.in_(acc_ids),
            BranchStock.cantidad > 0
        ).all()
        for bs in bs_accs:
            bs_acc_map.setdefault(bs.product_id, []).append(bs)

    accesorios_cambio_data = []
    for acc in accesorios_disponibles:
        bs_list = bs_acc_map.get(acc.id, [])
        stock_acc_total = sum((b.cantidad or 0) for b in bs_list) if bs_list else int(acc.total_stock or 0)
        if stock_acc_total <= 0:
            continue
        variantes_data = []
        if acc.variantes:
            for v in acc.variantes:
                v_bs = [b for b in bs_list if b.variant_id == v.id]
                v_st = sum((b.cantidad or 0) for b in v_bs) if v_bs else int(v.cantidad_stock or 0)
                if v_st > 0:
                    v_sede_nom = branch_names.get(v_bs[0].branch_id, 'Inventario') if v_bs else 'Inventario'
                    variantes_data.append({
                        'id': v.id,
                        'nombre': v.nombre_variante,
                        'stock': v_st,
                        'branch_id': v_bs[0].branch_id if v_bs else '',
                        'branch_nombre': v_sede_nom,
                        'precio_sugerido': float(v.precio_sugerido or acc.precio_sugerido or 0),
                        'precio_costo': float(v.precio_costo or acc.precio_costo or 0),
                    })
        sede_nom_acc = branch_names.get(bs_list[0].branch_id, 'Inventario') if len({b.branch_id for b in bs_list}) == 1 else ('Múltiples Sedes' if bs_list else 'Inventario')
        sede_id_acc = bs_list[0].branch_id if bs_list else ''
        accesorios_cambio_data.append({
            'id': acc.id,
            'sku': acc.sku or '',
            'nombre': acc.nombre or '',
            'stock': stock_acc_total,
            'precio_sugerido': float(acc.precio_sugerido or 0),
            'precio_minimo': float(acc.precio_minimo or 0),
            'precio_costo': float(acc.precio_costo or 0),
            'sede_nombre': sede_nom_acc,
            'sede_id': sede_id_acc,
            'variantes': variantes_data
        })

    warranties = query.order_by(Warranty.created_at.desc()).all()
    return render_template(
        'warranties/index.html',
        warranties=warranties,
        tecnicos_disponibles=tecnicos_disponibles,
        asesores_disponibles=asesores_disponibles,
        sucursales_activas=sucursales_activas,
        accesorios_disponibles=accesorios_disponibles,
        accesorios_cambio_data=accesorios_cambio_data,
        celulares_disponibles=celulares_disponibles,
        sede_celular_map=sede_celular_map
    )

@warranties_bp.route('/api/search', methods=['GET'])
@login_required
def search_sale():
    query = request.args.get('q', '').strip()
    if not query:
        return jsonify({'success': False, 'message': 'Escribe un término de búsqueda.'})

    sale = None
    
    # 1. Intentar buscar por ID de Factura (número exacto) o número consecutivo (ej. REM181-7, FAC2140-29)
    if query.isdigit():
        sale = Sale.query.get(int(query))
    if not sale:
        sale = Sale.query.filter(Sale.numero_factura.ilike(f'%{query}%')).order_by(Sale.id.desc()).first()

    # 2. Si no se encontró, buscar por Cédula o Nombre de cliente
    if not sale:
        client = SaleClient.query.filter(
            db.or_(
                SaleClient.documento == query,
                SaleClient.nombre.ilike(f'%{query}%')
            )
        ).order_by(SaleClient.id.desc()).first()
        if client:
            sale = client.venta

    # 3. Si no se encontró, buscar por IMEI, SKU o Nombre de producto en SaleDetail
    if not sale:
        detail = SaleDetail.query.outerjoin(Product).filter(
            db.or_(
                Product.imei == query,
                Product.imei2 == query,
                Product.sku.ilike(f'%{query}%'),
                Product.nombre.ilike(f'%{query}%'),
                SaleDetail.nombre_manual.ilike(f'%{query}%')
            )
        ).order_by(SaleDetail.id.desc()).first()
        if detail:
            sale = detail.venta

    if not sale:
        return jsonify({'success': False, 'message': 'No se encontró ninguna factura asociada a ese ID, Factura, Cédula, IMEI o Accesorio.'})

    # Preparar detalles de la factura
    details_data = []
    for d in sale.detalles:
        prod = d.producto
        if not prod and d.variante and d.variante.producto:
            prod = d.variante.producto
        es_celular = bool(prod and prod.tipo_inventario == 'celulares')
        nombre_item = d.nombre_manual or (prod.nombre if prod else 'Desconocido')
        if d.variante and d.variante.nombre_variante:
            nombre_item = f"{nombre_item} ({d.variante.nombre_variante})"
        details_data.append({
            'detail_id': d.id,
            'product_id': prod.id if prod else d.product_id,
            'variant_id': d.variant_id,
            'nombre': nombre_item,
            'cantidad': d.cantidad_vendida,
            'precio': str(d.precio_venta_final),
            'es_obsequio': bool(d.es_obsequio or float(d.precio_venta_final or 0) == 0),
            'es_celular': es_celular,
            'tipo_label': 'CELULAR' if es_celular else 'ACCESORIO'
        })

    client_doc = sale.cliente.documento if sale.cliente else 'N/A'
    client_name = sale.cliente.nombre if sale.cliente else 'Consumidor Final'
    sucursal_origen = sale.branch.nombre if getattr(sale, 'branch', None) else (sale.sucursal or 'Principal')

    return jsonify({
        'success': True,
        'sale': {
            'id': sale.id,
            'numero_factura': sale.numero_factura or f"#{sale.id}",
            'fecha': sale.fecha_venta.strftime('%d/%m/%Y %I:%M %p'),
            'total': str(sale.monto_total),
            'cliente_doc': client_doc,
            'cliente_nombre': client_name,
            'sucursal': sucursal_origen
        },
        'details': details_data
    })

@warranties_bp.route('/nueva', methods=['POST'])
@login_required
def create_warranty():
    modo_registro = (request.form.get('modo_registro') or 'factura').strip()
    sale_id_raw = (request.form.get('sale_id') or '').strip()
    sale_id = int(sale_id_raw) if sale_id_raw.isdigit() else None
    detail_index_str = request.form.get('detail_index') # formato "product_id|nombre_manual|variant_id"
    reason = request.form.get('reason', '').strip()

    # Determinar la sucursal física donde se radica el reclamo:
    # 1. Si el usuario es vendedor/bodega, siempre es su local asignado.
    # 2. Si tiene factura original (sale_id), hereda el local de esa factura.
    # 3. Si no, usa la sede activa en el selector superior.
    sale_obj_for_branch = Sale.query.get(sale_id) if sale_id else None
    if current_user.rol in ['vendedor', 'bodega'] and current_user.branch_id:
        receiving_branch_id = current_user.branch_id
    elif sale_obj_for_branch and sale_obj_for_branch.branch_id:
        receiving_branch_id = sale_obj_for_branch.branch_id
    else:
        active_b = session.get('active_branch_id')
        if active_b:
            receiving_branch_id = int(active_b)
        else:
            branch_def = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
            receiving_branch_id = branch_def.id if branch_def else 1

    # Checklist inicial de recepción
    asesor_id = request.form.get('asesor_id', type=int)
    estado_estetico = request.form.get('estado_estetico', 'Bueno').strip()
    detalles_esteticos = request.form.get('detalles_esteticos', '').strip()
    porcentaje_bateria = request.form.get('porcentaje_bateria', type=int)

    product_id = None
    variant_id = None
    nombre_manual = None
    tipo_articulo_manual = 'celulares'
    imei_manual = None
    factura_referencia_manual = None
    cliente_nombre_manual = None
    cliente_documento_manual = None
    cliente_telefono_manual = None

    if modo_registro == 'manual' or not sale_id:
        sale_id = None
        nombre_manual = (request.form.get('nombre_articulo_manual') or '').strip()
        tipo_articulo_manual = (request.form.get('tipo_articulo_manual') or 'celulares').strip()
        imei_manual = (request.form.get('imei_manual') or '').strip() or None
        factura_referencia_manual = (request.form.get('factura_referencia_manual') or '').strip() or 'Venta Previa al Sistema'
        cliente_nombre_manual = (request.form.get('cliente_nombre_manual') or '').strip() or 'Consumidor Final'
        cliente_documento_manual = (request.form.get('cliente_documento_manual') or '').strip() or None
        cliente_telefono_manual = (request.form.get('cliente_telefono_manual') or '').strip() or None

        if not nombre_manual or not reason:
            flash('Debes indicar el nombre/modelo del artículo y la descripción de la falla.', 'danger')
            return redirect(url_for('warranties_bp.index'))

        # Si ingresó un IMEI manual y el producto existió alguna vez en products, vincularlo opcionalmente
        if imei_manual:
            prod_match = Product.query.filter(
                db.or_(Product.imei == imei_manual, Product.imei2 == imei_manual)
            ).first()
            if prod_match:
                product_id = prod_match.id
    else:
        if not sale_id or not detail_index_str or not reason:
            flash('Todos los campos son obligatorios.', 'danger')
            return redirect(url_for('warranties_bp.index'))

        # Parse detail
        parts = detail_index_str.split('|')
        product_id_str = parts[0]
        nombre_manual = parts[1] if len(parts) > 1 else None
        variant_id_str = parts[2] if len(parts) > 2 else None

        product_id = int(product_id_str) if (product_id_str and product_id_str not in ('None', 'null', '')) else None
        variant_id = int(variant_id_str) if (variant_id_str and variant_id_str not in ('None', 'null', '')) else None

    warranty = Warranty()
    warranty.sale_id = sale_id
    warranty.branch_id = receiving_branch_id
    warranty.product_id = product_id
    warranty.variant_id = variant_id
    warranty.nombre_manual = nombre_manual
    warranty.tipo_articulo_manual = tipo_articulo_manual
    warranty.imei_manual = imei_manual
    warranty.factura_referencia_manual = factura_referencia_manual
    warranty.cliente_nombre_manual = cliente_nombre_manual
    warranty.cliente_documento_manual = cliente_documento_manual
    warranty.cliente_telefono_manual = cliente_telefono_manual
    warranty.quantity = 1
    warranty.reason = reason
    warranty.motivo_reportado = reason
    warranty.recibido_por_id = current_user.id
    warranty.asesor_id = asesor_id
    warranty.estado_estetico = estado_estetico
    warranty.detalles_esteticos = detalles_esteticos
    warranty.porcentaje_bateria = porcentaje_bateria
    db.session.add(warranty)
    db.session.commit()

    flash('Garantía registrada exitosamente con checklist inicial de custodia.', 'success')
    return redirect(url_for('warranties_bp.ticket', id=warranty.id))

@warranties_bp.route('/ticket/<int:id>')
def ticket(id):
    from services.public_links import generar_token_documento

    warranty = Warranty.query.get_or_404(id)
    public_token = generar_token_documento('warranty', warranty.id)
    public_url = url_for('warranties_bp.ticket', id=warranty.id, t=public_token, _external=True)
    return render_template('warranties/ticket.html', warranty=warranty, public_url=public_url)

@warranties_bp.route('/entregar/<int:id>', methods=['POST'])
@login_required
def entregar_garantia(id):
    from models import obtener_hora_bogota, AuditLog
    warranty = Warranty.query.get_or_404(id)
    soporte = request.form.get('soporte_entrega', '').strip()
    notas = request.form.get('notas_entrega', '').strip()

    warranty.resolution = 'Entregada'
    warranty.entregado_por_id = current_user.id
    warranty.fecha_entrega = obtener_hora_bogota()
    warranty.firma_o_soporte_entrega = soporte or 'Entregado a conformidad y satisfacción del cliente'
    if notas:
        warranty.admin_notes = f"Entrega: {notas} | {warranty.admin_notes or ''}".strip()

    AuditLog.registrar(
        action='ENTREGA_GARANTIA',
        user_id=current_user.id,
        motivo=f'Entrega y liquidación física de garantía #{warranty.id}. Soporte: {warranty.firma_o_soporte_entrega}',
        target_id=warranty.id,
        target_type='WARRANTY'
    )
    db.session.commit()

    flash(f'Garantía #{warranty.id} marcada como ENTREGADA a satisfacción del cliente.', 'success')
    return redirect(url_for('warranties_bp.index'))

@warranties_bp.route('/dar-cambio/<int:id>', methods=['POST'])
@login_required
def dar_cambio_garantia(id):
    """
    Flujo completo de Garantías Comerciales con Entrega de Equipo de Cambio (Reemplazo)
    y Gestión Financiera de Excedente (Upgrade) en una sola transacción atómica.
    Accesible para el vendedor en su local y para el administrador.
    """
    if current_user.rol not in ['admin', 'vendedor', 'bodega', 'coordinador']:
        flash('No tienes permisos para registrar cambios de garantía.', 'danger')
        return redirect(url_for('warranties_bp.index'))

    warranty = Warranty.query.get_or_404(id)

    # 1. Validaciones Previas
    if warranty.replacement_product_id is not None or warranty.resolution == 'Cambio Entregado':
        flash(f'⚠️ La garantía #{warranty.id} ya tiene un equipo de cambio/reemplazo entregado previamente.', 'warning')
        return redirect(url_for('warranties_bp.index'))

    replacement_product_id = request.form.get('replacement_product_id', type=int)
    replacement_variant_id = request.form.get('replacement_variant_id', type=int)
    excedente_raw = request.form.get('excedente', '0')
    metodo_pago = (request.form.get('metodo_pago') or 'efectivo').strip().lower()
    if metodo_pago == 'bolt':
        metodo_pago = 'bold'
    nota_cambio = (request.form.get('nota_cambio') or '').strip()
    branch_id_form = request.form.get('branch_id', type=int)
    asesor_id_form = request.form.get('asesor_id', type=int)

    if not replacement_product_id:
        flash('Debes seleccionar el producto de reemplazo que se entregará al cliente.', 'danger')
        return redirect(url_for('warranties_bp.index'))

    excedente_clean = str(excedente_raw or '0').replace('$', '').replace('.', '').replace(',', '').strip()
    try:
        excedente = Decimal(excedente_clean or '0')
    except Exception:
        excedente = Decimal('0.00')

    if excedente < Decimal('0.00'):
        flash('El valor del excedente no puede ser negativo.', 'danger')
        return redirect(url_for('warranties_bp.index'))

    metodos_validos = ['efectivo', 'bancolombia', 'nequi', 'daviplata', 'davivienda', 'bold', 'addi', 'sistecredito', 'crediconvenio', 'transferencia', 'tarjeta_credito']
    if metodo_pago not in metodos_validos:
        metodo_pago = 'efectivo'

    try:
        replacement = Product.query.with_for_update().get(replacement_product_id)
        if not replacement:
            flash('El producto de reemplazo seleccionado no existe en el inventario.', 'danger')
            return redirect(url_for('warranties_bp.index'))

        es_garantia_celular = warranty.es_celular
        es_reemplazo_celular = (replacement.tipo_inventario == 'celulares')

        if es_garantia_celular and not es_reemplazo_celular:
            flash('⚠️ Un celular en garantía solo puede cambiarse por otro equipo del inventario de Celulares.', 'danger')
            return redirect(url_for('warranties_bp.index'))

        if not es_garantia_celular and es_reemplazo_celular:
            flash('⚠️ Un accesorio en garantía solo puede cambiarse por un producto del inventario de Accesorios.', 'danger')
            return redirect(url_for('warranties_bp.index'))

        if es_reemplazo_celular and warranty.product_id and replacement.id == warranty.product_id:
            flash('El equipo de reemplazo no puede ser exactamente el mismo registro de producto que ingresó por garantía.', 'warning')
            return redirect(url_for('warranties_bp.index'))

        if (replacement.total_stock or 0) <= 0 and (replacement.cantidad_stock or 0) <= 0:
            flash(f"El producto '{replacement.nombre}' ({replacement.imei or replacement.sku}) no tiene stock disponible.", 'danger')
            return redirect(url_for('warranties_bp.index'))

        # 2. Afectación de Inventario del Producto de Reemplazo (Multi-sede BranchStock + Product + Variantes + Kardex)
        bs_query = BranchStock.query.filter(
            BranchStock.product_id == replacement.id,
            BranchStock.cantidad > 0
        )
        if not es_reemplazo_celular and replacement_variant_id:
            bs_query = bs_query.filter(BranchStock.variant_id == replacement_variant_id)
        bs_rows = bs_query.with_for_update().all()

        # Determinar automáticamente el local de la operación:
        auto_branch_id = None
        if current_user.rol in ['vendedor', 'bodega'] and current_user.branch_id:
            auto_branch_id = current_user.branch_id
        elif warranty.sale and warranty.sale.branch_id:
            auto_branch_id = warranty.sale.branch_id
        elif bs_rows:
            auto_branch_id = bs_rows[0].branch_id
        elif warranty.branch_id:
            auto_branch_id = warranty.branch_id
        elif session.get('active_branch_id'):
            auto_branch_id = int(session.get('active_branch_id'))

        if not auto_branch_id:
            b_def = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
            auto_branch_id = b_def.id if b_def else 1

        target_branch_id = branch_id_form or auto_branch_id
        if warranty.sale and warranty.sale.branch_id:
            warranty.branch_id = warranty.sale.branch_id

        stock_origin_branch_id = target_branch_id
        rep_variant_obj = None

        if es_reemplazo_celular:
            stock_anterior_val = int(replacement.cantidad_stock or 1)
            if bs_rows:
                bs_target = next((b for b in bs_rows if b.branch_id == target_branch_id), bs_rows[0])
                stock_origin_branch_id = bs_target.branch_id
                for b_row in bs_rows:
                    b_row.cantidad = 0

            for var_rep in replacement.variantes:
                var_rep.cantidad_stock = 0

            replacement.cantidad_stock = 0
            replacement.estado_celular = 'Vendido'
            db.session.flush()
            sync_global_product_stock(replacement.id, None)

            # Si por importaciones o retomas existiera otro registro Product con el mismo IMEI, sacarlo también del inventario activo
            if replacement.imei:
                dups = Product.query.filter(
                    Product.id != replacement.id,
                    db.or_(Product.imei == replacement.imei, Product.imei2 == replacement.imei)
                ).all()
                for d_prod in dups:
                    bs_dups = BranchStock.query.filter(BranchStock.product_id == d_prod.id, BranchStock.cantidad > 0).all()
                    for bd in bs_dups:
                        bd.cantidad = 0
                    for vd in d_prod.variantes:
                        vd.cantidad_stock = 0
                    d_prod.cantidad_stock = 0
                    d_prod.estado_celular = 'Vendido'
                    sync_global_product_stock(d_prod.id, None)

            kardex_mov = StockAdjustment(
                product_id=replacement.id,
                admin_id=current_user.id,
                branch_id=stock_origin_branch_id,
                tipo_movimiento=f"Cambio por Garantía #{warranty.id}",
                stock_anterior=stock_anterior_val,
                stock_nuevo=0
            )
            db.session.add(kardex_mov)
        else:
            # Accesorio: descontar exactamente 1 unidad (respetando variante y sucursal)
            if replacement.variantes:
                if not replacement_variant_id:
                    var_con_stock = [v for v in replacement.variantes if (v.cantidad_stock or 0) > 0]
                    if len(var_con_stock) == 1:
                        replacement_variant_id = var_con_stock[0].id
                    else:
                        flash('Debes seleccionar la variante/referencia del accesorio de reemplazo.', 'warning')
                        return redirect(url_for('warranties_bp.index'))
                rep_variant_obj = ProductVariant.query.with_for_update().get(replacement_variant_id)
                if not rep_variant_obj or rep_variant_obj.product_id != replacement.id:
                    flash('La variante del accesorio seleccionado no es válida.', 'danger')
                    return redirect(url_for('warranties_bp.index'))

            bs_target = None
            if bs_rows:
                bs_target = next((b for b in bs_rows if b.branch_id == target_branch_id), bs_rows[0])
                stock_origin_branch_id = bs_target.branch_id
            else:
                bs_target = get_or_create_branch_stock(target_branch_id, replacement.id, replacement_variant_id, for_update=True)
                if bs_target.cantidad <= 0:
                    fallback_qty = int(rep_variant_obj.cantidad_stock if rep_variant_obj else (replacement.cantidad_stock or 0))
                    if fallback_qty > 0:
                        bs_target.cantidad = fallback_qty

            if not bs_target or (bs_target.cantidad or 0) < 1:
                flash(f"No hay unidades disponibles de '{replacement.nombre}' en inventario para entregar el cambio.", 'danger')
                return redirect(url_for('warranties_bp.index'))

            stock_anterior_val = int(bs_target.cantidad)
            bs_target.cantidad = stock_anterior_val - 1
            if rep_variant_obj and (rep_variant_obj.cantidad_stock or 0) > 0:
                rep_variant_obj.cantidad_stock = max(0, int(rep_variant_obj.cantidad_stock) - 1)
            db.session.flush()
            sync_global_product_stock(replacement.id, replacement_variant_id)

            var_label = f" ({rep_variant_obj.nombre_variante})" if rep_variant_obj else ""
            kardex_mov = StockAdjustment(
                product_id=replacement.id,
                admin_id=current_user.id,
                branch_id=stock_origin_branch_id,
                tipo_movimiento=f"Cambio por Garantía #{warranty.id}{var_label}",
                stock_anterior=stock_anterior_val,
                stock_nuevo=bs_target.cantidad
            )
            db.session.add(kardex_mov)

        # 3. Lógica Financiera del Excedente (Si excedente > 0)
        nueva_venta = None
        if excedente > Decimal('0.00'):
            sale_branch = Branch.query.with_for_update().get(target_branch_id)
            if not sale_branch:
                sale_branch = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
                target_branch_id = sale_branch.id

            sale_branch.ultimo_consecutivo = (sale_branch.ultimo_consecutivo or 0) + 1
            prefijo_sede = sale_branch.prefijo_factura or 'FAC'
            numero_factura_generado = f"{prefijo_sede}-{sale_branch.ultimo_consecutivo}"

            from routes.arqueo import obtener_turno_abierto, calcular_totales_dia
            turno_activo = obtener_turno_abierto(sale_branch.id) if sale_branch.tipo == 'tienda' else None
            asesor_final_id = asesor_id_form or warranty.asesor_id or (warranty.sale.asesor_id if warranty.sale else None)
            ahora_bogota = obtener_hora_bogota()

            nueva_venta = Sale(
                vendedor_id=current_user.id,
                asesor_id=asesor_final_id,
                monto_total=excedente,
                metodo_pago=metodo_pago,
                fecha_venta=ahora_bogota,
                tipo_venta='celulares' if es_reemplazo_celular else 'general',
                sucursal=sale_branch.nombre,
                branch_id=sale_branch.id,
                numero_factura=numero_factura_generado,
                shift_id=turno_activo.id if turno_activo else None,
                ingreso_neto_real=excedente
            )
            db.session.add(nueva_venta)
            db.session.flush()

            # Clonar/Vincular los datos del cliente original (SaleClient o datos manuales de la garantía) a esta nueva venta
            orig_client = warranty.sale.cliente if (warranty.sale and warranty.sale.cliente) else None
            nuevo_cliente = SaleClient(
                sale_id=nueva_venta.id,
                nombre=orig_client.nombre if orig_client else (warranty.cliente_nombre_manual or 'Cliente Garantía'),
                documento=orig_client.documento if orig_client else (warranty.cliente_documento_manual or 'N/A'),
                telefono=orig_client.telefono if orig_client else (warranty.cliente_telefono_manual or 'N/A'),
                email=orig_client.email if orig_client else None,
                direccion=orig_client.direccion if orig_client else None
            )
            db.session.add(nuevo_cliente)

            # Crear SaleDetail con el producto de reemplazo y el valor del excedente
            detalle_venta = SaleDetail(
                sale_id=nueva_venta.id,
                product_id=replacement.id,
                variant_id=replacement_variant_id if not es_reemplazo_celular else None,
                cantidad_vendida=1,
                precio_venta_final=excedente,
                costo_unitario=Decimal(str((rep_variant_obj.precio_costo if (rep_variant_obj and rep_variant_obj.precio_costo) else replacement.precio_costo) or 0)),
                nombre_manual=f"Cambio por Garantía #{warranty.id} (Excedente) - {replacement.nombre}"
            )
            db.session.add(detalle_venta)

            # Crear SalePayment
            pago_venta = SalePayment(
                sale_id=nueva_venta.id,
                metodo_pago=metodo_pago,
                monto=excedente
            )
            db.session.add(pago_venta)
            db.session.flush()

            # Enlazar la nueva venta y el excedente a la garantía
            warranty.cambio_sale_id = nueva_venta.id
            warranty.excedente_cobrado = excedente

            # Si el Arqueo de Caja de hoy en esa sede ya estaba cerrado, sincronizar Arqueo y Bancos automáticamente
            arqueo_hoy = ArqueoCaja.query.filter(
                ArqueoCaja.fecha_arqueo == ahora_bogota.date(),
                ArqueoCaja.tipo_arqueo == 'general',
                ArqueoCaja.branch_id == sale_branch.id
            ).first()
            if arqueo_hoy:
                ventas_dia = Sale.query.filter(
                    db.func.date(Sale.fecha_venta) == ahora_bogota.date(),
                    Sale.tipo_venta.in_(['general', 'celulares']),
                    Sale.branch_id == sale_branch.id
                ).all()
                t_efec, t_trans, t_ret = calcular_totales_dia(ventas_dia)
                arqueo_hoy.total_efectivo_sistema = t_efec
                arqueo_hoy.total_transferencia_sistema = t_trans
                arqueo_hoy.total_retomas_sistema = t_ret
                esperado_efec = float(arqueo_hoy.base_inicial or 0) + float(t_efec) - float(arqueo_hoy.gastos_del_dia or 0)
                arqueo_hoy.diferencia = Decimal(str(float(arqueo_hoy.efectivo_fisico or 0) - esperado_efec))

                from services.bank_service import registrar_movimiento_banco
                registrar_movimiento_banco(
                    codigo_metodo=metodo_pago,
                    monto=excedente,
                    tipo_movimiento='INGRESO',
                    origen='ARQUEO_CIERRE',
                    descripcion=f"Excedente Cambio Garantía #{warranty.id} (Fac {nueva_venta.numero_factura} - {sale_branch.nombre})",
                    referencia_id=arqueo_hoy.id,
                    usuario_id=current_user.id
                )
        else:
            warranty.excedente_cobrado = Decimal('0.00')

        # 4. Cierre de Garantía y Trazabilidad
        warranty.replacement_product_id = replacement.id
        warranty.resolution = 'Cambio Entregado'
        warranty.estado_equipo_recibido = warranty.estado_equipo_recibido or 'PENDIENTE'
        warranty.entregado_por_id = current_user.id
        warranty.fecha_entrega = obtener_hora_bogota()
        if asesor_id_form:
            warranty.asesor_id = asesor_id_form
        warranty.firma_o_soporte_entrega = (
            f"Cambio por Garantía entregado: {replacement.nombre} (IMEI: {replacement.imei or replacement.sku})"
        )

        imei_txt = replacement.imei or replacement.sku or 'N/A'
        if nueva_venta:
            fac_label = nueva_venta.numero_factura or str(nueva_venta.id)
            estampa_auditoria = (
                f"Cambio entregado: {replacement.nombre} (IMEI: {imei_txt}) | "
                f"Excedente: ${float(excedente):,.0f} (Fac #{nueva_venta.id} [{fac_label}] - {metodo_pago.upper()})."
            )
        else:
            estampa_auditoria = (
                f"Cambio entregado: {replacement.nombre} (IMEI: {imei_txt}) | "
                f"Excedente: $0 (Mano a Mano)"
            )

        if nota_cambio:
            estampa_auditoria += f" - {nota_cambio}"

        if warranty.admin_notes:
            warranty.admin_notes = f"{warranty.admin_notes} | {estampa_auditoria}"
        else:
            warranty.admin_notes = estampa_auditoria

        # Si había una orden de Soporte Técnico activa para esta garantía, dejar constancia
        ordenes_soporte = TechnicalService.query.filter(
            TechnicalService.warranty_id == warranty.id,
            TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])
        ).all()
        for srv in ordenes_soporte:
            nota_srv = f"Garantía #{warranty.id} resuelta mediante Cambio de Equipo ({replacement.nombre} - IMEI: {imei_txt})."
            srv.solucion_aplicada = f"{srv.solucion_aplicada} | {nota_srv}".strip(' |') if srv.solucion_aplicada else nota_srv

        AuditLog.registrar(
            action='CAMBIO_EQUIPO_GARANTIA',
            user_id=current_user.id,
            motivo=f"Garantía #{warranty.id}: {estampa_auditoria}",
            target_id=warranty.id,
            target_type='WARRANTY'
        )

        db.session.commit()

        if nueva_venta:
            flash(
                f"✅ Cambio por Garantía #{warranty.id} registrado exitosamente. Se entregó '{replacement.nombre}' (IMEI: {imei_txt}) "
                f"y se generó la Factura de Excedente {nueva_venta.numero_factura} por ${float(excedente):,.0f}.",
                'success'
            )
        else:
            flash(
                f"✅ Cambio por Garantía #{warranty.id} (Mano a Mano) registrado exitosamente. Se entregó '{replacement.nombre}' (IMEI: {imei_txt}) y se descontó del inventario.",
                'success'
            )
    except Exception as e:
        db.session.rollback()
        flash(f"Error al procesar el cambio por garantía: {str(e)}", 'danger')

    return redirect(url_for('warranties_bp.index'))


@warranties_bp.route('/api/update_status/<int:id>', methods=['POST'])
@login_required
def update_status(id):
    from models import obtener_hora_bogota, AuditLog
    warranty = Warranty.query.get_or_404(id)
    if (
        warranty.replacement_product_id is not None
        or warranty.resolution in ['Repuesto (Pérdida)', 'Entregada', 'Cambio Entregado']
        or 'Repuesto' in (warranty.resolution or '')
    ):
        return jsonify({
            'success': False,
            'error': 'Esta garantía ya fue ejecutada (Cambio Entregado / Pérdida / Entregada) y su estado está cerrado.'
        }), 400

    data = request.get_json()
    new_status = data.get('status')
    admin_notes = data.get('admin_notes')
    
    if new_status:
        warranty.resolution = new_status
        if new_status == 'Entregada' and not warranty.entregado_por_id:
            warranty.entregado_por_id = current_user.id
            warranty.fecha_entrega = obtener_hora_bogota()
            warranty.firma_o_soporte_entrega = 'Entregado a conformidad en punto de venta'
        if admin_notes:
            warranty.admin_notes = admin_notes
        db.session.commit()
        return jsonify({'success': True, 'message': 'Estado actualizado correctamente.'})
    
    return jsonify({'success': False, 'error': 'Estado no válido.'}), 400


@warranties_bp.route('/reingresar-inventario/<int:id>', methods=['POST'])
@login_required
def reingresar_a_inventario(id):
    """
    Envía / reingresa el equipo celular defectuoso recibido en garantía al inventario activo
    de celulares de la sucursal (después de revisión o reparación, o directamente).
    """
    if current_user.rol not in ['admin', 'vendedor', 'bodega', 'coordinador']:
        flash('No tienes permisos para reingresar equipos desde garantías.', 'danger')
        return redirect(url_for('warranties_bp.index'))

    warranty = Warranty.query.get_or_404(id)
    if warranty.estado_equipo_recibido == 'EN_INVENTARIO':
        flash(f'El equipo recibido en la Garantía #{warranty.id} ya fue ingresado al inventario previamente.', 'warning')
        return redirect(url_for('warranties_bp.index'))

    def _clean_money(raw, fallback=0.0):
        s = str(raw or '').replace('$', '').replace('.', '').replace(',', '').strip()
        try:
            return float(s) if s else float(fallback)
        except Exception:
            return float(fallback)

    target_branch_id = request.form.get('branch_id', type=int)
    if current_user.rol in ['vendedor', 'bodega'] and current_user.branch_id:
        target_branch_id = current_user.branch_id
    elif not target_branch_id:
        target_branch_id = warranty.branch_id or session.get('active_branch_id')
    if not target_branch_id:
        b_def = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
        target_branch_id = b_def.id if b_def else 1

    branch_obj = Branch.query.get(target_branch_id)
    branch_nom = branch_obj.nombre if branch_obj else 'Principal'

    estado_cel = (request.form.get('estado_celular') or 'Usado').strip() or 'Usado'
    bateria = (request.form.get('bateria') or '').strip()
    color = (request.form.get('color') or '').strip()
    memoria = (request.form.get('memoria') or '').strip()
    nota = (request.form.get('nota_reingreso') or '').strip()

    try:
        if not warranty.es_celular:
            # Reingreso de ACCESORIO recibido en garantía (+1 unidad en la sucursal de destino)
            prod = warranty.product
            if prod and prod.tipo_inventario == 'celulares':
                prod = None

            if prod:
                precio_costo = _clean_money(request.form.get('precio_costo'), float(prod.precio_costo or 0))
                precio_minimo = _clean_money(request.form.get('precio_minimo'), float(prod.precio_minimo or 0))
                precio_sugerido = _clean_money(request.form.get('precio_sugerido'), float(prod.precio_sugerido or 0))
                if precio_costo > 0:
                    prod.precio_costo = Decimal(str(precio_costo))
                if precio_minimo > 0:
                    prod.precio_minimo = Decimal(str(precio_minimo))
                if precio_sugerido > 0:
                    prod.precio_sugerido = Decimal(str(precio_sugerido))

                var_id_reing = warranty.variant_id if warranty.variant_id else None
                bs_target = get_or_create_branch_stock(target_branch_id, prod.id, var_id_reing, for_update=True)
                stock_prev = int(bs_target.cantidad or 0)
                bs_target.cantidad = stock_prev + 1
                if var_id_reing:
                    var_obj = ProductVariant.query.with_for_update().get(var_id_reing)
                    if var_obj:
                        var_obj.cantidad_stock = int(var_obj.cantidad_stock or 0) + 1
                sync_global_product_stock(prod.id, var_id_reing)
                db.session.add(StockAdjustment(
                    product_id=prod.id,
                    admin_id=current_user.id,
                    branch_id=target_branch_id,
                    tipo_movimiento=f"Reingreso Accesorio a Inventario desde Garantía #{warranty.id} ({branch_nom})",
                    stock_anterior=stock_prev,
                    stock_nuevo=bs_target.cantidad
                ))
                warranty.reingresado_product_id = prod.id
            else:
                nombre_new = (request.form.get('nombre_equipo') or warranty.nombre_manual or 'Accesorio Garantía').strip()
                precio_costo = _clean_money(request.form.get('precio_costo'), 0.0)
                precio_minimo = _clean_money(request.form.get('precio_minimo'), 0.0)
                precio_sugerido = _clean_money(request.form.get('precio_sugerido'), 0.0)
                sku_new = f"GAR-ACC-{warranty.id}-{obtener_hora_bogota().strftime('%y%m%d%H%M')}"
                nuevo_acc = Product(
                    nombre=nombre_new,
                    sku=sku_new,
                    tipo_inventario='tienda',
                    cantidad_stock=1,
                    precio_costo=Decimal(str(precio_costo)),
                    precio_minimo=Decimal(str(precio_minimo)),
                    precio_sugerido=Decimal(str(precio_sugerido)),
                    observacion=f"[INGRESO DESDE GARANTÍA #{warranty.id} - {branch_nom}]: {nota or 'Accesorio recibido en garantía e ingresado a inventario.'}"
                )
                db.session.add(nuevo_acc)
                db.session.flush()
                bs_target = get_or_create_branch_stock(target_branch_id, nuevo_acc.id, None, for_update=True)
                bs_target.cantidad = 1
                sync_global_product_stock(nuevo_acc.id, None)
                db.session.add(StockAdjustment(
                    product_id=nuevo_acc.id,
                    admin_id=current_user.id,
                    branch_id=target_branch_id,
                    tipo_movimiento=f"Ingreso Accesorio a Inventario desde Garantía #{warranty.id} ({branch_nom})",
                    stock_anterior=0,
                    stock_nuevo=1
                ))
                warranty.reingresado_product_id = nuevo_acc.id
                if not warranty.product_id:
                    warranty.product_id = nuevo_acc.id
        else:
            prod = warranty.product if (warranty.product and warranty.product.id != warranty.replacement_product_id) else None
            if not prod and warranty.imei_display:
                prod_match = Product.query.filter(
                    Product.tipo_inventario == 'celulares',
                    db.or_(Product.imei == warranty.imei_display, Product.imei2 == warranty.imei_display)
                ).first()
                if prod_match and prod_match.id != warranty.replacement_product_id:
                    prod = prod_match

            if prod:
                precio_costo = _clean_money(request.form.get('precio_costo'), float(prod.precio_costo or 0))
                precio_minimo = _clean_money(request.form.get('precio_minimo'), float(prod.precio_minimo or 0))
                precio_sugerido = _clean_money(request.form.get('precio_sugerido'), float(prod.precio_sugerido or 0))

                if bateria:
                    prod.bateria = bateria if bateria.endswith('%') else f"{bateria}%"
                if color:
                    prod.color = color
                if memoria:
                    prod.memoria = memoria
                if precio_costo > 0:
                    prod.precio_costo = Decimal(str(precio_costo))
                if precio_minimo > 0:
                    prod.precio_minimo = Decimal(str(precio_minimo))
                if precio_sugerido > 0:
                    prod.precio_sugerido = Decimal(str(precio_sugerido))

                for bs in prod.branch_stocks:
                    if bs.branch_id != target_branch_id and bs.cantidad > 0:
                        bs.cantidad = 0

                bs_target = get_or_create_branch_stock(target_branch_id, prod.id, None, for_update=True)
                stock_prev = int(bs_target.cantidad or 0)
                if bs_target.cantidad <= 0:
                    bs_target.cantidad = 1
                sync_global_product_stock(prod.id, None)
                prod.estado_celular = estado_cel
                prod.observacion = f"[REINGRESO GARANTÍA #{warranty.id} - {branch_nom}]: {nota or 'Equipo revisado y habilitado para la venta.'}"

                db.session.add(StockAdjustment(
                    product_id=prod.id,
                    admin_id=current_user.id,
                    branch_id=target_branch_id,
                    tipo_movimiento=f"Reingreso a Inventario desde Garantía #{warranty.id} ({branch_nom})",
                    stock_anterior=stock_prev,
                    stock_nuevo=bs_target.cantidad
                ))
                warranty.reingresado_product_id = prod.id
            else:
                nombre_new = (request.form.get('nombre_equipo') or warranty.nombre_manual or 'Celular Garantía').strip()
                imei_new = (request.form.get('imei_equipo') or warranty.imei_display or '').strip() or None
                precio_costo = _clean_money(request.form.get('precio_costo'), 0.0)
                precio_minimo = _clean_money(request.form.get('precio_minimo'), 0.0)
                precio_sugerido = _clean_money(request.form.get('precio_sugerido'), 0.0)
                bateria_fmt = (bateria if bateria.endswith('%') else f"{bateria}%") if bateria else (f"{warranty.porcentaje_bateria}%" if warranty.porcentaje_bateria else None)

                sku_new = f"GAR-{warranty.id}-{obtener_hora_bogota().strftime('%y%m%d%H%M')}"
                nuevo_prod = Product(
                    nombre=nombre_new,
                    modelo_celular=nombre_new,
                    sku=sku_new,
                    tipo_inventario='celulares',
                    cantidad_stock=1,
                    precio_costo=Decimal(str(precio_costo)),
                    precio_minimo=Decimal(str(precio_minimo)),
                    precio_sugerido=Decimal(str(precio_sugerido)),
                    imei=imei_new,
                    color=color or None,
                    bateria=bateria_fmt,
                    memoria=memoria or None,
                    estado_celular=estado_cel,
                    proveedor=f"Garantía #{warranty.id}",
                    inventario='PRINCIPAL',
                    observacion=f"[INGRESO DESDE GARANTÍA #{warranty.id} - {branch_nom}]: {nota or 'Equipo recibido en garantía e ingresado a inventario.'}"
                )
                db.session.add(nuevo_prod)
                db.session.flush()

                bs_target = get_or_create_branch_stock(target_branch_id, nuevo_prod.id, None, for_update=True)
                bs_target.cantidad = 1
                sync_global_product_stock(nuevo_prod.id, None)

                db.session.add(StockAdjustment(
                    product_id=nuevo_prod.id,
                    admin_id=current_user.id,
                    branch_id=target_branch_id,
                    tipo_movimiento=f"Ingreso a Inventario desde Garantía #{warranty.id} ({branch_nom})",
                    stock_anterior=0,
                    stock_nuevo=1
                ))
                warranty.reingresado_product_id = nuevo_prod.id
                if not warranty.product_id:
                    warranty.product_id = nuevo_prod.id

        warranty.estado_equipo_recibido = 'EN_INVENTARIO'
        stamp = f"Equipo recibido enviado a Inventario ({branch_nom})" + (f": {nota}" if nota else "")
        warranty.admin_notes = f"{warranty.admin_notes} | {stamp}".strip(' |') if warranty.admin_notes else stamp

        AuditLog.registrar(
            action='REINGRESO_GARANTIA_INVENTARIO',
            user_id=current_user.id,
            motivo=f"Garantía #{warranty.id}: {stamp}",
            target_id=warranty.id,
            target_type='WARRANTY'
        )
        db.session.commit()
        flash(f"✅ Equipo de Garantía #{warranty.id} enviado al inventario de '{branch_nom}' exitosamente.", 'success')
    except Exception as e:
        db.session.rollback()
        flash(f"Error al enviar el equipo a inventario: {str(e)}", 'danger')

    return redirect(url_for('warranties_bp.index'))


@warranties_bp.route('/baja-equipo/<int:id>', methods=['POST'])
@login_required
def dar_baja_equipo(id):
    """Marca el equipo defectuoso recibido en garantía como No Reparable / Dado de Baja."""
    if current_user.rol not in ['admin', 'vendedor', 'bodega', 'coordinador']:
        flash('No tienes permisos para actualizar garantías.', 'danger')
        return redirect(url_for('warranties_bp.index'))

    warranty = Warranty.query.get_or_404(id)
    motivo_baja = (request.form.get('motivo_baja') or '').strip() or 'Dado de baja / No reparable'
    warranty.estado_equipo_recibido = 'NO_REPARABLE'
    stamp = f"Equipo recibido dado de baja: {motivo_baja}"
    warranty.admin_notes = f"{warranty.admin_notes} | {stamp}".strip(' |') if warranty.admin_notes else stamp

    AuditLog.registrar(
        action='BAJA_EQUIPO_GARANTIA',
        user_id=current_user.id,
        motivo=f"Garantía #{warranty.id}: {stamp}",
        target_id=warranty.id,
        target_type='WARRANTY'
    )
    db.session.commit()
    flash(f'Equipo de Garantía #{warranty.id} marcado como Dado de Baja / No Reparable.', 'info')
    return redirect(url_for('warranties_bp.index'))
