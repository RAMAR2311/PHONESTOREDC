import os
from werkzeug.utils import secure_filename
from flask import current_app, Blueprint, render_template, request, redirect, url_for, flash, abort, send_file, send_from_directory, jsonify
from flask_login import login_required, current_user
from decimal import Decimal
from sqlalchemy import or_
from models import db, Product, StockAdjustment, ProductVariant, Branch, BranchStock, Activo, obtener_hora_bogota
from services.stock_service import get_or_create_branch_stock, sync_global_product_stock, get_product_stock_distribution
from decorators import admin_required, admin_or_bodega_required
from flask import session
import pandas as pd
from io import BytesIO

inventory_bp = Blueprint('inventory_bp', __name__)

def _parse_precio_cop(raw_val, default=0.0):
    """Convierte precios con o sin separadores de miles a float limpio."""
    if raw_val is None:
        return default
    s = str(raw_val).replace('$', '').strip()
    if not s:
        return default
    # Si viene con formato COP (ej. '150.000' o '1.500.000'), quitar puntos de miles
    if '.' in s and ',' not in s:
        parts = s.split('.')
        if all(len(p) == 3 for p in parts[1:]) and parts[0].lstrip('-').isdigit():
            s = ''.join(parts)
    else:
        s = s.replace('.', '').replace(',', '.')
    try:
        return float(s)
    except ValueError:
        return default


def _resolve_target_branch_id(form_branch_id=None):
    """Helper para determinar la sucursal de destino en creación o ingreso de mercancía."""
    if current_user.rol == 'bodega':
        if current_user.branch_id:
            return current_user.branch_id
        bodega_b = Branch.query.filter_by(tipo='bodega', activa=True).first()
        if bodega_b:
            return bodega_b.id
    elif current_user.rol == 'vendedor':
        if current_user.branch_id:
            return current_user.branch_id

    # Rol admin o fallback
    if form_branch_id and str(form_branch_id).isdigit():
        b_form = Branch.query.get(int(form_branch_id))
        if b_form:
            return b_form.id
    if session.get('active_branch_id'):
        b_sess = Branch.query.get(int(session['active_branch_id']))
        if b_sess:
            return b_sess.id
    
    # Sucursal por defecto (garantizando existencia real en BD)
    default_b = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first() or Branch.query.order_by(Branch.id.asc()).first()
    if not default_b:
        default_b = Branch(
            nombre='Principal',
            codigo='PRIN',
            tipo='tienda',
            direccion='Sede Principal',
            activa=True
        )
        db.session.add(default_b)
        db.session.flush()
    return default_b.id

def _build_inventory_base_query():
    """Construye la consulta filtrada de inventario de accesorios compartida entre vista y exportación Excel."""
    q = request.args.get('q', '').strip()
    estado = request.args.get('estado', 'activos').strip()

    active_b_id = None
    if current_user.rol in ['admin', 'coordinador']:
        branch_param = request.args.get('branch_id', '').strip()
        if branch_param in ('all', '0'):
            active_b_id = None
        elif branch_param.isdigit():
            active_b_id = int(branch_param)
        else:
            active_b_id = session.get('active_branch_id')
    elif current_user.rol in ['vendedor', 'bodega', 'vendedor_bodega']:
        active_b_id = current_user.branch_id

    if current_user.rol == 'bodega':
        base_query = Product.query.filter(Product.tipo_inventario.in_(['tienda', 'bodega']))
        if not active_b_id:
            bodega_b = Branch.query.filter_by(tipo='bodega', activa=True).first()
            active_b_id = bodega_b.id if bodega_b else 2
    elif current_user.rol == 'vendedor_bodega':
        base_query = Product.query.filter_by(tipo_inventario='bodega')
    else:
        base_query = Product.query.filter_by(tipo_inventario='tienda')

    if estado == 'inactivos':
        base_query = base_query.filter(Product.activo == False)
    else:
        base_query = base_query.filter(Product.activo == True)

    if estado != 'inactivos':
        if current_user.rol == 'vendedor':
            if not active_b_id:
                default_b = Branch.query.filter_by(tipo='tienda', activa=True).first()
                active_b_id = default_b.id if default_b else 1

            base_query = base_query.join(
                BranchStock,
                (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id)
            ).filter(BranchStock.cantidad > 0).distinct()
        elif current_user.rol in ['admin', 'coordinador'] and active_b_id is not None:
            base_query = base_query.join(
                BranchStock,
                (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id)
            ).filter(BranchStock.cantidad > 0).distinct()

    if q:
        from sqlalchemy import or_
        for token in q.split():
            t = token.strip()
            if t:
                base_query = base_query.filter(
                    or_(
                        Product.sku.ilike(f'%{t}%'),
                        Product.nombre.ilike(f'%{t}%'),
                        Product.variantes.any(ProductVariant.nombre_variante.ilike(f'%{t}%'))
                    )
                )

    return base_query, active_b_id, q, estado


@inventory_bp.route('/', methods=['GET'])
@login_required
def index():
    from sqlalchemy.orm import selectinload

    page = request.args.get('page', 1, type=int)
    per_page = 50
    base_query, active_b_id, q, estado = _build_inventory_base_query()

    # Calcular IDs filtrados sin selectinload para KPIs rápidos en SQL
    filtered_ids_sq = base_query.with_entities(Product.id).subquery()

    # Paginación real en servidor (50 filas por página -> respuesta ultrarrápida)
    paginacion = base_query.options(selectinload(Product.variantes)).order_by(Product.nombre).paginate(
        page=page, per_page=per_page, error_out=False
    )
    productos = paginacion.items

    # Obtener desglose de stock por sucursal en 1 sola consulta para las 50 filas actuales
    stock_por_producto = {}
    todas_sucursales = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()

    prod_ids = [p.id for p in productos]
    bs_all = BranchStock.query.filter(BranchStock.product_id.in_(prod_ids)).all() if prod_ids else []

    # Mapa: (product_id, branch_id, is_variant) -> suma de cantidad
    bs_sum_map = {}
    for bs in bs_all:
        key = (bs.product_id, bs.branch_id, bs.variant_id is not None)
        bs_sum_map[key] = bs_sum_map.get(key, 0) + (bs.cantidad or 0)

    for p in productos:
        has_vars = bool(p.variantes)
        if current_user.rol == 'vendedor':
            cant_local = int(bs_sum_map.get((p.id, active_b_id, has_vars), 0))
            stock_por_producto[p.id] = {
                'local_stock': cant_local,
                'distribucion': [{
                    'branch_id': active_b_id,
                    'branch_name': current_user.branch.nombre if current_user.branch else 'Local',
                    'branch_code': current_user.branch.codigo if current_user.branch else 'LOC',
                    'cantidad': cant_local
                }]
            }
        else:
            distribucion = []
            stock_local = 0
            for b in todas_sucursales:
                cant_b = int(bs_sum_map.get((p.id, b.id, has_vars), 0))
                distribucion.append({
                    'branch_id': b.id,
                    'branch_name': b.nombre,
                    'branch_code': b.codigo,
                    'tipo': b.tipo,
                    'cantidad': cant_b
                })
                if active_b_id and b.id == active_b_id:
                    stock_local = cant_b
            if not active_b_id:
                stock_local = p.total_stock

            stock_por_producto[p.id] = {
                'local_stock': stock_local,
                'distribucion': distribucion
            }

    # --- KPIs de Inventario directamente en SQL (evita cargar 15,000+ objetos en memoria) ---
    total_productos = paginacion.total
    if active_b_id is not None:
        kpi_row = db.session.query(
            db.func.coalesce(db.func.sum(BranchStock.cantidad), 0),
            db.func.coalesce(db.func.sum(BranchStock.cantidad * db.func.coalesce(Product.precio_costo, 0)), 0),
            db.func.coalesce(db.func.sum(BranchStock.cantidad * db.func.coalesce(Product.precio_sugerido, 0)), 0),
        ).join(Product, BranchStock.product_id == Product.id).filter(
            Product.id.in_(db.select(filtered_ids_sq.c.id)),
            BranchStock.branch_id == active_b_id,
            BranchStock.cantidad > 0
        ).first()
        total_unidades_fisicas = int(kpi_row[0] or 0)
        valor_costo = float(kpi_row[1] or 0)
        valor_sugerido = float(kpi_row[2] or 0)
    else:
        has_var_exists = db.session.query(ProductVariant.id).filter(ProductVariant.product_id == Product.id).exists()
        kpi_sin_var = db.session.query(
            db.func.coalesce(db.func.sum(Product.cantidad_stock), 0),
            db.func.coalesce(db.func.sum(Product.cantidad_stock * db.func.coalesce(Product.precio_costo, 0)), 0),
            db.func.coalesce(db.func.sum(Product.cantidad_stock * db.func.coalesce(Product.precio_sugerido, 0)), 0),
        ).filter(
            Product.id.in_(db.select(filtered_ids_sq.c.id)),
            ~has_var_exists
        ).first()
        kpi_con_var = db.session.query(
            db.func.coalesce(db.func.sum(ProductVariant.cantidad_stock), 0),
            db.func.coalesce(db.func.sum(ProductVariant.cantidad_stock * db.func.coalesce(Product.precio_costo, 0)), 0),
            db.func.coalesce(db.func.sum(ProductVariant.cantidad_stock * db.func.coalesce(Product.precio_sugerido, 0)), 0),
        ).join(Product, ProductVariant.product_id == Product.id).filter(
            Product.id.in_(db.select(filtered_ids_sq.c.id))
        ).first()
        total_unidades_fisicas = int((kpi_sin_var[0] or 0) + (kpi_con_var[0] or 0))
        valor_costo = float((kpi_sin_var[1] or 0) + (kpi_con_var[1] or 0))
        valor_sugerido = float((kpi_sin_var[2] or 0) + (kpi_con_var[2] or 0))

    tipo_inactivos = ['tienda', 'bodega'] if current_user.rol == 'bodega' else (['bodega'] if current_user.rol == 'vendedor_bodega' else ['tienda'])
    total_inactivos = Product.query.filter(Product.tipo_inventario.in_(tipo_inactivos), Product.activo == False).count()
    bloqueo_eliminacion_producto = session.pop('bloqueo_eliminacion_producto', None)

    return render_template(
        'inventory/index.html',
        productos=productos,
        paginacion=paginacion,
        total_productos=total_productos,
        valor_costo=valor_costo,
        valor_sugerido=valor_sugerido,
        total_unidades_fisicas=total_unidades_fisicas,
        stock_por_producto=stock_por_producto,
        active_b_id=active_b_id,
        todas_sucursales=todas_sucursales,
        q=q,
        estado=estado,
        total_inactivos=total_inactivos,
        bloqueo_eliminacion_producto=bloqueo_eliminacion_producto
    )


@inventory_bp.route('/exportar-excel', methods=['GET'])
@login_required
def exportar_excel():
    """Exporta a Excel (.xlsx) el inventario actual de accesorios respetando sede, rol y búsqueda."""
    from sqlalchemy.orm import selectinload
    from services.excel_service import build_excel_workbook_bytes

    base_query, active_b_id, _q, _estado = _build_inventory_base_query()
    productos = base_query.options(selectinload(Product.variantes)).order_by(Product.nombre.asc()).all()

    todas_sucursales = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    branch_by_id = {b.id: b for b in todas_sucursales}
    prod_ids = [p.id for p in productos]
    bs_all = BranchStock.query.filter(BranchStock.product_id.in_(prod_ids)).all() if prod_ids else []

    bs_map = {}
    for bs in bs_all:
        bs_map[(bs.product_id, bs.branch_id, bs.variant_id)] = int(bs.cantidad or 0)

    mostrar_costo = (current_user.rol != 'coordinador')
    es_vendedor = (current_user.rol == 'vendedor')
    sede_activa = branch_by_id.get(active_b_id) if active_b_id else None

    stock_col_title = f'Stock ({sede_activa.nombre})' if sede_activa else 'Stock Total'
    headers = ['SKU', 'Producto', 'Subcategoría / Variante', stock_col_title]

    if not es_vendedor:
        if sede_activa:
            headers.append('Stock Total Global')
        for b in todas_sucursales:
            headers.append(f'Stock {b.codigo}')

    currency_cols = []
    if mostrar_costo:
        headers.append('Precio Costo')
        currency_cols.append(len(headers))
    headers.append('Precio Mínimo')
    currency_cols.append(len(headers))
    headers.append('Precio Sugerido')
    currency_cols.append(len(headers))
    if mostrar_costo:
        headers.append('Costo Total (Stock)')
        currency_cols.append(len(headers))
    headers.append('Valor Venta Estimado')
    currency_cols.append(len(headers))

    def _append_product_row(rows_list, p, var_name, stock_actual, stock_global, branch_vals, costo_u, min_u, sug_u):
        row = [p.sku or '', p.nombre or '', var_name, stock_actual]
        if not es_vendedor:
            if sede_activa:
                row.append(stock_global)
            row.extend(branch_vals)
        if mostrar_costo:
            row.append(costo_u)
        row.extend([min_u, sug_u])
        if mostrar_costo:
            row.append(stock_actual * costo_u)
        row.append(stock_actual * sug_u)
        rows_list.append(row)

    rows = []
    for p in productos:
        base_costo = float(p.precio_costo or 0)
        base_min = float(p.precio_minimo or 0)
        base_sug = float(p.precio_sugerido or 0)

        if p.variantes:
            variantes_ord = sorted(p.variantes, key=lambda v: (v.nombre_variante or '').lower())
            emitted_variant = False
            for v in variantes_ord:
                stock_global = int(v.cantidad_stock or 0)
                stock_actual = bs_map.get((p.id, active_b_id, v.id), 0) if active_b_id is not None else stock_global
                if active_b_id is not None and stock_actual <= 0:
                    continue

                branch_vals = [bs_map.get((p.id, b.id, v.id), 0) for b in todas_sucursales] if not es_vendedor else []
                costo_u = float(v.precio_costo if v.precio_costo is not None else base_costo)
                min_u = float(v.precio_minimo if v.precio_minimo is not None else base_min)
                sug_u = float(v.precio_sugerido if v.precio_sugerido is not None else base_sug)

                _append_product_row(rows, p, v.nombre_variante or '-', stock_actual, stock_global, branch_vals, costo_u, min_u, sug_u)
                emitted_variant = True

            if not emitted_variant:
                stock_global = int(p.total_stock or 0)
                stock_actual = bs_map.get((p.id, active_b_id, None), 0) if active_b_id is not None else stock_global
                branch_vals = [bs_map.get((p.id, b.id, None), 0) for b in todas_sucursales] if not es_vendedor else []
                _append_product_row(rows, p, '-', stock_actual, stock_global, branch_vals, base_costo, base_min, base_sug)
        else:
            stock_global = int(p.cantidad_stock or 0)
            stock_actual = bs_map.get((p.id, active_b_id, None), 0) if active_b_id is not None else stock_global
            branch_vals = [bs_map.get((p.id, b.id, None), 0) for b in todas_sucursales] if not es_vendedor else []
            _append_product_row(rows, p, '-', stock_actual, stock_global, branch_vals, base_costo, base_min, base_sug)

    output = build_excel_workbook_bytes(
        sheet_title='Inventario Accesorios',
        headers=headers,
        rows=rows,
        text_cols=(1,),
        currency_cols=currency_cols,
    )
    fecha_str = obtener_hora_bogota().strftime('%Y%m%d_%H%M')
    sede_tag = f'_{sede_activa.codigo}' if sede_activa and sede_activa.codigo else ''
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'inventario_accesorios{sede_tag}_{fecha_str}.xlsx',
    )


@inventory_bp.route('/nuevo', methods=['GET', 'POST'])
@login_required
@admin_or_bodega_required
def nuevo():
    if request.method == 'POST':
        # --- Manejo de Imagen ---
        imagen_filename = None
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                try:
                    file.save(os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
                    imagen_filename = filename
                except OSError as e:
                    flash(f'Error al guardar la imagen (Revisa permisos o la ruta en el VPS): {str(e)}', 'danger')
                    return redirect(url_for('inventory_bp.nuevo'))

        # La instanciación agrupa todos los parámetros del nuevo producto
        tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
        
        # Recibir variantes
        v_nombres = request.form.getlist('v_nombre[]')
        v_stocks = request.form.getlist('v_stock[]')
        v_costos = request.form.getlist('v_costo[]')
        v_mins = request.form.getlist('v_min[]')
        v_sugs = request.form.getlist('v_sug[]')

        sku_val = (request.form.get('sku') or '').strip()
        nombre_val = (request.form.get('nombre') or '').strip()
        if not sku_val or not nombre_val:
            flash('El SKU y el nombre del producto son obligatorios.', 'warning')
            return redirect(url_for('inventory_bp.nuevo'))

        if Product.query.filter_by(sku=sku_val).first():
            flash(f"Ya existe un producto registrado con el SKU '{sku_val}'.", 'warning')
            return redirect(url_for('inventory_bp.nuevo'))

        # Si hay variantes, el stock base del producto maestro se ignora o se pone en 0
        stock_base = 0 if v_nombres else int(request.form.get('cantidad_stock') or 0)

        nuevo_prod = Product(
            sku=sku_val,
            nombre=nombre_val,
            tipo_inventario=tipo,
            cantidad_stock=stock_base,
            precio_costo=_parse_precio_cop(request.form.get('precio_costo'), 0.0),
            precio_minimo=_parse_precio_cop(request.form.get('precio_minimo'), 0.0),
            precio_sugerido=_parse_precio_cop(request.form.get('precio_sugerido'), 0.0),
            imagen=imagen_filename,
            observacion=request.form.get('observacion')
        )
        
        target_branch_id = _resolve_target_branch_id(request.form.get('branch_id'))

        try:
            db.session.add(nuevo_prod)
            db.session.flush() # Para obtener el ID del producto
            
            # Crear variantes si existen
            if v_nombres:
                for i in range(len(v_nombres)):
                    if not v_nombres[i]: continue
                    cant_var = int(v_stocks[i] or 0)
                    nueva_v = ProductVariant(
                        product_id=nuevo_prod.id,
                        nombre_variante=v_nombres[i],
                        cantidad_stock=cant_var,
                        precio_costo=_parse_precio_cop(v_costos[i], nuevo_prod.precio_costo) if v_costos[i] else nuevo_prod.precio_costo,
                        precio_minimo=_parse_precio_cop(v_mins[i], nuevo_prod.precio_minimo) if v_mins[i] else nuevo_prod.precio_minimo,
                        precio_sugerido=_parse_precio_cop(v_sugs[i], nuevo_prod.precio_sugerido) if v_sugs[i] else nuevo_prod.precio_sugerido
                    )
                    db.session.add(nueva_v)
                    db.session.flush()

                    # Asignar stock a la sucursal de destino
                    b_stock = get_or_create_branch_stock(target_branch_id, nuevo_prod.id, nueva_v.id)
                    b_stock.cantidad = cant_var
                    sync_global_product_stock(nuevo_prod.id, nueva_v.id)
            else:
                # Producto simple sin variantes
                b_stock = get_or_create_branch_stock(target_branch_id, nuevo_prod.id, None)
                b_stock.cantidad = stock_base
                sync_global_product_stock(nuevo_prod.id, None)

            # Crear ajuste inicial automáticamente en el Kardex
            ajuste_inicial = StockAdjustment(
                product_id=nuevo_prod.id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento='Creación Inicial' + (' (con Variantes)' if v_nombres else ''),
                stock_anterior=0,
                stock_nuevo=nuevo_prod.total_stock
            )
            db.session.add(ajuste_inicial)
            db.session.commit()

            flash('Producto Maestro y sus subcategorías creados exitosamente.', 'success')
            return redirect(url_for('inventory_bp.index'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error al intentar guardar el producto: {str(e)}', 'danger')
            
    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    default_branch_id = _resolve_target_branch_id()
    return render_template('inventory/form.html', sucursales=sucursales_activas, default_branch_id=default_branch_id)

@inventory_bp.route('/editar/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_or_bodega_required
def editar_producto(id):
    # get_or_404 protege la ruta en caso de que se envíe un ID inexistente en la URL
    producto = Product.query.get_or_404(id)
    tipo = 'bodega' if current_user.rol in ['bodega', 'vendedor_bodega'] else 'tienda'
    if current_user.rol != 'admin' and producto.tipo_inventario != tipo:
        abort(403)

    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()

    if request.method == 'POST':
        stock_total_anterior = producto.total_stock
        
        # Actualizar Imagen si se sube una nueva
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                try:
                    file.save(os.path.join(current_app.config['UPLOAD_FOLDER'], filename))
                    producto.imagen = filename
                except OSError as e:
                    flash(f'Error al guardar la imagen (Revisa permisos o la ruta en el VPS): {str(e)}', 'danger')
                    return redirect(url_for('inventory_bp.editar_producto', id=id))
                
        # Datos básicos
        producto.sku = (request.form.get('sku') or '').strip()
        producto.nombre = (request.form.get('nombre') or '').strip()
        producto.precio_costo = _parse_precio_cop(request.form.get('precio_costo'), 0.0)
        producto.precio_minimo = _parse_precio_cop(request.form.get('precio_minimo'), 0.0)
        producto.precio_sugerido = _parse_precio_cop(request.form.get('precio_sugerido'), 0.0)
        producto.observacion = request.form.get('observacion')
        
        # Sincronización de Variantes
        v_ids = request.form.getlist('variant_id[]')
        v_nombres = request.form.getlist('v_nombre[]')
        v_stocks = request.form.getlist('v_stock[]')
        v_costos = request.form.getlist('v_costo[]')
        v_mins = request.form.getlist('v_min[]')
        v_sugs = request.form.getlist('v_sug[]')

        ids_en_formulario = [int(vid) for vid in v_ids if vid]
        
        # 1. Eliminar las que ya no están en el formulario (limpiando su BranchStock asociado)
        for v_existente in producto.variantes[:]:
            if v_existente.id not in ids_en_formulario:
                BranchStock.query.filter_by(product_id=producto.id, variant_id=v_existente.id).delete()
                db.session.delete(v_existente)
        
        # 2. Actualizar o crear sincronizando BranchStock por cada sede
        if not v_nombres:
            # Producto plano (sin variantes): limpiar restos de BranchStock con variant_id si existieran
            has_branch_inputs = any(f'branch_stock_{b.id}' in request.form for b in sucursales_activas)
            if has_branch_inputs:
                for b in sucursales_activas:
                    raw_qty = request.form.get(f'branch_stock_{b.id}', '0')
                    qty = max(0, int(raw_qty or 0))
                    bs = get_or_create_branch_stock(b.id, producto.id, None, for_update=True)
                    anterior_local = bs.cantidad or 0
                    if anterior_local != qty:
                        bs.cantidad = qty
                        db.session.add(StockAdjustment(
                            product_id=producto.id,
                            admin_id=current_user.id,
                            branch_id=b.id,
                            tipo_movimiento=f'Ajuste Directo en Edición ({b.codigo})',
                            stock_anterior=anterior_local,
                            stock_nuevo=qty
                        ))
                sync_global_product_stock(producto.id, None)
            else:
                producto.cantidad_stock = max(0, int(request.form.get('cantidad_stock') or 0))
        else:
            # Producto con variantes: limpiar BranchStock plano (variant_id is None) si existía
            BranchStock.query.filter(
                BranchStock.product_id == producto.id,
                BranchStock.variant_id.is_(None)
            ).delete(synchronize_session=False)
            producto.cantidad_stock = 0

            v_branch_lists = {b.id: request.form.getlist(f'v_branch_stock_{b.id}[]') for b in sucursales_activas}
            has_variant_branch_inputs = any(len(lst) > 0 for lst in v_branch_lists.values())

            for i in range(len(v_nombres)):
                nombre_v = v_nombres[i].strip()
                if not nombre_v:
                    continue
                
                vid = v_ids[i] if i < len(v_ids) else None
                stock_v = max(0, int(v_stocks[i] or 0)) if i < len(v_stocks) else 0
                costo_v = _parse_precio_cop(v_costos[i], producto.precio_costo) if (i < len(v_costos) and v_costos[i]) else producto.precio_costo
                min_v = _parse_precio_cop(v_mins[i], producto.precio_minimo) if (i < len(v_mins) and v_mins[i]) else producto.precio_minimo
                sug_v = _parse_precio_cop(v_sugs[i], producto.precio_sugerido) if (i < len(v_sugs) and v_sugs[i]) else producto.precio_sugerido

                if vid:
                    v_obj = ProductVariant.query.get(int(vid))
                    if v_obj:
                        v_obj.nombre_variante = nombre_v
                        v_obj.cantidad_stock = stock_v
                        v_obj.precio_costo = costo_v
                        v_obj.precio_minimo = min_v
                        v_obj.precio_sugerido = sug_v
                else:
                    v_obj = ProductVariant(
                        product_id=producto.id,
                        nombre_variante=nombre_v,
                        cantidad_stock=stock_v,
                        precio_costo=costo_v,
                        precio_minimo=min_v,
                        precio_sugerido=sug_v
                    )
                    db.session.add(v_obj)
                    db.session.flush()

                if v_obj and has_variant_branch_inputs:
                    for b in sucursales_activas:
                        lst = v_branch_lists.get(b.id, [])
                        qty_b = max(0, int(lst[i] or 0)) if i < len(lst) else 0
                        bs = get_or_create_branch_stock(b.id, producto.id, v_obj.id, for_update=True)
                        anterior_local = bs.cantidad or 0
                        if anterior_local != qty_b:
                            bs.cantidad = qty_b
                            db.session.add(StockAdjustment(
                                product_id=producto.id,
                                admin_id=current_user.id,
                                branch_id=b.id,
                                tipo_movimiento=f'Ajuste Directo en Edición ({v_obj.nombre_variante} · {b.codigo})',
                                stock_anterior=anterior_local,
                                stock_nuevo=qty_b
                            ))
                    sync_global_product_stock(producto.id, v_obj.id)

        try:
            db.session.commit()
            flash('Producto Maestro y existencias por sede actualizados correctamente.', 'success')
            return redirect(url_for('inventory_bp.index'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error en la base de datos: {str(e)}', 'danger')

    # Mapear existencias actuales por sede para pre-llenar el formulario
    bs_rows = BranchStock.query.filter_by(product_id=producto.id).all()
    stock_base_sedes = {b.id: 0 for b in sucursales_activas}
    stock_var_sedes = {}
    for bs in bs_rows:
        if bs.variant_id is None:
            stock_base_sedes[bs.branch_id] = int(bs.cantidad or 0)
        else:
            stock_var_sedes[(bs.variant_id, bs.branch_id)] = int(bs.cantidad or 0)

    return render_template(
        'inventory/form.html',
        producto=producto,
        sucursales=sucursales_activas,
        stock_base_sedes=stock_base_sedes,
        stock_var_sedes=stock_var_sedes
    )

@inventory_bp.route('/historial-ajustes')
@login_required
@admin_or_bodega_required
def historial_ajustes():
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    ajustes = StockAdjustment.query.join(Product).filter(Product.tipo_inventario == tipo).order_by(StockAdjustment.fecha_ajuste.desc()).all()
    return render_template('inventory/historial_ajustes.html', ajustes=ajustes)

@inventory_bp.route('/ver/<int:id>', methods=['GET'])
@login_required
@admin_or_bodega_required
def ver_producto(id):
    producto = Product.query.get_or_404(id)
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    if producto.tipo_inventario != tipo:
        abort(403)
    ajustes = StockAdjustment.query.filter_by(product_id=id).order_by(StockAdjustment.fecha_ajuste.desc()).all()
    return render_template('inventory/ver.html', producto=producto, ajustes=ajustes)

@inventory_bp.route('/api/historial/<int:id>', methods=['GET'])
@login_required
@admin_or_bodega_required
def api_historial_producto(id):
    """Consulta si un producto tiene historial vinculado que impida su eliminación física."""
    producto = Product.query.get_or_404(id)
    modulos = producto.obtener_modulos_con_historial()
    mensaje = (
        f"No se puede eliminar este producto ({producto.nombre}) porque tiene historial en: {', '.join(modulos)}."
        if modulos else
        "Este producto no tiene historial operativo y puede eliminarse físicamente."
    )
    return jsonify({
        'id': producto.id,
        'nombre': producto.nombre,
        'sku': producto.sku,
        'activo': bool(producto.activo),
        'tiene_historial': bool(modulos),
        'modulos': modulos,
        'mensaje': mensaje
    })

@inventory_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_or_bodega_required
def eliminar_producto(id):
    producto = Product.query.get_or_404(id)
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    
    if producto.tipo_inventario != tipo:
        abort(403)
        
    modulos_historial = producto.obtener_modulos_con_historial()
    if modulos_historial:
        modulos_txt = ', '.join(modulos_historial)
        session['bloqueo_eliminacion_producto'] = {
            'id': producto.id,
            'nombre': producto.nombre,
            'sku': producto.sku,
            'modulos': modulos_historial,
            'modulos_txt': modulos_txt
        }
        flash(
            f'No se puede eliminar "{producto.nombre}" porque tiene historial en: {modulos_txt}. '
            f'Puedes Inactivarlo / Archivarlo para que deje de aparecer en inventario y POS sin perder trazabilidad.',
            'warning'
        )
        return redirect(url_for('inventory_bp.index'))
        
    try:
        BranchStock.query.filter_by(product_id=producto.id).delete()
        StockAdjustment.query.filter_by(product_id=producto.id).delete()
        nombre = producto.nombre
        db.session.delete(producto)
        db.session.commit()
        flash(f'Producto "{nombre}" eliminado físicamente del inventario.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error al eliminar el producto: {str(e)}', 'danger')
        
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/inactivar/<int:id>', methods=['POST'])
@login_required
@admin_or_bodega_required
def inactivar_producto(id):
    """Inactiva/archiva un producto preservando toda su trazabilidad."""
    producto = Product.query.get_or_404(id)
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    if producto.tipo_inventario != tipo:
        abort(403)

    try:
        producto.activo = False
        db.session.commit()
        session.pop('bloqueo_eliminacion_producto', None)
        from models import AuditLog
        AuditLog.registrar(
            action='INACTIVAR_PRODUCTO',
            user_id=current_user.id,
            motivo=f'Producto inactivado/archivado: {producto.nombre} (SKU: {producto.sku})',
            target_id=producto.id,
            target_type='PRODUCT'
        )
        flash(f'Producto "{producto.nombre}" inactivado/archivado. Ya no aparecerá en inventario ni POS manteniendo su trazabilidad.', 'info')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al inactivar el producto: {str(e)}', 'danger')
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/reactivar/<int:id>', methods=['POST'])
@login_required
@admin_or_bodega_required
def reactivar_producto(id):
    """Reactiva un producto previamente archivado."""
    producto = Product.query.get_or_404(id)
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    if producto.tipo_inventario != tipo:
        abort(403)

    try:
        producto.activo = True
        db.session.commit()
        flash(f'Producto "{producto.nombre}" reactivado en el inventario.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al reactivar el producto: {str(e)}', 'danger')
    return redirect(url_for('inventory_bp.index', estado='inactivos'))

@inventory_bp.route('/producto/<int:id>/agregar_variante', methods=['POST'])
@login_required
@admin_or_bodega_required
def agregar_variante(id):
    producto = Product.query.get_or_404(id)
    nombre_variante = request.form.get('nombre_variante')
    cantidad_stock = int(request.form.get('cantidad_stock', 0))
    target_branch_id = _resolve_target_branch_id()
    
    precio_costo_req = request.form.get('precio_costo')
    precio_minimo_req = request.form.get('precio_minimo')
    precio_sugerido_req = request.form.get('precio_sugerido')

    if not nombre_variante:
        flash('El nombre de la variante es obligatorio.', 'danger')
        return redirect(url_for('inventory_bp.index'))

    nueva_variante = ProductVariant(
        product_id=producto.id,
        nombre_variante=nombre_variante,
        cantidad_stock=cantidad_stock,
        precio_costo=float(precio_costo_req) if precio_costo_req else producto.precio_costo,
        precio_minimo=float(precio_minimo_req) if precio_minimo_req else producto.precio_minimo,
        precio_sugerido=float(precio_sugerido_req) if precio_sugerido_req else producto.precio_sugerido
    )
    try:
        db.session.add(nueva_variante)
        db.session.flush()

        # Asignar a BranchStock
        b_stock = get_or_create_branch_stock(target_branch_id, producto.id, nueva_variante.id)
        b_stock.cantidad += cantidad_stock
        sync_global_product_stock(producto.id, nueva_variante.id)
        
        if cantidad_stock > 0:
            ajuste = StockAdjustment(
                product_id=producto.id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento=f'Creación de Subcategoría: {nombre_variante}',
                stock_anterior=0,
                stock_nuevo=cantidad_stock
            )
            db.session.add(ajuste)
            
        db.session.commit()
        flash(f'Variante "{nombre_variante}" agregada con éxito.', 'success')
    except Exception as e:
        db.session.rollback()
        flash('Error al agregar la variante.', 'danger')

    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/variante/<int:id>/editar', methods=['POST'])
@login_required
@admin_or_bodega_required
def editar_variante(id):
    variante = ProductVariant.query.get_or_404(id)
    target_branch_id = _resolve_target_branch_id()
    
    variante.nombre_variante = request.form.get('nombre_variante')
    stock_anterior = variante.cantidad_stock
    
    cantidad_stock_req = request.form.get('cantidad_stock')
    cantidad_sumar = request.form.get('cantidad_sumar')
    
    delta = 0
    if cantidad_sumar and int(cantidad_sumar) != 0:
        delta = int(cantidad_sumar)
    elif cantidad_stock_req is not None:
        delta = int(cantidad_stock_req) - variante.cantidad_stock
    
    precio_costo_req = request.form.get('precio_costo')
    precio_minimo_req = request.form.get('precio_minimo')
    precio_sugerido_req = request.form.get('precio_sugerido')
    
    if precio_costo_req: variante.precio_costo = float(precio_costo_req)
    if precio_minimo_req: variante.precio_minimo = float(precio_minimo_req)
    if precio_sugerido_req: variante.precio_sugerido = float(precio_sugerido_req)
    
    try:
        if delta != 0:
            b_stock = get_or_create_branch_stock(target_branch_id, variante.product_id, variante.id)
            b_stock.cantidad = max(0, b_stock.cantidad + delta)
            sync_global_product_stock(variante.product_id, variante.id)

            ajuste = StockAdjustment(
                product_id=variante.product_id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento=f'Edición de stock Subcategoría: {variante.nombre_variante}',
                stock_anterior=stock_anterior,
                stock_nuevo=variante.cantidad_stock
            )
            db.session.add(ajuste)

        db.session.commit()
        flash('Variante editada con éxito.', 'success')
    except Exception as e:
        db.session.rollback()
        flash('Error al editar la variante.', 'danger')
        
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/variantes_masivo/<int:producto_id>', methods=['POST'])
@login_required
@admin_or_bodega_required
def editar_variantes_masivo(producto_id):
    v_ids = request.form.getlist('v_id[]')
    nombres = request.form.getlist('nombre_variante[]')
    sumas = request.form.getlist('cantidad_sumar[]')
    costos = request.form.getlist('precio_costo[]')
    minimos = request.form.getlist('precio_minimo[]')
    sugs = request.form.getlist('precio_sugerido[]')
    target_branch_id = _resolve_target_branch_id()
    
    cambios_realizados = 0

    for i, vid_str in enumerate(v_ids):
        try:
            vid = int(vid_str)
            variante = ProductVariant.query.get(vid)
            if not variante or variante.product_id != producto_id:
                continue
                
            # Actualizar nombres si cambiaron
            if nombres[i].strip() and variante.nombre_variante != nombres[i].strip():
                variante.nombre_variante = nombres[i].strip()
                cambios_realizados += 1
            
            # Sumar stock
            stock_anterior = variante.cantidad_stock
            if sumas[i] and int(sumas[i]) != 0:
                delta_sum = int(sumas[i])
                b_stock = get_or_create_branch_stock(target_branch_id, producto_id, variante.id)
                b_stock.cantidad = max(0, b_stock.cantidad + delta_sum)
                sync_global_product_stock(producto_id, variante.id)

                ajuste = StockAdjustment(
                    product_id=variante.product_id,
                    admin_id=current_user.id,
                    branch_id=target_branch_id,
                    tipo_movimiento=f'Edición masiva de stock Subcategoría: {variante.nombre_variante}',
                    stock_anterior=stock_anterior,
                    stock_nuevo=variante.cantidad_stock
                )
                db.session.add(ajuste)
                cambios_realizados += 1
                
            # Precios
            if costos[i] and float(costos[i]) != variante.precio_costo:
                variante.precio_costo = float(costos[i])
                cambios_realizados += 1
            if minimos[i] and float(minimos[i]) != variante.precio_minimo:
                variante.precio_minimo = float(minimos[i])
                cambios_realizados += 1
            if sugs[i] and float(sugs[i]) != variante.precio_sugerido:
                variante.precio_sugerido = float(sugs[i])
                cambios_realizados += 1

        except Exception as e:
            continue
            
    if cambios_realizados > 0:
        try:
            db.session.commit()
            flash('Subcategorías actualizadas masivamente con éxito.', 'success')
        except Exception as e:
            db.session.rollback()
            flash('Error al guardar los cambios masivos.', 'danger')
    else:
        flash('No se detectaron cambios en las subcategorías.', 'info')
        
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/variante/<int:id>/eliminar', methods=['POST'])
@login_required
@admin_or_bodega_required
def eliminar_variante(id):
    variante = ProductVariant.query.get_or_404(id)
    
    from models import SaleDetail
    # Validar si ya hay ventas facturadas con esta variante para evitar conflictos en el Balance Financiero
    if SaleDetail.query.filter_by(variant_id=variante.id).first():
        flash('Acción denegada: No se puede eliminar una variante que tiene ventas facturadas (por integridad financiera). Sugerencia: Actualiza su stock a 0.', 'warning')
        return redirect(url_for('inventory_bp.index'))
        
    try:
        nombre = variante.nombre_variante
        product_id = variante.product_id
        stock_anterior = variante.cantidad_stock
        
        db.session.delete(variante)
        
        if stock_anterior > 0:
            ajuste = StockAdjustment(
                product_id=product_id,
                admin_id=current_user.id,
                tipo_movimiento=f'Eliminación de Subcategoría: {nombre}',
                stock_anterior=stock_anterior,
                stock_nuevo=0
            )
            db.session.add(ajuste)
            
        db.session.commit()
        flash(f'La subcategoría "{nombre}" fue borrada exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error grave en servidor al eliminar la variante: {str(e)}', 'danger')
        
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/plantilla-importacion')
@login_required
@admin_or_bodega_required
def descargar_plantilla():
    # Crear un DataFrame de estructura requerida
    df = pd.DataFrame(columns=['sku', 'nombre', 'subcategoria', 'cantidad_stock', 'precio_costo', 'precio_minimo', 'precio_sugerido', 'observacion'])
    
    # Filas de ejemplo para guiar al usuario
    df.loc[0] = ['SKU-EJEMPLO-01', 'Audífonos Bluetooth Inalambricos', '', 50, 10000, 14000, 20000, 'Producto sencillo sin variantes']
    df.loc[1] = ['SKU-EJEMPLO-02', 'Cargador Original Carga Rápida', 'Color Negro', 100, 5000, 7500, 12000, 'Ejemplo de Variante/Subcategoría']
    df.loc[2] = ['SKU-EJEMPLO-02', 'Cargador Original Carga Rápida', 'Color Blanco', 30, 5000, 7500, 12000, 'Se agrupará al mismo SKU']
    
    output = BytesIO()
    df.to_excel(output, index=False, engine='openpyxl')
    output.seek(0)
    
    return send_file(output, download_name="plantilla_importacion.xlsx", as_attachment=True)

@inventory_bp.route('/importar', methods=['POST'])
@login_required
@admin_or_bodega_required
def importar_inventario():
    if 'archivo' not in request.files:
        flash('No se seleccionó ningún archivo.', 'danger')
        return redirect(url_for('inventory_bp.index'))
        
    archivo = request.files['archivo']
    if archivo.filename == '':
        flash('Ningún archivo seleccionado.', 'danger')
        return redirect(url_for('inventory_bp.index'))
        
    if not (archivo.filename.endswith('.xlsx') or archivo.filename.endswith('.csv')):
        flash('Formato no válido. Solo debes subir archivos .xlsx o .csv', 'warning')
        return redirect(url_for('inventory_bp.index'))
        
    try:
        # Lectura con pandas según la extensión
        if archivo.filename.endswith('.csv'):
            df = pd.read_csv(archivo)
        else:
            df = pd.read_excel(archivo)
            
        required_cols = ['sku', 'nombre', 'cantidad_stock', 'precio_costo', 'precio_minimo', 'precio_sugerido', 'observacion']
        
        # Limpieza de encabezados para evitar problemas por mayúsculas o espacios accidentales
        df.columns = [str(c).strip().lower() for c in df.columns]
        
        missing = [c for c in required_cols if c not in df.columns]
        if missing:
            flash(f"El archivo rechazado. Faltan las siguientes columnas: {', '.join(missing)}", 'danger')
            return redirect(url_for('inventory_bp.index'))
            
        if 'subcategoria' not in df.columns:
            df['subcategoria'] = ''
            
        tipo = 'bodega' if current_user.rol in ['bodega', 'vendedor_bodega'] else 'tienda'
        target_branch_id = _resolve_target_branch_id(request.form.get('branch_id'))
        creados = 0
        actualizados = 0
        
        for idx, row in df.iterrows():
            sku_raw = str(row['sku']).strip()
            if not sku_raw or sku_raw.lower() == 'nan':
                continue
                
            # Limpiar cantidades para evitar errores NaN o Nulls
            cant = int(row['cantidad_stock']) if pd.notna(row['cantidad_stock']) else 0
            costo = float(row['precio_costo']) if pd.notna(row['precio_costo']) else 0.0
            minimo = float(row['precio_minimo']) if pd.notna(row['precio_minimo']) else 0.0
            sugerido = float(row['precio_sugerido']) if pd.notna(row['precio_sugerido']) else 0.0
            nombre_val = str(row['nombre']).strip()
            
            subcat_val = str(row['subcategoria']).strip() if 'subcategoria' in row and pd.notna(row['subcategoria']) else ''
            if subcat_val.lower() == 'nan': subcat_val = ''
            
            obs_val = str(row['observacion']).strip() if pd.notna(row['observacion']) else ''
            if obs_val.lower() == 'nan':
                obs_val = ''

            prod = Product.query.filter_by(sku=sku_raw, tipo_inventario=tipo).first()
            
            if prod:
                # Si EXISTE el producto padre
                if subcat_val:
                    variante = ProductVariant.query.filter_by(product_id=prod.id, nombre_variante=subcat_val).first()
                    if variante:
                        # Actualizar variante existente
                        stock_anterior = variante.cantidad_stock
                        variante.precio_costo = costo
                        variante.precio_minimo = minimo
                        variante.precio_sugerido = sugerido

                        # Multisucursal: Stock en la sede destino
                        b_stock = get_or_create_branch_stock(target_branch_id, prod.id, variante.id)
                        stock_ant_local = b_stock.cantidad
                        b_stock.cantidad += cant
                        sync_global_product_stock(prod.id, variante.id)
                        
                        if cant > 0:
                            ajuste = StockAdjustment(
                                product_id=prod.id,
                                admin_id=current_user.id,
                                branch_id=target_branch_id,
                                tipo_movimiento=f'Ingreso Masivo Subcategoría {subcat_val}',
                                stock_anterior=stock_ant_local,
                                stock_nuevo=b_stock.cantidad
                            )
                            db.session.add(ajuste)
                        actualizados += 1
                    else:
                        # Crear nueva variante dentro del producto existente
                        nueva_variante = ProductVariant(
                            product_id=prod.id,
                            nombre_variante=subcat_val,
                            cantidad_stock=cant,
                            precio_costo=costo,
                            precio_minimo=minimo,
                            precio_sugerido=sugerido
                        )
                        db.session.add(nueva_variante)
                        db.session.flush()

                        # Multisucursal
                        b_stock = get_or_create_branch_stock(target_branch_id, prod.id, nueva_variante.id)
                        b_stock.cantidad = cant
                        sync_global_product_stock(prod.id, nueva_variante.id)

                        # También sumar al historial para el Kardex
                        ajuste = StockAdjustment(
                            product_id=prod.id,
                            admin_id=current_user.id,
                            branch_id=target_branch_id,
                            tipo_movimiento=f'Creación Excel Subcategoría {subcat_val}',
                            stock_anterior=0,
                            stock_nuevo=cant
                        )
                        db.session.add(ajuste)
                        creados += 1
                else:
                    # Sin variante, actualizar producto base
                    stock_anterior = prod.cantidad_stock
                    prod.precio_costo = costo
                    prod.precio_minimo = minimo
                    prod.precio_sugerido = sugerido
                    prod.nombre = nombre_val 
                    prod.observacion = obs_val
                    
                    b_stock = get_or_create_branch_stock(target_branch_id, prod.id, None)
                    stock_ant_local = b_stock.cantidad
                    b_stock.cantidad += cant
                    sync_global_product_stock(prod.id, None)

                    if cant > 0:
                        ajuste = StockAdjustment(
                            product_id=prod.id,
                            admin_id=current_user.id,
                            branch_id=target_branch_id,
                            tipo_movimiento='Suma por Ingreso Masivo (Excel)',
                            stock_anterior=stock_ant_local,
                            stock_nuevo=b_stock.cantidad
                        )
                        db.session.add(ajuste)
                    actualizados += 1
            else:
                # CREAR NUEVO PRODUCTO MAESTRO
                nuevo_prod = Product(
                    sku=sku_raw,
                    nombre=nombre_val,
                    tipo_inventario=tipo,
                    cantidad_stock=0,
                    precio_costo=costo,
                    precio_minimo=minimo,
                    precio_sugerido=sugerido,
                    observacion=obs_val
                )
                db.session.add(nuevo_prod)
                db.session.flush() # Generar ID autoincremental
                
                if subcat_val:
                    # Insertar variante atada al nuevo producto
                    nueva_variante = ProductVariant(
                        product_id=nuevo_prod.id,
                        nombre_variante=subcat_val,
                        cantidad_stock=cant,
                        precio_costo=costo,
                        precio_minimo=minimo,
                        precio_sugerido=sugerido
                    )
                    db.session.add(nueva_variante)
                    db.session.flush()

                    b_stock = get_or_create_branch_stock(target_branch_id, nuevo_prod.id, nueva_variante.id)
                    b_stock.cantidad = cant
                    sync_global_product_stock(nuevo_prod.id, nueva_variante.id)
                    
                    ajuste = StockAdjustment(
                        product_id=nuevo_prod.id,
                        admin_id=current_user.id,
                        branch_id=target_branch_id,
                        tipo_movimiento=f'Cr. Inicial Excel + Subcat {subcat_val}',
                        stock_anterior=0,
                        stock_nuevo=cant
                    )
                    db.session.add(ajuste)
                else:
                    b_stock = get_or_create_branch_stock(target_branch_id, nuevo_prod.id, None)
                    b_stock.cantidad = cant
                    sync_global_product_stock(nuevo_prod.id, None)

                    ajuste = StockAdjustment(
                        product_id=nuevo_prod.id,
                        admin_id=current_user.id,
                        branch_id=target_branch_id,
                        tipo_movimiento='Creación Inicial (Excel)',
                        stock_anterior=0,
                        stock_nuevo=cant
                    )
                    db.session.add(ajuste)
                creados += 1
                
        db.session.commit()
        flash(f'Carga masiva completada exitosamente. Productos creados: {creados} | Agregados a stock existente: {actualizados}.', 'success')
        
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error leyendo las filas de tu archivo: {str(e)}', 'danger')
        
    return redirect(url_for('inventory_bp.index'))

@inventory_bp.route('/api/search')
@login_required
def api_search():
    query = request.args.get('q', '').strip()
    tipo = 'bodega' if current_user.rol == 'bodega' else 'tienda'
    
    if len(query) < 2:
        return jsonify([])
    
    from sqlalchemy import or_
    q_db = Product.query.filter_by(tipo_inventario=tipo)
    for token in query.split():
        t = token.strip()
        if t:
            q_db = q_db.filter(
                or_(
                    Product.sku.ilike(f'%{t}%'),
                    Product.nombre.ilike(f'%{t}%')
                )
            )
    productos = q_db.order_by(Product.nombre.asc()).limit(25).all()
    
    results = []
    for p in productos:
        results.append({
            'id': p.id,
            'sku': p.sku,
            'nombre': p.nombre,
            'stock': p.total_stock,
            'url': url_for('inventory_bp.ver_producto', id=p.id)
        })
    
    return jsonify(results)


@inventory_bp.route('/subir_sticker/<int:id>', methods=['POST'])
@login_required
@admin_or_bodega_required
def subir_sticker(id):
    producto = Product.query.get_or_404(id)
    file = request.files.get('sticker_file') or request.files.get('imagen')
    if not file or not file.filename:
        flash('Debes seleccionar una imagen o sticker para subir.', 'warning')
        return redirect(request.referrer or url_for('inventory_bp.index'))

    allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.svg', '.pdf'}
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in allowed_exts:
        flash('Formato no permitido. Usa PNG, JPG, WEBP, SVG o PDF.', 'danger')
        return redirect(request.referrer or url_for('inventory_bp.index'))

    os.makedirs(current_app.config['UPLOAD_FOLDER'], exist_ok=True)
    clean_name = secure_filename(file.filename)
    filename = f"sticker_{producto.id}_{clean_name}"
    file_path = os.path.join(current_app.config['UPLOAD_FOLDER'], filename)

    try:
        file.save(file_path)
        producto.imagen = filename
        db.session.commit()
        flash(f'Sticker / imagen actualizado para "{producto.nombre}".', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al guardar el sticker: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('inventory_bp.index'))


@inventory_bp.route('/descargar_sticker/<int:id>', methods=['GET'])
@login_required
def descargar_sticker(id):
    producto = Product.query.get_or_404(id)
    if not producto.imagen:
        flash(f'El producto "{producto.nombre}" aún no tiene un sticker o imagen subida.', 'warning')
        return redirect(request.referrer or url_for('inventory_bp.index'))

    upload_dir = current_app.config['UPLOAD_FOLDER']
    file_path = os.path.join(upload_dir, producto.imagen)
    if not os.path.exists(file_path):
        flash('El archivo del sticker no se encuentra en el servidor.', 'danger')
        return redirect(request.referrer or url_for('inventory_bp.index'))

    ext = os.path.splitext(producto.imagen)[1].lower() or '.png'
    dl_name = f"sticker_{secure_filename(producto.sku or str(producto.id))}{ext}"
    return send_from_directory(upload_dir, producto.imagen, as_attachment=True, download_name=dl_name)


def _next_activo_codigo():
    usados = set()
    for a in Activo.query.all():
        cod = (a.codigo_interno or '').strip().upper()
        if cod.startswith('ACT-'):
            part = cod.replace('ACT-', '').strip()
            if part.isdigit():
                usados.add(int(part))
    n = 1
    while n in usados:
        n += 1
    return f"ACT-{n:03d}"


@inventory_bp.route('/activos', methods=['GET'])
@login_required
def activos():
    """Inventario de Activos Fijos: Admin gestiona todo; locales/bodega solo visualizan los de su sede."""
    es_admin = (current_user.rol == 'admin')
    if not es_admin and not current_user.tiene_permiso('inventario_activos') and current_user.rol not in ['vendedor', 'bodega', 'coordinador']:
        flash('No tienes permiso para acceder al módulo de activos.', 'warning')
        return redirect(url_for('admin_bp.dashboard'))

    q = (request.args.get('q') or '').strip()
    cat_filtro = (request.args.get('categoria') or '').strip()
    sucursales = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()

    query = Activo.query
    branch_filtro_id = None
    if es_admin:
        branch_filtro_id = request.args.get('branch_id', type=int) or session.get('active_branch_id')
        if branch_filtro_id:
            query = query.filter(Activo.branch_id == branch_filtro_id)
    else:
        if current_user.branch_id:
            branch_filtro_id = current_user.branch_id
            query = query.filter(Activo.branch_id == current_user.branch_id)
        else:
            query = query.filter(Activo.id == -1)

    sede_actual = Branch.query.get(branch_filtro_id) if branch_filtro_id else None

    resumen_sedes = []
    if es_admin and not sede_actual:
        todos_activos = Activo.query.all()
        for s in sucursales:
            acts = [a for a in todos_activos if a.branch_id == s.id]
            resumen_sedes.append({
                'branch': s,
                'registros': len(acts),
                'unidades': sum((a.cantidad or 0) for a in acts),
                'valor': sum((float(a.valor_estimado or 0) * (a.cantidad or 1)) for a in acts),
            })

    if cat_filtro:
        query = query.filter(Activo.categoria == cat_filtro)
    if q:
        like_q = f"%{q}%"
        query = query.filter(
            or_(
                Activo.nombre.ilike(like_q),
                Activo.codigo_interno.ilike(like_q),
                Activo.serial.ilike(like_q),
                Activo.observaciones.ilike(like_q),
            )
        )

    activos_list = query.order_by(Activo.fecha_registro.desc(), Activo.id.desc()).all()
    total_unidades = sum((a.cantidad or 0) for a in activos_list)
    total_valor = sum((float(a.valor_estimado or 0) * (a.cantidad or 1)) for a in activos_list)
    categorias = ['Mobiliario', 'Tecnología', 'Exhibición', 'Herramientas', 'Seguridad', 'Otro']

    return render_template(
        'inventory/activos.html',
        activos=activos_list,
        sucursales=sucursales,
        branch_filtro_id=branch_filtro_id,
        q=q,
        cat_filtro=cat_filtro,
        categorias=categorias,
        total_unidades=total_unidades,
        total_valor=total_valor,
        next_codigo=_next_activo_codigo() if es_admin else None,
        es_admin=es_admin,
        sede_actual=sede_actual,
        resumen_sedes=resumen_sedes,
    )


def _guardar_foto_activo(file_storage):
    """Guarda una foto de activo en static/uploads/activos/ y devuelve su ruta relativa a static/."""
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return None
    ext = os.path.splitext(secure_filename(file_storage.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp', '.gif'}:
        return None
    import uuid
    carpeta = os.path.join(current_app.root_path, 'static', 'uploads', 'activos')
    os.makedirs(carpeta, exist_ok=True)
    nombre_archivo = f"activo_{uuid.uuid4().hex[:12]}{ext}"
    file_storage.save(os.path.join(carpeta, nombre_archivo))
    return f"uploads/activos/{nombre_archivo}"


def _eliminar_foto_activo(foto_path):
    if not foto_path:
        return
    ruta_abs = os.path.join(current_app.root_path, 'static', foto_path.replace('/', os.sep))
    if os.path.isfile(ruta_abs):
        try:
            os.remove(ruta_abs)
        except OSError:
            pass


@inventory_bp.route('/activos/crear', methods=['POST'])
@login_required
def crear_activo():
    if current_user.rol != 'admin':
        abort(403)

    nombre = (request.form.get('nombre') or '').strip()
    branch_id = request.form.get('branch_id', type=int)
    categoria = (request.form.get('categoria') or 'Mobiliario').strip()
    codigo_interno = (request.form.get('codigo_interno') or '').strip().upper() or _next_activo_codigo()
    serial = (request.form.get('serial') or '').strip() or None
    cantidad = request.form.get('cantidad', type=int) or 1
    estado = (request.form.get('estado') or 'Bueno').strip()
    obs = (request.form.get('observaciones') or '').strip() or None
    val_raw = str(request.form.get('valor_estimado') or '0').replace('$', '').replace('.', '').replace(',', '').strip()
    try:
        valor_est = Decimal(val_raw) if val_raw else Decimal('0.0')
    except Exception:
        valor_est = Decimal('0.0')

    if not nombre or not branch_id:
        flash('El nombre del activo y la sucursal/bodega son obligatorios.', 'danger')
        return redirect(url_for('inventory_bp.activos'))

    if Activo.query.filter_by(codigo_interno=codigo_interno).first():
        codigo_interno = _next_activo_codigo()

    foto_path = _guardar_foto_activo(request.files.get('foto'))

    nuevo = Activo(
        codigo_interno=codigo_interno,
        nombre=nombre,
        categoria=categoria,
        serial=serial,
        cantidad=max(1, cantidad),
        estado=estado,
        valor_estimado=valor_est,
        observaciones=obs,
        foto_path=foto_path,
        branch_id=branch_id,
        created_by_id=current_user.id,
    )
    db.session.add(nuevo)
    db.session.commit()
    flash(f'Activo "{nombre}" ({codigo_interno}) asignado correctamente.', 'success')
    return redirect(url_for('inventory_bp.activos', branch_id=branch_id))


@inventory_bp.route('/activos/<int:id>/editar', methods=['POST'])
@login_required
def editar_activo(id):
    if current_user.rol != 'admin':
        abort(403)

    activo = Activo.query.get_or_404(id)
    nombre = (request.form.get('nombre') or '').strip()
    branch_id = request.form.get('branch_id', type=int)
    if not nombre or not branch_id:
        flash('El nombre y la sede son obligatorios.', 'danger')
        return redirect(url_for('inventory_bp.activos'))

    activo.nombre = nombre
    activo.branch_id = branch_id
    activo.categoria = (request.form.get('categoria') or activo.categoria).strip()
    activo.serial = (request.form.get('serial') or '').strip() or None
    activo.cantidad = max(1, request.form.get('cantidad', type=int) or 1)
    activo.estado = (request.form.get('estado') or activo.estado).strip()
    activo.observaciones = (request.form.get('observaciones') or '').strip() or None
    val_raw = str(request.form.get('valor_estimado') or '0').replace('$', '').replace('.', '').replace(',', '').strip()
    try:
        activo.valor_estimado = Decimal(val_raw) if val_raw else Decimal('0.0')
    except Exception:
        pass

    nueva_foto = _guardar_foto_activo(request.files.get('foto'))
    if nueva_foto:
        _eliminar_foto_activo(activo.foto_path)
        activo.foto_path = nueva_foto
    elif request.form.get('eliminar_foto') == '1':
        _eliminar_foto_activo(activo.foto_path)
        activo.foto_path = None

    db.session.commit()
    flash(f'Activo "{activo.nombre}" actualizado.', 'success')
    return redirect(url_for('inventory_bp.activos', branch_id=activo.branch_id))


@inventory_bp.route('/activos/<int:id>/eliminar', methods=['POST'])
@login_required
def eliminar_activo(id):
    if current_user.rol != 'admin':
        abort(403)

    activo = Activo.query.get_or_404(id)
    b_id = activo.branch_id
    nom = activo.nombre
    _eliminar_foto_activo(activo.foto_path)
    db.session.delete(activo)
    db.session.commit()
    flash(f'Activo "{nom}" eliminado del inventario.', 'success')
    return redirect(url_for('inventory_bp.activos', branch_id=b_id))
