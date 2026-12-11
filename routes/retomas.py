import os
import re
import io
import json
import uuid
import hashlib
from datetime import datetime
import pandas as pd
from flask import Blueprint, request, flash, redirect, render_template, url_for, jsonify, session, current_app, send_file, send_from_directory, abort
from werkzeug.utils import secure_filename
from flask_login import login_required, current_user
from models import (
    db, Product, Retoma, obtener_hora_bogota, AuditLog, TechnicalService, 
    Branch, Technician, Asesor, RetomaImportBatch, BranchStock, StockAdjustment, SaleDetail
)
from decorators import admin_required
from decimal import Decimal
from sqlalchemy.orm import joinedload
from sqlalchemy import or_

retomas_bp = Blueprint('retomas_bp', __name__)

ALLOWED_RETOMA_EXTS = {'.png', '.jpg', '.jpeg', '.webp', '.pdf'}

def _get_retomas_upload_dir():
    upload_dir = os.path.join(current_app.root_path, 'uploads', 'retomas')
    os.makedirs(upload_dir, exist_ok=True)
    return upload_dir

def _guardar_archivo_privado_retoma(file_storage, prefijo):
    if not file_storage or not file_storage.filename:
        return None
    filename = secure_filename(file_storage.filename)
    _, ext = os.path.splitext(filename.lower())
    if ext not in ALLOWED_RETOMA_EXTS:
        return None
    unique_name = f"{prefijo}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}{ext}"
    dest = os.path.join(_get_retomas_upload_dir(), unique_name)
    file_storage.save(dest)
    return unique_name

def _calcular_hash_contrato(retoma):
    partes = [
        str(retoma.id or ''),
        str(retoma.imei1 or ''),
        str(retoma.serial or ''),
        str(retoma.valor_retoma or '0'),
        str(retoma.vendedor_documento or ''),
        str(retoma.fecha_consulta_imei or ''),
        str(retoma.firma_vendedor or '')[:64],
    ]
    return hashlib.sha256('|'.join(partes).encode('utf-8')).hexdigest()

@retomas_bp.route('/cuarentena', methods=['GET'])
@login_required
@admin_required
def cuarentena():
    from models import User, Sale, Technician, Asesor, Branch
    q = request.args.get('q', '').strip()
    filtro_branch_id = request.args.get('branch_id', type=int)
    page = request.args.get('page', 1, type=int)
    per_page = 20

    # Auto-sincronizar branch_id en retomas que no lo tenían directo pero su factura o vendedor sí
    try:
        retomas_sin_branch = Retoma.query.filter(Retoma.branch_id.is_(None)).all()
        hubo_sync_ret = False
        for r_sb in retomas_sin_branch:
            if r_sb.venta and r_sb.venta.branch_id:
                r_sb.branch_id = r_sb.venta.branch_id
                hubo_sync_ret = True
            elif r_sb.vendedor and r_sb.vendedor.branch_id:
                r_sb.branch_id = r_sb.vendedor.branch_id
                hubo_sync_ret = True
        if hubo_sync_ret:
            db.session.commit()
    except Exception:
        db.session.rollback()

    sucursales_disponibles = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).all()

    # Base query: all retomas
    base_query = Retoma.query.options(
        joinedload(Retoma.branch),
        joinedload(Retoma.venta).joinedload(Sale.branch),
        joinedload(Retoma.vendedor).joinedload(User.branch),
        joinedload(Retoma.producto_generado).joinedload(Product.detalles_venta),
        joinedload(Retoma.producto_generado).joinedload(Product.branch_stocks).joinedload(BranchStock.branch)
    )

    active_b_filter = int(session['active_branch_id']) if session.get('active_branch_id') else None
    if active_b_filter:
        base_query = base_query.filter(Retoma.branch_id == active_b_filter)

    # Optional text search
    if q:
        base_query = base_query.filter(
            or_(
                Retoma.marca.ilike(f'%{q}%'),
                Retoma.modelo.ilike(f'%{q}%'),
                Retoma.imei1.ilike(f'%{q}%'),
                Retoma.imei2.ilike(f'%{q}%'),
            )
        )

    paginacion = base_query.order_by(Retoma.fecha_registro.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    
    for r_item in paginacion.items:
        r_item.es_reingreso = False
        if r_item.imei1:
            prod_previo = Product.query.filter(
                ((Product.imei == r_item.imei1) | (Product.imei2 == r_item.imei1)),
                Product.cantidad_stock == 0
            ).first()
            if prod_previo:
                r_item.es_reingreso = True

    tecnicos_disponibles = Technician.query.filter_by(activo=True).order_by(Technician.nombre.asc()).all()
    asesores_disponibles = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()

    return render_template('retomas/cuarentena.html',
                           retomas=paginacion.items,
                           paginacion=paginacion,
                           tecnicos_disponibles=tecnicos_disponibles,
                           asesores_disponibles=asesores_disponibles,
                           sucursales_disponibles=sucursales_disponibles,
                           q=q)

@retomas_bp.route('/crear', methods=['POST'])
@login_required
@admin_required
def crear_retoma_directa():
    # Detectar si viene en lote (arrays) o individual
    modelos = request.form.getlist('modelo[]')
    marcas = request.form.getlist('marca[]')
    imeis1 = request.form.getlist('imei1[]')
    imeis2 = request.form.getlist('imei2[]')
    colores = request.form.getlist('color[]')
    baterias = request.form.getlist('bateria[]')
    memorias = request.form.getlist('memoria[]')
    valores_raw = request.form.getlist('valor_retoma[]')
    observaciones_list = request.form.getlist('observaciones[]')
    serials = request.form.getlist('serial[]')

    # Si no vienen en arrays, tomar valores simples para compatibilidad
    if not modelos and request.form.get('modelo'):
        modelos = [request.form.get('modelo')]
        marcas = [request.form.get('marca')]
        imeis1 = [request.form.get('imei1')]
        imeis2 = [request.form.get('imei2')]
        colores = [request.form.get('color')]
        baterias = [request.form.get('bateria')]
        memorias = [request.form.get('memoria')]
        valores_raw = [request.form.get('valor_retoma')]
        observaciones_list = [request.form.get('observaciones')]
        serials = [request.form.get('serial')]

    if not modelos or not imeis1:
        flash('Debes ingresar al menos un equipo con modelo e IMEI.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    # Checklist obligatorio de verificación IMEI y cuentas
    imei_verificado = request.form.get('imei_verificado') in ('1', 'true', 'on', 'True')
    if not imei_verificado:
        flash('Debes confirmar el checklist obligatorio de consulta de IMEI y equipo libre de cuentas antes de guardar.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    # Datos del vendedor (cliente) y transacción
    vendedor_nombre = (request.form.get('vendedor_nombre') or '').strip()
    vendedor_tipo_doc = (request.form.get('vendedor_tipo_doc') or 'CC').strip()
    vendedor_documento = (request.form.get('vendedor_documento') or '').strip()
    vendedor_telefono = (request.form.get('vendedor_telefono') or '').strip()
    lugar_expedicion_doc = (request.form.get('lugar_expedicion_doc') or '').strip()
    direccion = (request.form.get('direccion') or '').strip()
    correo = (request.form.get('correo') or '').strip()
    modalidad_pago = (request.form.get('modalidad_pago') or 'Retoma / Parte de pago').strip()
    firma_vendedor = (request.form.get('firma_vendedor') or '').strip() or None

    proveedor = vendedor_nombre or request.form.get('proveedor', '').strip() or 'Cliente'
    branch_id_input = request.form.get('branch_id', type=int)
    asesor_id_input = request.form.get('asesor_retoma_id', type=int)
    target_branch_id = branch_id_input or current_user.branch_id or 1

    asesor_obj = Asesor.query.get(asesor_id_input) if asesor_id_input else None
    asesor_id_input = asesor_obj.id if asesor_obj else None

    # Guardar archivos privados fuera de static/ (Ley 1581)
    evidencia_imei_path = _guardar_archivo_privado_retoma(request.files.get('evidencia_imei'), 'imei')
    cedula_frente_path = _guardar_archivo_privado_retoma(request.files.get('cedula_frente'), 'cc_frente')
    cedula_reverso_path = _guardar_archivo_privado_retoma(request.files.get('cedula_reverso'), 'cc_reverso')
    fecha_consulta_imei = obtener_hora_bogota()

    # Validar duplicados dentro del mismo lote enviado
    vistos_en_lote = set()
    equipos_a_crear = []

    for i in range(len(modelos)):
        mod = (modelos[i] or '').strip()
        mrc = (marcas[i] or '').strip() if i < len(marcas) else ''
        im1 = (imeis1[i] or '').strip() if i < len(imeis1) else ''
        im2 = (imeis2[i] or '').strip() if i < len(imeis2) else ''
        col = (colores[i] or '').strip() if i < len(colores) else ''
        bat = (baterias[i] or '').strip() if i < len(baterias) else ''
        mem = (memorias[i] or '').strip() if i < len(memorias) else ''
        v_raw = valores_raw[i] if i < len(valores_raw) else '0'
        obs = (observaciones_list[i] or '').strip() if i < len(observaciones_list) else ''
        ser = (serials[i] or '').strip() if i < len(serials) else ''

        if not mod or not im1:
            continue

        if im1 in vistos_en_lote:
            flash(f'El IMEI "{im1}" está repetido dentro del mismo lote.', 'danger')
            return redirect(url_for('retomas_bp.cuarentena'))
        vistos_en_lote.add(im1)

        # Validar en base de datos
        retoma_existente = Retoma.query.filter_by(imei1=im1, estado='en_evaluacion').first()
        if retoma_existente:
            flash(f'El IMEI "{im1}" ({mod}) ya está registrado en evaluación (Retoma #{retoma_existente.id}).', 'danger')
            return redirect(url_for('retomas_bp.cuarentena'))

        prod_activo = Product.query.filter_by(imei=im1).first()
        if prod_activo and prod_activo.total_stock > 0:
            flash(f'El IMEI "{im1}" ({mod}) ya pertenece a un celular activo en stock ({prod_activo.nombre}).', 'danger')
            return redirect(url_for('retomas_bp.cuarentena'))

        # Limpiar valor
        val_clean = re.sub(r'[^\d.]', '', str(v_raw).replace(',', ''))
        try:
            val_dec = Decimal(val_clean)
        except:
            val_dec = Decimal('0')

        if val_dec <= 0:
            flash(f'Debes ingresar un valor de retoma válido mayor a $0 para el equipo "{mod}".', 'danger')
            return redirect(url_for('retomas_bp.cuarentena'))

        equipos_a_crear.append({
            'modelo': mod,
            'marca': mrc,
            'imei1': im1,
            'imei2': im2 or None,
            'color': col or None,
            'bateria': bat or None,
            'memoria': mem or None,
            'serial': ser or None,
            'valor_retoma': val_dec,
            'observaciones': obs or None
        })

    if not equipos_a_crear:
        flash('No se encontraron equipos válidos para registrar.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    try:
        creados = []
        for eq in equipos_a_crear:
            nueva_retoma = Retoma(
                sale_id=None,
                modelo=eq['modelo'],
                marca=eq['marca'],
                proveedor=proveedor,
                valor_retoma=eq['valor_retoma'],
                arreglos=Decimal('0.00'),
                imei1=eq['imei1'],
                imei2=eq['imei2'],
                color=eq['color'],
                bateria=eq['bateria'],
                memoria=eq['memoria'],
                serial=eq['serial'],
                modalidad_pago=modalidad_pago,
                observaciones=eq['observaciones'],
                vendedor_nombre=vendedor_nombre or proveedor,
                vendedor_tipo_doc=vendedor_tipo_doc,
                vendedor_documento=vendedor_documento or None,
                vendedor_telefono=vendedor_telefono or None,
                lugar_expedicion_doc=lugar_expedicion_doc or None,
                direccion=direccion or None,
                correo=correo or None,
                imei_verificado=True,
                fecha_consulta_imei=fecha_consulta_imei,
                evidencia_imei_path=evidencia_imei_path,
                cedula_frente_path=cedula_frente_path,
                cedula_reverso_path=cedula_reverso_path,
                firma_vendedor=firma_vendedor,
                estado='en_evaluacion',
                vendedor_id=current_user.id,
                branch_id=target_branch_id,
                asesor_retoma_id=asesor_id_input
            )
            db.session.add(nueva_retoma)
            db.session.flush()
            nueva_retoma.contrato_hash_sha256 = _calcular_hash_contrato(nueva_retoma)
            creados.append(nueva_retoma)

        db.session.commit()

        # Registro en auditoría
        asesor_label = asesor_obj.nombre if asesor_obj else current_user.nombre
        detalles_log = f"Lote de {len(creados)} retoma(s) directas creado por {asesor_label}: " + ", ".join([f"#{r.id} ({r.marca} {r.modelo} - IMEI {r.imei1})" for r in creados])
        log = AuditLog(
            user_id=current_user.id,
            action='CREAR_RETOMAS_LOTE',
            details=detalles_log
        )
        db.session.add(log)
        db.session.commit()

        if len(creados) == 1:
            flash(f'Retoma #{creados[0].id} ({creados[0].marca} {creados[0].modelo}) registrada exitosamente en Cuarentena.', 'success')
        else:
            flash(f'¡Se registraron exitosamente {len(creados)} retomas en Cuarentena!', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar las retomas: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.cuarentena'))

@retomas_bp.route('/aprobar/<int:id>', methods=['POST'])
@login_required
@admin_required
def aprobar_retoma(id):
    retoma = Retoma.query.get_or_404(id)
    if retoma.estado != 'en_evaluacion':
        flash('Esta retoma ya fue procesada.', 'warning')
        return redirect(url_for('retomas_bp.cuarentena'))

    nombre_definitivo = request.form.get('nombre_definitivo')
    precio_sugerido = request.form.get('precio_sugerido')
    precio_minimo = request.form.get('precio_minimo', precio_sugerido)
    arreglos = request.form.get('arreglos', '0')
    bateria_input = request.form.get('bateria', retoma.bateria or '').strip()
    inventario_input = request.form.get('inventario', '').strip() or 'PRINCIPAL'
    branch_id_form = request.form.get('branch_id', type=int)

    if not nombre_definitivo or not precio_sugerido:
        flash('Faltan datos obligatorios para crear el producto.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    def _to_dec(raw_val, default='0'):
        clean = re.sub(r'[^\d]', '', str(raw_val or ''))
        return Decimal(clean) if clean else Decimal(default)

    arreglos_val = _to_dec(arreglos, '0')
    precio_min_dec = _to_dec(precio_minimo, '0')
    precio_sug_dec = _to_dec(precio_sugerido, '0')

    # Guardar costo de arreglos y nueva batería en la retoma
    retoma.arreglos = arreglos_val
    if bateria_input:
        retoma.bateria = bateria_input

    from models import Branch, StockAdjustment
    from services.stock_service import get_or_create_branch_stock, sync_global_product_stock

    # Determinar la sucursal o bodega de destino para la retoma
    branch_obj = Branch.query.filter_by(id=branch_id_form, activa=True).first() if branch_id_form else None
    if branch_obj:
        target_branch_id = branch_obj.id
    else:
        target_branch_id = retoma.branch_id or current_user.branch_id or 1
        branch_obj = Branch.query.get(target_branch_id)

    retoma.branch_id = target_branch_id
    branch_nom = branch_obj.nombre if branch_obj else 'Principal'

    costo_total_retoma = retoma.valor_retoma + arreglos_val

    imei1_val = (retoma.imei1 or '').strip()
    imei2_val = (retoma.imei2 or '').strip() or None

    try:
        producto_final = None
        es_reingreso = False

        if imei1_val:
            prod_existente = Product.query.filter_by(imei=imei1_val).first()
            if prod_existente:
                if prod_existente.total_stock > 0 or prod_existente.cantidad_stock > 0:
                    flash(f'El IMEI "{imei1_val}" ya está registrado y activo con stock en el inventario ({prod_existente.nombre}).', 'danger')
                    return redirect(url_for('retomas_bp.cuarentena'))
                
                # REINGRESO INTELIGENTE DE IMEI EXISTENTE:
                # NO duplicar el Product (evita violar unique constraint).
                # Se reactiva el producto existente con nuevos datos y +1 stock en la sucursal de retoma.
                prod_existente.nombre = nombre_definitivo
                prod_existente.precio_costo = costo_total_retoma
                prod_existente.precio_minimo = precio_min_dec
                prod_existente.precio_sugerido = precio_sug_dec
                prod_existente.estado_celular = 'Usado'
                prod_existente.inventario = inventario_input
                if bateria_input:
                    prod_existente.bateria = bateria_input
                if retoma.observaciones:
                    prod_existente.observacion = f"{prod_existente.observacion or ''} | Retoma #{retoma.id}: {retoma.observaciones}".strip(' |')
                
                producto_final = prod_existente
                es_reingreso = True

        if not producto_final:
            nuevo_sku = f"RET-{retoma.id}-{obtener_hora_bogota().strftime('%Y%m%d%H%M%S')}"
            producto_final = Product(
                nombre=nombre_definitivo,
                sku=nuevo_sku,
                tipo_inventario='celulares',
                inventario=inventario_input,
                cantidad_stock=0, # Se actualizará vía BranchStock + sync_global
                precio_costo=costo_total_retoma,
                precio_minimo=precio_min_dec,
                precio_sugerido=precio_sug_dec,
                observacion=retoma.observaciones,
                imei=imei1_val,
                imei2=imei2_val,
                color=retoma.color,
                bateria=bateria_input or retoma.bateria,
                memoria=retoma.memoria,
                proveedor=retoma.proveedor or 'Cliente',
                marca=retoma.marca or '',
                modelo_celular=retoma.modelo,
                estado_celular='Usado'
            )
            db.session.add(producto_final)
            db.session.flush()

        # Sumar +1 en BranchStock para la sucursal donde se recibió la retoma
        b_stock = get_or_create_branch_stock(target_branch_id, producto_final.id, None, for_update=True)
        stock_ant = b_stock.cantidad
        b_stock.cantidad += 1
        sync_global_product_stock(producto_final.id, None)

        # Registrar StockAdjustment con branch_id
        tipo_mov = 'REINGRESO_RETOMA' if es_reingreso else 'INGRESO_RETOMA'
        ajuste = StockAdjustment(
            product_id=producto_final.id,
            admin_id=current_user.id,
            branch_id=target_branch_id,
            tipo_movimiento=f"{tipo_mov} (Retoma #{retoma.id} en {branch_nom})",
            stock_anterior=stock_ant,
            stock_nuevo=b_stock.cantidad
        )
        db.session.add(ajuste)

        retoma.producto_generado_id = producto_final.id
        retoma.estado = 'aprobado'
        db.session.commit()
        
        msg = f'Retoma aprobada con éxito como {"reingreso de celular previo" if es_reingreso else "nuevo producto"} en sucursal {branch_nom}.'
        flash(msg, 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al procesar la aprobación de la retoma: {str(e)}', 'danger')
        
    return redirect(url_for('retomas_bp.cuarentena'))

@retomas_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_required
def eliminar_retoma(id):
    retoma = Retoma.query.get_or_404(id)
    try:
        # Si la retoma generó un producto que sigue sin venderse en stock, eliminarlo también
        if retoma.producto_generado and retoma.producto_generado.cantidad_stock > 0:
            db.session.delete(retoma.producto_generado)

        db.session.delete(retoma)
        db.session.commit()
        flash('Retoma eliminada correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar la retoma: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.cuarentena'))

@retomas_bp.route('/editar/<int:id>', methods=['POST'])
@login_required
@admin_required
def editar_retoma(id):
    retoma = Retoma.query.get_or_404(id)

    marca = request.form.get('marca', '').strip()
    modelo = request.form.get('modelo', '').strip()
    memoria = request.form.get('memoria', '').strip()
    color = request.form.get('color', '').strip()
    bateria = request.form.get('bateria', '').strip()
    imei1 = request.form.get('imei1', '').strip()
    imei2 = request.form.get('imei2', '').strip() or None
    valor_retoma_raw = request.form.get('valor_retoma', '0')
    observaciones = request.form.get('observaciones', '').strip()

    if not modelo or not imei1:
        flash('El modelo y el IMEI 1 son obligatorios.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    # Verificar IMEI 1 duplicado en retomas (excluyendo la actual)
    existente = Retoma.query.filter(Retoma.imei1 == imei1, Retoma.id != id).first()
    if existente:
        flash(f'El IMEI 1 "{imei1}" ya está registrado en otra retoma.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    try:
        clean_val = re.sub(r'[^\d.]', '', str(valor_retoma_raw))
        valor_retoma = Decimal(clean_val) if clean_val else retoma.valor_retoma
    except:
        valor_retoma = retoma.valor_retoma

    retoma.marca = marca
    retoma.modelo = modelo
    retoma.memoria = memoria
    retoma.serial = (request.form.get('serial') or '').strip() or retoma.serial
    retoma.color = color
    retoma.bateria = bateria
    retoma.imei1 = imei1
    retoma.imei2 = imei2
    retoma.valor_retoma = valor_retoma
    retoma.observaciones = observaciones
    retoma.modalidad_pago = (request.form.get('modalidad_pago') or '').strip() or retoma.modalidad_pago

    # Completar / actualizar datos del vendedor (cliente) y evidencias (ej. retomas desde POS)
    if 'vendedor_nombre' in request.form:
        v_nom = request.form.get('vendedor_nombre', '').strip()
        if v_nom:
            retoma.vendedor_nombre = v_nom
            retoma.proveedor = v_nom
    if 'vendedor_tipo_doc' in request.form:
        retoma.vendedor_tipo_doc = request.form.get('vendedor_tipo_doc', 'CC').strip()
    if 'vendedor_documento' in request.form:
        retoma.vendedor_documento = request.form.get('vendedor_documento', '').strip() or None
    if 'vendedor_telefono' in request.form:
        retoma.vendedor_telefono = request.form.get('vendedor_telefono', '').strip() or None
    if 'lugar_expedicion_doc' in request.form:
        retoma.lugar_expedicion_doc = request.form.get('lugar_expedicion_doc', '').strip() or None
    if 'direccion' in request.form:
        retoma.direccion = request.form.get('direccion', '').strip() or None
    if 'correo' in request.form:
        retoma.correo = request.form.get('correo', '').strip() or None

    firma_nueva = (request.form.get('firma_vendedor') or '').strip()
    if firma_nueva:
        retoma.firma_vendedor = firma_nueva

    if request.form.get('imei_verificado') in ('1', 'true', 'on', 'True'):
        retoma.imei_verificado = True
        if not retoma.fecha_consulta_imei:
            retoma.fecha_consulta_imei = obtener_hora_bogota()

    ev_imei = _guardar_archivo_privado_retoma(request.files.get('evidencia_imei'), f'imei_{retoma.id}')
    if ev_imei:
        retoma.evidencia_imei_path = ev_imei
    cc_fr = _guardar_archivo_privado_retoma(request.files.get('cedula_frente'), f'cc_frente_{retoma.id}')
    if cc_fr:
        retoma.cedula_frente_path = cc_fr
    cc_rev = _guardar_archivo_privado_retoma(request.files.get('cedula_reverso'), f'cc_reverso_{retoma.id}')
    if cc_rev:
        retoma.cedula_reverso_path = cc_rev

    retoma.contrato_hash_sha256 = _calcular_hash_contrato(retoma)

    # Si la retoma ya había generado un producto en el inventario, mantener el producto sincronizado
    if retoma.producto_generado:
        prod = retoma.producto_generado
        prod.marca = marca
        prod.modelo_celular = modelo
        prod.memoria = memoria
        prod.color = color
        prod.bateria = bateria
        prod.imei = imei1
        prod.imei2 = imei2
        prod.precio_costo = valor_retoma + (retoma.arreglos or Decimal('0.00'))
        prod.observacion = observaciones
        if prod.nombre:
            clean_marca = (marca or '').strip()
            clean_modelo = (modelo or '').strip()
            if clean_marca and clean_marca.lower() in clean_modelo.lower():
                nombre_base = clean_modelo
            else:
                nombre_base = f"{clean_marca} {clean_modelo}".strip() if clean_marca else clean_modelo
            prod.nombre = re.sub(r'\s*\([Uu]sado\)', '', nombre_base).strip()

    try:
        db.session.commit()
        flash('Retoma actualizada exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar la retoma: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.cuarentena'))

@retomas_bp.route('/enviar-soporte-lote', methods=['POST'])
@login_required
@admin_required
def enviar_soporte_lote():
    """Envía un grupo de equipos de retoma en lote a soporte técnico."""
    ids_str = request.form.get('selected_ids', '').strip()
    if not ids_str:
        flash('No seleccionaste ninguna retoma para enviar a soporte.', 'warning')
        return redirect(url_for('retomas_bp.cuarentena'))

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        flash('Lista de retomas inválida.', 'warning')
        return redirect(url_for('retomas_bp.cuarentena'))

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
            from datetime import datetime
            fecha_estimada = datetime.strptime(fecha_estimada_str, '%Y-%m-%d').date()
        except ValueError:
            pass

    user_branch_default = current_user.branch_id
    if not user_branch_default:
        from models import Branch
        default_b = Branch.query.filter_by(activa=True).first()
        user_branch_default = default_b.id if default_b else 1

    from models import TechnicalService, AuditLog
    retomas_list = Retoma.query.filter(Retoma.id.in_(ids)).all()

    enviados = 0
    omitidos = 0
    try:
        for r in retomas_list:
            # Evitar duplicar órdenes activas para un equipo que ya está en taller o aprobado
            if r.estado in ('aprobado', 'en_soporte') or r.soporte_activo:
                omitidos += 1
                continue

            r_branch_id = r.branch_id or user_branch_default

            servicio = TechnicalService(
                origen='RETOMA',
                retoma_id=r.id,
                product_id=r.producto_generado_id,
                branch_id=r_branch_id,
                technician_id=technician_id,
                asesor_id=asesor_id or r.asesor_retoma_id,
                created_by_id=current_user.id,
                marca=r.marca,
                modelo=r.modelo,
                imei=r.imei1,
                color=r.color,
                motivo_falla=motivo_falla,
                tipo_arreglo=tipo_arreglo,
                estado='EN_REVISION',
                fecha_estimada=fecha_estimada
            )
            db.session.add(servicio)
            r.estado = 'en_soporte'
            r.observaciones = f"[EN TALLER / SOPORTE TÉCNICO]: {motivo_falla} | Falla: {tipo_arreglo}. " + (r.observaciones or '')
            enviados += 1

        if enviados > 0:
            db.session.commit()

            AuditLog.registrar(
                action='ENVIO_SOPORTE_RETOMAS_LOTE',
                user_id=current_user.id,
                motivo=f'Envío en lote de {enviados} retomas a soporte técnico ({tipo_arreglo})',
                target_id=None,
                target_type='TECHNICAL_SERVICE_BATCH'
            )
            db.session.commit()

            msg = f'¡Éxito! Se enviaron {enviados} equipo(s) de retoma a Soporte Técnico.'
            if omitidos:
                msg += f' Se omitieron {omitidos} porque ya estaban en taller o aprobados.'
            flash(msg, 'success')
        else:
            flash('Los equipos seleccionados ya se encuentran en Soporte Técnico o ya fueron aprobados.', 'warning')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al enviar retomas a soporte: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.cuarentena'))

@retomas_bp.route('/eliminar-lote', methods=['POST'])
@login_required
@admin_required
def eliminar_retomas_lote():
    """Elimina en lote retomas seleccionadas con confirmación de token secreto."""
    import os
    token_ingresado = request.form.get('token_secreto', '').strip()
    token_correcto = os.environ.get('DELETE_TOKEN', '1234').strip()

    if not token_ingresado or token_ingresado != token_correcto:
        flash('Token secreto incorrecto. Eliminación en lote cancelada.', 'danger')
        return redirect(url_for('retomas_bp.cuarentena'))

    ids_str = request.form.get('selected_ids', '').strip()
    if not ids_str:
        flash('No seleccionaste ninguna retoma para eliminar.', 'warning')
        return redirect(url_for('retomas_bp.cuarentena'))

    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids:
        flash('Lista de retomas inválida.', 'warning')
        return redirect(url_for('retomas_bp.cuarentena'))

    from models import AuditLog
    retomas_list = Retoma.query.filter(Retoma.id.in_(ids)).all()
    eliminados = 0

    try:
        for r in retomas_list:
            # Si ya tiene un producto aprobado vendido, no permitir eliminar
            if r.producto_generado and r.producto_generado.detalles_venta:
                continue

            db.session.delete(r)
            eliminados += 1

        db.session.commit()

        AuditLog.registrar(
            action='ELIMINACION_RETOMAS_LOTE',
            user_id=current_user.id,
            motivo=f'Eliminación en lote de {eliminados} retomas mediante token de seguridad',
            target_id=None,
            target_type='RETOMA_BATCH'
        )

        flash(f'Se eliminaron correctamente {eliminados} retomas del sistema.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar retomas en lote: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.cuarentena'))


# ==========================================================
# CARGA MASIVA DE RETOMAS DIRECTAS A INVENTARIO CON ROLLBACK
# ==========================================================

@retomas_bp.route('/importar_masivo', methods=['GET'])
@login_required
@admin_required
def importar_masivo():
    batches = RetomaImportBatch.query.order_by(RetomaImportBatch.fecha_creacion.desc()).limit(25).all()
    sucursales = Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).all()
    asesores = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre.asc()).all()
    
    lotes_procesados = []
    for b in batches:
        detalles = {}
        try:
            detalles = json.loads(b.detalles_json or '{}')
        except:
            pass
        lotes_procesados.append({
            'obj': b,
            'retoma_ids': detalles.get('retoma_ids', []),
            'product_ids': detalles.get('product_ids', []),
            'resumen_asesores': detalles.get('resumen_asesores', {})
        })

    return render_template('retomas/importar_masivo.html', 
                           batches=lotes_procesados, 
                           sucursales=sucursales, 
                           asesores=asesores)


@retomas_bp.route('/importar_masivo/preview', methods=['POST'])
@login_required
@admin_required
def importar_masivo_preview():
    if 'archivo' not in request.files:
        flash('No se seleccionó ningún archivo.', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    file = request.files['archivo']
    if not file or file.filename == '':
        flash('El archivo seleccionado está vacío.', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    filename_lower = file.filename.lower()
    if not (filename_lower.endswith('.xlsx') or filename_lower.endswith('.xls') or filename_lower.endswith('.csv')):
        flash('Formato de archivo no válido. Debe ser Excel (.xlsx, .xls) o CSV (.csv).', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    default_branch_id = request.form.get('default_branch_id', type=int) or current_user.branch_id or 1

    try:
        if filename_lower.endswith('.csv'):
            content = file.read()
            try:
                decoded = content.decode('utf-8')
            except UnicodeDecodeError:
                decoded = content.decode('latin1', errors='replace')
            sep = ';' if ';' in decoded[:1000] else ','
            df = pd.read_csv(io.StringIO(decoded), sep=sep, dtype=str)
        else:
            df = pd.read_excel(file, dtype=str)

        def norm_col(c):
            c = str(c).strip().lower()
            c = c.replace('á', 'a').replace('é', 'e').replace('í', 'i').replace('ó', 'o').replace('ú', 'u')
            c = c.replace('.', '').replace('_', ' ').replace('-', ' ')
            return ' '.join(c.split())

        col_map = {}
        for original in df.columns:
            n = norm_col(original)
            if 'codigo asesor' in n or 'asesor' in n or 'cod asesor' in n:
                col_map['codigo_asesor'] = original
            elif 'marca' in n or 'brand' in n:
                col_map['marca'] = original
            elif 'modelo' in n or 'referencia' in n:
                col_map['modelo'] = original
            elif 'almacenamiento' in n or 'capacidad' in n or 'memoria' in n:
                col_map['almacenamiento'] = original
            elif 'imei 1' in n or 'imei1' in n or 'serial' in n or n == 'imei':
                col_map['imei1'] = original
            elif 'imei 2' in n or 'imei2' in n:
                col_map['imei2'] = original
            elif 'color' in n:
                col_map['color'] = original
            elif 'bateria' in n:
                col_map['bateria'] = original
            elif 'valor retoma' in n or 'costo' in n or 'retoma' in n:
                col_map['valor_retoma'] = original
            elif 'precio minimo' in n or 'p minimo' in n or 'minimo' in n:
                col_map['precio_minimo'] = original
            elif 'precio sugerido' in n or 'p sugerido' in n or 'sugerido' in n or 'precio venta' in n:
                col_map['precio_sugerido'] = original
            elif 'arreglo' in n or 'reparacion' in n:
                col_map['arreglos'] = original
            elif 'proveedor' in n or 'cliente' in n:
                col_map['proveedor'] = original
            elif 'sede' in n or 'sucursal' in n or 'branch' in n:
                col_map['sede'] = original
            elif 'observacion' in n or 'detalle' in n:
                col_map['observaciones'] = original

        if 'imei1' not in col_map or 'modelo' not in col_map:
            flash("El archivo debe contener al menos las columnas 'modelo' y 'imei1' (o serial).", 'danger')
            return redirect(url_for('retomas_bp.importar_masivo'))

        df = df.fillna('')

        todas_sucursales = Branch.query.filter_by(activa=True).all()
        branch_by_name = {b.nombre.strip().lower(): b for b in todas_sucursales}
        branch_by_code = {b.codigo.strip().lower(): b for b in todas_sucursales if b.codigo}
        branch_by_id = {b.id: b for b in todas_sucursales}
        default_branch = branch_by_id.get(default_branch_id) or (todas_sucursales[0] if todas_sucursales else None)

        todos_asesores = Asesor.query.filter_by(activo=True).all()
        asesor_by_code = {}
        asesor_by_id_map = {}
        for a in todos_asesores:
            asesor_by_id_map[str(a.id)] = a
            if a.codigo:
                cod_clean = a.codigo.strip().upper()
                asesor_by_code[cod_clean] = a
                # Fallback con ceros a la izquierda y sin ceros si el código es numérico
                if cod_clean.isdigit():
                    num_val = int(cod_clean)
                    asesor_by_code[str(num_val)] = a
                    asesor_by_code[str(num_val).zfill(3)] = a
                    asesor_by_code[str(num_val).zfill(2)] = a
            asesor_by_code[f"ASE-{a.id:03d}"] = a
            asesor_by_code[f"ASE-{a.id}"] = a

        def limpiar_texto(val):
            if val is None:
                return ''
            s = str(val).strip()
            if s.endswith('.0'):
                s = s[:-2].strip()
            return s

        def es_vacio(val):
            if val is None:
                return True
            s = str(val).strip().lower()
            return s in ('', 'nan', 'none', 'null', 'n/a', 'na')

        def limpiar_monto(val):
            if es_vacio(val):
                return Decimal('0.00')
            s = str(val).replace('$', '').replace(',', '').replace(' ', '').strip()
            try:
                return Decimal(s)
            except:
                return Decimal('0.00')

        filas_procesadas = []
        alertas = []
        vistos_archivo = set()
        resumen_asesores = {}
        resumen_sedes = {}
        total_costo = Decimal('0.00')

        for idx, row in df.iterrows():
            fila_num = idx + 2
            
            # 1. Serial / IMEI 1 preservando formato exacto de texto
            raw_imei1 = limpiar_texto(row[col_map['imei1']])
            
            if es_vacio(raw_imei1):
                alertas.append({'fila': fila_num, 'tipo': 'danger', 'msg': 'Fila omitida por IMEI1/Serial vacío.'})
                continue

            if raw_imei1 in vistos_archivo:
                alertas.append({'fila': fila_num, 'tipo': 'danger', 'msg': f'Serial/IMEI "{raw_imei1}" duplicado dentro del mismo archivo.'})
                continue
            vistos_archivo.add(raw_imei1)

            # Validar que no esté activo en Product con stock > 0
            prod_activo = Product.query.filter(Product.imei == raw_imei1, Product.cantidad_stock > 0).first()
            if prod_activo:
                alertas.append({'fila': fila_num, 'tipo': 'danger', 'msg': f'El serial "{raw_imei1}" ya está activo en inventario con stock ({prod_activo.nombre}).'})
                continue

            modelo = str(row[col_map['modelo']]).strip()
            marca = str(row.get(col_map.get('marca', ''), '')).strip()
            almacenamiento = str(row.get(col_map.get('almacenamiento', ''), '')).strip()
            color = str(row.get(col_map.get('color', ''), '')).strip()
            
            raw_bat = str(row.get(col_map.get('bateria', ''), '')).strip()
            bateria = raw_bat
            if raw_bat:
                try:
                    num_bat = float(raw_bat.replace('%', ''))
                    if 0 < num_bat <= 1.0:
                        bateria = f"{int(num_bat * 100)}%"
                    else:
                        bateria = f"{int(num_bat)}%"
                except:
                    bateria = raw_bat

            raw_imei2 = limpiar_texto(row.get(col_map.get('imei2', ''), ''))

            # 3. Asesor(es) con soporte para múltiples códigos separados por coma y fallback zfill(3)
            raw_asesor_cell = limpiar_texto(row.get(col_map.get('codigo_asesor', ''), ''))
            asesores_ids = []
            asesores_nombres = []

            if not es_vacio(raw_asesor_cell):
                # Separar por coma (soporta uno o varios: ej. "900509, 2009" o "004, 5")
                partes_codigo = [p.strip() for p in re.split(r'[,;]+', raw_asesor_cell) if not es_vacio(p)]
                for parte in partes_codigo:
                    cod_p = limpiar_texto(parte)
                    if es_vacio(cod_p):
                        continue
                    cod_lookup = cod_p.upper()
                    asesor_obj = asesor_by_code.get(cod_lookup)

                    # Fallback con relleno de ceros zfill(3) si viene sin ceros (ej. "4" -> "004")
                    if not asesor_obj and cod_p.isdigit():
                        num_int_str = str(int(cod_p))
                        asesor_obj = asesor_by_code.get(cod_p.zfill(3)) or \
                                     asesor_by_code.get(cod_p.zfill(2)) or \
                                     asesor_by_code.get(f"ASE-{cod_p.zfill(3)}") or \
                                     asesor_by_id_map.get(num_int_str)

                    if asesor_obj:
                        if asesor_obj.id not in asesores_ids:
                            asesores_ids.append(asesor_obj.id)
                            asesores_nombres.append(asesor_obj.nombre)
                            resumen_asesores[asesor_obj.nombre] = resumen_asesores.get(asesor_obj.nombre, 0) + 1
                    else:
                        alertas.append({
                            'fila': fila_num,
                            'tipo': 'warning',
                            'msg': f'Código de asesor "{cod_p}" no encontrado en asesores activos.'
                        })
            else:
                raw_asesor_cell = None

            if not asesores_ids:
                asesor_nombre = "Sin asesor / Sin comisión"
                if raw_asesor_cell is None:
                    resumen_asesores["Sin asesor / Sin comisión"] = resumen_asesores.get("Sin asesor / Sin comisión", 0) + 1
            else:
                asesor_nombre = ", ".join(asesores_nombres)

            asesor_id = asesores_ids[0] if asesores_ids else None

            # 4. Sede
            raw_sede = limpiar_texto(row.get(col_map.get('sede', ''), ''))
            branch_obj = None
            if raw_sede:
                s_lower = raw_sede.lower()
                branch_obj = branch_by_code.get(s_lower) or branch_by_name.get(s_lower)
                if not branch_obj and raw_sede.isdigit():
                    branch_obj = branch_by_id.get(int(raw_sede))

            if not branch_obj:
                branch_obj = default_branch

            branch_id = branch_obj.id if branch_obj else 1
            branch_nom = branch_obj.nombre if branch_obj else 'Principal'
            resumen_sedes[branch_nom] = resumen_sedes.get(branch_nom, 0) + 1

            # Costos y Precios
            v_ret = limpiar_monto(row.get(col_map.get('valor_retoma', ''), 0))
            v_arr = limpiar_monto(row.get(col_map.get('arreglos', ''), 0))
            p_sug = limpiar_monto(row.get(col_map.get('precio_sugerido', ''), 0))
            p_min = limpiar_monto(row.get(col_map.get('precio_minimo', ''), 0))

            costo_total = v_ret + v_arr
            if p_sug <= 0:
                p_sug = (costo_total * Decimal('1.30')).quantize(Decimal('1'))
            if p_min <= 0:
                p_min = (costo_total * Decimal('1.15')).quantize(Decimal('1'))

            total_costo += v_ret

            proveedor = str(row.get(col_map.get('proveedor', ''), '')).strip() or 'Cliente'
            observaciones = str(row.get(col_map.get('observaciones', ''), '')).strip()

            nombre_producto = f"{marca} {modelo} {almacenamiento}".strip()
            if not nombre_producto:
                nombre_producto = f"Equipo {raw_imei1}"

            filas_procesadas.append({
                'fila': fila_num,
                'codigo_asesor': raw_asesor_cell,
                'asesor_id': asesor_id,
                'asesores_ids': asesores_ids,
                'asesores_nombres': asesores_nombres,
                'asesor_nombre': asesor_nombre,
                'marca': marca,
                'modelo': modelo,
                'almacenamiento': almacenamiento,
                'nombre_producto': nombre_producto,
                'imei1': raw_imei1,
                'imei2': raw_imei2 or None,
                'color': color or None,
                'bateria': bateria or None,
                'valor_retoma': float(v_ret),
                'arreglos': float(v_arr),
                'precio_minimo': float(p_min),
                'precio_sugerido': float(p_sug),
                'proveedor': proveedor,
                'branch_id': branch_id,
                'branch_nombre': branch_nom,
                'observaciones': observaciones
            })

        if not filas_procesadas:
            flash('No se encontraron filas válidas para procesar.', 'danger')
            return redirect(url_for('retomas_bp.importar_masivo'))

        # Guardar en archivo temporal en disco (evita exceder el límite de cookie de Nginx 502 Bad Gateway)
        session.pop('import_retomas_preview', None)
        preview_token = str(uuid.uuid4())
        tmp_dir = os.path.join(current_app.instance_path, 'tmp_retomas_preview')
        os.makedirs(tmp_dir, exist_ok=True)
        tmp_path = os.path.join(tmp_dir, f'{preview_token}.json')
        with open(tmp_path, 'w', encoding='utf-8') as tf:
            json.dump({
                'archivo_nombre': file.filename,
                'filas': filas_procesadas,
                'default_branch_id': default_branch_id,
                'total_costo': float(total_costo),
                'resumen_asesores': resumen_asesores
            }, tf, ensure_ascii=False)

        return render_template('retomas/importar_masivo_preview.html',
                               preview_token=preview_token,
                               archivo_nombre=file.filename,
                               filas=filas_procesadas,
                               total_equipos=len(filas_procesadas),
                               total_costo=total_costo,
                               resumen_asesores=resumen_asesores,
                               resumen_sedes=resumen_sedes,
                               alertas=alertas)

    except Exception as e:
        flash(f'Error procesando el archivo: {str(e)}', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))


@retomas_bp.route('/importar_masivo/ejecutar', methods=['POST'])
@login_required
@admin_required
def importar_masivo_ejecutar():
    preview_token = (request.form.get('preview_token') or '').strip()
    if not preview_token or not re.match(r'^[a-f0-9\-]+$', preview_token):
        flash('Sesión de carga inválida o expirada. Por favor sube el archivo nuevamente.', 'warning')
        return redirect(url_for('retomas_bp.importar_masivo'))

    tmp_path = os.path.join(current_app.instance_path, 'tmp_retomas_preview', f'{preview_token}.json')
    if not os.path.exists(tmp_path):
        flash('No hay datos en espera de confirmación o el archivo temporal expiró. Por favor sube el archivo nuevamente.', 'warning')
        return redirect(url_for('retomas_bp.importar_masivo'))

    try:
        with open(tmp_path, 'r', encoding='utf-8') as tf:
            preview_data = json.load(tf)
    except Exception:
        flash('Error leyendo los datos temporales de carga. Por favor sube el archivo nuevamente.', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    if not preview_data or not preview_data.get('filas'):
        flash('No hay datos en espera de confirmación. Por favor sube el archivo nuevamente.', 'warning')
        return redirect(url_for('retomas_bp.importar_masivo'))

    filas = preview_data['filas']
    archivo_nombre = preview_data.get('archivo_nombre', 'importacion_masiva.xlsx')
    resumen_asesores = preview_data.get('resumen_asesores', {})
    batch_code = f"BATCH-RET-{datetime.now().strftime('%Y%m%d%H%M%S')}"

    from services.stock_service import get_or_create_branch_stock, sync_global_product_stock

    retomas_creadas_ids = []
    productos_creados_ids = []
    total_costo_lote = Decimal('0.00')
    primary_branch_id = filas[0]['branch_id'] if filas else (current_user.branch_id or 1)

    try:
        for f in filas:
            val_ret = Decimal(str(f['valor_retoma']))
            arr_val = Decimal(str(f['arreglos']))
            costo_total = val_ret + arr_val
            p_min = Decimal(str(f['precio_minimo']))
            p_sug = Decimal(str(f['precio_sugerido']))
            total_costo_lote += val_ret

            # 1. Crear Retoma en estado 'aprobado'
            nueva_retoma = Retoma(
                sale_id=None,
                modelo=f['modelo'],
                marca=f['marca'],
                proveedor=f['proveedor'],
                valor_retoma=val_ret,
                arreglos=arr_val,
                imei1=f['imei1'],
                imei2=f['imei2'],
                color=f['color'],
                bateria=f['bateria'],
                memoria=f['almacenamiento'],
                observaciones=f"{f['observaciones']} [Lote: {batch_code}]".strip(),
                estado='aprobado',
                vendedor_id=current_user.id,
                branch_id=f['branch_id'],
                asesor_retoma_id=f['asesor_id'],
                asesores_recepcion_ids=json.dumps(f['asesores_ids']) if f.get('asesores_ids') else None
            )
            db.session.add(nueva_retoma)
            db.session.flush()

            # 2. Crear Product en estado 'Usado' y tipo_inventario 'celulares'
            nuevo_sku = f"RET-{nueva_retoma.id}-{datetime.now().strftime('%Y%m%d%H%M%S%f')[:22]}"
            nuevo_prod = Product(
                nombre=f['nombre_producto'],
                sku=nuevo_sku,
                tipo_inventario='celulares',
                estado_celular='Usado',
                cantidad_stock=0,
                precio_costo=costo_total,
                precio_minimo=p_min,
                precio_sugerido=p_sug,
                observacion=f"Carga Masiva Retoma [{batch_code}]. {f['observaciones']}".strip(),
                imei=f['imei1'],
                imei2=f['imei2'],
                color=f['color'],
                bateria=f['bateria'],
                memoria=f['almacenamiento'],
                proveedor=f['proveedor'],
                marca=f['marca'],
                modelo_celular=f['modelo'],
                inventario=f['branch_nombre'].upper()
            )
            db.session.add(nuevo_prod)
            db.session.flush()

            # 3. Enlazar Retoma con Producto
            nueva_retoma.producto_generado_id = nuevo_prod.id

            # 4. Asignar stock en BranchStock y sincronizar global
            b_stock = get_or_create_branch_stock(f['branch_id'], nuevo_prod.id, None, for_update=True)
            stock_ant = b_stock.cantidad
            b_stock.cantidad += 1
            sync_global_product_stock(nuevo_prod.id, None)

            # 5. Registro de ajuste / auditoría de stock
            ajuste = StockAdjustment(
                product_id=nuevo_prod.id,
                admin_id=current_user.id,
                branch_id=f['branch_id'],
                tipo_movimiento=f"INGRESO_RETOMA_LOTE ({batch_code} en {f['branch_nombre']})",
                stock_anterior=stock_ant,
                stock_nuevo=b_stock.cantidad
            )
            db.session.add(ajuste)

            retomas_creadas_ids.append(nueva_retoma.id)
            productos_creados_ids.append(nuevo_prod.id)

        # 6. Registrar el Lote en RetomaImportBatch
        batch = RetomaImportBatch(
            batch_code=batch_code,
            user_id=current_user.id,
            branch_id=primary_branch_id,
            total_equipos=len(retomas_creadas_ids),
            total_costo=total_costo_lote,
            estado='COMPLETADO',
            archivo_nombre=archivo_nombre,
            detalles_json=json.dumps({
                'retoma_ids': retomas_creadas_ids,
                'product_ids': productos_creados_ids,
                'resumen_asesores': resumen_asesores
            })
        )
        db.session.add(batch)

        # 7. Auditoría global
        AuditLog.registrar(
            action='IMPORTACION_MASIVA_RETOMAS',
            user_id=current_user.id,
            motivo=f'Carga masiva de {len(retomas_creadas_ids)} retomas directas a inventario ({batch_code})',
            target_id=batch.id,
            target_type='RETOMA_BATCH',
            detalles=f'Archivo: {archivo_nombre}. Total costo: ${total_costo_lote:,.2f}'
        )

        db.session.commit()
        session.pop('import_retomas_preview', None)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

        flash(f'¡Carga masiva exitosa! Se importaron y pusieron a la venta {len(retomas_creadas_ids)} equipos de retoma bajo el lote {batch_code}.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error ejecutando la carga masiva: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.importar_masivo'))


@retomas_bp.route('/importar_masivo/deshacer/<int:batch_id>', methods=['POST'])
@login_required
@admin_required
def importar_masivo_deshacer(batch_id):
    batch = RetomaImportBatch.query.get_or_404(batch_id)

    if batch.estado == 'REVERTIDO':
        flash('Este lote ya se encuentra revertido.', 'warning')
        return redirect(url_for('retomas_bp.importar_masivo'))

    detalles = {}
    try:
        detalles = json.loads(batch.detalles_json or '{}')
    except:
        pass

    retoma_ids = detalles.get('retoma_ids', [])
    product_ids = detalles.get('product_ids', [])

    if not product_ids and not retoma_ids:
        flash('No se encontraron registros asociados a este lote.', 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    # 1. Validar si alguno ya fue vendido
    vendidos = []
    for pid in product_ids:
        detalle = SaleDetail.query.filter_by(product_id=pid).first()
        if detalle:
            prod = Product.query.get(pid)
            nombre_p = prod.nombre if prod else f'Producto #{pid}'
            imei_p = prod.imei if prod else 'N/A'
            vendidos.append(f"{nombre_p} (Serial: {imei_p}, Venta #{detalle.sale_id})")

    if vendidos:
        msg = f"No es posible revertir el lote {batch.batch_code} porque ya registra {len(vendidos)} venta(s): " + ", ".join(vendidos[:3])
        if len(vendidos) > 3:
            msg += f" y {len(vendidos)-3} más."
        flash(msg, 'danger')
        return redirect(url_for('retomas_bp.importar_masivo'))

    # 2. Eliminación atómica segura
    try:
        # Eliminar stocks y movimientos
        BranchStock.query.filter(BranchStock.product_id.in_(product_ids)).delete(synchronize_session=False)
        StockAdjustment.query.filter(StockAdjustment.product_id.in_(product_ids)).delete(synchronize_session=False)

        # Desvincular de retomas y eliminar retomas
        Retoma.query.filter(Retoma.id.in_(retoma_ids)).delete(synchronize_session=False)

        # Eliminar productos
        Product.query.filter(Product.id.in_(product_ids)).delete(synchronize_session=False)

        batch.estado = 'REVERTIDO'
        batch.fecha_reversion = obtener_hora_bogota()

        AuditLog.registrar(
            action='DESHACER_LOTE_RETOMAS',
            user_id=current_user.id,
            motivo=f'Rollback exitoso de lote {batch.batch_code}',
            target_id=batch.id,
            target_type='RETOMA_BATCH',
            detalles=f'Se eliminaron {len(retoma_ids)} retomas y {len(product_ids)} productos de inventario sin ventas.'
        )

        db.session.commit()
        flash(f'Lote {batch.batch_code} revertido exitosamente. Se eliminaron los {len(product_ids)} equipos de inventario y retomas de forma limpia.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al deshacer el lote: {str(e)}', 'danger')

    return redirect(url_for('retomas_bp.importar_masivo'))


@retomas_bp.route('/exportar-excel', methods=['GET'])
@login_required
@admin_required
def exportar_retomas_excel():
    """Exporta a Excel (.xlsx) todas las retomas actuales aplicando el filtro de sede y búsqueda activos."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from models import User, Sale

    q = request.args.get('q', '').strip()
    active_b_filter = int(session['active_branch_id']) if session.get('active_branch_id') else None

    base_query = Retoma.query.options(
        joinedload(Retoma.branch),
        joinedload(Retoma.venta).joinedload(Sale.branch),
        joinedload(Retoma.vendedor).joinedload(User.branch),
        joinedload(Retoma.producto_generado).joinedload(Product.branch_stocks).joinedload(BranchStock.branch)
    )
    if active_b_filter:
        base_query = base_query.filter(Retoma.branch_id == active_b_filter)

    if q:
        base_query = base_query.filter(
            or_(
                Retoma.marca.ilike(f'%{q}%'),
                Retoma.modelo.ilike(f'%{q}%'),
                Retoma.imei1.ilike(f'%{q}%'),
                Retoma.imei2.ilike(f'%{q}%'),
            )
        )

    retomas_list = base_query.order_by(Retoma.fecha_registro.desc()).all()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Retomas'

    headers = [
        'ID', 'Marca', 'Referencia / Modelo', 'Capacidad', 'Batería',
        'Local / Sede', 'Color', 'IMEI 1', 'IMEI 2', 'Proveedor',
        'Asesores Recepción', 'Fecha Registro', 'Valor Retoma', 'Arreglos',
        'Estado', 'Observaciones'
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color='0F172A', end_color='0F172A', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')

    for r in retomas_list:
        asesores_nom = ', '.join([a.nombre for a in r.asesores_recepcion_obj]) if r.asesores_recepcion_obj else ''
        if r.estado == 'aprobado':
            estado_txt = 'Aprobado en Inventario'
        elif r.soporte_activo or r.estado == 'en_soporte':
            estado_txt = 'En Taller'
        else:
            estado_txt = 'En Cuarentena / Pendiente'

        row_vals = [
            r.id,
            r.marca or '',
            r.modelo or '',
            r.memoria or '',
            r.bateria or '',
            r.local_actual_nombre or '',
            r.color or '',
            str(r.imei1 or ''),
            str(r.imei2 or ''),
            r.proveedor or 'Cliente',
            asesores_nom,
            r.fecha_registro.strftime('%d/%m/%Y %I:%M %p') if r.fecha_registro else '',
            float(r.valor_retoma or 0),
            float(r.arreglos or 0),
            estado_txt,
            r.observaciones or ''
        ]
        ws.append(row_vals)
        row_num = ws.max_row
        ws.cell(row=row_num, column=8).number_format = '@'
        ws.cell(row=row_num, column=9).number_format = '@'
        ws.cell(row=row_num, column=13).number_format = '#,##0'
        ws.cell(row=row_num, column=14).number_format = '#,##0'

    for col in ws.columns:
        max_len = 0
        col_letter = col[0].column_letter
        for c in col:
            val_len = len(str(c.value or ''))
            if val_len > max_len:
                max_len = val_len
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 40)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    fecha_str = obtener_hora_bogota().strftime('%Y%m%d_%H%M')
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'retomas_phonestoredc_{fecha_str}.xlsx'
    )


@retomas_bp.route('/subir-evidencias-pos', methods=['POST'])
@login_required
def subir_evidencias_pos():
    """Guarda archivos privados de retoma desde el POS fuera de static/ (Ley 1581)."""
    ev_imei = _guardar_archivo_privado_retoma(request.files.get('evidencia_imei'), 'pos_imei')
    cc_frente = _guardar_archivo_privado_retoma(request.files.get('cedula_frente'), 'pos_cc_frente')
    cc_reverso = _guardar_archivo_privado_retoma(request.files.get('cedula_reverso'), 'pos_cc_reverso')
    return jsonify({
        'success': True,
        'evidencia_imei_path': ev_imei,
        'cedula_frente_path': cc_frente,
        'cedula_reverso_path': cc_reverso,
    })


@retomas_bp.route('/evidencia/<int:id>/<string:tipo>', methods=['GET'])
@login_required
def ver_evidencia(id, tipo):
    """Ruta protegida para servir evidencias privadas (cédulas, pantallazo IMEI) fuera de static/."""
    retoma = Retoma.query.get_or_404(id)
    mapa_campos = {
        'imei': retoma.evidencia_imei_path,
        'cedula_frente': retoma.cedula_frente_path,
        'cedula_reverso': retoma.cedula_reverso_path,
    }
    filename = mapa_campos.get(tipo)
    if not filename:
        abort(404)
    upload_dir = _get_retomas_upload_dir()
    filepath = os.path.join(upload_dir, filename)
    if not os.path.isfile(filepath):
        abort(404)
    return send_from_directory(upload_dir, filename)


@retomas_bp.route('/contrato/<int:id>', methods=['GET'])
@login_required
def ver_contrato(id):
    """Genera el Contrato de Compraventa y Retoma de Equipo Móvil Usado (Colombia)."""
    from routes.admin import numero_a_letras

    retoma = Retoma.query.get_or_404(id)
    sucursal = (
        retoma.local_actual_obj
        or retoma.branch
        or (current_user.branch if current_user.branch else None)
        or Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
        or Branch.query.filter_by(activa=True).order_by(Branch.id.asc()).first()
    )

    # Resolver asesor / usuario receptor (nunca mostrar 'admin' literal)
    asesor_obj = retoma.asesor_retoma
    receptor_nombre = None
    if asesor_obj and asesor_obj.nombre:
        receptor_nombre = asesor_obj.nombre
    elif retoma.vendedor and retoma.vendedor.nombre and retoma.vendedor.rol != 'admin':
        receptor_nombre = retoma.vendedor.nombre
    elif current_user.nombre and current_user.rol != 'admin':
        receptor_nombre = current_user.nombre
    elif retoma.vendedor and retoma.vendedor.nombre:
        receptor_nombre = retoma.vendedor.nombre
    else:
        receptor_nombre = "Representante Autorizado de Tienda"

    if not retoma.contrato_hash_sha256:
        retoma.contrato_hash_sha256 = _calcular_hash_contrato(retoma)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    valor_en_letras = numero_a_letras(retoma.valor_retoma or 0)

    return render_template(
        'retomas/contrato.html',
        retoma=retoma,
        sucursal=sucursal,
        receptor_nombre=receptor_nombre,
        valor_en_letras=valor_en_letras,
        fecha_emision=obtener_hora_bogota()
    )
