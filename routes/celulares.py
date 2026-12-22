from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, send_file, session, abort
from flask_login import login_required, current_user
from sqlalchemy import or_
from models import (
    db, Product, Sale, SaleDetail, SalePayment, ProductVariant, ArqueoCaja,
    Maneo, StockAdjustment, Branch, BranchStock, AuditLog,
    SaleClient, ClientDirectory, ClientImportBatch
)
from services.stock_service import get_or_create_branch_stock, sync_global_product_stock
from decorators import admin_required
from datetime import datetime
import pytz
import os
import csv
import io
import math
import unicodedata
from werkzeug.utils import secure_filename
from decimal import Decimal

celulares_bp = Blueprint('celulares_bp', __name__)

def _resolve_celular_branch_id(form_branch_id=None):
    if current_user.rol == 'bodega':
        if current_user.branch_id:
            return current_user.branch_id
        bodega_b = Branch.query.filter_by(tipo='bodega', activa=True).first()
        if bodega_b:
            return bodega_b.id
    elif current_user.rol == 'vendedor':
        if current_user.branch_id:
            return current_user.branch_id

    if form_branch_id and str(form_branch_id).isdigit():
        b_form = Branch.query.get(int(form_branch_id))
        if b_form:
            return b_form.id
    if session.get('active_branch_id'):
        b_sess = Branch.query.get(int(session['active_branch_id']))
        if b_sess:
            return b_sess.id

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

def obtener_hora_bogota():
    return datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

def _build_celulares_inventario_query():
    """Construye la consulta filtrada de inventario de celulares compartida entre vista y exportación Excel."""
    from sqlalchemy.orm import selectinload, joinedload
    from models import TechnicalService, DeviceExchange

    q = request.args.get('q', '').strip().replace("'", "-").replace("’", "-").replace("´", "-").replace("`", "-")
    referencias_seleccionadas = request.args.getlist('referencias')
    if not referencias_seleccionadas and request.args.get('referencia'):
        referencias_seleccionadas = [r.strip() for r in request.args.get('referencia').split(',') if r.strip()]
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

    base_query = Product.query.options(
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta),
        selectinload(Product.maneos),
        selectinload(Product.servicios_tecnicos).joinedload(TechnicalService.technician),
        selectinload(Product.cambios_salida).joinedload(DeviceExchange.partner),
        selectinload(Product.branch_stocks).joinedload(BranchStock.branch)
    ).filter_by(tipo_inventario='celulares')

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
            )
            if estado == 'activos':
                base_query = base_query.filter(BranchStock.cantidad > 0)
        elif current_user.rol in ['admin', 'coordinador'] and active_b_id is not None:
            base_query = base_query.join(
                BranchStock,
                (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id)
            )
            if estado == 'activos':
                base_query = base_query.filter(BranchStock.cantidad > 0)

    if estado == 'activos':
        base_query = base_query.filter(Product.cantidad_stock > 0)
    elif estado == 'maneo':
        base_query = base_query.filter(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado == 'soporte':
        base_query = base_query.filter(Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])))
    elif estado == 'cambio':
        base_query = base_query.filter(Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE'))
    elif estado == 'vendidos':
        base_query = base_query.filter(
            Product.cantidad_stock == 0,
            ~Product.maneos.any(Maneo.estado == 'PENDIENTE'),
            ~Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])),
            ~Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE')
        )

    if referencias_seleccionadas:
        base_query = base_query.filter(Product.modelo_celular.in_(referencias_seleccionadas))

    if q:
        for token in q.replace('-', ' ').split():
            t = token.strip()
            if t:
                base_query = base_query.filter(
                    or_(
                        Product.marca.ilike(f'%{t}%'),
                        Product.modelo_celular.ilike(f'%{t}%'),
                        Product.memoria.ilike(f'%{t}%'),
                        Product.color.ilike(f'%{t}%'),
                        Product.imei.ilike(f'%{t}%'),
                        Product.imei2.ilike(f'%{t}%'),
                        Product.proveedor.ilike(f'%{t}%'),
                        Product.inventario.ilike(f'%{t}%'),
                    )
                )

    return base_query, active_b_id, estado, q, referencias_seleccionadas


@celulares_bp.route('/inventario')
@login_required
def inventario():
    from models import TechnicalService, DeviceExchange, ExchangePartner

    page = request.args.get('page', 1, type=int)
    per_page = 50
    base_query, active_b_id, estado, q, referencias_seleccionadas = _build_celulares_inventario_query()

    # Calcular KPIs directamente en SQL respetando la sucursal filtrada (evita cargar miles de filas en Python)
    if active_b_id is not None:
        kpi_row = db.session.query(
            db.func.coalesce(db.func.sum(BranchStock.cantidad), 0),
            db.func.coalesce(db.func.sum(BranchStock.cantidad * db.func.coalesce(Product.precio_costo, 0)), 0),
            db.func.coalesce(db.func.sum(BranchStock.cantidad * db.func.coalesce(Product.precio_sugerido, 0)), 0),
        ).join(Product, BranchStock.product_id == Product.id).filter(
            Product.tipo_inventario == 'celulares',
            Product.activo == True,
            BranchStock.branch_id == active_b_id,
            BranchStock.cantidad > 0
        ).first()
    else:
        kpi_row = db.session.query(
            db.func.coalesce(db.func.sum(Product.cantidad_stock), 0),
            db.func.coalesce(db.func.sum(Product.cantidad_stock * db.func.coalesce(Product.precio_costo, 0)), 0),
            db.func.coalesce(db.func.sum(Product.cantidad_stock * db.func.coalesce(Product.precio_sugerido, 0)), 0),
        ).filter(
            Product.tipo_inventario == 'celulares',
            Product.activo == True,
            Product.cantidad_stock > 0
        ).first()

    stock_activo = int(kpi_row[0] or 0)
    costo_total = float(kpi_row[1] or 0.0)
    ventas_estimadas = float(kpi_row[2] or 0.0)

    # Obtener lista única y ordenada de referencias para el filtro desplegable
    referencias_query = db.session.query(Product.modelo_celular).filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True,
        Product.modelo_celular != None,
        Product.modelo_celular != ''
    ).distinct().order_by(Product.modelo_celular.asc()).all()
    referencias_disponibles = [r[0] for r in referencias_query if r[0]]

    # Celulares actualmente prestados a locales vecinos (Maneo pendiente), soporte y cambio
    maneo_q = Product.query.filter(Product.tipo_inventario == 'celulares', Product.activo == True, Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    soporte_q = Product.query.filter(Product.tipo_inventario == 'celulares', Product.activo == True, Product.servicios_tecnicos.any(TechnicalService.estado.in_(['EN_REVISION', 'EN_REPARACION'])))
    cambio_q = Product.query.filter(Product.tipo_inventario == 'celulares', Product.activo == True, Product.cambios_salida.any(DeviceExchange.estado == 'PENDIENTE'))
    celulares_inactivos = Product.query.filter(Product.tipo_inventario == 'celulares', Product.activo == False).count()

    if active_b_id is not None:
        maneo_q = maneo_q.join(BranchStock, (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id))
        soporte_q = soporte_q.join(BranchStock, (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id))
        cambio_q = cambio_q.join(BranchStock, (BranchStock.product_id == Product.id) & (BranchStock.branch_id == active_b_id))

    celulares_en_maneo = maneo_q.count()
    celulares_en_soporte = soporte_q.count()
    celulares_en_cambio = cambio_q.count()

    paginacion = base_query.order_by(Product.fecha_creacion.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    # Mapa de ubicación actual (sucursal con cantidad > 0) para cada celular
    celular_ubicaciones = {}
    for c in paginacion.items:
        # Buscar en sus branch_stocks la que tenga cantidad > 0
        ubicacion = None
        for bs in c.branch_stocks:
            if bs.cantidad > 0 and bs.branch:
                ubicacion = {
                    'nombre': bs.branch.nombre,
                    'codigo': bs.branch.codigo,
                    'tipo': bs.branch.tipo
                }
                break
        celular_ubicaciones[c.id] = ubicacion

    from models import Technician, Asesor, ReferenceImage
    tecnicos_disponibles = Technician.query.filter_by(activo=True).order_by(Technician.nombre.asc()).all()
    asesores_disponibles = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
    sucursales_activas = Branch.query.filter_by(activa=True).order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    ref_images_map = {r.modelo_celular: r.imagen for r in ReferenceImage.query.all()}

    partners_disponibles = ExchangePartner.query.filter_by(activo=True).order_by(ExchangePartner.nombre.asc()).all()
    bloqueo_eliminacion_celular = session.pop('bloqueo_eliminacion_celular', None)
    bloqueo_eliminacion_lote = session.pop('bloqueo_eliminacion_lote', None)
    return render_template('celulares/inventario.html',
                           tecnicos_disponibles=tecnicos_disponibles,
                           asesores_disponibles=asesores_disponibles,
                           partners_disponibles=partners_disponibles,
                           celulares_en_cambio=celulares_en_cambio,
                           celulares_inactivos=celulares_inactivos,
                           bloqueo_eliminacion_celular=bloqueo_eliminacion_celular,
                           bloqueo_eliminacion_lote=bloqueo_eliminacion_lote,
                           celulares=paginacion.items,
                           paginacion=paginacion,
                           q=q,
                           referencias_seleccionadas=referencias_seleccionadas,
                           referencia=referencias_seleccionadas[0] if len(referencias_seleccionadas) == 1 else '',
                           referencias_disponibles=referencias_disponibles,
                           ref_images_map=ref_images_map,
                           estado=estado,
                           stock_activo=stock_activo,
                           costo_total=costo_total,
                           ventas_estimadas=ventas_estimadas,
                           celulares_en_maneo=celulares_en_maneo,
                           celular_ubicaciones=celular_ubicaciones,
                           sucursales_activas=sucursales_activas,
                           active_b_id=active_b_id)


@celulares_bp.route('/exportar-excel', methods=['GET'])
@login_required
def exportar_excel():
    """Exporta a Excel (.xlsx) el inventario de celulares actual respetando sede, pestaña y filtros activos."""
    from services.excel_service import build_excel_workbook_bytes

    base_query, active_b_id, estado, _q, _refs = _build_celulares_inventario_query()
    celulares = base_query.order_by(Product.fecha_creacion.desc()).all()

    mostrar_costo = (current_user.rol != 'coordinador')
    headers = [
        'Marca', 'Referencia / Modelo', 'Capacidad', 'Batería', 'Color',
        'IMEI 1', 'IMEI 2', 'Sede Actual', 'Stock', 'Proveedor', 'Inventario',
        'Estado', 'Fecha Ingreso', 'Detalle Estado / Fecha Venta'
    ]
    if mostrar_costo:
        headers.append('Precio Costo')
    headers.extend(['Precio Mínimo', 'Precio Sugerido'])

    rows = []
    for c in celulares:
        sede_nombre = '-'
        stock_fila = 0
        if active_b_id is not None:
            for bs in c.branch_stocks:
                if bs.branch_id == active_b_id:
                    stock_fila = int(bs.cantidad or 0)
                    if bs.branch and stock_fila > 0:
                        sede_nombre = bs.branch.nombre
                    break
        else:
            stock_fila = int(c.cantidad_stock or 0)
            for bs in c.branch_stocks:
                if (bs.cantidad or 0) > 0 and bs.branch:
                    sede_nombre = bs.branch.nombre
                    break

        detalle_estado = ''
        if c.cambio_activo:
            estado_txt = 'En Cambio'
            partner_nom = c.cambio_activo.partner.nombre if c.cambio_activo.partner else 'Tercero'
            detalle_estado = f'Con {partner_nom}'
        elif c.soporte_activo:
            estado_txt = 'En Soporte'
            tec_nom = c.soporte_activo.technician.nombre if getattr(c.soporte_activo, 'technician', None) else ''
            detalle_estado = f'Técnico: {tec_nom}' if tec_nom else 'En taller'
        elif c.maneo_activo:
            estado_txt = 'En Maneo'
            detalle_estado = f'Prestado a {c.maneo_activo.local_vecino}'
        elif (c.cantidad_stock or 0) > 0:
            estado_txt = 'Activo'
        else:
            estado_txt = 'Vendido'
            if c.detalles_venta and c.detalles_venta[0].venta and c.detalles_venta[0].venta.fecha_venta:
                detalle_estado = c.detalles_venta[0].venta.fecha_venta.strftime('%d/%m/%Y')

        row_vals = [
            c.marca or '',
            c.modelo_celular or c.nombre or '',
            c.memoria or '',
            c.bateria or '',
            c.color or '',
            str(c.imei or ''),
            str(c.imei2 or ''),
            sede_nombre,
            stock_fila,
            c.proveedor or '',
            c.inventario or '',
            estado_txt,
            c.fecha_creacion.strftime('%d/%m/%Y') if c.fecha_creacion else '',
            detalle_estado,
        ]
        if mostrar_costo:
            row_vals.append(float(c.precio_costo or 0))
        row_vals.extend([
            float(c.precio_minimo or 0),
            float(c.precio_sugerido or 0),
        ])
        rows.append(row_vals)

    # Columnas 1-indexed: IMEI 1 (6), IMEI 2 (7); monedas al final (2 o 3 columnas)
    currency_cols = (15, 16, 17) if mostrar_costo else (15, 16)
    output = build_excel_workbook_bytes(
        sheet_title='Inventario Celulares',
        headers=headers,
        rows=rows,
        text_cols=(6, 7),
        currency_cols=currency_cols,
    )
    fecha_str = obtener_hora_bogota().strftime('%Y%m%d_%H%M')
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'inventario_celulares_{estado}_{fecha_str}.xlsx',
    )


@celulares_bp.route('/imagenes-referencia', methods=['POST'])
@login_required
@admin_required
def guardar_imagen_referencia():
    from models import ReferenceImage
    modelo_celular = request.form.get('modelo_celular', '').strip()
    archivo = request.files.get('imagen')

    if not modelo_celular:
        flash('Debes seleccionar o escribir una referencia/modelo.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    if not archivo or not archivo.filename:
        flash('Debes seleccionar una imagen válida.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    filename = secure_filename(archivo.filename)
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp', '.gif']:
        flash('Formato de imagen no permitido. Usa JPG, PNG, WEBP o GIF.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    nuevo_nombre = f"ref_{int(obtener_hora_bogota().timestamp())}_{filename}"
    upload_folder = os.path.join(current_app.root_path, 'static', 'uploads')
    os.makedirs(upload_folder, exist_ok=True)
    archivo.save(os.path.join(upload_folder, nuevo_nombre))

    ref_img = ReferenceImage.query.filter_by(modelo_celular=modelo_celular).first()
    if not ref_img:
        ref_img = ReferenceImage(modelo_celular=modelo_celular, imagen=nuevo_nombre)
        db.session.add(ref_img)
    else:
        ref_img.imagen = nuevo_nombre
        ref_img.updated_at = obtener_hora_bogota()

    db.session.commit()
    flash(f'Imagen fija asignada a la referencia "{modelo_celular}".', 'success')
    return redirect(url_for('celulares_bp.inventario'))


@celulares_bp.route('/imagenes-referencia/eliminar', methods=['POST'])
@login_required
@admin_required
def eliminar_imagen_referencia():
    from models import ReferenceImage
    modelo_celular = request.form.get('modelo_celular', '').strip()
    ref_img = ReferenceImage.query.filter_by(modelo_celular=modelo_celular).first()
    if ref_img:
        db.session.delete(ref_img)
        db.session.commit()
        flash(f'Imagen fija eliminada para "{modelo_celular}".', 'info')
    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/prestar/<int:id>', methods=['POST'])
@login_required
def prestar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares' and not celular.imei:
        flash('El producto seleccionado no es un celular válido.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    if celular.cantidad_stock <= 0:
        flash(f'El celular "{celular.nombre}" no tiene unidades disponibles en stock para prestar.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    local_vecino = request.form.get('local_vecino', '').strip()
    if not local_vecino:
        flash('Debes indicar el nombre del local vecino o persona que recibe el celular.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        stock_anterior = celular.cantidad_stock
        celular.cantidad_stock -= 1

        nuevo_maneo = Maneo(
            product_id=celular.id,
            local_vecino=local_vecino,
            cantidad=1,
            estado='PENDIENTE'
        )
        db.session.add(nuevo_maneo)

        ajuste = StockAdjustment(
            product_id=celular.id,
            admin_id=current_user.id,
            tipo_movimiento=f'Préstamo (Maneo) a {local_vecino} [IMEI: {celular.imei or celular.sku}]',
            stock_anterior=stock_anterior,
            stock_nuevo=celular.cantidad_stock
        )
        db.session.add(ajuste)

        db.session.commit()
        flash(f'Celular {celular.nombre} (IMEI: {celular.imei}) entregado como préstamo a "{local_vecino}".', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el préstamo del celular: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario', estado='maneo'))


from sqlalchemy.exc import IntegrityError

@celulares_bp.route('/nuevo', methods=['GET', 'POST'])
@login_required
@admin_required
def nuevo_celular():
    if request.method == 'POST':
        marca = request.form.get('marca', '').strip()
        modelo_celular = request.form.get('modelo_celular', '').strip()
        color = request.form.get('color', '').strip()
        bateria = request.form.get('bateria', '').strip()
        memoria = request.form.get('memoria', '').strip()
        imei = request.form.get('imei', '').strip() or None
        imei2 = request.form.get('imei2', '').strip() or None
        proveedor = request.form.get('proveedor', '').strip()
        inventario = request.form.get('inventario', '').strip()

        if imei:
            existente = Product.query.filter_by(imei=imei).first()
            if existente:
                flash(f'El IMEI "{imei}" ya se encuentra registrado en el sistema (Producto: {existente.nombre}). No se pueden duplicar IMEIs.', 'danger')
                return render_template('celulares/form_celular.html', celular=None)
        
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            nombre_completo = f"{tipo_dispositivo} {marca} {modelo_celular} {color} {memoria}".strip()
        else:
            nombre_completo = f"{marca} {modelo_celular} {color} {memoria}".strip()
            
        sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        imagen_filename = None
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                imagen_filename = filename
        
        nuevo = Product(
            nombre=nombre_completo,
            sku=sku_base,
            tipo_inventario='celulares',
            cantidad_stock=1, # Siempre 1 porque es un registro único
            precio_costo=float(precio_costo_str) if precio_costo_str else 0.0,
            precio_minimo=float(precio_minimo_str) if precio_minimo_str else 0.0,
            precio_sugerido=float(precio_sugerido_str) if precio_sugerido_str else 0.0,
            marca=marca,
            modelo_celular=modelo_celular,
            color=color,
            bateria=bateria,
            memoria=memoria,
            imei=imei,
            imei2=imei2,
            proveedor=proveedor,
            inventario=inventario,
            imagen=imagen_filename
        )
        
        target_branch_id = _resolve_celular_branch_id(request.form.get('branch_id'))

        try:
            db.session.add(nuevo)
            db.session.flush()

            # Asignar a la sucursal seleccionada
            b_stock = get_or_create_branch_stock(target_branch_id, nuevo.id, None)
            b_stock.cantidad = 1
            sync_global_product_stock(nuevo.id, None)

            ajuste = StockAdjustment(
                product_id=nuevo.id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento='Ingreso Dispositivo Celular',
                stock_anterior=0,
                stock_nuevo=1
            )
            db.session.add(ajuste)
            db.session.commit()
            flash(f'{tipo_dispositivo} ingresado al inventario exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
            
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei}" ya existe registrado en la base de datos.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar el dispositivo: {str(e)}', 'danger')

    sucursales_activas = Branch.query.order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    default_branch_id = _resolve_celular_branch_id()
    return render_template('celulares/form_celular.html', celular=None, sucursales=sucursales_activas, default_branch_id=default_branch_id)

@celulares_bp.route('/editar/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def editar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('El producto seleccionado no pertenece a este inventario.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if request.method == 'POST':
        imei_val = request.form.get('imei', '').strip() or None
        imei2_val = request.form.get('imei2', '').strip() or None

        if imei_val:
            existente = Product.query.filter(Product.imei == imei_val, Product.id != id).first()
            if existente:
                flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado ({existente.nombre}).', 'danger')
                sucursales_activas = Branch.query.order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
                current_b_id = None
                for bs in celular.branch_stocks:
                    if bs.cantidad > 0:
                        current_b_id = bs.branch_id
                        break
                if not current_b_id and sucursales_activas:
                    current_b_id = sucursales_activas[0].id
                return render_template('celulares/form_celular.html', celular=celular, sucursales=sucursales_activas, default_branch_id=current_b_id)

        celular.marca = request.form.get('marca', '').strip()
        celular.modelo_celular = request.form.get('modelo_celular', '').strip()
        celular.color = request.form.get('color', '').strip()
        celular.bateria = request.form.get('bateria', '').strip()
        celular.memoria = request.form.get('memoria', '').strip()
        celular.imei = imei_val
        celular.imei2 = imei2_val
        celular.proveedor = request.form.get('proveedor', '').strip()
        celular.inventario = request.form.get('inventario', '').strip()
        
        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            celular.nombre = f"{tipo_dispositivo} {celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
        else:
            celular.nombre = f"{celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
            
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        celular.precio_costo = float(precio_costo_str) if precio_costo_str else 0.0
        celular.precio_minimo = float(precio_minimo_str) if precio_minimo_str else 0.0
        celular.precio_sugerido = float(precio_sugerido_str) if precio_sugerido_str else 0.0
        
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                celular.imagen = filename
            
        # Reubicación / Asignación de Sucursal o Bodega
        nueva_branch_id = request.form.get('branch_id')
        if nueva_branch_id:
            try:
                target_b_id = int(nueva_branch_id)
                # Reasignar stock: poner en 0 en otras sedes y 1 en la sede destino
                for bs in celular.branch_stocks:
                    if bs.branch_id == target_b_id:
                        bs.cantidad = 1
                    else:
                        bs.cantidad = 0
                # Si no existía el registro de branch_stock para esa sede, crearlo
                b_stock = get_or_create_branch_stock(target_b_id, celular.id, None)
                b_stock.cantidad = 1
                sync_global_product_stock(celular.id, None)
            except Exception as e_stock:
                current_app.logger.warning(f"Error reasignando sucursal a celular {celular.id}: {e_stock}")

        try:
            db.session.commit()
            flash('Celular actualizado exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al actualizar: {str(e)}', 'danger')
            
    sucursales_activas = Branch.query.order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    # Identificar la sucursal actual del equipo
    current_b_id = None
    for bs in celular.branch_stocks:
        if bs.cantidad > 0:
            current_b_id = bs.branch_id
            break
    if not current_b_id and sucursales_activas:
        current_b_id = sucursales_activas[0].id

    return render_template('celulares/form_celular.html', celular=celular, sucursales=sucursales_activas, default_branch_id=current_b_id)

@celulares_bp.route('/api/historial/<int:id>', methods=['GET'])
@login_required
def api_historial_celular(id):
    """Consulta si un celular tiene historial en otros módulos que impida eliminarlo físicamente."""
    celular = Product.query.get_or_404(id)
    modulos = celular.obtener_modulos_con_historial()
    nombre_mostrar = f"{celular.marca or ''} {celular.modelo_celular or celular.nombre}".strip()
    mensaje = (
        f"No se puede eliminar este equipo porque tiene historial en: {', '.join(modulos)}."
        if modulos else
        "Este equipo no tiene historial operativo vinculado y puede eliminarse físicamente."
    )
    return jsonify({
        'id': celular.id,
        'nombre': nombre_mostrar,
        'imei': celular.imei or '',
        'activo': bool(celular.activo),
        'tiene_historial': bool(modulos),
        'modulos': modulos,
        'mensaje': mensaje
    })

@celulares_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_required
def eliminar_celular(id):
    # Validación estricta de Token Secreto de Administrador
    token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
    token_recibido = request.form.get('token_secreto', '').strip()

    if not token_recibido or token_recibido != token_esperado:
        flash('⚠️ Token secreto incorrecto o no suministrado. Acción de eliminación rechazada por seguridad.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('No es un celular', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    modulos_historial = celular.obtener_modulos_con_historial()
    if modulos_historial:
        modulos_txt = ', '.join(modulos_historial)
        nombre_disp = f"{celular.marca or ''} {celular.modelo_celular or celular.nombre}".strip()
        session['bloqueo_eliminacion_celular'] = {
            'id': celular.id,
            'nombre': nombre_disp,
            'imei': celular.imei or '',
            'modulos': modulos_historial,
            'modulos_txt': modulos_txt
        }
        flash(
            f'No se puede eliminar este equipo ({nombre_disp} | IMEI: {celular.imei or "N/A"}) porque tiene historial en: {modulos_txt}. '
            f'Puedes Inactivarlo / Archivarlo para ocultarlo del inventario, catálogo y POS sin perder la trazabilidad.',
            'warning'
        )
        return redirect(url_for('celulares_bp.inventario'))
    
    try:
        imei_eliminado = celular.imei
        nombre_eliminado = celular.nombre
        
        # Eliminar registros de branch_stocks y ajustes relacionados
        BranchStock.query.filter_by(product_id=celular.id).delete()
        StockAdjustment.query.filter_by(product_id=celular.id).delete()

        db.session.delete(celular)
        db.session.commit()

        AuditLog.registrar(
            action='ELIMINACION_CELULAR',
            user_id=current_user.id,
            motivo=f'Eliminación física autorizada con token de celular {nombre_eliminado} (IMEI: {imei_eliminado}) sin historial previo',
            target_id=id,
            target_type='PRODUCT'
        )

        flash(f'Dispositivo {nombre_eliminado} (IMEI: {imei_eliminado}) eliminado físicamente del inventario.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar el dispositivo: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/inactivar/<int:id>', methods=['POST'])
@login_required
@admin_required
def inactivar_celular(id):
    """Inactiva/archiva un celular para ocultarlo de inventario, catálogo y POS preservando su trazabilidad."""
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('No es un celular', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        celular.activo = False
        db.session.commit()
        session.pop('bloqueo_eliminacion_celular', None)

        AuditLog.registrar(
            action='INACTIVAR_CELULAR',
            user_id=current_user.id,
            motivo=f'Equipo inactivado/archivado: {celular.nombre} (IMEI: {celular.imei or "N/A"})',
            target_id=celular.id,
            target_type='PRODUCT'
        )
        flash(
            f'Equipo "{celular.modelo_celular or celular.nombre}" (IMEI: {celular.imei or "N/A"}) inactivado/archivado correctamente. '
            f'Ya no aparecerá en inventario, catálogo ni POS, manteniendo su trazabilidad histórica.',
            'info'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'Error al inactivar el equipo: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/reactivar/<int:id>', methods=['POST'])
@login_required
@admin_required
def reactivar_celular(id):
    """Reactiva un celular previamente archivado/inactivado."""
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('No es un celular', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        celular.activo = True
        db.session.commit()
        AuditLog.registrar(
            action='REACTIVAR_CELULAR',
            user_id=current_user.id,
            motivo=f'Equipo reactivado en inventario: {celular.nombre} (IMEI: {celular.imei or "N/A"})',
            target_id=celular.id,
            target_type='PRODUCT'
        )
        flash(f'Equipo "{celular.modelo_celular or celular.nombre}" reactivado en el inventario.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al reactivar el equipo: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario', estado='inactivos'))

@celulares_bp.route('/eliminar-lote', methods=['POST'])
@login_required
@admin_required
def eliminar_celulares_lote():
    # Validación estricta de Token Secreto de Administrador
    token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
    token_recibido = request.form.get('token_secreto', '').strip()

    if not token_recibido or token_recibido != token_esperado:
        flash('⚠️ Token secreto incorrecto o no suministrado. Eliminación masiva rechazada por seguridad.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    ids_str = request.form.get('selected_ids', '')
    if not ids_str:
        flash('No seleccionaste ningún equipo para eliminar.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        flash('Lista de celulares inválida.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    eliminados = 0
    bloqueados = []
    try:
        celulares = Product.query.filter(Product.id.in_(ids), Product.tipo_inventario == 'celulares').all()
        for c in celulares:
            modulos_h = c.obtener_modulos_con_historial()
            if modulos_h:
                bloqueados.append({
                    'id': c.id,
                    'nombre': f"{c.marca or ''} {c.modelo_celular or c.nombre}".strip(),
                    'imei': c.imei or '',
                    'modulos': modulos_h,
                    'modulos_txt': ', '.join(modulos_h)
                })
                continue
            
            BranchStock.query.filter_by(product_id=c.id).delete()
            StockAdjustment.query.filter_by(product_id=c.id).delete()
            db.session.delete(c)
            eliminados += 1

        db.session.commit()

        AuditLog.registrar(
            action='ELIMINACION_CELULARES_LOTE',
            user_id=current_user.id,
            motivo=f'Eliminación masiva con token de {eliminados} celulares ({len(bloqueados)} bloqueados por historial)',
            target_id=None,
            target_type='PRODUCT_BATCH'
        )

        if eliminados > 0 and not bloqueados:
            flash(f'Se eliminaron {eliminados} celulares físicamente de forma exitosa.', 'success')
        elif eliminados > 0 and bloqueados:
            session['bloqueo_eliminacion_lote'] = {
                'ids': [b['id'] for b in bloqueados],
                'equipos': bloqueados
            }
            mods_union = sorted({m for b in bloqueados for m in b['modulos']})
            flash(
                f'Se eliminaron {eliminados} equipo(s) sin historial. No se pudieron eliminar {len(bloqueados)} equipo(s) porque tienen historial en: {", ".join(mods_union)}. '
                f'Puedes Inactivarlos / Archivarlos a continuación.',
                'warning'
            )
        else:
            session['bloqueo_eliminacion_lote'] = {
                'ids': [b['id'] for b in bloqueados],
                'equipos': bloqueados
            }
            mods_union = sorted({m for b in bloqueados for m in b['modulos']})
            flash(
                f'No se puede eliminar ningún equipo seleccionado ({len(bloqueados)}) porque tienen historial en: {", ".join(mods_union)}. '
                f'Usa la opción Inactivar / Archivar para ocultarlos sin perder su trazabilidad.',
                'warning'
            )
    except Exception as e:
        db.session.rollback()
        flash(f'Error al procesar la eliminación en lote: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/inactivar-lote', methods=['POST'])
@login_required
@admin_required
def inactivar_celulares_lote():
    """Inactiva/archiva un lote de celulares para que dejen de aparecer en inventario, catálogo y POS."""
    ids_str = request.form.get('selected_ids', '')
    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        flash('No seleccionaste ningún equipo para inactivar.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        celulares = Product.query.filter(Product.id.in_(ids), Product.tipo_inventario == 'celulares').all()
        for c in celulares:
            c.activo = False
        db.session.commit()
        session.pop('bloqueo_eliminacion_lote', None)

        AuditLog.registrar(
            action='INACTIVAR_CELULARES_LOTE',
            user_id=current_user.id,
            motivo=f'Inactivación/archivo en lote de {len(celulares)} celulares',
            target_id=None,
            target_type='PRODUCT_BATCH'
        )
        flash(f'{len(celulares)} equipo(s) inactivados/archivados. Ya no aparecerán en inventario, catálogo ni POS.', 'info')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al inactivar lote: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/enviar-soporte-lote', methods=['POST'])
@login_required
def enviar_soporte_lote():
    ids_str = request.form.get('selected_ids', '')
    if not ids_str:
        flash('No seleccionaste ningún celular para enviar a soporte.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        flash('Lista de equipos inválida.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    technician_id = request.form.get('technician_id', type=int)
    asesor_id = request.form.get('asesor_id', type=int)
    tipo_arreglo = request.form.get('tipo_arreglo', '').strip()
    if tipo_arreglo == 'Otro':
        otro_tipo = request.form.get('tipo_arreglo_otro', '').strip()
        if otro_tipo:
            tipo_arreglo = f"Otro: {otro_tipo}"
    if not tipo_arreglo:
        tipo_arreglo = 'Diagnóstico General / Revisión'
    motivo_falla = request.form.get('motivo_falla', '').strip() or 'Envío en lote a revisión técnica'
    fecha_estimada_str = request.form.get('fecha_estimada', '').strip()

    fecha_estimada = None
    if fecha_estimada_str:
        try:
            fecha_estimada = datetime.strptime(fecha_estimada_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    user_branch_default = current_user.branch_id or (session.get('active_branch_id') or None)
    if not user_branch_default:
        default_b = Branch.query.filter_by(activa=True).first()
        user_branch_default = default_b.id if default_b else 1

    from models import TechnicalService
    celulares = Product.query.filter(Product.id.in_(ids), Product.tipo_inventario == 'celulares').all()

    enviados = 0
    try:
        for p in celulares:
            # Identificar la sede específica de este celular
            p_branch_id = None
            for bs in p.branch_stocks:
                if bs.cantidad > 0:
                    p_branch_id = bs.branch_id
                    break
            if not p_branch_id:
                p_branch_id = user_branch_default

            servicio = TechnicalService(
                origen='INVENTARIO',
                product_id=p.id,
                branch_id=p_branch_id,
                technician_id=technician_id,
                asesor_id=asesor_id,
                created_by_id=current_user.id,
                marca=p.marca,
                modelo=p.modelo_celular or p.nombre,
                imei=p.imei,
                color=p.color,
                motivo_falla=motivo_falla,
                tipo_arreglo=tipo_arreglo,
                estado='EN_REVISION',
                fecha_estimada=fecha_estimada
            )
            db.session.add(servicio)
            p.observacion = f"[EN TALLER / SOPORTE TÉCNICO]: {motivo_falla} | Falla: {tipo_arreglo}"
            enviados += 1

        db.session.commit()

        AuditLog.registrar(
            action='ENVIO_SOPORTE_LOTE',
            user_id=current_user.id,
            motivo=f'Envío en lote de {enviados} celulares a soporte técnico ({tipo_arreglo})',
            target_id=None,
            target_type='TECHNICAL_SERVICE_BATCH'
        )

        flash(f'¡{enviados} celulares fueron enviados a Soporte Técnico exitosamente!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al enviar celulares a soporte: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario'))

def _normalizar_capacidad_memoria(val):
    """Normaliza capacidades quitando espacios y estandarizando mayúsculas (ej. '256 GB' -> '256GB', '1 TB' -> '1T')."""
    if not val:
        return ''
    clean = ''.join(str(val).split()).upper()
    if clean in ('', 'N/A', 'NA', 'NONE', '-'):
        return ''
    if clean in ('1TB', '1000GB', '1024GB'):
        return '1T'
    if clean in ('2TB', '2000GB', '2048GB'):
        return '2T'
    if clean.isdigit() and clean in ('32', '64', '128', '256', '512'):
        return f'{clean}GB'
    return clean

@celulares_bp.route('/api/referencias-modelos', methods=['GET'])
@login_required
def api_referencias_modelos():
    """Devuelve las referencias de celulares desglosadas por capacidad normalizada (ej. '256 GB' y '256GB' unificados)."""
    filas = db.session.query(
        Product.modelo_celular,
        Product.memoria,
        db.func.count(Product.id).label('total'),
        db.func.min(Product.precio_minimo).label('min_p_minimo'),
        db.func.max(Product.precio_minimo).label('max_p_minimo'),
        db.func.min(Product.precio_sugerido).label('min_p_sugerido'),
        db.func.max(Product.precio_sugerido).label('max_p_sugerido'),
        db.func.min(Product.precio_costo).label('min_p_costo'),
        db.func.max(Product.precio_costo).label('max_p_costo')
    ).filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True,
        Product.modelo_celular != None,
        Product.modelo_celular != '',
        Product.cantidad_stock > 0
    ).group_by(Product.modelo_celular, Product.memoria).order_by(Product.modelo_celular.asc(), Product.memoria.asc()).all()

    modelos_map = {}
    for f in filas:
        mod_name = f.modelo_celular
        mem_norm = _normalizar_capacidad_memoria(f.memoria)
        mem_key = mem_norm if mem_norm else '__SIN_MEMORIA__'
        mem_label = mem_norm if mem_norm else 'Sin capacidad / N/A'

        if mod_name not in modelos_map:
            modelos_map[mod_name] = {
                'modelo': mod_name,
                'cantidad': 0,
                'precio_minimo': 0.0,
                'precio_sugerido': 0.0,
                'precio_costo': 0.0,
                'capacidades': []
            }

        entry = modelos_map[mod_name]
        entry['cantidad'] += f.total
        p_min = float(f.max_p_minimo or 0)
        p_sug = float(f.max_p_sugerido or 0)
        p_cos = float(f.max_p_costo or 0)

        if p_min > entry['precio_minimo']:
            entry['precio_minimo'] = p_min
        if p_sug > entry['precio_sugerido']:
            entry['precio_sugerido'] = p_sug
        if p_cos > entry['precio_costo']:
            entry['precio_costo'] = p_cos

        # Unificar capacidades equivalentes (ej. '256 GB' y '256GB' comparten mem_key == '256GB')
        cap_existente = next((c for c in entry['capacidades'] if c['key'] == mem_key), None)
        if cap_existente:
            cap_existente['cantidad'] += f.total
            cap_existente['precio_minimo'] = max(cap_existente['precio_minimo'], p_min)
            cap_existente['precio_sugerido'] = max(cap_existente['precio_sugerido'], p_sug)
            cap_existente['precio_costo'] = max(cap_existente['precio_costo'], p_cos)
        else:
            entry['capacidades'].append({
                'key': mem_key,
                'label': mem_label,
                'cantidad': f.total,
                'precio_minimo': p_min,
                'precio_sugerido': p_sug,
                'precio_costo': p_cos
            })

    data = list(modelos_map.values())
    return jsonify({'success': True, 'modelos': data})

@celulares_bp.route('/editar_precios_masivo', methods=['POST'])
@login_required
@admin_required
def editar_precios_masivo():
    """Actualiza masivamente los precios (costo, mínimo y sugerido) de una referencia y capacidad seleccionada."""
    modelo_celular = request.form.get('modelo_celular', '').strip()
    memoria_celular = request.form.get('memoria_celular', '').strip()
    aplicar_costo = request.form.get('aplicar_costo') == 'on'
    aplicar_minimo = request.form.get('aplicar_minimo') == 'on'
    aplicar_sugerido = request.form.get('aplicar_sugerido') == 'on'

    costo_str = request.form.get('nuevo_precio_costo', '').replace('$', '').replace('.', '').replace(',', '').strip()
    minimo_str = request.form.get('nuevo_precio_minimo', '').replace('$', '').replace('.', '').replace(',', '').strip()
    sugerido_str = request.form.get('nuevo_precio_sugerido', '').replace('$', '').replace('.', '').replace(',', '').strip()

    if not modelo_celular:
        flash('Debe seleccionar una referencia o modelo.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    if not memoria_celular:
        flash('Debe seleccionar la capacidad (memoria) que desea actualizar.', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    if not (aplicar_costo or aplicar_minimo or aplicar_sugerido):
        flash('Debe marcar al menos un precio para actualizar (Costo, Mínimo o Sugerido).', 'warning')
        return redirect(url_for('celulares_bp.inventario'))

    # Buscar celulares activos de ese modelo y filtrar por capacidad normalizada (incluye con o sin espacio)
    todos_modelo = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.modelo_celular == modelo_celular,
        Product.cantidad_stock > 0
    ).all()

    if memoria_celular == '__SIN_MEMORIA__':
        celulares = [c for c in todos_modelo if not _normalizar_capacidad_memoria(c.memoria)]
        cap_desc = 'Sin capacidad / N/A'
    elif memoria_celular != '__TODAS__':
        target_norm = _normalizar_capacidad_memoria(memoria_celular)
        celulares = [c for c in todos_modelo if _normalizar_capacidad_memoria(c.memoria) == target_norm]
        cap_desc = target_norm
    else:
        celulares = todos_modelo
        cap_desc = 'Todas las capacidades'

    if not celulares:
        flash(f'No se encontraron celulares activos de la referencia "{modelo_celular}" ({cap_desc}).', 'info')
        return redirect(url_for('celulares_bp.inventario'))

    count = 0
    for cel in celulares:
        # Aprovechar para dejar estandarizada la memoria sin espacios (ej. '256 GB' -> '256GB')
        mem_estandar = _normalizar_capacidad_memoria(cel.memoria)
        if mem_estandar and cel.memoria != mem_estandar:
            cel.memoria = mem_estandar
        if aplicar_costo and costo_str:
            cel.precio_costo = float(costo_str)
        if aplicar_minimo and minimo_str:
            cel.precio_minimo = float(minimo_str)
        if aplicar_sugerido and sugerido_str:
            cel.precio_sugerido = float(sugerido_str)
        count += 1

    db.session.commit()

    from models import AuditLog
    detalles_cambio = f"Ref: {modelo_celular} ({cap_desc}) | Total: {count} equipos | "
    if aplicar_sugerido and sugerido_str: detalles_cambio += f"Sugerido: ${sugerido_str} "
    if aplicar_minimo and minimo_str: detalles_cambio += f"Minimo: ${minimo_str} "
    if aplicar_costo and costo_str: detalles_cambio += f"Costo: ${costo_str}"

    AuditLog.registrar(
        action='ACTUALIZACION_MASIVA_PRECIOS',
        user_id=current_user.id,
        motivo=f'Edición masiva de precios para {modelo_celular} [{cap_desc}] ({count} equipos)',
        detalles=detalles_cambio
    )

    flash(f'¡Precios actualizados con éxito en {count} celular(es) de "{modelo_celular}" ({cap_desc})!', 'success')
    return redirect(url_for('celulares_bp.inventario', referencia=modelo_celular))

def _norm_texto_cliente(valor):
    texto = str(valor or '').strip().lower()
    if not texto:
        return ''
    return ''.join(
        ch for ch in unicodedata.normalize('NFD', texto)
        if unicodedata.category(ch) != 'Mn'
    )


def _formatear_tiempo_transcurrido(fecha_venta, ahora_ref=None):
    """Devuelve texto amigable en español del tiempo transcurrido desde una compra (ej: '10 meses', '8 días', '1 año y 2 meses')."""
    if not fecha_venta:
        return ''
    if ahora_ref is None:
        ahora_ref = datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)
    f = fecha_venta.replace(tzinfo=None) if getattr(fecha_venta, 'tzinfo', None) else fecha_venta
    ref = ahora_ref.replace(tzinfo=None) if getattr(ahora_ref, 'tzinfo', None) else ahora_ref
    if f > ref:
        return 'hoy'
    dias = (ref.date() - f.date()).days
    if dias <= 0:
        return 'hoy'
    if dias == 1:
        return '1 día'
    if dias < 30:
        return f'{dias} días'

    meses = (ref.year - f.year) * 12 + (ref.month - f.month)
    if ref.day < f.day:
        meses -= 1
    meses = max(1, meses)
    if meses < 12:
        return '1 mes' if meses == 1 else f'{meses} meses'

    anios = meses // 12
    rem_meses = meses % 12
    parte_anio = '1 año' if anios == 1 else f'{anios} años'
    if rem_meses == 0:
        return parte_anio
    parte_mes = '1 mes' if rem_meses == 1 else f'{rem_meses} meses'
    return f'{parte_anio} y {parte_mes}'


def _consultar_clientes_unificados(q='', producto='', page=1, per_page=50):
    """
    Unifica clientes de sale_clients (con prioridad) y clients_directory,
    permite búsqueda en vivo por tokens y filtro por producto comprado,
    y adjunta historial de compras con tiempo transcurrido para campañas personalizadas.
    """
    page = max(1, int(page or 1))
    per_page = max(1, min(200, int(per_page or 50)))
    q_clean = (q or '').strip()
    producto_clean = (producto or '').strip()
    producto_norm = _norm_texto_cliente(producto_clean)
    tokens = [t for t in _norm_texto_cliente(q_clean).split() if t]

    ahora_bogota = datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

    # Mapa de compras por documento (producto, fecha, tiempo transcurrido) y catálogo de productos vendidos
    compras_por_doc = {}
    modelos_por_doc = {}
    productos_set = set()
    rows_compras = db.session.query(
        SaleClient.documento,
        Sale.fecha_venta,
        Product.modelo_celular,
        Product.nombre,
        SaleDetail.nombre_manual
    ).join(
        Sale, Sale.id == SaleClient.sale_id
    ).join(
        SaleDetail, SaleDetail.sale_id == Sale.id
    ).outerjoin(
        Product, Product.id == SaleDetail.product_id
    ).order_by(
        Sale.fecha_venta.desc()
    ).all()

    seen_doc_prod = set()
    for doc_m, sale_fecha, mod_cel, prod_nom, nom_man in rows_compras:
        d_key = (doc_m or '').strip().lower()
        prod_label = (prod_nom or mod_cel or nom_man or '').strip()
        if prod_label:
            productos_set.add(prod_label)
        if not d_key or not prod_label:
            continue

        partes = ' '.join(filter(None, [mod_cel, prod_nom, nom_man]))
        if partes:
            modelos_por_doc[d_key] = (modelos_por_doc.get(d_key, '') + ' ' + _norm_texto_cliente(partes)).strip()

        dedup_key = (d_key, _norm_texto_cliente(prod_label))
        if dedup_key in seen_doc_prod:
            continue
        seen_doc_prod.add(dedup_key)

        compras_por_doc.setdefault(d_key, []).append({
            'producto': prod_label,
            'fecha_str': sale_fecha.strftime('%d/%m/%Y') if sale_fecha else '',
            'tiempo': _formatear_tiempo_transcurrido(sale_fecha, ahora_bogota)
        })

    productos_disponibles = sorted(productos_set, key=_norm_texto_cliente)

    # 1. SaleClient: tomar el registro más reciente por documento (prioridad)
    subquery = db.session.query(
        db.func.max(SaleClient.id).label('max_id')
    ).group_by(SaleClient.documento).subquery()

    sale_rows = db.session.query(
        SaleClient.documento,
        SaleClient.nombre,
        SaleClient.telefono,
        SaleClient.email,
        SaleClient.direccion
    ).filter(SaleClient.id == subquery.c.max_id).all()

    clientes_map = {}
    for doc, nom, tel, email, direc in sale_rows:
        doc_clean = (doc or '').strip()
        key = doc_clean.lower()
        if not key or key in clientes_map:
            continue
        compras_cli = compras_por_doc.get(key, [])
        primera = compras_cli[0] if compras_cli else {}
        clientes_map[key] = {
            'documento': doc_clean,
            'nombre': (nom or '').strip(),
            'telefono': (tel or '').strip() if tel and str(tel).strip().upper() != 'N/A' else '',
            'email': (email or '').strip() or None,
            'direccion': (direc or '').strip() or None,
            'fuente': 'ventas',
            'modelos': modelos_por_doc.get(key, ''),
            'compras': compras_cli,
            'producto_campana': primera.get('producto', ''),
            'tiempo_campana': primera.get('tiempo', ''),
            'fecha_campana': primera.get('fecha_str', '')
        }
    total_sale_clients = len(clientes_map)

    # 2. ClientDirectory: agregar solo documentos que no existan en sale_clients
    dir_rows = db.session.query(
        ClientDirectory.documento,
        ClientDirectory.nombre,
        ClientDirectory.telefono,
        ClientDirectory.email,
        ClientDirectory.direccion
    ).all()

    total_directory_only = 0
    for doc, nom, tel, email, direc in dir_rows:
        doc_clean = (doc or '').strip()
        key = doc_clean.lower()
        if not key or key in clientes_map:
            continue
        total_directory_only += 1
        clientes_map[key] = {
            'documento': doc_clean,
            'nombre': (nom or '').strip(),
            'telefono': (tel or '').strip() if tel else '',
            'email': (email or '').strip() or None,
            'direccion': (direc or '').strip() or None,
            'fuente': 'directorio',
            'modelos': '',
            'compras': [],
            'producto_campana': '',
            'tiempo_campana': '',
            'fecha_campana': ''
        }

    todos = list(clientes_map.values())

    if producto_norm:
        filtrados_prod = []
        for c in todos:
            match_compra = next(
                (comp for comp in c['compras'] if producto_norm in _norm_texto_cliente(comp['producto'])),
                None
            )
            if match_compra:
                c['producto_campana'] = match_compra['producto']
                c['tiempo_campana'] = match_compra['tiempo']
                c['fecha_campana'] = match_compra['fecha_str']
                filtrados_prod.append(c)
        todos = filtrados_prod

    if tokens:
        filtrados = []
        for c in todos:
            haystack = _norm_texto_cliente(
                f"{c['nombre']} {c['documento']} {c['telefono']} {c['email'] or ''} {c['direccion'] or ''} {c['modelos']}"
            )
            if all(tok in haystack for tok in tokens):
                filtrados.append(c)
        todos = filtrados

    todos.sort(key=lambda c: _norm_texto_cliente(c['nombre']))

    total = len(todos)
    total_pages = max(1, math.ceil(total / per_page))
    if page > total_pages:
        page = total_pages
    start = (page - 1) * per_page
    items = todos[start:start + per_page]

    return {
        'items': items,
        'total': total,
        'page': page,
        'per_page': per_page,
        'total_pages': total_pages,
        'has_prev': page > 1,
        'has_next': page < total_pages,
        'total_global': total_sale_clients + total_directory_only,
        'productos_disponibles': productos_disponibles
    }


@celulares_bp.route('/clientes')
@login_required
def clientes():
    if current_user.rol not in ['admin', 'coordinador', 'vendedor']:
        abort(403)
    q = request.args.get('q', '').strip()
    producto = request.args.get('producto', '').strip()
    page = request.args.get('page', 1, type=int) or 1
    res = _consultar_clientes_unificados(q=q, producto=producto, page=page, per_page=50)
    lotes_importacion = ClientImportBatch.query.order_by(ClientImportBatch.fecha_creacion.desc()).limit(25).all()
    return render_template(
        'celulares/clientes.html',
        clientes=res['items'],
        paginacion=res,
        q=q,
        producto=producto,
        productos_disponibles=res['productos_disponibles'],
        lotes_importacion=lotes_importacion
    )


@celulares_bp.route('/clientes/buscar-ajax')
@login_required
def buscar_clientes_ajax():
    if current_user.rol not in ['admin', 'coordinador', 'vendedor']:
        return jsonify({'error': 'Acceso denegado'}), 403
    q = request.args.get('q', '').strip()
    producto = request.args.get('producto', '').strip()
    page = request.args.get('page', 1, type=int) or 1
    res = _consultar_clientes_unificados(q=q, producto=producto, page=page, per_page=50)
    items_json = []
    for c in res['items']:
        tel = c['telefono'] or ''
        items_json.append({
            'documento': c['documento'],
            'nombre': c['nombre'],
            'telefono': tel,
            'email': c['email'] or '',
            'direccion': c['direccion'] or '',
            'fuente': c['fuente'],
            'compras': c['compras'],
            'producto_campana': c['producto_campana'],
            'tiempo_campana': c['tiempo_campana'],
            'fecha_campana': c['fecha_campana'],
            'detalle_url': url_for('celulares_bp.detalle_cliente', documento=c['documento'])
        })
    return jsonify({
        'items': items_json,
        'total': res['total'],
        'page': res['page'],
        'per_page': res['per_page'],
        'total_pages': res['total_pages'],
        'has_prev': res['has_prev'],
        'has_next': res['has_next'],
        'total_global': res['total_global']
    })


@celulares_bp.route('/clientes/plantilla-csv')
@login_required
@admin_required
def descargar_plantilla_clientes_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['nombre', 'documento', 'telefono', 'email', 'direccion'])
    writer.writerow(['Juan Carlos Pérez', '1020304050', '3001234567', 'cliente@correo.com', 'Cra 10 # 20-30'])
    bytes_out = io.BytesIO(output.getvalue().encode('utf-8-sig'))
    bytes_out.seek(0)
    return send_file(
        bytes_out,
        mimetype='text/csv; charset=utf-8',
        as_attachment=True,
        download_name='plantilla_clientes_phonestoredc.csv'
    )


@celulares_bp.route('/clientes/importar', methods=['POST'])
@login_required
@admin_required
def importar_clientes_csv():
    archivo = request.files.get('archivo_csv')
    if not archivo or not archivo.filename:
        flash('Debes seleccionar un archivo CSV (UTF-8) para importar.', 'danger')
        return redirect(url_for('celulares_bp.clientes'))

    nombre_archivo = secure_filename(archivo.filename) or 'clientes_importados.csv'
    if not nombre_archivo.lower().endswith('.csv'):
        flash('El archivo debe tener extensión .csv (UTF-8).', 'danger')
        return redirect(url_for('celulares_bp.clientes'))

    raw_bytes = archivo.read()
    if not raw_bytes:
        flash('El archivo CSV está vacío.', 'warning')
        return redirect(url_for('celulares_bp.clientes'))

    texto = None
    for enc in ('utf-8-sig', 'utf-8', 'latin-1'):
        try:
            texto = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue

    if texto is None:
        flash('No se pudo leer la codificación del CSV. Guárdalo en formato CSV UTF-8.', 'danger')
        return redirect(url_for('celulares_bp.clientes'))

    # Detectar delimitador automáticamente (, o ;) manteniendo soporte estándar CSV
    sample = texto[:4096]
    delimiter = ';' if sample.count(';') > sample.count(',') else ','
    reader = csv.DictReader(io.StringIO(texto), delimiter=delimiter)

    if not reader.fieldnames:
        flash('El CSV no contiene encabezados válidos.', 'danger')
        return redirect(url_for('celulares_bp.clientes'))

    # Normalizar encabezados y exigir las 5 columnas exactas requeridas
    field_map = {str(col).strip().lower(): col for col in reader.fieldnames if col is not None}
    columnas_req = {'nombre', 'documento', 'telefono', 'email', 'direccion'}
    faltantes = sorted(columnas_req - set(field_map.keys()))
    if faltantes:
        flash(
            f"Faltan columnas obligatorias en el CSV: {', '.join(faltantes)}. "
            f"Columnas esperadas: nombre, documento, telefono, email, direccion.",
            'danger'
        )
        return redirect(url_for('celulares_bp.clientes'))

    # Precargar documentos existentes en sale_clients y clients_directory
    docs_sale = {
        str(r[0]).strip().lower()
        for r in db.session.query(SaleClient.documento).distinct().all()
        if r[0] and str(r[0]).strip()
    }
    docs_dir = {
        str(r[0]).strip().lower()
        for r in db.session.query(ClientDirectory.documento).distinct().all()
        if r[0] and str(r[0]).strip()
    }
    docs_existentes_bd = docs_sale | docs_dir
    docs_en_archivo = set()

    filas_nuevas = []
    total_omitidos = 0
    errores_filas = []

    for idx_fila, row in enumerate(reader, start=2):
        doc_val = (row.get(field_map['documento']) or '').strip()
        nom_val = (row.get(field_map['nombre']) or '').strip()
        tel_raw = (row.get(field_map['telefono']) or '').strip()
        email_raw = (row.get(field_map['email']) or '').strip()
        dir_raw = (row.get(field_map['direccion']) or '').strip()

        if not doc_val and not nom_val:
            continue

        if not doc_val or not nom_val:
            errores_filas.append(f"Fila {idx_fila}: falta nombre o documento.")
            continue

        doc_val = doc_val[:50]
        nom_val = nom_val[:150]
        doc_key = doc_val.lower()

        if doc_key in docs_existentes_bd or doc_key in docs_en_archivo:
            total_omitidos += 1
            continue

        docs_en_archivo.add(doc_key)
        filas_nuevas.append({
            'documento': doc_val,
            'nombre': nom_val,
            'telefono': tel_raw[:50] if tel_raw else None,
            'email': email_raw[:120] if email_raw else None,
            'direccion': dir_raw[:200] if dir_raw else None
        })

    if not filas_nuevas and total_omitidos == 0:
        msg_err = f" Errores: {' | '.join(errores_filas[:5])}" if errores_filas else ''
        flash(f'No se encontraron filas válidas para importar.{msg_err}', 'warning')
        return redirect(url_for('celulares_bp.clientes'))

    try:
        lote = ClientImportBatch(
            archivo=nombre_archivo[:255],
            total_insertados=len(filas_nuevas),
            total_omitidos=total_omitidos,
            estado='activo',
            usuario_id=current_user.id
        )
        db.session.add(lote)
        db.session.flush()

        objetos = [
            ClientDirectory(
                documento=f['documento'],
                nombre=f['nombre'],
                telefono=f['telefono'],
                email=f['email'],
                direccion=f['direccion'],
                origen='importacion',
                import_batch_id=lote.id
            )
            for f in filas_nuevas
        ]
        if objetos:
            db.session.add_all(objetos)

        AuditLog.registrar(
            action='IMPORTAR_CLIENTES_MASIVO',
            user_id=current_user.id,
            motivo=f"Importación CSV '{nombre_archivo}': {len(filas_nuevas)} insertados, {total_omitidos} omitidos (Lote #{lote.id})",
            target_id=lote.id,
            target_type='CLIENT_IMPORT_BATCH',
            detalles=f"Errores de formato: {len(errores_filas)}"
        )
        db.session.commit()

        resumen = (
            f"✅ Lote #{lote.id} procesado ({nombre_archivo}): "
            f"{len(filas_nuevas)} clientes importados, {total_omitidos} omitidos por ya existir."
        )
        if errores_filas:
            muestra = ' | '.join(errores_filas[:3])
            resumen += f" ⚠️ {len(errores_filas)} fila(s) con error: {muestra}"
        flash(resumen, 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al importar el lote (se revirtió automáticamente sin cambios): {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.clientes'))


@celulares_bp.route('/clientes/importar/<int:batch_id>/revertir', methods=['POST'])
@login_required
@admin_required
def revertir_lote_clientes(batch_id):
    token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
    token_recibido = request.form.get('token_secreto', '').strip()
    if not token_recibido or token_recibido != token_esperado:
        flash('⚠️ PIN de seguridad incorrecto. Reversión masiva rechazada.', 'danger')
        return redirect(url_for('celulares_bp.clientes'))

    lote = ClientImportBatch.query.get_or_404(batch_id)
    if lote.estado == 'revertido':
        flash(f'El Lote #{lote.id} ya había sido revertido anteriormente.', 'warning')
        return redirect(url_for('celulares_bp.clientes'))

    try:
        eliminados = ClientDirectory.query.filter_by(import_batch_id=lote.id).delete(synchronize_session=False)
        lote.estado = 'revertido'
        AuditLog.registrar(
            action='REVERTIR_LOTE_CLIENTES',
            user_id=current_user.id,
            motivo=f"Reversión masiva del Lote #{lote.id} ({lote.archivo}): {eliminados} clientes eliminados de clients_directory",
            target_id=lote.id,
            target_type='CLIENT_IMPORT_BATCH'
        )
        db.session.commit()
        flash(
            f"🔄 Lote #{lote.id} ({lote.archivo}) revertido exitosamente: "
            f"se eliminaron {eliminados} registros importados sin tocar ventas ni otros lotes.",
            'success'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'Error al revertir el Lote #{lote.id}: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.clientes'))


@celulares_bp.route('/clientes/detalle/<path:documento>')
@login_required
def detalle_cliente(documento):
    if current_user.rol not in ['admin', 'coordinador', 'vendedor']:
        abort(403)
    doc_clean = (documento or '').strip()
    registros = SaleClient.query.filter_by(documento=doc_clean).order_by(SaleClient.id.desc()).all()
    if registros:
        cliente_info = registros[0]
        return render_template(
            'celulares/detalle_cliente.html',
            cliente=cliente_info,
            registros=registros,
            solo_directorio=False
        )

    cliente_dir = ClientDirectory.query.filter_by(documento=doc_clean).first()
    if not cliente_dir:
        flash('Cliente no encontrado.', 'warning')
        return redirect(url_for('celulares_bp.clientes'))

    return render_template(
        'celulares/detalle_cliente.html',
        cliente=cliente_dir,
        registros=[],
        solo_directorio=True
    )


@celulares_bp.route('/api/cliente/buscar')
@login_required
def api_buscar_cliente():
    documento = request.args.get('documento', '').strip()
    if not documento:
        return jsonify({'encontrado': False})

    cliente = SaleClient.query.filter_by(documento=documento).order_by(SaleClient.id.desc()).first()
    if cliente:
        return jsonify({
            'encontrado': True,
            'nombre': cliente.nombre,
            'telefono': cliente.telefono or '',
            'email': cliente.email or '',
            'direccion': cliente.direccion or '',
            'fuente': 'sale_clients'
        })

    cliente_dir = ClientDirectory.query.filter_by(documento=documento).first()
    if cliente_dir:
        return jsonify({
            'encontrado': True,
            'nombre': cliente_dir.nombre,
            'telefono': cliente_dir.telefono or '',
            'email': cliente_dir.email or '',
            'direccion': cliente_dir.direccion or '',
            'fuente': 'clients_directory'
        })

    return jsonify({'encontrado': False})

@celulares_bp.route('/venta', methods=['GET', 'POST'])
@login_required
def venta():
    # Mostrar solo celulares que están en stock
    celulares_disponibles = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True,
        Product.cantidad_stock > 0
    ).all()
    
    if request.method == 'POST':
        celular_id = request.form.get('celular_id')
        precio_venta_final = float(request.form.get('precio_venta_final', 0.0))
        
        # Pagos mixtos
        metodos_pago = request.form.getlist('metodo_pago[]')
        montos_pago = request.form.getlist('monto_pago[]')
        
        if not celular_id or not metodos_pago or not montos_pago:
            flash('Datos incompletos para la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        celular = Product.query.get(celular_id)
        if not celular or celular.cantidad_stock < 1:
            flash('El celular seleccionado no está disponible en stock.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        if precio_venta_final < float(celular.precio_minimo) and current_user.rol != 'admin':
            flash(f'El precio de venta no puede ser menor al mínimo permitido (${float(celular.precio_minimo or 0):,.0f}).'.replace(',', '.'), 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Crear la Venta General (Se registrará en cajas)
        nueva_venta = Sale(
            vendedor_id=current_user.id,
            monto_total=precio_venta_final,
            # metode_pago is legacy, we can put the primary one or 'mixto'
            metodo_pago=metodos_pago[0] if len(metodos_pago) == 1 else 'mixto',
            tipo_venta='celulares'
        )
        db.session.add(nueva_venta)
        db.session.flush()
        
        # Registrar pagos
        suma_pagos = 0.0
        for mp, monto in zip(metodos_pago, montos_pago):
            monto_float = float(monto)
            if monto_float > 0:
                pago = SalePayment(
                    sale_id=nueva_venta.id,
                    metodo_pago=mp,
                    monto=monto_float
                )
                db.session.add(pago)
                suma_pagos += monto_float
                
        if abs(suma_pagos - precio_venta_final) > 0.01:
            db.session.rollback()
            flash('La suma de los métodos de pago no coincide con el total de la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Registrar detalle
        detalle = SaleDetail(
            sale_id=nueva_venta.id,
            product_id=celular.id,
            cantidad_vendida=1,
            precio_venta_final=precio_venta_final
        )
        db.session.add(detalle)
        
        # Descontar stock
        celular.cantidad_stock -= 1

        # Registrar factura al proveedor si corresponde
        if celular.proveedor:
            from models import Provider, ProviderInvoice
            provider_obj = Provider.query.filter(Provider.nombre.ilike(celular.proveedor.strip())).first()
            if provider_obj and celular.precio_costo and float(celular.precio_costo) > 0:
                ref_factura = celular.modelo_celular if celular.modelo_celular else celular.nombre
                if celular.imei:
                    ref_factura = f"{ref_factura} (IMEI: {celular.imei})"
                factura_prov = ProviderInvoice(
                    provider_id=provider_obj.id,
                    sale_id=nueva_venta.id,
                    monto_total=float(celular.precio_costo),
                    numero_factura=ref_factura,
                    descripcion=f"Venta #{nueva_venta.id}"
                )
                db.session.add(factura_prov)
        
        try:
            db.session.commit()
            flash('Venta de celular registrada exitosamente.', 'success')
            return redirect(url_for('celulares_bp.historial_ventas'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar la venta: {str(e)}', 'danger')
            
    return render_template('celulares/venta.html', celulares=celulares_disponibles)

def _es_celular_historial(prod):
    """Retorna True si el producto es celular propio o celular externo (excluye accesorios externos)."""
    if not prod:
        return False
    if prod.tipo_inventario == 'celulares':
        return True
    if prod.tipo_inventario == 'externos' and not str(prod.sku or '').startswith('EXTACC-'):
        return True
    return False


@celulares_bp.route('/ventas/historial')
@login_required
def historial_ventas():
    from sqlalchemy.orm import joinedload
    from sqlalchemy import and_
    filtro_inventario = request.args.get('inventario', '').strip()
    filtro_metodo = request.args.get('metodo_pago', '').strip().lower()
    q_cliente = request.args.get('q', '').strip()

    es_celular_sql = or_(
        Product.tipo_inventario == 'celulares',
        and_(Product.tipo_inventario == 'externos', ~Product.sku.like('EXTACC-%'))
    )

    # Obtener opciones únicas de inventario para el filtro
    inventarios_disponibles = db.session.query(Product.inventario).filter(
        es_celular_sql,
        Product.inventario != None,
        Product.inventario != ''
    ).distinct().all()
    inventarios_disponibles = [inv[0] for inv in inventarios_disponibles if inv[0]]

    # Obtener las ventas donde haya al menos un detalle de celular (propio o externo de proveedor)
    query = Sale.query.options(
        joinedload(Sale.cliente),
        joinedload(Sale.vendedor),
        joinedload(Sale.pagos),
        joinedload(Sale.branch),
        joinedload(Sale.detalles).joinedload(SaleDetail.producto)
    ).join(SaleDetail).join(Product).filter(es_celular_sql)

    if current_user.rol in ['admin', 'coordinador'] and session.get('active_branch_id'):
        query = query.filter(Sale.branch_id == int(session['active_branch_id']))
    elif current_user.rol == 'vendedor' and current_user.branch_id:
        query = query.filter(Sale.branch_id == current_user.branch_id)
    
    if filtro_inventario:
        query = query.filter(Product.inventario == filtro_inventario)
        
    ventas_celulares = query.order_by(Sale.fecha_venta.desc()).all()
    
    # Para la vista, queremos mostrar datos específicos incluyendo cliente y método de pago
    datos_historial = []
    vistos_detalle = set()
    for v in ventas_celulares:
        # Verificar filtro de método de pago
        metodos_venta = []
        if v.pagos:
            for p in v.pagos:
                m_cod = (p.metodo_pago or 'efectivo').lower().strip()
                if m_cod == 'bolt':
                    m_cod = 'bold'
                if m_cod == 'sitecredito':
                    m_cod = 'sistecredito'
                metodos_venta.append(m_cod)
            if len(v.pagos) > 1:
                metodos_venta.append('mixto')
        else:
            m_cod = (v.metodo_pago or 'efectivo').lower().strip()
            if m_cod == 'bolt':
                m_cod = 'bold'
            if m_cod == 'sitecredito':
                m_cod = 'sistecredito'
            metodos_venta.append(m_cod)

        if filtro_metodo and filtro_metodo not in metodos_venta:
            continue

        cli_obj = v.cliente
        cli_nombre = cli_obj.nombre if (cli_obj and cli_obj.nombre) else 'Consumidor Final'
        cli_doc = cli_obj.documento if (cli_obj and cli_obj.documento) else 'N/A'
        cli_tel = cli_obj.telefono if (cli_obj and cli_obj.telefono) else 'N/A'
        sede_nom = v.branch.nombre if v.branch else (v.sucursal or 'Principal')

        detalles_cel = [d for d in v.detalles if _es_celular_historial(d.producto)]
        for d in detalles_cel:
            if d.id in vistos_detalle:
                continue
            vistos_detalle.add(d.id)

            if q_cliente:
                q_low = q_cliente.lower()
                texto_busq = f"{v.id} {v.numero_factura or ''} {cli_nombre} {cli_doc} {cli_tel} {d.producto.nombre} {d.producto.imei or ''} {d.producto.proveedor or ''} {v.vendedor.nombre if v.vendedor else ''}".lower()
                if q_low not in texto_busq:
                    continue

            inv_label = d.producto.inventario
            if not inv_label:
                if d.producto.tipo_inventario == 'externos':
                    inv_label = f"Externo ({d.producto.proveedor})" if d.producto.proveedor else 'Externo'
                else:
                    inv_label = 'N/A'

            datos_historial.append({
                'id_detalle': d.id,
                'id_venta': v.id,
                'numero_factura': v.numero_factura or f"#{v.id}",
                'fecha': v.fecha_venta,
                'vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                'sede': sede_nom,
                'cliente_nombre': cli_nombre,
                'cliente_documento': cli_doc,
                'cliente_telefono': cli_tel,
                'celular': f"{d.producto.nombre} (IMEI: {d.producto.imei or 'N/A'})",
                'inventario': inv_label,
                'precio_venta': d.precio_venta_final,
                'metodo_pago': v.metodo_pago_display,
                'pagos_detalle': [f"{p.metodo_pago_cliente}: ${float(p.monto or 0):,.0f}".replace(',', '.') for p in (v.pagos or [])],
                'ok_inventario': getattr(d, 'ok_inventario', False)
            })
            
    return render_template('celulares/historial_ventas.html', 
                           historial=datos_historial, 
                           inventarios_disponibles=inventarios_disponibles,
                           filtro_inventario=filtro_inventario,
                           filtro_metodo=filtro_metodo,
                           q_cliente=q_cliente)

@celulares_bp.route('/toggle_ok_inventario/<int:detail_id>', methods=['POST'])
@login_required
@admin_required
def toggle_ok_inventario(detail_id):
    detalle = SaleDetail.query.get_or_404(detail_id)
    detalle.ok_inventario = not detalle.ok_inventario
    db.session.commit()
    return jsonify({'success': True, 'ok_inventario': detalle.ok_inventario})



import pandas as pd
import io

@celulares_bp.route('/descargar_plantilla')
@login_required
@admin_required
def descargar_plantilla():
    import openpyxl
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws_main = wb.active
    ws_main.title = 'Plantilla Celulares'

    # Catálogo enfocado: Apple, Samsung y Ray-Ban Meta
    catalogo_tipos = [
        'Celular',
        'Computador',
        'Tablet',
        'Gafas Inteligentes',
        'Smartwatch',
        'Otro'
    ]

    catalogo_marcas = [
        'Apple',
        'Samsung',
        'Meta',
        'Android'
    ]

    catalogo_modelos = [
        # Apple - iPhones
        'iPhone 11', 'iPhone 11 Pro', 'iPhone 11 Pro Max',
        'iPhone 12', 'iPhone 12 Mini', 'iPhone 12 Pro', 'iPhone 12 Pro Max',
        'iPhone 13', 'iPhone 13 Mini', 'iPhone 13 Pro', 'iPhone 13 Pro Max',
        'iPhone 14', 'iPhone 14 Plus', 'iPhone 14 Pro', 'iPhone 14 Pro Max',
        'iPhone 15', 'iPhone 15 Plus', 'iPhone 15 Pro', 'iPhone 15 Pro Max',
        'iPhone 16', 'iPhone 16 Plus', 'iPhone 16 Pro', 'iPhone 16 Pro Max',
        'iPhone 17', 'iPhone 17 Air', 'iPhone 17 Pro', 'iPhone 17 Pro Max',
        'iPhone 18', 'iPhone 18 Duo', 'iPhone 18 Pro', 'iPhone 18 Pro Max',
        # Apple - iPads, MacBooks, Apple Watch & AirPods
        'MacBook Neo', 'MacBook Air M5', 'MacBook Pro M5', 'MacBook Pro M5 Pro', 'MacBook Pro M5 Max',
        'AirPods Serie 4 (AirPods 4)', 'AirPods Serie 5 (AirPods 5)', 'AirPods Pro 3',
        'Apple Watch Serie 11 (42mm)', 'Apple Watch Serie 11 (46mm)', 'Apple Watch Ultra 3 (49mm)',
        # Samsung - Serie S24, S25, S26, Z Fold/Flip
        'Galaxy S24', 'Galaxy S24 Plus', 'Galaxy S24 Ultra',
        'Galaxy S25', 'Galaxy S25 Plus', 'Galaxy S25 Ultra', 'Galaxy S25 Slim',
        'Galaxy S26', 'Galaxy S26 Plus', 'Galaxy S26 Ultra',
        'Galaxy Z Fold 6', 'Galaxy Z Flip 6', 'Galaxy Z Fold 7', 'Galaxy Z Flip 7',
        # Meta (Ray-Ban & Oakley)
        'Ray-Ban Meta Wayfarer (Standard)', 'Ray-Ban Meta Wayfarer (Large)',
        'Ray-Ban Meta Headliner', 'Ray-Ban Meta Skyler',
        'Oakley Meta Performance Edition', 'Oakley Meta Radar EV Edition', 'Oakley Meta Holbrook Smart',
        # Android (Xiaomi / POCO / Redmi)
        'Xiaomi 15 Ultra', 'Xiaomi 15 Pro', 'Xiaomi 15', 'Xiaomi 14 Ultra', 'Xiaomi 14T Pro', 'Xiaomi 14T', 'Xiaomi MIX Flip',
        'POCO F7 Pro', 'POCO F7', 'POCO F6 Pro', 'POCO F6', 'POCO X7 Pro', 'POCO X6 Pro',
        'Redmi Note 14 Pro+ 5G', 'Redmi Note 14 Pro 5G', 'Redmi Note 14 5G', 'Redmi Note 13 Pro+ 5G', 'Redmi 14C'
    ]

    from models import Branch
    sucursales_db = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).all()
    catalogo_sucursales = [b.nombre for b in sucursales_db] if sucursales_db else ['BODEGA CENTRAL', 'TIENDA 1']

    # Hoja oculta con las listas del catálogo
    ws_cat = wb.create_sheet(title='_Catalogos')
    ws_cat.sheet_state = 'hidden'

    for idx, item in enumerate(catalogo_tipos, start=1):
        ws_cat.cell(row=idx, column=1, value=item)
    for idx, item in enumerate(catalogo_marcas, start=1):
        ws_cat.cell(row=idx, column=2, value=item)
    for idx, item in enumerate(catalogo_modelos, start=1):
        ws_cat.cell(row=idx, column=3, value=item)
    for idx, item in enumerate(catalogo_sucursales, start=1):
        ws_cat.cell(row=idx, column=4, value=item)

    # Cabeceras
    columnas = [
        'TIPO DISPOSITIVO', 'MARCA', 'REFERENCIA', 'CAPACIDAD', 
        'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 
        'SUCURSAL', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO'
    ]

    header_font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    align_center = Alignment(horizontal='center', vertical='center')

    for col_idx, col_name in enumerate(columnas, start=1):
        cell = ws_main.cell(row=1, column=col_idx, value=col_name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = align_center

    # Validaciones de Datos (Listas desplegables en Excel)
    dv_tipo = DataValidation(type='list', formula1=f"='_Catalogos'!$A$1:$A${len(catalogo_tipos)}", allow_blank=True)
    dv_tipo.error = 'Seleccione un tipo de dispositivo válido'
    dv_tipo.errorTitle = 'Tipo Inválido'
    ws_main.add_data_validation(dv_tipo)
    dv_tipo.add('A2:A1000')

    dv_marca = DataValidation(type='list', formula1=f"='_Catalogos'!$B$1:$B${len(catalogo_marcas)}", allow_blank=True)
    dv_marca.error = 'Seleccione una marca válida (Apple, Samsung o Ray-Ban Meta)'
    dv_marca.errorTitle = 'Marca Inválida'
    ws_main.add_data_validation(dv_marca)
    dv_marca.add('B2:B1000')

    dv_modelo = DataValidation(type='list', formula1=f"='_Catalogos'!$C$1:$C${len(catalogo_modelos)}", allow_blank=True)
    dv_modelo.error = 'Seleccione una referencia/modelo del catálogo'
    dv_modelo.errorTitle = 'Referencia Inválida'
    ws_main.add_data_validation(dv_modelo)
    dv_modelo.add('C2:C1000')

    dv_sucursal = DataValidation(type='list', formula1=f"='_Catalogos'!$D$1:$D${len(catalogo_sucursales)}", allow_blank=True)
    dv_sucursal.error = 'Seleccione una sucursal o bodega válida'
    dv_sucursal.errorTitle = 'Sucursal Inválida'
    ws_main.add_data_validation(dv_sucursal)
    dv_sucursal.add('J2:J1000')

    # Anchos de columna cómodos para visualización
    column_widths = {
        'A': 22, 'B': 18, 'C': 34, 'D': 16,
        'E': 14, 'F': 16, 'G': 20, 'H': 20,
        'I': 20, 'J': 24, 'K': 18, 'L': 16, 'M': 16, 'N': 16
    }
    for col, width in column_widths.items():
        ws_main.column_dimensions[col].width = width

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, download_name='plantilla_celulares.xlsx', as_attachment=True, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@celulares_bp.route('/importar_excel', methods=['POST'])
@login_required
@admin_required
def importar_excel():
    if 'archivo_excel' not in request.files:
        flash('No se subió ningún archivo.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    file = request.files['archivo_excel']
    if file.filename == '':
        flash('El archivo está vacío.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if not file.filename.endswith(('.xlsx', '.xls')):
        flash('Formato de archivo no válido. Debe ser Excel (.xlsx o .xls).', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    try:
        df = pd.read_excel(file)
        # Normalizar nombres de columnas (quitar espacios, tildes y pasar a mayúsculas) y aceptar alias del Excel exportado
        alias_cols = {
            'REFERENCIA / MODELO': 'REFERENCIA',
            'REFERENCIA/MODELO': 'REFERENCIA',
            'MODELO': 'REFERENCIA',
            'PRECIO COSTO': 'COSTO',
            'PRECIO MINIMO': 'P. MINIMO',
            'PRECIO SUGERIDO': 'P. SUGERIDO',
            'SEDE ACTUAL': 'SUCURSAL',
            'SEDE': 'SUCURSAL',
        }
        cols_norm = []
        for c in df.columns:
            c_clean = _norm_texto_cliente(c).upper()
            c_clean = ' '.join(c_clean.split())
            cols_norm.append(alias_cols.get(c_clean, c_clean))
        df.columns = cols_norm
        
        columnas_esperadas = ['MARCA', 'REFERENCIA', 'CAPACIDAD', 'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO']
        
        for col in columnas_esperadas:
            if col not in df.columns:
                flash(f'El archivo no tiene la columna requerida: {col}', 'danger')
                return redirect(url_for('celulares_bp.inventario'))
                
        # Limpiar NaNs
        df = df.fillna('')
        
        exitosos = 0
        omitidos = 0
        
        for index, row in df.iterrows():
            imei1 = str(row['IMEI 1']).strip()
            # Si el IMEI está vacío, omitimos la fila
            if not imei1:
                continue
                
            # Limpiamos decimales en caso de que pandas haya leido el IMEI como float e.g. 123456.0
            if imei1.endswith('.0'):
                imei1 = imei1[:-2]
                
            # Verificar si existe el IMEI actualmente activo en stock
            existente = Product.query.filter(Product.imei == imei1, Product.tipo_inventario == 'celulares', Product.cantidad_stock > 0).first()
            if existente:
                omitidos += 1
                continue
                
            tipo_disp_raw = str(row.get('TIPO DISPOSITIVO', '')).strip()
            if not tipo_disp_raw:
                tipo_disp = 'Celular'
            elif tipo_disp_raw.lower() in ['otro', 'ninguno', 'n/a']:
                tipo_disp = ''
            else:
                tipo_disp = tipo_disp_raw

            marca = str(row['MARCA']).strip()
            referencia = str(row['REFERENCIA']).strip()
            memoria = str(row['CAPACIDAD']).strip()
            bateria_raw = str(row['BATERIA']).strip()
            bateria = bateria_raw
            if bateria_raw:
                if not bateria_raw.endswith('%'):
                    try:
                        val = float(bateria_raw)
                        if val <= 1.0 and val > 0:
                            bateria = f"{int(val * 100)}%"
                        else:
                            bateria = f"{int(val)}%"
                    except ValueError:
                        pass
            color = str(row['COLOR']).strip()
            
            imei2 = str(row['IMEI 2']).strip()
            if imei2.endswith('.0'):
                imei2 = imei2[:-2]
                
            proveedor = str(row['PROVEEDOR']).strip()
            inventario = str(row.get('INVENTARIO', '')).strip()
            
            # Limpiar precios (quitar $ y comas/puntos si vienen como texto)
            def clean_price(val):
                val = str(val).strip().replace('$', '').replace(',', '').replace(' ', '')
                try:
                    return float(val) if val else 0.0
                except:
                    return 0.0
                    
            costo = clean_price(row['COSTO'])
            minimo = clean_price(row['P. MINIMO'])
            sugerido = clean_price(row['P. SUGERIDO'])
            
            if tipo_disp:
                nombre_completo = f"{tipo_disp} {marca} {referencia} {color} {memoria}".strip()
            else:
                nombre_completo = f"{marca} {referencia} {color} {memoria}".strip()
            sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S%f')}" # %f para evitar skus duplicados en el mismo segundo
            
            nuevo = Product(
                nombre=nombre_completo,
                sku=sku_base,
                tipo_inventario='celulares',
                cantidad_stock=1,
                precio_costo=costo,
                precio_minimo=minimo,
                precio_sugerido=sugerido,
                marca=marca,
                modelo_celular=referencia,
                color=color,
                bateria=bateria,
                memoria=memoria,
                imei=imei1,
                imei2=imei2,
                proveedor=proveedor,
                inventario=inventario
            )
            
            db.session.add(nuevo)
            db.session.flush()

            # Multisucursal: Determinar si la fila especificó SUCURSAL en el Excel
            sucursal_fila = str(row.get('SUCURSAL', '')).strip()
            fila_branch_id = None
            if sucursal_fila:
                from models import Branch
                # Buscar por nombre exacto o nombre insensible a mayúsculas/minúsculas o código
                b_match = Branch.query.filter(
                    (db.func.lower(Branch.nombre) == sucursal_fila.lower()) |
                    (db.func.lower(Branch.codigo) == sucursal_fila.lower())
                ).first()
                if b_match:
                    fila_branch_id = b_match.id

            target_branch_id = fila_branch_id or _resolve_celular_branch_id(request.form.get('branch_id'))
            b_stock = get_or_create_branch_stock(target_branch_id, nuevo.id, None)
            b_stock.cantidad = 1
            sync_global_product_stock(nuevo.id, None)

            ajuste = StockAdjustment(
                product_id=nuevo.id,
                admin_id=current_user.id,
                branch_id=target_branch_id,
                tipo_movimiento='Ingreso Masivo Celulares (Excel)',
                stock_anterior=0,
                stock_nuevo=1
            )
            db.session.add(ajuste)
            exitosos += 1
            
        db.session.commit()
        
        mensaje = f'Carga Masiva completada: {exitosos} equipos subidos exitosamente.'
        if omitidos > 0:
            mensaje += f' Se omitieron {omitidos} equipos porque el IMEI 1 ya existía en el sistema.'
            
        flash(mensaje, 'success' if exitosos > 0 else 'warning')
        
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error procesando el Excel: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))


@celulares_bp.route('/trazabilidad', methods=['GET'])
@login_required
def trazabilidad():
    imei_query = request.args.get('imei', '').strip()
    clean_imei = imei_query.replace('-EXT', '').strip()
    
    eventos = []
    producto_info = None
    estado_actual = None
    es_coordinador = getattr(current_user, 'rol', '') == 'coordinador'
    
    if clean_imei:
        from models import (
            StockAdjustment, StockTransferItem, StockTransfer,
            ProviderInvoice, Retoma, Maneo, Warranty,
            TechnicalService, DeviceExchange, BranchStock, Branch
        )

        # 1. Buscar productos que contengan el IMEI (históricos o activos)
        productos = Product.query.filter(
            or_(
                Product.imei == clean_imei,
                Product.imei2 == clean_imei,
                Product.imei == f"{clean_imei}-EXT",
                Product.imei.like(f"%{clean_imei}%"),
                Product.imei2.like(f"%{clean_imei}%")
            )
        ).all()
        
        # Buscar también productos hermanos (ej. si existió con -EXT o duplicado)
        hermanos = Product.query.filter(
            or_(
                Product.imei == f"{clean_imei}-EXT",
                Product.imei == clean_imei,
                Product.imei2 == clean_imei
            )
        ).all()
        for h in hermanos:
            if h not in productos:
                productos.append(h)

        p_ids = [p.id for p in productos]

        # Guardar info principal del equipo si se encuentra
        if productos:
            p_latest = productos[-1] # El registro más reciente
            producto_info = {
                'id': p_latest.id,
                'nombre': p_latest.nombre,
                'marca': p_latest.marca,
                'modelo': p_latest.modelo_celular,
                'color': p_latest.color,
                'bateria': p_latest.bateria,
                'memoria': p_latest.memoria,
                'imei1': p_latest.imei,
                'imei2': p_latest.imei2,
                'proveedor': p_latest.proveedor,
                'inventario': p_latest.inventario,
                'stock_actual': p_latest.total_stock,
                'precio_costo': None if es_coordinador else p_latest.precio_costo,
                'precio_sugerido': p_latest.precio_sugerido
            }

        # Evento 1: Ingreso a inventario (para cada producto encontrado)
        for p in productos:
            detalles_ingreso = {
                'Producto': p.nombre,
                'Proveedor': p.proveedor or 'Cliente/Externo',
                'Inventario': p.inventario or 'N/A',
                'Precio Sugerido': f"${float(p.precio_sugerido or 0):,.0f}".replace(',', '.'),
                'Estado Stock': 'En Stock (Disponible)' if p.total_stock > 0 else 'Agotado (Vendido / Salida)'
            }
            if not es_coordinador:
                detalles_ingreso['Precio Costo'] = f"${float(p.precio_costo or 0):,.0f}".replace(',', '.')

            eventos.append({
                'tipo': 'COMPRA_INGRESO',
                'titulo': f'Ingreso a Inventario ({p.inventario or "Tienda"})',
                'fecha': p.fecha_creacion,
                'icono': 'fa-solid fa-boxes-stacked text-primary',
                'badge_color': 'bg-primary text-white',
                'detalles': detalles_ingreso
            })

        # Evento 1.1: Ajustes e Ingresos de Stock (StockAdjustment) con sucursal
        if p_ids:
            ajustes = StockAdjustment.query.filter(StockAdjustment.product_id.in_(p_ids)).all()
            for aj in ajustes:
                branch_name = aj.branch.nombre if aj.branch else 'Sede Central'
                admin_name = aj.admin.nombre if aj.admin else 'Sistema'
                eventos.append({
                    'tipo': 'AJUSTE_STOCK',
                    'titulo': f'Ajuste de Stock: {aj.tipo_movimiento}',
                    'fecha': aj.fecha_ajuste,
                    'icono': 'fa-solid fa-sliders text-secondary',
                    'badge_color': 'bg-secondary text-white',
                    'detalles': {
                        'Sucursal': branch_name,
                        'Registrado por': admin_name,
                        'Stock Anterior': aj.stock_anterior,
                        'Stock Nuevo': aj.stock_nuevo,
                        'Tipo Movimiento': aj.tipo_movimiento
                    }
                })

        # Evento 1.2: Traslados entre sedes (StockTransferItem -> StockTransfer)
        transf_items = []
        if p_ids:
            transf_items = StockTransferItem.query.filter(StockTransferItem.product_id.in_(p_ids)).all()
            for ti in transf_items:
                t = getattr(ti, 'transfer', None)
                if t:
                    origen_nom = t.origin_branch.nombre if t.origin_branch else 'N/A'
                    destino_nom = t.destination_branch.nombre if t.destination_branch else 'N/A'
                    solicitante = t.usuario_despacha.nombre if t.usuario_despacha else 'N/A'
                    receptor = t.usuario_recibe.nombre if t.usuario_recibe else 'Pendiente'
                    eventos.append({
                        'tipo': 'TRASLADO',
                        'titulo': f'Traslado entre Sedes: {origen_nom} ➔ {destino_nom}',
                        'fecha': t.created_at,
                        'icono': 'fa-solid fa-truck-arrow-right text-info',
                        'badge_color': 'bg-info text-dark',
                        'detalles': {
                            'Transferencia': f"#{t.id}",
                            'Ruta': f"{origen_nom} ➔ {destino_nom}",
                            'Estado': (t.status or 'PENDIENTE').upper(),
                            'Cantidad': ti.cantidad,
                            'Enviado por': solicitante,
                            'Recibido por': receptor,
                            'Fecha Recibido': t.resolved_at.strftime('%d/%m/%Y %H:%M') if t.resolved_at else 'Pendiente'
                        }
                    })

        # 2. Buscar Ventas (SaleDetail) vinculadas a los productos o al IMEI
        detalles_venta = []
        if p_ids:
            detalles_venta = SaleDetail.query.filter(SaleDetail.product_id.in_(p_ids)).all()
        
        ventas_procesadas = set()
        for d in detalles_venta:
            v = d.venta
            if not v or v.id in ventas_procesadas:
                continue
            ventas_procesadas.add(v.id)
            
            cliente_nombre = 'Cliente General'
            if hasattr(v, 'cliente') and v.cliente:
                cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
            
            branch_venta = v.branch.nombre if getattr(v, 'branch', None) else (v.sucursal or 'N/A')
                
            eventos.append({
                'tipo': 'VENTA',
                'titulo': f'Venta de Celular (Factura #{v.id})',
                'fecha': v.fecha_venta,
                'icono': 'fa-solid fa-cart-shopping text-success',
                'badge_color': 'bg-success text-white',
                'sale_id': v.id,
                'detalles': {
                    'Factura': f"#{v.id}",
                    'Cliente': cliente_nombre,
                    'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                    'Sucursal': branch_venta,
                    'Precio Venta Final': f"${float(d.precio_venta_final or 0):,.0f}".replace(',', '.'),
                    'Método de Pago': v.metodo_pago_display,
                    'OK Inventario': 'SÍ' if d.ok_inventario else 'NO'
                }
            })

        # Si aún no encontró la venta en SaleDetail, buscar a través de ProviderInvoice generada para este IMEI
        invoices_prov = ProviderInvoice.query.filter(
            or_(
                ProviderInvoice.numero_factura.ilike(f"%{clean_imei}%"),
                ProviderInvoice.descripcion.ilike(f"%{clean_imei}%")
            )
        ).all()
        for inv in invoices_prov:
            if inv.sale and inv.sale.id not in ventas_procesadas:
                v = inv.sale
                ventas_procesadas.add(v.id)
                cliente_nombre = 'Cliente General'
                if hasattr(v, 'cliente') and v.cliente:
                    cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
                
                branch_venta = v.branch.nombre if getattr(v, 'branch', None) else (v.sucursal or 'N/A')

                eventos.append({
                    'tipo': 'VENTA',
                    'titulo': f'Venta de Celular (Factura #{v.id})',
                    'fecha': v.fecha_venta,
                    'icono': 'fa-solid fa-cart-shopping text-success',
                    'badge_color': 'bg-success text-white',
                    'sale_id': v.id,
                    'detalles': {
                        'Factura': f"#{v.id}",
                        'Cliente': cliente_nombre,
                        'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                        'Sucursal': branch_venta,
                        'Monto Venta': f"${float(v.monto_total or 0):,.0f}".replace(',', '.'),
                        'Método de Pago': v.metodo_pago_display,
                        'Proveedor Liquidado': inv.provider.nombre if inv.provider else 'N/A'
                    }
                })

        # 3. Buscar Retomas (Retoma) vinculadas al IMEI
        retomas = Retoma.query.filter(
            or_(
                Retoma.imei1 == clean_imei,
                Retoma.imei2 == clean_imei,
                Retoma.imei1.like(f"%{clean_imei}%"),
                Retoma.imei2.like(f"%{clean_imei}%")
            )
        ).all()

        for r in retomas:
            branch_retoma = r.branch.nombre if getattr(r, 'branch', None) else (r.venta.sucursal if r.venta else 'N/A')
            detalles_retoma = {
                'Equipo Entregado': f"{r.marca or ''} {r.modelo}".strip(),
                'Sucursal Receptor': branch_retoma,
                'Vendedor Receptor': r.vendedor.nombre if r.vendedor else 'N/A',
                'Estado': r.estado.upper(),
                'Observaciones': r.observaciones or 'Sin notas'
            }
            if not es_coordinador:
                detalles_retoma['Valor de Retoma'] = f"${float(r.valor_retoma or 0):,.0f}".replace(',', '.')
                detalles_retoma['Costo Arreglos'] = f"${float(r.arreglos or 0):,.0f}".replace(',', '.')

            eventos.append({
                'tipo': 'RETOMA',
                'titulo': f'Recibido como Retoma (Retoma #{r.id})',
                'fecha': r.fecha_registro,
                'icono': 'fa-solid fa-recycle text-warning',
                'badge_color': 'bg-warning text-dark',
                'sale_id': r.sale_id,
                'detalles': detalles_retoma
            })

        # 4. Buscar Préstamos de Maneo vinculados
        for p in productos:
            for m in p.maneos:
                branch_maneo = m.branch.nombre if getattr(m, 'branch', None) else 'N/A'
                eventos.append({
                    'tipo': 'MANEO',
                    'titulo': f'Préstamo a Local Vecino ({m.local_vecino})',
                    'fecha': m.fecha_prestamo,
                    'icono': 'fa-solid fa-handshake text-info',
                    'badge_color': 'bg-info text-dark',
                    'detalles': {
                        'Sucursal Origen': branch_maneo,
                        'Local Receptor': m.local_vecino,
                        'Estado': m.estado,
                        'Fecha Préstamo': m.fecha_prestamo.strftime('%d/%m/%Y %H:%M') if m.fecha_prestamo else 'N/A',
                        'Fecha Resolución': m.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if m.fecha_resolucion else 'Pendiente'
                    }
                })

        # 5. SOPORTE TÉCNICO / REPARACIONES (TechnicalService)
        st_filters = [
            TechnicalService.imei == clean_imei,
            TechnicalService.imei.like(f"%{clean_imei}%")
        ]
        if p_ids:
            st_filters.append(TechnicalService.product_id.in_(p_ids))
        servicios_tec = TechnicalService.query.filter(or_(*st_filters)).all()

        for st in servicios_tec:
            taller_nombre = st.technician.nombre if st.technician else 'Taller Externo'
            if st.technician and st.technician.telefono:
                taller_nombre += f" (Tel: {st.technician.telefono})"
            
            branch_st = st.branch.nombre if st.branch else 'Sede Central'
            responsable = st.asesor.nombre if st.asesor else (st.created_by.nombre if st.created_by else 'N/A')

            detalles_st = {
                'Taller / Técnico': taller_nombre,
                'Origen': 'Garantía de Cliente' if st.origen == 'GARANTIA' else 'Inventario Tienda',
                'Motivo / Falla': st.motivo_falla,
                'Tipo de Arreglo': st.tipo_arreglo,
                'Estado': st.estado.replace('_', ' '),
                'Sucursal Remitente': branch_st,
                'Diagnóstico Técnico': st.diagnostico_tecnico or 'En revisión preliminar',
                'Solución / Reparación': st.solucion_aplicada or 'En proceso',
                'Responsable': responsable,
                'Fecha Estimada Entrega': st.fecha_estimada.strftime('%d/%m/%Y') if st.fecha_estimada else 'No estimada',
                'Fecha Retorno Taller': st.fecha_salida.strftime('%d/%m/%Y %H:%M') if st.fecha_salida else 'Aún en taller técnico'
            }
            if not es_coordinador:
                detalles_st['Costo Reparación'] = f"${float(st.costo_reparacion or 0):,.0f}".replace(',', '.')

            badge_st = 'bg-warning text-dark' if st.estado in ['EN_REVISION', 'EN_REPARACION'] else ('bg-success text-white' if st.estado in ['REPARADO', 'ENTREGADO'] else 'bg-secondary text-white')

            eventos.append({
                'tipo': 'SOPORTE_TECNICO',
                'titulo': f'Envío a Soporte Técnico: {st.tipo_arreglo} ({st.estado.replace("_", " ")})',
                'fecha': st.fecha_ingreso,
                'icono': 'fa-solid fa-screwdriver-wrench text-warning',
                'badge_color': badge_st,
                'detalles': detalles_st
            })

            # Si el servicio técnico ya fue resuelto y entregado, generar hito de retorno
            if st.fecha_salida:
                eventos.append({
                    'tipo': 'SOPORTE_RETORNO',
                    'titulo': f'Retorno de Soporte Técnico: {st.estado.replace("_", " ")}',
                    'fecha': st.fecha_salida,
                    'icono': 'fa-solid fa-circle-check text-success',
                    'badge_color': 'bg-success text-white',
                    'detalles': {
                        'Taller': taller_nombre,
                        'Resultado': st.estado.replace('_', ' '),
                        'Solución Aplicada': st.solucion_aplicada or 'Reparación completada',
                        'Recibido en Sucursal': branch_st,
                        'Fecha Entrega': st.fecha_salida.strftime('%d/%m/%Y %H:%M')
                    }
                })

        # 6. CAMBIOS DE CELULARES (DeviceExchange)
        cs_filters = [
            DeviceExchange.imei_salida == clean_imei,
            DeviceExchange.imei_salida.like(f"%{clean_imei}%")
        ]
        if p_ids:
            cs_filters.append(DeviceExchange.product_salida_id.in_(p_ids))
        cambios_salida = DeviceExchange.query.filter(or_(*cs_filters)).all()

        for cs in cambios_salida:
            partner_nom = cs.partner.nombre if cs.partner else 'Tercero / Aliado'
            branch_cs = cs.branch.nombre if cs.branch else 'Sede Central'
            eventos.append({
                'tipo': 'CAMBIO_SALIDA',
                'titulo': f'Salida por Intercambio con Aliado ({partner_nom})',
                'fecha': cs.fecha_salida,
                'icono': 'fa-solid fa-right-left text-danger',
                'badge_color': 'bg-danger text-white',
                'detalles': {
                    'Aliado Comercial': partner_nom,
                    'Estado del Cambio': cs.estado,
                    'Motivo de Salida': cs.motivo_salida or 'Intercambio de mercancía',
                    'Equipo Recibido a Cambio': f"{cs.marca_entrada or ''} {cs.modelo_entrada or ''} (IMEI: {cs.imei1_entrada or 'Pendiente'})".strip() if cs.modelo_entrada else 'Pendiente por definir',
                    'Sucursal': branch_cs,
                    'Registrado por': cs.usuario.nombre if cs.usuario else 'N/A',
                    'Fecha Resolución': cs.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if cs.fecha_resolucion else 'Pendiente'
                }
            })

        ce_filters = [
            DeviceExchange.imei1_entrada == clean_imei,
            DeviceExchange.imei2_entrada == clean_imei
        ]
        if p_ids:
            ce_filters.append(DeviceExchange.product_entrada_id.in_(p_ids))
        cambios_entrada = DeviceExchange.query.filter(or_(*ce_filters)).all()

        for ce in cambios_entrada:
            partner_nom = ce.partner.nombre if ce.partner else 'Tercero / Aliado'
            branch_ce = ce.branch.nombre if ce.branch else 'Sede Central'
            eventos.append({
                'tipo': 'CAMBIO_ENTRADA',
                'titulo': f'Ingreso por Intercambio desde Aliado ({partner_nom})',
                'fecha': ce.fecha_resolucion or ce.fecha_salida,
                'icono': 'fa-solid fa-arrow-right-to-bracket text-info',
                'badge_color': 'bg-info text-dark',
                'detalles': {
                    'Aliado Comercial': partner_nom,
                    'Equipo Entregado a Cambio': f"{ce.modelo_salida or 'N/A'} (IMEI: {ce.imei_salida or 'N/A'})",
                    'Estado': ce.estado,
                    'Sucursal Receptora': branch_ce,
                    'Fecha Ingreso': ce.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if ce.fecha_resolucion else 'N/A'
                }
            })

        # 7. GARANTÍAS DE CLIENTES (Warranty)
        warranties_encontradas = []
        if p_ids:
            w_prods = Warranty.query.filter(
                or_(
                    Warranty.product_id.in_(p_ids),
                    Warranty.replacement_product_id.in_(p_ids),
                    Warranty.reingresado_product_id.in_(p_ids)
                )
            ).all()
            warranties_encontradas.extend(w_prods)
        if ventas_procesadas:
            w_ventas = Warranty.query.filter(
                or_(
                    Warranty.sale_id.in_(list(ventas_procesadas)),
                    Warranty.cambio_sale_id.in_(list(ventas_procesadas))
                )
            ).all()
            for wv in w_ventas:
                if wv not in warranties_encontradas:
                    warranties_encontradas.append(wv)
        
        # Búsqueda por IMEI en campos descriptivos y manuales de Warranty
        w_directas = Warranty.query.filter(
            or_(
                Warranty.imei_manual == clean_imei,
                Warranty.imei_manual.ilike(f"%{clean_imei}%"),
                Warranty.nombre_manual.ilike(f"%{clean_imei}%"),
                Warranty.detalles_esteticos.ilike(f"%{clean_imei}%"),
                Warranty.motivo_reportado.ilike(f"%{clean_imei}%"),
                Warranty.admin_notes.ilike(f"%{clean_imei}%")
            )
        ).all()
        for wd in w_directas:
            if wd not in warranties_encontradas:
                warranties_encontradas.append(wd)
        
        for w in warranties_encontradas:
            branch_garantia = w.branch.nombre if getattr(w, 'branch', None) else 'N/A'
            recibido_nom = w.recibido_por.nombre if w.recibido_por else (w.asesor.nombre if w.asesor else 'N/A')
            entregado_nom = w.entregado_por.nombre if w.entregado_por else 'Pendiente'
            es_reemplazo_buscado = bool(w.replacement_product_id and w.replacement_product_id in p_ids)
            if es_reemplazo_buscado:
                eventos.append({
                    'tipo': 'GARANTÍA (CAMBIO ENTREGADO)',
                    'titulo': f'Entregado como Reemplazo en Garantía #{w.id}',
                    'fecha': w.fecha_entrega or w.created_at,
                    'icono': 'fa-solid fa-rotate text-primary',
                    'badge_color': 'bg-primary text-white',
                    'sale_id': w.cambio_sale_id or w.sale_id,
                    'detalles': {
                        'Garantía ID': f"#{w.id}",
                        'Sucursal Operación': branch_garantia,
                        'Cliente': w.cliente_nombre_display,
                        'Equipo Defectuoso Recibido': f"{w.product.nombre if w.product else (w.nombre_manual or 'Equipo')} (IMEI: {w.imei_display or 'N/A'})",
                        'Excedente Cobrado': f"${float(w.excedente_cobrado or 0):,.0f}".replace(',', '.'),
                        'Entregado por': entregado_nom,
                        'Fecha Entrega': w.fecha_entrega.strftime('%d/%m/%Y %H:%M') if w.fecha_entrega else 'N/A',
                        'Observaciones': w.admin_notes or 'Sin observaciones'
                    }
                })
            else:
                eventos.append({
                    'tipo': 'GARANTIA',
                    'titulo': f'Reclamo de Garantía #{w.id} ({w.resolution or "Pendiente"})',
                    'fecha': w.created_at,
                    'icono': 'fa-solid fa-shield-halved text-danger',
                    'badge_color': 'bg-danger text-white',
                    'sale_id': w.sale_id,
                    'detalles': {
                        'Garantía ID': f"#{w.id}",
                        'Sucursal Receptora': branch_garantia,
                        'Motivo Reportado': w.motivo_reportado or w.reason,
                        'Estado Resolución': w.resolution,
                        'Estado Equipo Recibido': w.estado_equipo_recibido or 'PENDIENTE',
                        'Estado Estético Recibido': w.estado_estetico or 'No especificado',
                        'Detalles Físicos': w.detalles_esteticos or 'Sin detalles',
                        'Batería al Recibir': f"{w.porcentaje_bateria}%" if w.porcentaje_bateria else 'N/A',
                        'Recibido por': recibido_nom,
                        'Factura Venta Asociada': w.factura_origen_display,
                        'Entregado al Cliente por': entregado_nom,
                        'Fecha Entrega Cliente': w.fecha_entrega.strftime('%d/%m/%Y %H:%M') if w.fecha_entrega else 'Pendiente de entrega',
                        'Observaciones': w.admin_notes or 'Sin observaciones'
                    }
                })

        # Reconstruir producto_info si no existía como Product formal
        if not producto_info:
            if servicios_tec:
                st0 = servicios_tec[0]
                producto_info = {
                    'id': None,
                    'nombre': f"{st0.marca or ''} {st0.modelo or ''}".strip() or f"Celular IMEI {clean_imei}",
                    'marca': st0.marca or 'N/A',
                    'modelo': st0.modelo or 'N/A',
                    'color': st0.color or 'N/A',
                    'bateria': 'N/A',
                    'memoria': 'N/A',
                    'imei1': clean_imei,
                    'imei2': None,
                    'proveedor': 'Soporte Técnico',
                    'inventario': 'Taller / Soporte',
                    'stock_actual': 0,
                    'precio_costo': None,
                    'precio_sugerido': None
                }
            elif retomas:
                r0 = retomas[0]
                producto_info = {
                    'id': None,
                    'nombre': f"{r0.marca or ''} {r0.modelo or ''}".strip(),
                    'marca': r0.marca or 'N/A',
                    'modelo': r0.modelo or 'N/A',
                    'color': r0.color or 'N/A',
                    'bateria': r0.bateria or 'N/A',
                    'memoria': r0.memoria or 'N/A',
                    'imei1': r0.imei1 or clean_imei,
                    'imei2': r0.imei2,
                    'proveedor': 'Retoma Cliente',
                    'inventario': 'Retoma',
                    'stock_actual': 0,
                    'precio_costo': None,
                    'precio_sugerido': None
                }
            elif cambios_salida or cambios_entrada:
                c0 = (cambios_salida or cambios_entrada)[0]
                partner_nom = c0.partner.nombre if c0.partner else 'Tercero'
                producto_info = {
                    'id': None,
                    'nombre': f"{c0.marca_entrada or ''} {c0.modelo_entrada or ''}".strip() or (c0.modelo_salida or f"Celular IMEI {clean_imei}"),
                    'marca': c0.marca_entrada or 'N/A',
                    'modelo': c0.modelo_entrada or c0.modelo_salida or 'N/A',
                    'color': c0.color_entrada or 'N/A',
                    'bateria': 'N/A',
                    'memoria': c0.memoria_entrada or 'N/A',
                    'imei1': clean_imei,
                    'imei2': None,
                    'proveedor': f'Aliado: {partner_nom}',
                    'inventario': 'Cambio Celulares',
                    'stock_actual': 0,
                    'precio_costo': None,
                    'precio_sugerido': None
                }
            elif warranties_encontradas:
                w0 = warranties_encontradas[0]
                producto_info = {
                    'id': None,
                    'nombre': w0.nombre_manual or f"Celular IMEI {clean_imei}",
                    'marca': 'Garantía',
                    'modelo': w0.nombre_manual or 'N/A',
                    'color': 'N/A',
                    'bateria': w0.porcentaje_bateria or 'N/A',
                    'memoria': 'N/A',
                    'imei1': clean_imei,
                    'imei2': None,
                    'proveedor': 'Garantía Cliente',
                    'inventario': 'Garantía',
                    'stock_actual': 0,
                    'precio_costo': None,
                    'precio_sugerido': None
                }

        # 8. DETERMINAR EL ESTADO Y UBICACIÓN ACTUAL ("¿DÓNDE ESTÁ AHORA?")
        # Prioridad 1: Soporte Técnico activo
        st_activo = next((s for s in servicios_tec if s.estado in ['EN_REVISION', 'EN_REPARACION']), None)
        # Prioridad 2: Préstamo de Maneo activo a local vecino
        maneo_activo = next((m for p in productos for m in p.maneos if m.estado == 'PENDIENTE'), None)
        # Prioridad 3: Cambio de mercancía activo (salida a aliado)
        cambio_activo = next((c for c in cambios_salida if c.estado == 'PENDIENTE'), None)
        # Prioridad 4: Garantía en trámite / custodia
        garantia_activa = next((w for w in warranties_encontradas if w.resolution in ['Pendiente', 'En Revisión', 'En Proceso'] and not w.fecha_entrega), None)
        # Prioridad 5: Traslado en tránsito
        traslado_activo = next((ti.transfer for ti in transf_items if getattr(ti, 'transfer', None) and ti.transfer.status == 'PENDIENTE'), None)

        if st_activo:
            taller_n = st_activo.technician.nombre if st_activo.technician else 'Taller Externo'
            estado_actual = {
                'estado': f'En Soporte Técnico ({st_activo.estado.replace("_", " ")})',
                'badge_class': 'bg-warning text-dark',
                'icono': 'fa-solid fa-screwdriver-wrench',
                'ubicacion': f"Taller: {taller_n}",
                'custodio': f"{taller_n} (Remitente: {st_activo.branch.nombre if st_activo.branch else 'Sede Central'})",
                'ultimo_movimiento': st_activo.fecha_ingreso,
                'descripcion': f"Falla: {st_activo.motivo_falla} | Diagnóstico: {st_activo.diagnostico_tecnico or 'En revisión preliminar'}"
            }
        elif maneo_activo:
            estado_actual = {
                'estado': 'En Préstamo a Local Vecino (Maneo)',
                'badge_class': 'bg-info text-dark',
                'icono': 'fa-solid fa-handshake',
                'ubicacion': f"Local Vecino: {maneo_activo.local_vecino}",
                'custodio': f"{maneo_activo.local_vecino} (Sucursal: {maneo_activo.branch.nombre if maneo_activo.branch else 'Tienda'})",
                'ultimo_movimiento': maneo_activo.fecha_prestamo,
                'descripcion': f"Prestado para exhibición / negocio con local vecino desde el {maneo_activo.fecha_prestamo.strftime('%d/%m/%Y')}"
            }
        elif cambio_activo:
            partner_n = cambio_activo.partner.nombre if cambio_activo.partner else 'Aliado Comercial'
            estado_actual = {
                'estado': 'En Proceso de Cambio / Trueque',
                'badge_class': 'bg-primary text-white',
                'icono': 'fa-solid fa-right-left',
                'ubicacion': f"En poder del Aliado: {partner_n}",
                'custodio': partner_n,
                'ultimo_movimiento': cambio_activo.fecha_salida,
                'descripcion': f"Salida entregada al aliado para intercambio. Motivo: {cambio_activo.motivo_salida or 'Cambio comercial'}"
            }
        elif garantia_activa:
            branch_w = garantia_activa.branch.nombre if getattr(garantia_activa, 'branch', None) else 'Sede Principal'
            estado_actual = {
                'estado': 'En Custodia por Garantía',
                'badge_class': 'bg-danger text-white',
                'icono': 'fa-solid fa-shield-halved',
                'ubicacion': f"Custodia en Sucursal: {branch_w}",
                'custodio': f"Sucursal {branch_w}",
                'ultimo_movimiento': garantia_activa.created_at,
                'descripcion': f"Reclamo #{garantia_activa.id} por falla: {garantia_activa.motivo_reportado or garantia_activa.reason}"
            }
        elif traslado_activo:
            orig_n = traslado_activo.origin_branch.nombre if traslado_activo.origin_branch else 'N/A'
            dest_n = traslado_activo.destination_branch.nombre if traslado_activo.destination_branch else 'N/A'
            estado_actual = {
                'estado': 'En Traslado entre Sedes (En Tránsito)',
                'badge_class': 'bg-primary text-white',
                'icono': 'fa-solid fa-truck-fast',
                'ubicacion': f"Ruta: {orig_n} ➔ {dest_n}",
                'custodio': f"Traslado #{traslado_activo.id} (Mensajería / Traslado)",
                'ultimo_movimiento': traslado_activo.created_at,
                'descripcion': f"Enviado por {traslado_activo.usuario_despacha.nombre if traslado_activo.usuario_despacha else 'Usuario'} hacia {dest_n}"
            }
        elif any(p.total_stock > 0 for p in productos):
            stocks_pos = BranchStock.query.filter(BranchStock.product_id.in_(p_ids), BranchStock.cantidad > 0).all() if p_ids else []
            if stocks_pos:
                sucursales_str = ", ".join([f"{bs.branch.nombre} ({bs.cantidad} und)" for bs in stocks_pos if bs.branch])
                sede_principal = stocks_pos[0].branch.nombre if stocks_pos[0].branch else 'Tienda'
                p_ref = productos[-1]
                estado_actual = {
                    'estado': 'Disponible en Stock',
                    'badge_class': 'bg-success text-white',
                    'icono': 'fa-solid fa-circle-check',
                    'ubicacion': sucursales_str or sede_principal,
                    'custodio': f"Sucursal {sede_principal}",
                    'ultimo_movimiento': p_ref.fecha_creacion,
                    'descripcion': f"El celular está disponible físicamente para la venta en: {sucursales_str}"
                }
            else:
                p_ref = productos[-1]
                estado_actual = {
                    'estado': 'Disponible en Stock',
                    'badge_class': 'bg-success text-white',
                    'icono': 'fa-solid fa-circle-check',
                    'ubicacion': p_ref.inventario or 'Tienda Principal',
                    'custodio': 'Tienda',
                    'ultimo_movimiento': p_ref.fecha_creacion,
                    'descripcion': 'El equipo registra stock disponible en inventario.'
                }
        elif detalles_venta:
            ult_det = detalles_venta[-1]
            ult_v = ult_det.venta
            cli_nom = ult_v.cliente.nombre if (ult_v and hasattr(ult_v, 'cliente') and ult_v.cliente) else 'Cliente General'
            branch_v = ult_v.branch.nombre if (ult_v and getattr(ult_v, 'branch', None)) else (ult_v.sucursal if ult_v else 'Tienda')
            estado_actual = {
                'estado': 'Vendido al Cliente',
                'badge_class': 'bg-dark text-white',
                'icono': 'fa-solid fa-user-check',
                'ubicacion': f"En poder del Cliente ({cli_nom})",
                'custodio': f"Cliente: {cli_nom} (Factura #{ult_v.id if ult_v else 'N/A'})",
                'ultimo_movimiento': ult_v.fecha_venta if ult_v else None,
                'descripcion': f"Vendido el {ult_v.fecha_venta.strftime('%d/%m/%Y')} en sucursal {branch_v}." if ult_v else "Equipo vendido."
            }
        else:
            estado_actual = {
                'estado': 'Fuera de Stock / Baja',
                'badge_class': 'bg-secondary text-white',
                'icono': 'fa-solid fa-box-archive',
                'ubicacion': 'Sin inventario físico en sedes',
                'custodio': 'Histórico',
                'ultimo_movimiento': eventos[-1]['fecha'] if eventos else None,
                'descripcion': 'El equipo no registra stock activo actualmente.'
            }

        # Ordenar eventos cronológicamente (de más antiguo a más reciente, normalizando tzinfo)
        def _sort_key_fecha(ev):
            f = ev.get('fecha')
            if not f:
                return datetime.min
            if getattr(f, 'tzinfo', None) is not None:
                return f.replace(tzinfo=None)
            return f

        eventos.sort(key=_sort_key_fecha)

    return render_template('celulares/trazabilidad.html',
                           imei=clean_imei,
                           producto_info=producto_info,
                           estado_actual=estado_actual,
                           eventos=eventos)


@celulares_bp.route('/alertas', methods=['GET'])
@login_required
def alertas_estancados():
    from models import SystemSetting, Product, Branch, BranchStock
    from datetime import datetime, timedelta

    # 1. Obtener umbral de meses configurado o solicitado
    meses_sistema = int(SystemSetting.get_value('meses_alerta_estancados', '3'))
    meses_solicitados = request.args.get('meses', type=int)
    if not meses_solicitados or meses_solicitados < 1:
        meses_actual = meses_sistema
    else:
        meses_actual = meses_solicitados

    # Filtros opcionales
    sucursal_id = request.args.get('sucursal_id', type=int)
    marca_filtro = request.args.get('marca', '').strip()
    q_filtro = request.args.get('q', '').strip()

    # Fecha de corte
    dias_umbral = int(meses_actual * 30.4375)
    ahora = datetime.now()
    fecha_corte = ahora - timedelta(days=dias_umbral)

    query = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.activo == True,
        Product.cantidad_stock > 0,
        Product.fecha_creacion <= fecha_corte
    )

    if marca_filtro:
        query = query.filter(Product.marca.ilike(f"%{marca_filtro}%"))

    if q_filtro:
        query = query.filter(
            or_(
                Product.nombre.ilike(f"%{q_filtro}%"),
                Product.modelo_celular.ilike(f"%{q_filtro}%"),
                Product.imei.ilike(f"%{q_filtro}%"),
                Product.imei2.ilike(f"%{q_filtro}%"),
                Product.sku.ilike(f"%{q_filtro}%")
            )
        )

    # Filtrar por sucursal si se especifica
    if sucursal_id:
        query = query.join(BranchStock).filter(
            BranchStock.branch_id == sucursal_id,
            BranchStock.cantidad > 0
        )
    elif current_user.rol in ['admin', 'coordinador'] and session.get('active_branch_id'):
        sucursal_id = int(session['active_branch_id'])
        query = query.join(BranchStock).filter(
            BranchStock.branch_id == sucursal_id,
            BranchStock.cantidad > 0
        )
    elif current_user.rol not in ['admin', 'coordinador'] and current_user.branch_id:
        query = query.join(BranchStock).filter(
            BranchStock.branch_id == current_user.branch_id,
            BranchStock.cantidad > 0
        )

    productos_raw = query.order_by(Product.fecha_creacion.asc()).all()

    es_coordinador = getattr(current_user, 'rol', '') == 'coordinador'

    equipos = []
    costo_total = 0.0
    venta_total = 0.0
    total_dias = 0
    max_dias = 0
    equipo_mas_antiguo = None

    for p in productos_raw:
        dias = (ahora - p.fecha_creacion).days if p.fecha_creacion else 0
        meses_transcurridos = round(dias / 30.4375, 1)
        
        # Texto legible de tiempo (ej. "3 meses y 14 días")
        m_ent = dias // 30
        d_rem = dias % 30
        tiempo_texto = f"{m_ent} mes{'es' if m_ent != 1 else ''}"
        if d_rem > 0:
            tiempo_texto += f" y {d_rem} día{'s' if d_rem != 1 else ''}"

        # Nivel de severidad
        if meses_transcurridos >= meses_actual * 1.5:
            severidad = 'CRÍTICA'
            badge_severidad = 'bg-danger text-white'
        else:
            severidad = 'ALERTA'
            badge_severidad = 'bg-warning text-dark'

        # Ubicación física actual vía BranchStock
        stocks_pos = [bs for bs in p.branch_stocks if bs.cantidad > 0]
        if stocks_pos:
            ubicacion = ", ".join([f"{bs.branch.nombre} ({bs.cantidad} und)" for bs in stocks_pos if bs.branch])
        else:
            ubicacion = p.inventario or 'Tienda'

        c_unit = float(p.precio_costo or 0)
        sug_unit = float(p.precio_sugerido or 0)
        min_unit = float(p.precio_minimo or 0)

        costo_total += c_unit * p.total_stock
        venta_total += sug_unit * p.total_stock
        total_dias += dias

        if dias > max_dias:
            max_dias = dias
            equipo_mas_antiguo = p.nombre

        equipos.append({
            'id': p.id,
            'nombre': p.nombre,
            'marca': p.marca,
            'modelo': p.modelo_celular,
            'color': p.color,
            'memoria': p.memoria,
            'bateria': p.bateria,
            'imei': p.imei,
            'imei2': p.imei2,
            'stock': p.total_stock,
            'ubicacion': ubicacion,
            'fecha_ingreso': p.fecha_creacion,
            'dias_en_stock': dias,
            'meses_transcurridos': meses_transcurridos,
            'tiempo_texto': tiempo_texto,
            'severidad': severidad,
            'badge_severidad': badge_severidad,
            'precio_costo': None if es_coordinador else c_unit,
            'precio_sugerido': sug_unit,
            'precio_minimo': min_unit,
            'imagen': p.imagen
        })

    kpis = {
        'total_equipos': len(equipos),
        'costo_total': costo_total if not es_coordinador else None,
        'venta_sugerida_total': venta_total,
        'dias_promedio': round(total_dias / len(equipos)) if equipos else 0,
        'dias_maximo': max_dias,
        'equipo_mas_antiguo': equipo_mas_antiguo
    }

    # Marcas disponibles para filtro
    marcas_disponibles = [
        r[0] for r in db.session.query(Product.marca).filter(
            Product.tipo_inventario == 'celulares',
            Product.marca != None,
            Product.marca != ''
        ).distinct().order_by(Product.marca.asc()).all() if r[0]
    ]

    sucursales = Branch.query.filter_by(activa=True).all()

    return render_template(
        'celulares/alertas.html',
        equipos=equipos,
        kpis=kpis,
        meses_actual=meses_actual,
        meses_sistema=meses_sistema,
        sucursales=sucursales,
        sucursal_id=sucursal_id,
        marca_filtro=marca_filtro,
        q_filtro=q_filtro,
        marcas_disponibles=marcas_disponibles,
        es_coordinador=es_coordinador
    )


@celulares_bp.route('/alertas/configurar', methods=['POST'])
@login_required
@admin_required
def configurar_alerta_estancados():
    from models import SystemSetting
    meses = request.form.get('meses', type=int)
    if not meses or meses < 1:
        flash('El umbral de meses debe ser un número entero mayor o igual a 1.', 'danger')
        return redirect(url_for('celulares_bp.alertas_estancados'))

    SystemSetting.set_value(
        'meses_alerta_estancados',
        str(meses),
        'Umbral predeterminado de meses para alertar celulares estancados sin venderse'
    )
    flash(f'¡Umbral predeterminado actualizado! Ahora el sistema alertará automáticamente equipos con más de {meses} meses sin venderse.', 'success')
    return redirect(url_for('celulares_bp.alertas_estancados', meses=meses))


