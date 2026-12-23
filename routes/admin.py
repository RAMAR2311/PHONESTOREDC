import os
import uuid
import re
from flask import Blueprint, render_template, abort, request, redirect, url_for, flash, session, jsonify, current_app
from flask_login import login_required, current_user
from models import db, Product, ProductVariant, Sale, User, Maneo, SaleDetail, SalePayment, StockAdjustment, Expense, Branch, CommissionPayment, CashShift, Retoma, Asesor, obtener_hora_bogota, AuditLog
from sqlalchemy import or_
from sqlalchemy.sql import func
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename
from decorators import admin_required
from decimal import Decimal
from datetime import datetime

admin_bp = Blueprint('admin_bp', __name__)

def get_next_branch_code(tipo='tienda'):
    """Calcula automáticamente el siguiente código correlativo según el tipo de sede."""
    prefix = 'LOC' if tipo == 'tienda' else 'BOD'
    branches = Branch.query.all()
    existing_nums = []
    for b in branches:
        code = (b.codigo or '').upper().strip()
        if prefix == 'BOD' and code == 'BOD':
            existing_nums.append(1)
        match = re.search(rf'^{prefix}(\d+)$', code)
        if match:
            existing_nums.append(int(match.group(1)))
    next_num = max(existing_nums) + 1 if existing_nums else (1 if prefix != 'BOD' else 2)
    return f"{prefix}{next_num}"


def procesar_logo_sucursal(file_storage, codigo):
    """
    Procesa, normaliza y adapta inteligentemente la imagen del logo subida para que quede perfecta en la factura.
    - Soporta PNG, JPG, JPEG, WEBP, SVG.
    - Si la imagen es gigante o pequeña, la recorta (quita bordes vacíos) y redimensiona proporcionalmente a máx 400x140.
    - Preserva transparencia y la guarda optimizada en static/uploads/logos/.
    """
    if not file_storage or file_storage.filename == '':
        return None

    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ['.png', '.jpg', '.jpeg', '.webp', '.svg']:
        return None

    logo_folder = os.path.join(current_app.config['UPLOAD_FOLDER'], 'logos')
    os.makedirs(logo_folder, exist_ok=True)

    if ext == '.svg':
        clean_svg_name = secure_filename(f"logo_{codigo.lower()}_{uuid.uuid4().hex[:6]}.svg")
        file_storage.save(os.path.join(logo_folder, clean_svg_name))
        return f"/static/uploads/logos/{clean_svg_name}"

    try:
        from PIL import Image
        im = Image.open(file_storage.stream)
        if im.mode not in ('RGBA', 'RGB'):
            im = im.convert('RGBA')

        # Recortar márgenes transparentes si aplica
        if im.mode == 'RGBA':
            bbox = im.getbbox()
            if bbox:
                im = im.crop(bbox)

        # Redimensionar proporcionalmente para factura (máximo 400x140 manteniendo proporción)
        im.thumbnail((400, 140), Image.Resampling.LANCZOS)
        clean_png_name = secure_filename(f"logo_{codigo.lower()}_{uuid.uuid4().hex[:6]}.png")
        final_path = os.path.join(logo_folder, clean_png_name)
        im.save(final_path, 'PNG', optimize=True)
        return f"/static/uploads/logos/{clean_png_name}"
    except Exception:
        file_storage.seek(0)
        clean_filename = secure_filename(f"logo_{codigo.lower()}_{uuid.uuid4().hex[:6]}{ext}")
        file_storage.save(os.path.join(logo_folder, clean_filename))
        return f"/static/uploads/logos/{clean_filename}"


@admin_bp.route('/api/siguiente-codigo-sede', methods=['GET'])
@login_required
@admin_required
def api_siguiente_codigo_sede():
    """Retorna en vivo el siguiente código sugerido según el tipo de sede seleccionado."""
    tipo = request.args.get('tipo', 'tienda').strip().lower()
    codigo_sugerido = get_next_branch_code(tipo)
    return jsonify({'success': True, 'tipo': tipo, 'codigo': codigo_sugerido})

@admin_bp.route('/vendedores', methods=['GET', 'POST'])
@login_required
@admin_required
def vendedores():
    import json
    from models import CATALOGO_PERMISOS_SISTEMA, PERMISOS_POR_DEFECTO_ROL, TODOS_CODIGOS_PERMISOS
    if request.method == 'POST':
        nombre = request.form.get('nombre')
        email = request.form.get('email')
        telefono = request.form.get('telefono')
        password = request.form.get('password')
        rol = request.form.get('rol', 'vendedor')
        branch_id = request.form.get('branch_id', type=int)
        permisos_seleccionados = [p for p in request.form.getlist('permisos') if p in TODOS_CODIGOS_PERMISOS]

        # Para el rol admin siempre tiene todos los permisos; para los demás roles guarda los seleccionados o los del rol
        if rol == 'admin':
            permisos_json_val = None
        else:
            if not permisos_seleccionados and request.form.get('permisos_custom_enviado') != '1':
                permisos_seleccionados = list(PERMISOS_POR_DEFECTO_ROL.get(rol, []))
            permisos_json_val = json.dumps(permisos_seleccionados)

        # Validar obligatoriedad de branch_id para roles operativos (vendedor / bodega)
        if rol in ['vendedor', 'bodega'] and not branch_id:
            flash("La Sucursal asignada es obligatoria para usuarios con rol de Vendedor o Bodega.", "danger")
            return redirect(url_for('admin_bp.vendedores'))
        
        # Validar branch
        branch_obj = Branch.query.get(branch_id) if branch_id else None
        sucursal_nombre = branch_obj.nombre if branch_obj else ('GLOBAL' if rol in ['admin', 'coordinador'] else 'PRINCIPAL')
        
        # Se previene registrar vendedores con un mismo email para preservar la unicidad de las credenciales de acceso
        if User.query.filter_by(email=email).first():
            flash('Acción Denegada: Ese correo ya le pertenece a otro usuario.', 'danger')
        else:
            try:
                # Se aplica un hash a la contraseña para evitar guardar texto plano, previniendo exposición en caso de brechas
                nuevo_usuario = User(
                    nombre=nombre.strip(),
                    email=email.strip(),
                    telefono=telefono.strip() if telefono else None,
                    password_hash=generate_password_hash(password),
                    rol=rol,
                    sucursal=sucursal_nombre,
                    branch_id=branch_id,
                    permisos_json=permisos_json_val
                )
                db.session.add(nuevo_usuario)
                db.session.commit()
                flash(f"¡Usuario '{nombre}' registrado con rol '{rol}' y permisos configurados exitosamente!", "success")
            except Exception:
                db.session.rollback()
                flash('Ocurrió un error en la base de datos al intentar registrar al usuario.', 'danger')
            
        return redirect(url_for('admin_bp.vendedores'))
        
    # Se pasa la lista para poblar la tabla HTML de gestión de personal
    # Mostramos todos los usuarios que no son eliminados
    lista_vendedores = User.query.filter(User.rol != 'eliminado').order_by(User.nombre).all()
    todas_sucursales = Branch.query.filter_by(activa=True).order_by(Branch.nombre).all()
    return render_template(
        'admin/vendedores.html',
        vendedores=lista_vendedores,
        sucursales=todas_sucursales,
        catalogo_permisos=CATALOGO_PERMISOS_SISTEMA,
        permisos_por_defecto_rol=PERMISOS_POR_DEFECTO_ROL
    )

@admin_bp.route('/vendedores/<int:id>/eliminar', methods=['POST'])
@login_required
@admin_required
def eliminar_vendedor(id):
    # Validación estricta de Token Secreto de Administrador para eliminación de cuentas
    token_esperado = os.environ.get('DELETE_TOKEN', '1234').strip()
    token_recibido = request.form.get('token_secreto', '').strip()

    if not token_recibido or token_recibido != token_esperado:
        flash('⚠️ Token secreto / código de confirmación incorrecto o no suministrado. Eliminación de cuenta rechazada por seguridad.', 'danger')
        return redirect(url_for('admin_bp.vendedores'))

    usuario = User.query.get_or_404(id)
    if usuario.id == current_user.id:
        flash("No puedes eliminar tu propia cuenta.", "danger")
        return redirect(url_for('admin_bp.vendedores'))
        
    try:
        # En lugar de hacer un delete() duro que rompe las llaves foráneas (ventas, facturas), hacemos un soft delete
        usuario.rol = 'eliminado'
        usuario.email = f"eliminado_{usuario.id}_{usuario.email}"
        db.session.commit()
        flash(f"¡Usuario '{usuario.nombre}' eliminado exitosamente!", "success")
    except Exception:
        db.session.rollback()
        flash("Ocurrió un error al intentar eliminar el usuario.", "danger")
        
    return redirect(url_for('admin_bp.vendedores'))

@admin_bp.route('/vendedores/<int:id>/editar', methods=['POST'])
@login_required
@admin_required
def editar_vendedor(id):
    usuario = User.query.get_or_404(id)
        
    nombre = request.form.get('nombre')
    telefono = request.form.get('telefono')
    rol = request.form.get('rol')
    password = request.form.get('password')
    branch_id_raw = request.form.get('branch_id')
    
    if usuario.id == current_user.id and rol and rol != 'admin':
        flash("No puedes quitarte tus propios permisos de administrador.", "danger")
        return redirect(url_for('admin_bp.vendedores'))
    
    try:
        if nombre:
            usuario.nombre = nombre.strip()
        if telefono is not None:
            usuario.telefono = telefono.strip()
        if rol:
            usuario.rol = rol
            
        target_rol = rol or usuario.rol
        if target_rol in ['vendedor', 'bodega']:
            if not branch_id_raw or branch_id_raw in ['', 'None']:
                if not usuario.branch_id:
                    flash("La Sucursal asignada es obligatoria para usuarios con rol de Vendedor o Bodega.", "danger")
                    return redirect(url_for('admin_bp.vendedores'))
            
        if branch_id_raw is not None:
            if branch_id_raw == '' or branch_id_raw == 'None':
                if target_rol in ['vendedor', 'bodega']:
                    flash("No puedes desasignar la sucursal de un Vendedor o Bodeguero.", "danger")
                    return redirect(url_for('admin_bp.vendedores'))
                usuario.branch_id = None
                usuario.sucursal = 'GLOBAL' if usuario.rol in ['admin', 'coordinador'] else 'PRINCIPAL'
            else:
                b_id = int(branch_id_raw)
                b_obj = Branch.query.get(b_id)
                usuario.branch_id = b_id
                if b_obj:
                    usuario.sucursal = b_obj.nombre

        if password and password.strip():
            usuario.password_hash = generate_password_hash(password)

        if request.form.get('permisos_custom_enviado') == '1':
            import json
            from models import TODOS_CODIGOS_PERMISOS
            if usuario.rol == 'admin':
                usuario.permisos_json = None
            else:
                permisos_edit = [p for p in request.form.getlist('permisos') if p in TODOS_CODIGOS_PERMISOS]
                usuario.permisos_json = json.dumps(permisos_edit)

        db.session.commit()
        flash(f"¡Usuario '{usuario.nombre}' actualizado exitosamente!", "success")
    except Exception:
        db.session.rollback()
        flash("Ocurrió un error al intentar actualizar el usuario.", "danger")
        
    return redirect(url_for('admin_bp.vendedores'))


@admin_bp.route('/vendedores/<int:id>/permisos', methods=['POST'])
@login_required
@admin_required
def actualizar_permisos_vendedor(id):
    """Actualiza de forma granular los permisos de módulos y subcategorías de un usuario (excepto admin, que siempre tiene todos)."""
    import json
    from models import TODOS_CODIGOS_PERMISOS, PERMISOS_POR_DEFECTO_ROL
    usuario = User.query.get_or_404(id)
    if usuario.rol == 'admin':
        flash("El perfil Administrador siempre cuenta con todos los permisos del sistema.", "info")
        return redirect(url_for('admin_bp.vendedores'))

    try:
        if request.form.get('restaurar_defecto') == '1':
            usuario.permisos_json = json.dumps(list(PERMISOS_POR_DEFECTO_ROL.get(usuario.rol, [])))
            msg_perm = f"Permisos de '{usuario.nombre}' restaurados a los valores por defecto del rol '{usuario.rol}'."
        else:
            permisos_sel = [p for p in request.form.getlist('permisos') if p in TODOS_CODIGOS_PERMISOS]
            usuario.permisos_json = json.dumps(permisos_sel)
            msg_perm = f"✅ Permisos de '{usuario.nombre}' ({len(permisos_sel)} módulos habilitados) guardados exitosamente."

        AuditLog.registrar(
            action='ACTUALIZACION_PERMISOS_USUARIO',
            user_id=current_user.id,
            motivo=msg_perm,
            target_id=usuario.id,
            target_type='USER'
        )
        db.session.commit()
        flash(msg_perm, "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error al actualizar permisos: {str(e)}", "danger")

    return redirect(url_for('admin_bp.vendedores'))

from datetime import timedelta

@admin_bp.route('/dashboard')
@login_required
@admin_required
def dashboard():
    from models import Product, Sale, Maneo, Provider, Warranty, PriceApproval, BankAccount, SalePayment
    
    hoy = obtener_hora_bogota()
    periodo = request.args.get('periodo', 'mes').lower()
    mes_filtro = request.args.get('mes')

    MESES_ES = {
        1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril',
        5: 'Mayo', 6: 'Junio', 7: 'Julio', 8: 'Agosto',
        9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre'
    }
    MESES_CORTO_ES = {
        1: 'Ene', 2: 'Feb', 3: 'Mar', 4: 'Abr',
        5: 'May', 6: 'Jun', 7: 'Jul', 8: 'Ago',
        9: 'Sep', 10: 'Oct', 11: 'Nov', 12: 'Dic'
    }

    # 1. Definición del rango temporal según el filtro seleccionado
    if mes_filtro and periodo == 'mes':
        try:
            año, mes = map(int, mes_filtro.split('-'))
            inicio_periodo = datetime(año, mes, 1, 0, 0, 0)
            if mes == 12:
                fin_periodo = datetime(año + 1, 1, 1, 0, 0, 0)
            else:
                fin_periodo = datetime(año, mes + 1, 1, 0, 0, 0)
            nombre_mes = MESES_ES.get(mes, f"Mes {mes}")
            texto_periodo = f"{nombre_mes} {año}"
        except Exception:
            inicio_periodo = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            fin_periodo = hoy.replace(year=hoy.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0) if hoy.month == 12 else hoy.replace(month=hoy.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
            mes_filtro = hoy.strftime('%Y-%m')
            texto_periodo = f"{MESES_ES.get(hoy.month, '')} {hoy.year}"
    elif periodo == 'dia':
        inicio_periodo = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
        fin_periodo = inicio_periodo + timedelta(days=1)
        texto_periodo = f"Hoy ({hoy.strftime('%d/%m/%Y')})"
        mes_filtro = hoy.strftime('%Y-%m')
    elif periodo == 'semana':
        # Semana actual de lunes a domingo
        inicio_periodo = (hoy - timedelta(days=hoy.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        fin_periodo = inicio_periodo + timedelta(days=7)
        domingo = inicio_periodo + timedelta(days=6)
        texto_periodo = f"Semana ({inicio_periodo.day} {MESES_CORTO_ES.get(inicio_periodo.month, '')} - {domingo.day} {MESES_CORTO_ES.get(domingo.month, '')})"
        mes_filtro = hoy.strftime('%Y-%m')
    elif periodo == 'quincena':
        if hoy.day <= 15:
            inicio_periodo = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            fin_periodo = hoy.replace(day=16, hour=0, minute=0, second=0, microsecond=0)
            texto_periodo = f"1ª Quincena (1-15 {MESES_CORTO_ES.get(hoy.month, '')})"
        else:
            inicio_periodo = hoy.replace(day=16, hour=0, minute=0, second=0, microsecond=0)
            fin_periodo = hoy.replace(year=hoy.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0) if hoy.month == 12 else hoy.replace(month=hoy.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
            ultimo_dia = (fin_periodo - timedelta(days=1)).day
            texto_periodo = f"2ª Quincena (16-{ultimo_dia} {MESES_CORTO_ES.get(hoy.month, '')})"
        mes_filtro = hoy.strftime('%Y-%m')
    else:
        periodo = 'mes'
        inicio_periodo = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        fin_periodo = hoy.replace(year=hoy.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0) if hoy.month == 12 else hoy.replace(month=hoy.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
        mes_filtro = hoy.strftime('%Y-%m')
        texto_periodo = f"{MESES_ES.get(hoy.month, '')} {hoy.year}"

    from flask import session
    from models import Branch, BranchStock

    active_branch_id = session.get('active_branch_id')
    active_branch_obj = Branch.query.get(active_branch_id) if active_branch_id else None

    # 2. Métricas de Ventas en el período (filtradas por sucursal si hay una seleccionada)
    ventas_query = Sale.query.filter(Sale.fecha_venta >= inicio_periodo, Sale.fecha_venta < fin_periodo)
    if active_branch_id:
        ventas_query = ventas_query.filter(Sale.branch_id == active_branch_id)

    total_ventas = db.session.query(
        func.sum(Sale.monto_total - func.coalesce(Sale.comision_metodo_pago, 0))
    ).filter(
        Sale.fecha_venta >= inicio_periodo, Sale.fecha_venta < fin_periodo
    )
    if active_branch_id:
        total_ventas = total_ventas.filter(Sale.branch_id == active_branch_id)
    total_ventas = total_ventas.scalar() or 0.0

    conteo_ventas = ventas_query.count()

    # 3. Métricas de Bancos, Medios Digitales y Pendientes por Ingresar (Comisiones y Plazos)
    from models import PaymentCommissionConfig, ArqueoCaja
    PaymentCommissionConfig.ensure_defaults()
    com_configs = PaymentCommissionConfig.query.order_by(PaymentCommissionConfig.orden.asc()).all()

    # Sincronizar automáticamente estados (Inmediato, +N días calendario, Siguiente martes)
    for cfg in com_configs:
        _sincronizar_estado_ingresos_por_plazo(cfg, user_id=current_user.id, forzar_recalculo=False)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    codigos_comision_eq = set()
    for cfg in com_configs:
        for alias_cod in _codigos_equivalentes_comision(cfg.codigo):
            codigos_comision_eq.add(alias_cod.lower())

    pagos_digitales_q = db.session.query(SalePayment, Sale).join(
        Sale, SalePayment.sale_id == Sale.id
    ).filter(
        Sale.fecha_venta >= inicio_periodo,
        Sale.fecha_venta < fin_periodo,
        SalePayment.metodo_pago != 'retoma'
    )
    if active_branch_id:
        pagos_digitales_q = pagos_digitales_q.filter(Sale.branch_id == active_branch_id)

    recaudo_pagos_ingresado = Decimal('0.00')
    pendiente_comisiones_periodo = Decimal('0.00')
    conteo_pendiente_comisiones = 0

    for sp_row, _sale_row in pagos_digitales_q.all():
        monto_neto = max(Decimal('0.00'), Decimal(str(sp_row.monto or 0)) - Decimal(str(sp_row.comision_monto or 0)))
        met_low = (sp_row.metodo_pago or '').strip().lower()
        estado_cons = (sp_row.estado_consignacion or 'PENDIENTE').strip().upper()
        if met_low in codigos_comision_eq and estado_cons != 'CONSIGNADO':
            pendiente_comisiones_periodo += monto_neto
            conteo_pendiente_comisiones += 1
        else:
            recaudo_pagos_ingresado += monto_neto

    # Total pendiente global (todas las fechas)
    pendiente_comisiones_global = Decimal('0.00')
    if codigos_comision_eq:
        pagos_pend_global_q = db.session.query(SalePayment, Sale).join(
            Sale, SalePayment.sale_id == Sale.id
        ).filter(
            func.lower(SalePayment.metodo_pago).in_(list(codigos_comision_eq)),
            func.upper(func.coalesce(SalePayment.estado_consignacion, 'PENDIENTE')) != 'CONSIGNADO'
        )
        if active_branch_id:
            pagos_pend_global_q = pagos_pend_global_q.filter(Sale.branch_id == active_branch_id)

        for sp_g, _sale_g in pagos_pend_global_q.all():
            monto_g = max(Decimal('0.00'), Decimal(str(sp_g.monto or 0)) - Decimal(str(sp_g.comision_monto or 0)))
            pendiente_comisiones_global += monto_g

    # Saldo real en Bancos: Efectivo en Caja + Cuentas Digitales (excluye los métodos de Dinero por Ingresar)
    codigos_por_ingresar = {'sitecredito', 'sistecredito', 'addi', 'crediconvenio', 'tarjeta_credito', 'bold', 'bolt', 'tarjeta'}
    cuentas_reales = BankAccount.query.filter(BankAccount.activo == True).all()
    saldo_efectivo_total = sum(
        float(cta.saldo_actual or 0)
        for cta in cuentas_reales
        if (cta.codigo or '').strip().lower() == 'efectivo'
    )
    saldo_digitales_total = sum(
        float(cta.saldo_actual or 0)
        for cta in cuentas_reales
        if (cta.codigo or '').strip().lower() != 'efectivo'
        and (cta.codigo or '').strip().lower() not in codigos_por_ingresar
    )
    saldo_bancos_total = saldo_efectivo_total + saldo_digitales_total

    ventas_con_pagos = db.session.query(SalePayment.sale_id).distinct()
    recaudo_directo_q = db.session.query(func.sum(Sale.monto_total - func.coalesce(Sale.comision_metodo_pago, 0)))\
        .filter(Sale.fecha_venta >= inicio_periodo, Sale.fecha_venta < fin_periodo)\
        .filter(~Sale.id.in_(ventas_con_pagos))\
        .filter(Sale.metodo_pago != 'retoma')
    if active_branch_id:
        recaudo_directo_q = recaudo_directo_q.filter(Sale.branch_id == active_branch_id)
    recaudo_directo = recaudo_directo_q.scalar() or 0.0

    recaudo_bancos_periodo = float(recaudo_pagos_ingresado) + float(recaudo_directo)
    pendiente_comisiones_periodo = float(pendiente_comisiones_periodo)
    pendiente_comisiones_global = float(pendiente_comisiones_global)

    # 4. Métricas de Inventario y Operaciones
    if active_branch_id:
        total_productos = db.session.query(func.count(func.distinct(BranchStock.product_id))).join(
            Product, BranchStock.product_id == Product.id
        ).filter(
            BranchStock.branch_id == active_branch_id,
            BranchStock.cantidad > 0,
            Product.activo == True
        ).scalar() or 0
        productos_bajo_stock = db.session.query(func.count(func.distinct(BranchStock.product_id))).join(
            Product, BranchStock.product_id == Product.id
        ).filter(
            BranchStock.branch_id == active_branch_id,
            BranchStock.cantidad <= 5,
            Product.activo == True
        ).scalar() or 0
        maneos_activos = Maneo.query.filter_by(estado='PENDIENTE', branch_id=active_branch_id).count()
        garantias_pendientes = Warranty.query.filter_by(resolution='Pendiente', branch_id=active_branch_id).count()
    else:
        total_productos = Product.query.filter(Product.activo == True).count()
        productos_bajo_stock = Product.query.filter(Product.activo == True, Product.cantidad_stock <= 10).count()
        maneos_activos = Maneo.query.filter_by(estado='PENDIENTE').count()
        garantias_pendientes = Warranty.query.filter_by(resolution='Pendiente').count()

    # Equipos Estancados (> meses configurados sin venderse)
    from models import SystemSetting
    try:
        meses_alerta_estancados = int(SystemSetting.get_value('meses_alerta_estancados', '3'))
    except Exception:
        meses_alerta_estancados = 3
    fecha_corte_estancados = hoy - timedelta(days=int(meses_alerta_estancados * 30.4375))

    if active_branch_id:
        equipos_estancados_count = db.session.query(func.count(func.distinct(Product.id))).join(
            BranchStock, BranchStock.product_id == Product.id
        ).filter(
            Product.tipo_inventario == 'celulares',
            Product.activo == True,
            BranchStock.branch_id == active_branch_id,
            BranchStock.cantidad > 0,
            Product.fecha_creacion <= fecha_corte_estancados
        ).scalar() or 0
    else:
        equipos_estancados_count = Product.query.filter(
            Product.tipo_inventario == 'celulares',
            Product.activo == True,
            Product.cantidad_stock > 0,
            Product.fecha_creacion <= fecha_corte_estancados
        ).count()

    proveedores_activos = Provider.query.count()
    aprobaciones_pendientes = PriceApproval.query.filter_by(estado='pendiente').count()

    # 4.1 KPIs y Flujo de Traslados de la Jornada (Hoy)
    from models import StockTransfer
    inicio_hoy = hoy.replace(hour=0, minute=0, second=0, microsecond=0)
    fin_hoy = inicio_hoy + timedelta(days=1)

    # 1. En Tránsito (Pendientes)
    q_traslados_pend = StockTransfer.query.filter_by(status='PENDIENTE')
    if active_branch_id:
        q_traslados_pend = q_traslados_pend.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
    traslados_pendientes_count = q_traslados_pend.count()

    # 2. Enviados Hoy hacia Tiendas (origen bodega -> destino tienda)
    q_env_hoy = db.session.query(StockTransfer).join(
        Branch, StockTransfer.destination_branch_id == Branch.id
    ).filter(
        StockTransfer.created_at >= inicio_hoy,
        StockTransfer.created_at < fin_hoy,
        Branch.tipo == 'tienda'
    )
    if active_branch_id:
        q_env_hoy = q_env_hoy.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
    enviados_hoy_tiendas = q_env_hoy.count()

    # 3. Devoluciones / Retornos a Bodega Hoy
    q_ret_hoy = db.session.query(StockTransfer).join(
        Branch, StockTransfer.destination_branch_id == Branch.id
    ).filter(
        StockTransfer.created_at >= inicio_hoy,
        StockTransfer.created_at < fin_hoy,
        Branch.tipo == 'bodega'
    )
    if active_branch_id:
        q_ret_hoy = q_ret_hoy.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
    retornos_hoy_bodega = q_ret_hoy.count()

    # 4. Completados y Rechazados Hoy
    q_comp_hoy = StockTransfer.query.filter(
        StockTransfer.resolved_at >= inicio_hoy,
        StockTransfer.resolved_at < fin_hoy,
        StockTransfer.status == 'ACEPTADO'
    )
    q_rech_hoy = StockTransfer.query.filter(
        StockTransfer.resolved_at >= inicio_hoy,
        StockTransfer.resolved_at < fin_hoy,
        StockTransfer.status == 'RECHAZADO'
    )
    if active_branch_id:
        q_comp_hoy = q_comp_hoy.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
        q_rech_hoy = q_rech_hoy.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
    completados_hoy = q_comp_hoy.count()
    rechazados_hoy = q_rech_hoy.count()
    total_resueltos_hoy = completados_hoy + rechazados_hoy
    tasa_exito_recepcion = round((completados_hoy / total_resueltos_hoy * 100), 1) if total_resueltos_hoy > 0 else 100.0

    # 5. Lista rápida de Traslados Activos y de la Jornada
    q_jornada = StockTransfer.query.filter(
        (StockTransfer.status == 'PENDIENTE') | (StockTransfer.created_at >= inicio_hoy)
    )
    if active_branch_id:
        q_jornada = q_jornada.filter(
            (StockTransfer.origin_branch_id == active_branch_id) | (StockTransfer.destination_branch_id == active_branch_id)
        )
    traslados_jornada = q_jornada.order_by(
        StockTransfer.status.asc(), # PENDIENTE primero
        StockTransfer.created_at.desc()
    ).limit(15).all()

    # 5. Si es vista global (active_branch_id is None), calcular resumen comparativo por sucursal
    comparativa_sucursales = []
    if not active_branch_id:
        todas_sucursales = Branch.query.filter_by(activa=True).all()
        for b in todas_sucursales:
            v_sum = db.session.query(
                func.sum(Sale.monto_total - func.coalesce(Sale.comision_metodo_pago, 0))
            ).filter(
                Sale.branch_id == b.id,
                Sale.fecha_venta >= inicio_periodo,
                Sale.fecha_venta < fin_periodo
            ).scalar() or 0.0

            v_count = Sale.query.filter(
                Sale.branch_id == b.id,
                Sale.fecha_venta >= inicio_periodo,
                Sale.fecha_venta < fin_periodo
            ).count()

            g_sum = db.session.query(func.sum(Expense.monto)).filter(
                Expense.branch_id == b.id,
                Expense.fecha_gasto >= inicio_periodo,
                Expense.fecha_gasto < fin_periodo
            ).scalar() or 0.0

            comparativa_sucursales.append({
                'id': b.id,
                'nombre': b.nombre,
                'codigo': b.codigo,
                'tipo': b.tipo,
                'ventas_total': float(v_sum),
                'conteo_ventas': v_count,
                'gastos_total': float(g_sum)
            })

    return render_template('admin/dashboard.html', 
                           total_productos=total_productos,
                           productos_bajo_stock=productos_bajo_stock,
                           equipos_estancados_count=equipos_estancados_count,
                           meses_alerta_estancados=meses_alerta_estancados,
                           total_ventas=total_ventas,
                           conteo_ventas=conteo_ventas,
                           saldo_bancos_total=saldo_bancos_total,
                           saldo_efectivo_total=saldo_efectivo_total,
                           saldo_digitales_total=saldo_digitales_total,
                           recaudo_bancos_periodo=recaudo_bancos_periodo,
                           pendiente_comisiones_periodo=pendiente_comisiones_periodo,
                           pendiente_comisiones_global=pendiente_comisiones_global,
                           conteo_pendiente_comisiones=conteo_pendiente_comisiones,
                           periodo_actual=periodo,
                           mes_filtro=mes_filtro,
                           texto_periodo=texto_periodo,
                           maneos_activos=maneos_activos,
                           proveedores_activos=proveedores_activos,
                           garantias_pendientes=garantias_pendientes,
                           aprobaciones_pendientes=aprobaciones_pendientes,
                           active_branch_obj=active_branch_obj,
                           comparativa_sucursales=comparativa_sucursales,
                           traslados_pendientes_count=traslados_pendientes_count,
                           enviados_hoy_tiendas=enviados_hoy_tiendas,
                           retornos_hoy_bodega=retornos_hoy_bodega,
                           completados_hoy=completados_hoy,
                           rechazados_hoy=rechazados_hoy,
                           tasa_exito_recepcion=tasa_exito_recepcion,
                           traslados_jornada=traslados_jornada)

@admin_bp.route('/aprobaciones')
@login_required
@admin_required
def aprobaciones():
    from models import PriceApproval
    from flask import request
    
    page = request.args.get('page', 1, type=int)
    paginated_lista = PriceApproval.query.order_by(PriceApproval.fecha_solicitud.desc()).paginate(page=page, per_page=25, error_out=False)
    return render_template('admin/aprobaciones.html', aprobaciones=paginated_lista)
@admin_bp.route('/maneos')
@login_required
def maneos():
    lista_maneos = Maneo.query.order_by(Maneo.fecha_prestamo.desc()).all()
    # Priorizar PENDIENTE temporalmente
    lista_maneos.sort(key=lambda m: 0 if m.estado == 'PENDIENTE' else 1)
    
    # Obtener productos activos con stock > 0 para el selector rápido de préstamos
    productos = Product.query.filter(Product.activo == True, Product.cantidad_stock > 0).order_by(Product.tipo_inventario.desc(), Product.nombre).all()
    return render_template('admin/maneos.html', maneos=lista_maneos, productos=productos)

@admin_bp.route('/maneos/prestar', methods=['POST'])
@login_required
def maneos_prestar():
    sku = request.form.get('sku', '').strip()
    cantidad = int(request.form.get('cantidad', 1))
    local_vecino = request.form.get('local_vecino', '').strip()
    variant_id_str = request.form.get('variant_id')

    if not sku:
        flash('Asegúrate de escanear o ingresar un SKU o IMEI válido.', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    if not local_vecino:
        flash('Debes especificar el nombre del local vecino o persona.', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    # Buscar por SKU, IMEI o IMEI2
    from sqlalchemy import or_
    producto = Product.query.filter(
        or_(
            Product.sku == sku,
            Product.imei == sku,
            Product.imei2 == sku
        )
    ).first()

    # Si no se encontró directo, intentar buscar en variantes si tiene IMEI o subcategoría
    if not producto:
        variante_busqueda = ProductVariant.query.filter(ProductVariant.nombre_variante.ilike(f"%{sku}%")).first()
        if variante_busqueda:
            producto = variante_busqueda.producto
            if not variant_id_str:
                variant_id_str = str(variante_busqueda.id)

    if not producto:
        flash(f'Error: No se encontró ningún producto o celular con el SKU o IMEI "{sku}".', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    es_celular = (producto.tipo_inventario == 'celulares' or bool(producto.imei))
    if es_celular:
        cantidad = 1 # Cada celular físico con IMEI se presta de forma individual

    # Determinar si se seleccionó una variante
    variante = None
    if variant_id_str and variant_id_str.strip():
        variante = ProductVariant.query.get(int(variant_id_str))
        if not variante or variante.product_id != producto.id:
            flash('La subcategoría seleccionada no pertenece a este producto.', 'danger')
            return redirect(url_for('admin_bp.maneos'))
        
        if variante.cantidad_stock < cantidad:
            flash(f'Stock insuficiente en la subcategoría "{variante.nombre_variante}" para prestar {cantidad} uds. (Stock actual: {variante.cantidad_stock}).', 'danger')
            return redirect(url_for('admin_bp.maneos'))
    else:
        if producto.cantidad_stock < cantidad:
            flash(f'Stock insuficiente para prestar {cantidad} unids. (Stock actual: {producto.cantidad_stock}).', 'danger')
            return redirect(url_for('admin_bp.maneos'))

    try:
        # Descontar stock de la variante o del producto base
        if variante:
            stock_anterior = variante.cantidad_stock
            variante.cantidad_stock -= cantidad
            producto.cantidad_stock -= cantidad
        else:
            stock_anterior = producto.cantidad_stock
            producto.cantidad_stock -= cantidad

        nuevo_maneo = Maneo(
            product_id=producto.id,
            variant_id=variante.id if variante else None,
            local_vecino=local_vecino,
            cantidad=cantidad,
            estado='PENDIENTE'
        )
        db.session.add(nuevo_maneo)

        # Registro detallado en el Kardex
        detalle_extra = ''
        if es_celular and producto.imei:
            detalle_extra = f' [IMEI: {producto.imei}]'
        elif variante:
            detalle_extra = f' [{variante.nombre_variante}]'

        ajuste = StockAdjustment(
            product_id=producto.id,
            admin_id=current_user.id,
            tipo_movimiento=f'Préstamo (Maneo) a {local_vecino}{detalle_extra}',
            stock_anterior=stock_anterior,
            stock_nuevo=variante.cantidad_stock if variante else producto.cantidad_stock
        )
        db.session.add(ajuste)

        db.session.commit()
        flash(f'Maneo de "{producto.nombre}" prestado a {local_vecino} registrado y stock descontado exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el maneo: {str(e)}', 'danger')

    return redirect(url_for('admin_bp.maneos'))

@admin_bp.route('/maneos/facturar/<int:id>', methods=['POST'])
@login_required
def maneos_facturar(id):
    maneo = Maneo.query.get_or_404(id)
    if maneo.estado != 'PENDIENTE':
        flash('Este maneo ya fue resuelto.', 'warning')
        return redirect(url_for('admin_bp.maneos'))
    
    # Determinar precios según variante o producto base
    if maneo.variante:
        precio_sugerido_ref = float(maneo.variante.precio_sugerido or maneo.producto.precio_sugerido)
        precio_costo_ref = float(maneo.variante.precio_costo or maneo.producto.precio_costo)
        precio_minimo_ref = float(maneo.variante.precio_minimo or maneo.producto.precio_minimo)
    else:
        precio_sugerido_ref = float(maneo.producto.precio_sugerido)
        precio_costo_ref = float(maneo.producto.precio_costo)
        precio_minimo_ref = float(maneo.producto.precio_minimo)

    precio_venta = float(request.form.get('precio_venta', precio_sugerido_ref))
    cantidad_vendida = int(request.form.get('cantidad_vendida', maneo.cantidad))

    if cantidad_vendida <= 0 or cantidad_vendida > maneo.cantidad:
        flash(f'Operación rechazada: La cantidad vendida ({cantidad_vendida}) es inválida.', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    precio_limite = precio_costo_ref if current_user.rol == 'admin' else precio_minimo_ref

    if float(precio_venta) < float(precio_limite):
        flash(f'Operación rechazada: El precio ingresado (${precio_venta}) es menor al límite autorizado para tu perfil de usuario (${precio_limite}).', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    try:
        cantidad_no_vendida = maneo.cantidad - cantidad_vendida

        maneo.estado = 'FACTURADO'
        maneo.fecha_resolucion = obtener_hora_bogota()

        # Si hubo un cobro parcial, las unidades restantes vuelven al inventario
        if cantidad_no_vendida > 0:
            if maneo.variante:
                stock_anterior = maneo.variante.cantidad_stock
                maneo.variante.cantidad_stock += cantidad_no_vendida
                stock_nuevo = maneo.variante.cantidad_stock
            else:
                stock_anterior = maneo.producto.cantidad_stock
                maneo.producto.cantidad_stock += cantidad_no_vendida
                stock_nuevo = maneo.producto.cantidad_stock

            variante_label = f' [{maneo.variante.nombre_variante}]' if maneo.variante else ''
            ajuste_retorno = StockAdjustment(
                product_id=maneo.product_id,
                admin_id=current_user.id,
                tipo_movimiento=f'Dev. Parcial de Maneo ({maneo.local_vecino}){variante_label}',
                stock_anterior=stock_anterior,
                stock_nuevo=stock_nuevo
            )
            db.session.add(ajuste_retorno)
            
            # Actualizamos la cantidad del maneo a la realmente facturada para que el historial sea claro
            maneo.cantidad = cantidad_vendida

        metodo_pago_seleccionado = request.form.get('metodo_pago', 'efectivo')
        
        sucursal_actual = 'PRINCIPAL'
        es_celular = (maneo.producto.tipo_inventario == 'celulares' or bool(maneo.producto.imei))

        # Registrar la venta real del Maneo
        nueva_venta = Sale(
            vendedor_id=current_user.id,
            monto_total=(precio_venta * cantidad_vendida),
            metodo_pago=metodo_pago_seleccionado,
            sucursal=sucursal_actual,
            tipo_venta='celulares' if es_celular else 'general'
        )
        db.session.add(nueva_venta)
        db.session.flush() # forzar DB a darnos un ID para nueva_venta
        
        detalle = SaleDetail(
            sale_id=nueva_venta.id,
            product_id=maneo.product_id,
            variant_id=maneo.variant_id,
            cantidad_vendida=cantidad_vendida,
            precio_venta_final=precio_venta
        )
        db.session.add(detalle)

        # Registrar el pago en SalePayment para consistencia con pagos mixtos
        pago = SalePayment(
            sale_id=nueva_venta.id,
            metodo_pago=metodo_pago_seleccionado,
            monto=(precio_venta * cantidad_vendida)
        )
        db.session.add(pago)

        # Facturación automática al proveedor si es un celular/externo con proveedor y costo
        prod = maneo.producto
        if prod.proveedor and prod.tipo_inventario in ['celulares', 'externos']:
            from models import Provider, ProviderInvoice
            provider_obj = Provider.query.filter(Provider.nombre.ilike(prod.proveedor.strip())).first()
            if provider_obj and prod.precio_costo and prod.precio_costo > 0:
                ref_factura = prod.modelo_celular if prod.modelo_celular else prod.nombre
                if prod.imei:
                    ref_factura = f"{ref_factura} (IMEI: {prod.imei})"
                factura_prov = ProviderInvoice(
                    provider_id=provider_obj.id,
                    sale_id=nueva_venta.id,
                    monto_total=(prod.precio_costo * cantidad_vendida),
                    numero_factura=ref_factura,
                    descripcion=f"Facturación Maneo #{maneo.id} (Local: {maneo.local_vecino})"
                )
                db.session.add(factura_prov)
        
        db.session.commit()

        if cantidad_no_vendida > 0:
            flash(f'Maneo facturado parcialmente. Se registró la venta de ${precio_venta * cantidad_vendida} y se devolvieron {cantidad_no_vendida} uds al inventario.', 'success')
        else:
            flash(f'Maneo facturado totalmente. Se registró la venta de ${precio_venta * cantidad_vendida} en la caja.', 'success')
    except Exception:
        db.session.rollback()
        flash('Error al facturar el maneo.', 'danger')

    return redirect(url_for('admin_bp.maneos'))

@admin_bp.route('/maneos/devolver/<int:id>', methods=['POST'])
@login_required
def maneos_devolver(id):
    maneo = Maneo.query.get_or_404(id)
    if maneo.estado != 'PENDIENTE':
        flash('Este maneo ya fue resuelto.', 'warning')
        return redirect(url_for('admin_bp.maneos'))

    cantidad_devuelta = int(request.form.get('cantidad_devuelta', maneo.cantidad))

    if cantidad_devuelta <= 0:
        flash('La cantidad a devolver debe ser mayor a 0.', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    if cantidad_devuelta > maneo.cantidad:
        flash(f'No puedes devolver más de {maneo.cantidad} unidades (las que están prestadas).', 'danger')
        return redirect(url_for('admin_bp.maneos'))

    try:
        # Devolver stock a la variante o al producto base
        if maneo.variante:
            stock_anterior = maneo.variante.cantidad_stock
            maneo.variante.cantidad_stock += cantidad_devuelta
            stock_nuevo = maneo.variante.cantidad_stock
        else:
            stock_anterior = maneo.producto.cantidad_stock
            maneo.producto.cantidad_stock += cantidad_devuelta
            stock_nuevo = maneo.producto.cantidad_stock

        variante_label = f' [{maneo.variante.nombre_variante}]' if maneo.variante else ''

        # Registro en el Kardex del retorno
        ajuste = StockAdjustment(
            product_id=maneo.product_id,
            admin_id=current_user.id,
            tipo_movimiento=f'Devolución de Maneo ({maneo.local_vecino}){variante_label}',
            stock_anterior=stock_anterior,
            stock_nuevo=stock_nuevo
        )
        db.session.add(ajuste)

        # Determinar si es devolución total o parcial
        if cantidad_devuelta >= maneo.cantidad:
            # Devolución total: se cierra el maneo
            maneo.estado = 'DEVUELTO'
            maneo.fecha_resolucion = obtener_hora_bogota()
            db.session.commit()
            flash(f'Maneo cerrado. Se devolvieron {cantidad_devuelta} unidades al inventario.', 'success')
        else:
            # Devolución parcial: se reduce la cantidad y el maneo sigue PENDIENTE
            unidades_restantes = maneo.cantidad - cantidad_devuelta
            maneo.cantidad = unidades_restantes
            db.session.commit()
            flash(f'Devolución parcial registrada. Se devolvieron {cantidad_devuelta} uds al inventario. Quedan {unidades_restantes} uds pendientes de cobrar.', 'info')

    except Exception:
        db.session.rollback()
        flash('Error al procesar la devolución.', 'danger')

    return redirect(url_for('admin_bp.maneos'))

@admin_bp.route('/balance-financiero', methods=['GET', 'POST'])
@login_required
@admin_required
def balance_financiero():
    if request.method == 'POST':
        fecha_inicio_str = request.form.get('fecha_inicio')
        fecha_fin_str = request.form.get('fecha_fin')
        ambito = request.form.get('ambito', 'consolidado')
    else:
        fecha_inicio_str = request.args.get('fecha_inicio')
        fecha_fin_str = request.args.get('fecha_fin')
        ambito = request.args.get('ambito', 'consolidado')

    hoy = obtener_hora_bogota()
    import calendar
    if not fecha_inicio_str or not fecha_fin_str:
        # Por defecto, el mes actual
        primer_dia = hoy.replace(day=1)
        ultimo_dia_mes = calendar.monthrange(hoy.year, hoy.month)[1]
        ultimo_dia = hoy.replace(day=ultimo_dia_mes)
        
        fecha_inicio_str = primer_dia.strftime('%Y-%m-%d')
        fecha_fin_str = ultimo_dia.strftime('%Y-%m-%d')

    from datetime import datetime, timedelta
    try:
        inicio_dt = datetime.strptime(fecha_inicio_str, '%Y-%m-%d')
        fin_dt = datetime.strptime(fecha_fin_str, '%Y-%m-%d')
        # Avanzamos límite al inicio del siguiente día matemáticamente
        fin_dt_query = fin_dt + timedelta(days=1)
    except ValueError:
        flash("Formato de fecha inválido.", "danger")
        return redirect(url_for('admin_bp.dashboard'))

    from flask import session
    from models import Cliente, Provider, Expense, Sale, Product, Branch

    active_branch_id = session.get('active_branch_id')
    active_branch_obj = Branch.query.get(active_branch_id) if active_branch_id else None
    ambito = active_branch_obj.nombre if active_branch_obj else 'Consolidado Global'

    # ----------------------------------------------------
    # 1. CARGA DE VENTAS SEGÚN PERÍODO (FILTRADA POR SUCURSAL SI APLICA)
    # ----------------------------------------------------
    sales_q = Sale.query.filter(Sale.fecha_venta >= inicio_dt, Sale.fecha_venta < fin_dt_query)
    if active_branch_id:
        sales_q = sales_q.filter(Sale.branch_id == active_branch_id)
    ventas_query = sales_q.all()

    def calcular_metricas_ventas(lista_ventas):
        brutas = Decimal('0.00')
        costos = Decimal('0.00')
        efectivo = Decimal('0.00')
        transferencia = Decimal('0.00')
        retoma = Decimal('0.00')

        for v in lista_ventas:
            for d in v.detalles:
                cant = d.cantidad_vendida or 1
                pv = Decimal(str(d.precio_venta_final or 0))
                brutas += (pv * cant)

                if d.nombre_manual or getattr(d, 'es_servicio', False):
                    costos += Decimal(str(d.costo_unitario or d.precio_costo_manual or 0)) * cant
                elif d.variant_id:
                    var = d.variante
                    p = d.producto or (var.producto if var else None)
                    c_u = (var.precio_costo if (var and var.precio_costo is not None) else (p.precio_costo if p else Decimal('0.00'))) or Decimal('0.00')
                    costos += Decimal(str(c_u)) * cant
                elif d.product_id:
                    p = d.producto
                    if p:
                        costos += Decimal(str(p.precio_costo or 0)) * cant

            if v.pagos:
                for p in v.pagos:
                    monto_neto_p = max(Decimal('0.00'), Decimal(str(p.monto or 0)) - Decimal(str(getattr(p, 'comision_monto', 0) or 0)))
                    if p.metodo_pago == 'efectivo':
                        efectivo += monto_neto_p
                    elif p.metodo_pago != 'retoma':
                        transferencia += monto_neto_p
            else:
                monto_neto_v = max(Decimal('0.00'), Decimal(str(v.monto_total or 0)) - Decimal(str(getattr(v, 'comision_metodo_pago', 0) or 0)))
                if v.metodo_pago == 'efectivo':
                    efectivo += monto_neto_v
                elif v.metodo_pago != 'retoma':
                    transferencia += monto_neto_v

            for r in v.retomas_asociadas:
                retoma += Decimal(str(r.valor_retoma or 0))

        utilidad = brutas - costos
        margen = (utilidad / brutas * 100) if brutas > 0 else Decimal('0.00')

        return {
            'ventas_brutas': float(brutas),
            'costos_directos': float(costos),
            'utilidad_bruta': float(utilidad),
            'margen_bruto_pct': float(margen),
            'ventas_efectivo': float(efectivo),
            'ventas_transferencia': float(transferencia),
            'ventas_retoma': float(retoma),
            'cantidad_ventas': len(lista_ventas)
        }

    res_activo = calcular_metricas_ventas(ventas_query)

    # ----------------------------------------------------
    # 2. GASTOS Y COSTOS INDIRECTOS (FILTRADOS POR SUCURSAL SI APLICA)
    # ----------------------------------------------------
    exp_q = Expense.query.filter(Expense.fecha_gasto >= inicio_dt, Expense.fecha_gasto < fin_dt_query)
    if active_branch_id:
        exp_q = exp_q.filter(Expense.branch_id == active_branch_id)
    gastos_auditar = exp_q.all()

    costos_indirectos = sum(Decimal(str(g.monto or 0)) for g in gastos_auditar if g.tipo_gasto == 'Costo Indirecto')
    gastos_operacionales = sum(
        Decimal(str(g.monto or 0)) for g in gastos_auditar
        if g.tipo_gasto == 'Gasto Diario' and (g.categoria or '').strip().lower() != 'pago prod. externo'
    )

    # ----------------------------------------------------
    # 3. CONSOLIDACIÓN P&L (RESULTADOS OPERATIVOS)
    # ----------------------------------------------------
    total_ingresos = Decimal(str(res_activo['ventas_brutas']))
    costos_directos = Decimal(str(res_activo['costos_directos']))
    utilidad_bruta = Decimal(str(res_activo['utilidad_bruta']))
    margen_bruto_pct = res_activo['margen_bruto_pct']

    total_salidas = costos_directos + costos_indirectos + gastos_operacionales
    balance_neto = total_ingresos - total_salidas
    margen_neto_pct = float((balance_neto / total_ingresos * 100)) if total_ingresos > 0 else 0.0

    # ----------------------------------------------------
    # 4. BALANCE GENERAL PATRIMONIAL (SITUACIÓN A LA FECHA)
    # ----------------------------------------------------
    inventario_celulares_propios = Decimal('0.00')
    inventario_celulares_externos = Decimal('0.00')
    inventario_accesorios = Decimal('0.00')
    inventario_total = Decimal('0.00')

    detalle_accesorios = []
    productos_stock = Product.query.filter(Product.cantidad_stock > 0).all()
    for p in productos_stock:
        if p.variantes:
            val_p = sum(
                Decimal(str((v.precio_costo if v.precio_costo is not None else p.precio_costo) or 0)) * v.cantidad_stock
                for v in p.variantes
            )
        else:
            val_p = Decimal(str(p.precio_costo or 0)) * p.cantidad_stock

        inventario_total += val_p

        # Clasificación transparente:
        # 1. Celulares Externos (consignación/prestados no enviados al inventario propio)
        if p.tipo_inventario == 'externos' or (p.sku and p.sku.startswith('EXT-')):
            inventario_celulares_externos += val_p
        # 2. Celulares Propios (con IMEI, modelo celular o tipo celulares)
        elif p.tipo_inventario == 'celulares' or bool(p.imei) or bool(p.modelo_celular):
            inventario_celulares_propios += val_p
        # 3. Accesorios y otros artículos de tienda
        else:
            inventario_accesorios += val_p
            if p.variantes:
                for v in p.variantes:
                    if (v.cantidad_stock or 0) > 0:
                        c_u = float(v.precio_costo or p.precio_costo or 0)
                        detalle_accesorios.append({
                            'id': p.id,
                            'nombre': f"{p.nombre} ({v.nombre_variante})",
                            'sku': p.sku,
                            'stock': v.cantidad_stock,
                            'costo_u': c_u,
                            'costo_total': c_u * v.cantidad_stock,
                            'inventario': 'PRINCIPAL'
                        })
            else:
                c_u = float(p.precio_costo or 0)
                detalle_accesorios.append({
                    'id': p.id,
                    'nombre': p.nombre,
                    'sku': p.sku,
                    'stock': p.cantidad_stock,
                    'costo_u': c_u,
                    'costo_total': c_u * p.cantidad_stock,
                    'inventario': 'PRINCIPAL'
                })

    inventario_celulares_total = inventario_celulares_propios + inventario_celulares_externos
    inventario_activo = inventario_total

    cartera_clientes = sum(Decimal(str(c.deuda_total or 0)) for c in Cliente.query.all() if (c.deuda_total or 0) > 0)
    cuentas_por_pagar_proveedores = sum(
        Decimal(str(prov.saldo_pendiente or 0)) for prov in Provider.query.all() if (prov.saldo_pendiente or 0) > 0
    )

    total_activos = inventario_activo + cartera_clientes
    total_pasivos = cuentas_por_pagar_proveedores
    patrimonio_neto = total_activos - total_pasivos

    datos_financieros = {
        'ambito': ambito,
        # Métricas del ámbito activo
        'total_ingresos': float(total_ingresos),
        'ventas_efectivo': res_activo['ventas_efectivo'],
        'ventas_transferencia': res_activo['ventas_transferencia'],
        'ventas_retoma': res_activo['ventas_retoma'],
        'cantidad_ventas': res_activo['cantidad_ventas'],
        'costos_directos': float(costos_directos),
        'utilidad_bruta': float(utilidad_bruta),
        'margen_bruto_pct': float(margen_bruto_pct),
        'costos_indirectos': float(costos_indirectos),
        'gastos_operacionales': float(gastos_operacionales),
        'total_salidas': float(total_salidas),
        'balance_neto': float(balance_neto),
        'margen_neto_pct': float(margen_neto_pct),
        'res_136': res_activo,
        'res_197': res_activo,
        # Balance General Patrimonial
        'inventario_valorado_total': float(inventario_total),
        'inventario_valorado_136': float(inventario_total),
        'inventario_valorado_197': 0.0,
        'inventario_valorado_activo': float(inventario_activo),
        'inventario_valorado_celulares': float(inventario_celulares_total),
        'inventario_celulares_propios': float(inventario_celulares_propios),
        'inventario_celulares_externos': float(inventario_celulares_externos),
        'inventario_valorado_accesorios': float(inventario_accesorios),
        'detalle_accesorios': detalle_accesorios,
        'conteo_accesorios': len(detalle_accesorios),
        'cartera_clientes': float(cartera_clientes),
        'total_activos': float(total_activos),
        'cuentas_por_pagar_proveedores': float(cuentas_por_pagar_proveedores),
        'total_pasivos': float(total_pasivos),
        'patrimonio_neto': float(patrimonio_neto)
    }

    return render_template(
        'admin/balance_reporte.html',
        fecha_inicio=fecha_inicio_str,
        fecha_fin=fecha_fin_str,
        fecha_generacion=hoy.strftime('%Y-%m-%d %H:%M'),
        datos=datos_financieros
    )

@admin_bp.route('/limpiar-accesorios-prueba', methods=['POST'])
@login_required
@admin_required
def limpiar_accesorios_prueba():
    prods = Product.query.filter(
        Product.tipo_inventario.notin_(['celulares', 'externos']),
        (Product.imei == None) | (Product.imei == '')
    ).all()

    modificados = 0
    for p in prods:
        if p.cantidad_stock > 0:
            p.cantidad_stock = 0
            modificados += 1
        if p.variantes:
            for v in p.variantes:
                if (v.cantidad_stock or 0) > 0:
                    v.cantidad_stock = 0
                    modificados += 1

    try:
        db.session.commit()
        flash(f'Inventario de accesorios/prueba ajustado a 0 unidades con éxito ({modificados} ítems actualizados).', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al ajustar inventario: {str(e)}', 'danger')

    fecha_inicio = request.form.get('fecha_inicio', '')
    fecha_fin = request.form.get('fecha_fin', '')
    ambito = request.form.get('ambito', 'consolidado')
    return redirect(url_for('admin_bp.balance_financiero', fecha_inicio=fecha_inicio, fecha_fin=fecha_fin, ambito=ambito))

def numero_a_letras(numero):
    """Convierte un número a letras en pesos colombianos (PESOS M/CTE)."""
    try:
        n = int(round(float(numero)))
    except (ValueError, TypeError):
        return ""
    if n == 0:
        return "CERO PESOS M/CTE"
    if n < 0:
        return "MENOS " + numero_a_letras(abs(n))

    unidades = ["", "UN", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE"]
    decenas_10 = ["DIEZ", "ONCE", "DOCE", "TRECE", "CATORCE", "QUINCE", "DIECISEIS", "DIECISIETE", "DIECIOCHO", "DIECINUEVE"]
    decenas = ["", "DIEZ", "VEINTE", "TREINTA", "CUARENTA", "CINCUENTA", "SESENTA", "SETENTA", "OCHENTA", "NOVENTA"]
    veintis = ["VEINTE", "VEINTIUN", "VEINTIDOS", "VEINTITRES", "VEINTICUATRO", "VEINTICINCO", "VEINTISEIS", "VEINTISIETE", "VEINTIOCHO", "VEINTINUEVE"]
    centenas = ["", "CIENTO", "DOSCIENTOS", "TRESCIENTOS", "CUATROCIENTOS", "QUINIENTOS", "SEISCIENTOS", "SETECIENTOS", "OCHOCIENTOS", "NOVECIENTOS"]

    def _seccion(num):
        if num == 0:
            return ""
        if num == 100:
            return "CIEN"
        c = num // 100
        resto = num % 100
        cadena = centenas[c] if c < len(centenas) else ""
        if resto == 0:
            return cadena
        if cadena:
            cadena += " "
        if 10 <= resto <= 19:
            cadena += decenas_10[resto - 10]
        elif 20 <= resto <= 29:
            cadena += veintis[resto - 20]
        else:
            d = resto // 10
            u = resto % 10
            cadena += decenas[d]
            if d > 0 and u > 0:
                cadena += " Y " + unidades[u]
            elif u > 0:
                cadena += unidades[u]
        return cadena.strip()

    millones = n // 1000000
    miles = (n % 1000000) // 1000
    unidades_final = n % 1000

    partes = []
    if millones > 0:
        if millones == 1:
            partes.append("UN MILLON")
        else:
            partes.append(f"{_seccion(millones)} MILLONES")
    if miles > 0:
        if miles == 1:
            partes.append("MIL")
        else:
            partes.append(f"{_seccion(miles)} MIL")
    if unidades_final > 0:
        partes.append(_seccion(unidades_final))

    return " ".join(partes).strip() + " PESOS M/CTE"


def _es_detalle_celular_comisionable(det):
    """Retorna True si el ítem vendido es un celular o cualquier equipo con IMEI (no accesorio sin IMEI ni servicio)."""
    if getattr(det, 'es_servicio', False):
        return False
    prod = det.producto
    if not prod:
        return False
    if prod.tipo_inventario == 'celulares':
        return True
    if (prod.imei and str(prod.imei).strip()) or (prod.imei2 and str(prod.imei2).strip()):
        return True
    if prod.tipo_inventario == 'externos' and bool(prod.modelo_celular):
        return True
    return False


@admin_bp.route('/ventas-vendedores', methods=['GET'])
@login_required
@admin_required
def ventas_vendedores():
    import calendar
    from datetime import datetime
    
    # Obtener todos los asesores (ordenados por nombre)
    asesores_lista = Asesor.query.order_by(Asesor.nombre).all()
    
    asesor_id = request.args.get('asesor_id', type=int)
    mes_seleccionado = request.args.get('mes', '').strip()
    comision_fija_str = request.args.get('comision_fija', '20000').strip()
    
    try:
        comision_fija_num = Decimal(str(comision_fija_str).replace('$', '').replace('.', '').replace(',', '').strip())
    except Exception:
        comision_fija_num = Decimal('20000')

    # Si no hay mes seleccionado, por defecto usar el mes actual
    if not mes_seleccionado:
        mes_seleccionado = obtener_hora_bogota().strftime('%Y-%m')
        
    ventas = []
    ventas_procesadas = []
    retomas_procesadas = []
    pagos_comisiones = []
    asesor_filtro = None
    
    total_ventas_mes = Decimal('0.0')
    total_monto_inventario = Decimal('0.0')
    total_comision_inventario = Decimal('0.0')
    total_comision_retomas = Decimal('0.0')
    total_comision_mes = Decimal('0.0')
    total_anticipos = Decimal('0.0')
    total_liquidado = Decimal('0.0')
    saldo_pendiente = Decimal('0.0')
    
    if asesor_id:
        asesor_filtro = Asesor.query.get(asesor_id)
        if asesor_filtro:
            try:
                year, month = map(int, mes_seleccionado.split('-'))
                last_day = calendar.monthrange(year, month)[1]
                start_date = datetime(year, month, 1, 0, 0, 0)
                end_date = datetime(year, month, last_day, 23, 59, 59)
                
                # 1. Ventas de inventario en las que el asesor participó por apertura de caja/turno
                todas_ventas_mes = Sale.query.filter(
                    Sale.fecha_venta >= start_date,
                    Sale.fecha_venta <= end_date
                ).order_by(Sale.fecha_venta.desc()).all()

                for v in todas_ventas_mes:
                    shift_obj = getattr(v, "turno", None)
                    if not shift_obj and v.branch_id:
                        shift_obj = CashShift.query.filter(
                            CashShift.branch_id == v.branch_id,
                            CashShift.fecha_apertura <= v.fecha_venta,
                            or_(CashShift.fecha_cierre >= v.fecha_venta, CashShift.fecha_cierre == None)
                        ).first()

                    asesores_turno_ids = shift_obj.asesores_presentes_en_hora(v.fecha_venta) if shift_obj else []
                    if not asesores_turno_ids and v.asesor_id:
                        asesores_turno_ids = [v.asesor_id]

                    num_asesores_turno = max(1, len(asesores_turno_ids))
                    participa_turno = (asesor_id in asesores_turno_ids)

                    monto_inventario_venta = Decimal('0.0')
                    items_list = []
                    comision_venta_fija = Decimal('0.0')
                    tiene_items_inventario = False

                    for d in v.detalles:
                        cant = d.cantidad_vendida or 1
                        precio_u = Decimal(str(d.precio_venta_final or 0))
                        subtot = precio_u * Decimal(str(cant))
                        nom_item = d.producto.nombre if d.producto else (d.nombre_manual or 'Producto')
                        imei_item = d.producto.imei if (d.producto and d.producto.imei) else 'N/A'

                        es_celular = _es_detalle_celular_comisionable(d)
                        if not es_celular:
                            continue

                        es_retoma = bool(d.producto and d.producto.retoma_origen)
                        es_regalo = bool(getattr(d, 'es_obsequio', False) or precio_u == 0)

                        monto_inventario_venta += subtot

                        # Comisión fija dividida equitativamente entre los asesores que abrieron caja (SOLO CELULARES)
                        comision_item = Decimal('0.0')
                        comision_item_cuota = Decimal('0.0')
                        if es_celular and not es_retoma and not es_regalo:
                            tiene_items_inventario = True
                            comision_item = comision_fija_num * Decimal(str(cant))
                            comision_item_cuota = comision_item / Decimal(str(num_asesores_turno))
                            if participa_turno:
                                comision_venta_fija += comision_item_cuota

                        items_list.append({
                            'nombre': nom_item,
                            'imei': imei_item,
                            'cantidad': cant,
                            'precio': precio_u,
                            'subtotal': subtot,
                            'es_celular': es_celular,
                            'es_retoma': es_retoma,
                            'es_obsequio': es_regalo,
                            'comision_fija': comision_item_cuota if participa_turno else comision_item,
                            'comision_total_item': comision_item,
                            'num_asesores': num_asesores_turno
                        })

                    if participa_turno and tiene_items_inventario:
                        total_ventas_mes += v.monto_total
                        total_monto_inventario += monto_inventario_venta
                        total_comision_inventario += comision_venta_fija

                        ventas_procesadas.append({
                            'sale': v,
                            'monto_inventario': monto_inventario_venta,
                            'items_list': items_list,
                            'comision_venta': comision_venta_fija,
                            'num_asesores': num_asesores_turno,
                            'asesores_nombres': [a.nombre for a in shift_obj.asesores_obj] if (shift_obj and shift_obj.asesores_obj) else []
                        })

                # 2. Retomas: Bolsa del 15% sobre utilidad neta
                # Se computa ÚNICAMENTE si el equipo fue efectivamente VENDIDO.
                # Repartida equitativamente entre:
                # - Los asesores presentes en el turno cuando se recibió/abrió la retoma
                # - Los asesores presentes en el turno cuando se vendió la retoma
                for v_mes in todas_ventas_mes:
                    shift_venta = getattr(v_mes, "turno", None)
                    if not shift_venta and v_mes.branch_id:
                        shift_venta = CashShift.query.filter(
                            CashShift.branch_id == v_mes.branch_id,
                            CashShift.fecha_apertura <= v_mes.fecha_venta,
                            or_(CashShift.fecha_cierre >= v_mes.fecha_venta, CashShift.fecha_cierre == None)
                        ).first()

                    asesores_venta_ids = shift_venta.asesores_presentes_en_hora(v_mes.fecha_venta) if shift_venta else []
                    if not asesores_venta_ids and v_mes.asesor_id:
                        asesores_venta_ids = [v_mes.asesor_id]

                    for det in v_mes.detalles:
                        retomas_origen = []
                        if det.producto and det.producto.retoma_origen:
                            retomas_origen = det.producto.retoma_origen
                        elif det.product_id:
                            retomas_origen = Retoma.query.filter_by(producto_generado_id=det.product_id).all()

                        for ret_item in retomas_origen:
                            # 1) Obtener turno de recepción de la retoma
                            asesores_recepcion_ids = []
                            venta_origen = ret_item.venta
                            shift_recepcion = getattr(venta_origen, "turno", None) if venta_origen else None
                            if not shift_recepcion and venta_origen and venta_origen.branch_id:
                                shift_recepcion = CashShift.query.filter(
                                    CashShift.branch_id == venta_origen.branch_id,
                                    CashShift.fecha_apertura <= (venta_origen.fecha_venta or ret_item.fecha_registro),
                                    or_(CashShift.fecha_cierre >= (venta_origen.fecha_venta or ret_item.fecha_registro), CashShift.fecha_cierre == None)
                                ).first()

                            if shift_recepcion:
                                asesores_recepcion_ids = shift_recepcion.lista_asesores_ids
                            elif ret_item.lista_asesores_recepcion_ids:
                                asesores_recepcion_ids = ret_item.lista_asesores_recepcion_ids
                            elif ret_item.asesor_retoma_id:
                                asesores_recepcion_ids = [ret_item.asesor_retoma_id]
                            elif venta_origen and venta_origen.asesor_id:
                                asesores_recepcion_ids = [venta_origen.asesor_id]

                            # 2) Lista única de asesores involucrados: Turno Recepción + Turno Venta
                            involucrados_ids = []
                            for a_id in asesores_recepcion_ids:
                                if a_id not in involucrados_ids:
                                    involucrados_ids.append(a_id)
                            for a_id in asesores_venta_ids:
                                if a_id not in involucrados_ids:
                                    involucrados_ids.append(a_id)

                            # 3) Si el asesor consultado participó en alguno de los turnos
                            if asesor_id in involucrados_ids:
                                precio_vta = Decimal(str(det.precio_venta_final or 0))
                                costo_obsequios_vta = Decimal(str(getattr(v_mes, 'costo_total_obsequios', 0) or 0))
                                costo_ret = Decimal(str(ret_item.valor_retoma or 0))
                                arreglos_val = Decimal(str(ret_item.arreglos or 0))
                                utilidad_neta = (precio_vta - costo_obsequios_vta) - costo_ret - arreglos_val

                                if utilidad_neta > 0:
                                    bolsa_15 = utilidad_neta * Decimal('0.15')
                                    num_involucrados = max(1, len(involucrados_ids))
                                    cuota_asesor = bolsa_15 / Decimal(str(num_involucrados))
                                    total_comision_retomas += cuota_asesor

                                    # Identificar roles específicos
                                    roles = []
                                    if asesor_id in asesores_recepcion_ids:
                                        roles.append('Turno Recepción')
                                    if asesor_id in asesores_venta_ids:
                                        roles.append('Turno Venta')
                                    rol_str = ' + '.join(roles) if roles else 'Turno Caja'

                                    # Formatear nombres de involucrados con su etiqueta
                                    nombres_inv = []
                                    for inv_id in involucrados_ids:
                                        a_obj = Asesor.query.get(inv_id)
                                        if a_obj:
                                            etiquetas = []
                                            if inv_id in asesores_recepcion_ids:
                                                etiquetas.append('Recepción')
                                            if inv_id in asesores_venta_ids:
                                                etiquetas.append('Venta')
                                            tag = f"({'+'.join(etiquetas)})"
                                            nombres_inv.append(f"{a_obj.nombre} {tag}")

                                    retomas_procesadas.append({
                                        'venta': v_mes,
                                        'retoma': ret_item,
                                        'producto_nombre': det.producto.nombre if det.producto else ret_item.modelo,
                                        'precio_venta': precio_vta,
                                        'costo_retoma': costo_ret,
                                        'arreglos': arreglos_val,
                                        'utilidad_neta': utilidad_neta,
                                        'bolsa_total': bolsa_15,
                                        'num_involucrados': num_involucrados,
                                        'involucrados_str': ', '.join(nombres_inv),
                                        'cuota_asesor': cuota_asesor,
                                        'rol_asesor': rol_str
                                    })

                total_comision_inventario = total_comision_inventario.quantize(Decimal('1'))
                total_comision_retomas = Decimal('0.0')
                total_comision_mes = total_comision_inventario

                # 4. Historial de Anticipos y Pagos del Asesor en el Mes
                pagos_comisiones = CommissionPayment.query.filter(
                    CommissionPayment.asesor_id == asesor_id,
                    CommissionPayment.fecha_pago >= start_date,
                    CommissionPayment.fecha_pago <= end_date
                ).order_by(CommissionPayment.fecha_pago.desc()).all()

                # Backfill automático para pagos de comisiones/nómina previos sin Expense
                default_tienda = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
                changed_backfill = False
                for pc in pagos_comisiones:
                    if not pc.expense_id and default_tienda:
                        b_obj = Branch.query.get(pc.branch_id) if pc.branch_id else default_tienda
                        if not b_obj or b_obj.tipo != 'tienda':
                            b_obj = default_tienda
                        pc.branch_id = b_obj.id
                        _sincronizar_gasto_comision_nomina(pc, b_obj, pc.metodo_pago or 'efectivo', pc.registrado_por_id or current_user.id)
                        changed_backfill = True
                if changed_backfill:
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()

                for p in pagos_comisiones:
                    monto_pago = Decimal(str(p.monto or 0))
                    if p.tipo_pago == 'ANTICIPO':
                        total_anticipos += monto_pago
                    else:
                        total_liquidado += monto_pago

                total_pagado = total_anticipos + total_liquidado
                saldo_pendiente = max(Decimal('0'), (total_comision_mes - total_pagado).quantize(Decimal('1')))

            except Exception as e:
                flash(f"Error al procesar comisiones: {str(e)}", 'danger')

    from routes.vales import _calcular_saldos_por_local_y_metodo, METODOS_PAGO_VALE
    locales_tienda, saldos_locales = _calcular_saldos_por_local_y_metodo()

    return render_template(
        'admin/ventas_vendedores.html',
        asesores=asesores_lista,
        asesor_id=asesor_id,
        asesor_filtro=asesor_filtro,
        mes_seleccionado=mes_seleccionado,
        comision_fija=int(comision_fija_num),
        ventas=ventas,
        ventas_procesadas=ventas_procesadas,
        retomas_procesadas=retomas_procesadas,
        pagos_comisiones=pagos_comisiones,
        total_ventas_mes=total_ventas_mes,
        total_monto_inventario=total_monto_inventario,
        total_comision_inventario=total_comision_inventario,
        total_comision_retomas=total_comision_retomas,
        total_comision_mes=total_comision_mes,
        total_anticipos=total_anticipos,
        total_liquidado=total_liquidado,
        saldo_pendiente=saldo_pendiente,
        locales_tienda=locales_tienda,
        saldos_locales=saldos_locales,
        metodos_pago_vale=METODOS_PAGO_VALE
    )


def parse_monto_comision(monto_raw):
    """
    Parsea de forma segura cualquier monto monetario a Decimal entero en COP,
    evitando que strings decimales como '1850.00' o '10000.0' se multipliquen
    por 10, 100 o 1000 al eliminar el punto indiscriminadamente.
    """
    if monto_raw is None:
        return Decimal('0')
    if isinstance(monto_raw, (int, float, Decimal)):
        return Decimal(str(int(round(float(monto_raw)))))

    s = str(monto_raw).replace('$', '').strip()
    if not s:
        return Decimal('0')

    # Si contiene tanto coma como punto (ej: 1.850.000,00 o 1,850,000.00)
    if '.' in s and ',' in s:
        if s.rfind(',') > s.rfind('.'):
            # Formato hispano/colombiano: 1.850.000,00
            s = s.replace('.', '').replace(',', '.')
        else:
            # Formato anglosajón: 1,850,000.00
            s = s.replace(',', '')
    elif ',' in s:
        partes = s.split(',')
        if len(partes) == 2 and len(partes[1]) in [1, 2]:
            s = partes[0] + '.' + partes[1]
        else:
            s = s.replace(',', '')
    elif '.' in s:
        partes = s.split('.')
        if len(partes) > 2:
            # Múltiples puntos: separadores de miles "1.850.000"
            s = s.replace('.', '')
        else:
            # Un solo punto:
            left, right = partes[0], partes[1]
            if len(right) in [1, 2]:
                # Decimales estándar en Python / centavos
                s = left if set(right) == {'0'} else (left + '.' + right)
            elif len(right) == 3:
                # Si a la derecha hay 3 dígitos:
                # - Si la parte izquierda tiene 1 a 3 dígitos (ej: "10.000", "1.850", "250.000"),
                #   es un separador de miles colombiano escrito manualmente.
                # - Si la parte izquierda tiene 4 o más dígitos (ej: "1850.000", "10000.000"),
                #   es un número con decimales de precisión proveniente de Python/SQL.
                if len(left) <= 3:
                    s = left + right
                else:
                    s = left if set(right) == {'0'} else (left + '.' + right)
            else:
                try:
                    val = float(s)
                    return Decimal(str(int(round(val))))
                except Exception:
                    s = s.replace('.', '')

    try:
        val = Decimal(s)
        return Decimal(str(int(round(val))))
    except Exception:
        limpio = ''.join(c for c in s if c.isdigit() or c == '.')
        return Decimal(str(int(round(float(limpio or 0)))))


def _sincronizar_gasto_comision_nomina(pago, branch_obj, metodo_pago, user_id):
    """
    Crea o actualiza el registro de Gasto (Expense) asociado a un Anticipo,
    Liquidación de Comisión o Liquidación de Nómina de un asesor.
    """
    nombre_asesor = pago.asesor.nombre if pago.asesor else f'Asesor #{pago.asesor_id}'
    if pago.tipo_pago == 'ANTICIPO':
        cat = 'Anticipo de Comisión'
        prefijo = f"[ANTICIPO #COM-{pago.id:04d}]"
    elif pago.tipo_pago == 'LIQUIDACION_NOMINA':
        cat = 'Pago de Nómina'
        prefijo = f"[NÓMINA #NOM-{pago.id:04d}]"
    else:
        cat = 'Liquidación Comisiones'
        prefijo = f"[LIQ. COMISIÓN #COM-{pago.id:04d}]"

    desc_gasto = f"{prefijo} Asesor: {nombre_asesor} ({metodo_pago.capitalize()})"
    if pago.notas:
        desc_gasto += f" — {pago.notas}"
    desc_gasto = desc_gasto[:255]

    if pago.expense_id:
        gasto_existente = Expense.query.get(pago.expense_id)
        if gasto_existente:
            gasto_existente.monto = pago.monto
            gasto_existente.metodo_pago = metodo_pago
            gasto_existente.branch_id = branch_obj.id
            gasto_existente.sucursal = branch_obj.nombre
            gasto_existente.categoria = cat
            gasto_existente.descripcion = desc_gasto
            return gasto_existente

    nuevo_gasto = Expense(
        usuario_id=user_id,
        tipo_gasto='Gasto Diario',
        categoria=cat,
        descripcion=desc_gasto,
        monto=pago.monto,
        metodo_pago=metodo_pago,
        sucursal=branch_obj.nombre,
        branch_id=branch_obj.id,
        fecha_gasto=pago.fecha_pago or obtener_hora_bogota()
    )
    db.session.add(nuevo_gasto)
    db.session.flush()
    pago.expense_id = nuevo_gasto.id
    return nuevo_gasto


@admin_bp.route('/comisiones/anticipo', methods=['POST'])
@login_required
@admin_required
def registrar_anticipo_comision():
    asesor_id = request.form.get('asesor_id', type=int)
    monto_raw = request.form.get('monto', '0')
    branch_id_pago = request.form.get('branch_id_pago', type=int) or session.get('active_branch_id')
    metodo_pago = (request.form.get('metodo_pago') or 'efectivo').strip().lower()
    notas = request.form.get('notas', '').strip()
    mes_origen = request.form.get('mes', obtener_hora_bogota().strftime('%Y-%m'))
    comision_fija = request.form.get('comision_fija', '20000')
    origen_vista = request.form.get('origen_vista', 'comisiones').strip()

    asesor = Asesor.query.get_or_404(asesor_id)
    branch_obj = Branch.query.get(branch_id_pago) if branch_id_pago else None
    if not branch_obj or branch_obj.tipo != 'tienda':
        branch_obj = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()

    if not branch_obj:
        flash("Debes seleccionar un Local comercial válido de donde salió el dinero.", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))

    try:
        monto = parse_monto_comision(monto_raw)
        if monto <= 0:
            raise ValueError("El monto debe ser mayor a 0.")
    except Exception as e:
        flash(f"Monto inválido para el anticipo: {str(e)}", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))

    try:
        nuevo_pago = CommissionPayment(
            asesor_id=asesor.id,
            branch_id=branch_obj.id,
            monto=monto,
            tipo_pago='ANTICIPO',
            metodo_pago=metodo_pago,
            fecha_pago=obtener_hora_bogota(),
            registrado_por_id=current_user.id,
            notas=notas or f"Anticipo pagado desde {branch_obj.nombre} ({metodo_pago.capitalize()})."
        )
        db.session.add(nuevo_pago)
        db.session.flush()

        # 1. Generar Gasto automáticamente en el Local seleccionado
        gasto_obj = _sincronizar_gasto_comision_nomina(nuevo_pago, branch_obj, metodo_pago, current_user.id)

        # 2. Descontar en Bancos / Métodos de pago
        from services.bank_service import registrar_movimiento_banco
        registrar_movimiento_banco(
            codigo_metodo=metodo_pago,
            monto=monto,
            tipo_movimiento='EGRESO',
            origen='GASTO',
            descripcion=f'Anticipo Comisión #COM-{nuevo_pago.id:04d} a {asesor.nombre} [Desde: {branch_obj.nombre}]',
            referencia_id=gasto_obj.id,
            usuario_id=current_user.id
        )

        AuditLog.registrar(
            action='ANTICIPO_COMISION',
            user_id=current_user.id,
            motivo=f"Anticipo de comisión #COM-{nuevo_pago.id:04d} para '{asesor.nombre}' por ${float(monto):,.0f} desde {branch_obj.nombre} ({metodo_pago.capitalize()}) - Gasto #{gasto_obj.id}.",
            target_id=nuevo_pago.id,
            target_type='COMMISSION_PAYMENT'
        )

        db.session.commit()
        flash(
            f"✅ Anticipo por ${int(monto):,} registrado para {asesor.nombre}. "
            f"Se generó el Gasto automáticamente en {branch_obj.nombre} ({metodo_pago.capitalize()}).".replace(',', '.'),
            "success"
        )
        return redirect(url_for('admin_bp.recibo_comision', payment_id=nuevo_pago.id, comision_fija=comision_fija))
    except Exception as e:
        db.session.rollback()
        flash(f"Error al registrar anticipo: {str(e)}", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))


@admin_bp.route('/comisiones/liquidar', methods=['POST'])
@login_required
@admin_required
def liquidar_saldo_comision():
    asesor_id = request.form.get('asesor_id', type=int)
    monto_raw = request.form.get('monto', '0')
    branch_id_pago = request.form.get('branch_id_pago', type=int) or session.get('active_branch_id')
    metodo_pago = (request.form.get('metodo_pago') or 'efectivo').strip().lower()
    notas = request.form.get('notas', '').strip()
    mes_origen = request.form.get('mes', obtener_hora_bogota().strftime('%Y-%m'))
    comision_fija = request.form.get('comision_fija', '20000')
    origen_vista = request.form.get('origen_vista', 'comisiones').strip()
    tipo_pago_form = request.form.get('tipo_pago', 'LIQUIDACION_TOTAL').strip()

    asesor = Asesor.query.get_or_404(asesor_id)
    branch_obj = Branch.query.get(branch_id_pago) if branch_id_pago else None
    if not branch_obj or branch_obj.tipo != 'tienda':
        branch_obj = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()

    if not branch_obj:
        flash("Debes seleccionar un Local comercial válido de donde salió el dinero.", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))

    try:
        monto = parse_monto_comision(monto_raw)
        if monto <= 0:
            raise ValueError("El monto a liquidar debe ser mayor a 0.")
    except Exception as e:
        flash(f"Monto de liquidación inválido: {str(e)}", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))

    try:
        tipo_final = 'LIQUIDACION_NOMINA' if (origen_vista == 'nomina' or tipo_pago_form == 'LIQUIDACION_NOMINA') else 'LIQUIDACION_TOTAL'
        etiqueta_liq = 'Liquidación de Nómina' if tipo_final == 'LIQUIDACION_NOMINA' else 'Liquidación de Comisiones'

        nuevo_pago = CommissionPayment(
            asesor_id=asesor.id,
            branch_id=branch_obj.id,
            monto=monto,
            tipo_pago=tipo_final,
            metodo_pago=metodo_pago,
            fecha_pago=obtener_hora_bogota(),
            registrado_por_id=current_user.id,
            notas=notas or f"{etiqueta_liq} ({mes_origen}) pagada desde {branch_obj.nombre} ({metodo_pago.capitalize()})."
        )
        db.session.add(nuevo_pago)
        db.session.flush()

        # 1. Generar automáticamente el Gasto (Expense) en el Local seleccionado por el Neto desembolsado
        gasto_obj = _sincronizar_gasto_comision_nomina(nuevo_pago, branch_obj, metodo_pago, current_user.id)

        # 2. Descontar en Bancos / Métodos de pago
        from services.bank_service import registrar_movimiento_banco
        registrar_movimiento_banco(
            codigo_metodo=metodo_pago,
            monto=monto,
            tipo_movimiento='EGRESO',
            origen='GASTO',
            descripcion=f'{etiqueta_liq} #{nuevo_pago.id:04d} a {asesor.nombre} [Desde: {branch_obj.nombre}]',
            referencia_id=gasto_obj.id,
            usuario_id=current_user.id
        )

        AuditLog.registrar(
            action='LIQUIDACION_NOMINA' if tipo_final == 'LIQUIDACION_NOMINA' else 'LIQUIDACION_COMISION',
            user_id=current_user.id,
            motivo=(
                f"{etiqueta_liq} #{nuevo_pago.id:04d} para '{asesor.nombre}' por ${float(monto):,.0f} "
                f"pagada desde {branch_obj.nombre} en {metodo_pago.capitalize()} (Gasto #{gasto_obj.id})."
            ),
            target_id=nuevo_pago.id,
            target_type='COMMISSION_PAYMENT'
        )

        db.session.commit()
        flash(
            f"✅ {etiqueta_liq} por ${int(monto):,} registrada para {asesor.nombre}. "
            f"Se generó el Gasto #{gasto_obj.id} en {branch_obj.nombre} ({metodo_pago.capitalize()}) y se descontó del saldo.".replace(',', '.'),
            "success"
        )
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.recibo_comision', payment_id=nuevo_pago.id, comision_fija=comision_fija))
    except Exception as e:
        db.session.rollback()
        flash(f"Error al liquidar saldo: {str(e)}", "danger")
        if origen_vista == 'nomina':
            return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id, mes=mes_origen, comision_fija=comision_fija))


@admin_bp.route('/comisiones/pago/<int:payment_id>/reversar', methods=['POST'])
@login_required
@admin_required
def reversar_pago_comision_nomina(payment_id):
    """
    Permite al Administrador reversar/anular una liquidación de nómina, liquidación de comisión
    o anticipo exigiendo obligatoriamente el PIN de seguridad (1234).
    - Elimina el Gasto (Expense) asociado para que deje de descontar en el local.
    - Reversa el movimiento en Bancos devolviendo el saldo al método de pago.
    - Elimina el registro de pago para poder volver a liquidar correctamente.
    """
    token_ingresado = (request.form.get('token_secreto') or '').strip()
    expected_token = os.environ.get('DELETE_TOKEN', '1234').strip()
    mes_origen = request.form.get('mes', obtener_hora_bogota().strftime('%Y-%m'))
    comision_fija = request.form.get('comision_fija', '20000')
    origen_vista = request.form.get('origen_vista', 'nomina').strip()
    asesor_id_form = request.form.get('asesor_id', type=int)

    if not token_ingresado or token_ingresado != expected_token:
        flash('🚫 PIN de seguridad incorrecto. Operación de reversión cancelada.', 'danger')
        if origen_vista == 'comisiones' and asesor_id_form:
            return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id_form, mes=mes_origen, comision_fija=comision_fija))
        return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))

    pago = CommissionPayment.query.get_or_404(payment_id)
    motivo = (request.form.get('motivo_reversion') or 'Reversión de pago de nómina/comisión autorizada con PIN.').strip()

    try:
        asesor_id = pago.asesor_id
        nombre_asesor = pago.asesor.nombre if pago.asesor else f'Asesor #{asesor_id}'
        monto_val = Decimal(str(pago.monto or 0))
        metodo_ant = (pago.metodo_pago or 'efectivo').strip().lower()
        sede_nom = pago.branch.nombre if pago.branch else 'Local'
        gasto_id_elim = pago.expense_id
        tipo_ant = pago.tipo_pago

        # 1. Eliminar Gasto (Expense) asociado
        if pago.expense_id:
            gasto_asoc = Expense.query.get(pago.expense_id)
            pago.expense_id = None
            db.session.flush()
            if gasto_asoc:
                db.session.delete(gasto_asoc)

        # 2. Devolver el saldo en Bancos / Método de Pago
        if monto_val > 0:
            from services.bank_service import registrar_movimiento_banco
            registrar_movimiento_banco(
                codigo_metodo=metodo_ant,
                monto=monto_val,
                tipo_movimiento='INGRESO',
                origen='AJUSTE_MANUAL',
                descripcion=f'Reversión {tipo_ant} #{pago.id:04d} ({nombre_asesor}) [PIN Autorizado - {sede_nom}]',
                referencia_id=pago.id,
                usuario_id=current_user.id
            )

        AuditLog.registrar(
            action='REVERSION_NOMINA_COMISION',
            user_id=current_user.id,
            motivo=(
                f"Reversión de {tipo_ant} #{pago.id:04d} ({nombre_asesor}) por ${float(monto_val):,.0f} "
                f"[Sede: {sede_nom}, Método: {metodo_ant.capitalize()}, Gasto anulado: #{gasto_id_elim or 'N/A'}]. Motivo: {motivo}"
            ),
            target_id=pago.id,
            target_type='COMMISSION_PAYMENT'
        )

        db.session.delete(pago)
        db.session.commit()
        flash(
            f"🔄 Pago #{payment_id:04d} de '{nombre_asesor}' por ${int(monto_val):,} revertido exitosamente. "
            f"El gasto fue anulado y el saldo regresó a {sede_nom} ({metodo_ant.capitalize()}).".replace(',', '.'),
            'success'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'Error al reversar el pago: {str(e)}', 'danger')

    if origen_vista == 'comisiones' and (asesor_id_form or pago):
        return redirect(url_for('admin_bp.ventas_vendedores', asesor_id=asesor_id_form or pago.asesor_id, mes=mes_origen, comision_fija=comision_fija))
    return redirect(url_for('admin_bp.nomina', mes=mes_origen, comision_fija=comision_fija))


@admin_bp.route('/comisiones/recibo/<int:payment_id>', methods=['GET'])
@login_required
@admin_required
def recibo_comision(payment_id):
    pago = CommissionPayment.query.get_or_404(payment_id)
    asesor = pago.asesor
    monto_en_letras = numero_a_letras(pago.monto)
    comision_fija_str = request.args.get('comision_fija', '20000').strip()
    try:
        comision_fija_num = Decimal(str(comision_fija_str).replace('$', '').replace('.', '').replace(',', '').strip())
    except Exception:
        comision_fija_num = Decimal('20000')
    
    # Sucursal para encabezado
    active_b_id = session.get('active_branch_id') or (current_user.branch_id if current_user.branch_id else 1)
    sucursal = Branch.query.get(active_b_id)
    if not sucursal:
        sucursal = Branch.query.first()

    # Calcular saldo pendiente del asesor en el mes del pago
    import calendar
    fecha_pago = pago.fecha_pago
    year, month = fecha_pago.year, fecha_pago.month
    last_day = calendar.monthrange(year, month)[1]
    start_date = datetime(year, month, 1, 0, 0, 0)
    end_date = datetime(year, month, last_day, 23, 59, 59)

    # 1. Ventas de inventario normal (comisión fija dividida entre asesores que abrieron caja)
    todas_v = Sale.query.filter(Sale.fecha_venta >= start_date, Sale.fecha_venta <= end_date).all()
    comision_inventario = Decimal('0.0')
    for v in todas_v:
        s_obj = getattr(v, "turno", None)
        if not s_obj and v.branch_id:
            s_obj = CashShift.query.filter(
                CashShift.branch_id == v.branch_id,
                CashShift.fecha_apertura <= v.fecha_venta,
                or_(CashShift.fecha_cierre >= v.fecha_venta, CashShift.fecha_cierre == None)
            ).first()

        a_ids = s_obj.lista_asesores_ids if s_obj else ([v.asesor_id] if v.asesor_id else [])
        if asesor.id in a_ids:
            num_asesores = max(1, len(a_ids))
            for d in v.detalles:
                cant = d.cantidad_vendida or 1
                es_retoma = bool(d.producto and d.producto.retoma_origen)
                if not es_retoma:
                    comision_item = comision_fija_num * Decimal(str(cant))
                    comision_inventario += comision_item / Decimal(str(num_asesores))

    # 2. Retomas vendidas (15% repartido entre asesores del turno de recepción y turno de venta)
    comision_retomas = Decimal('0.0')
    for v_m in todas_v:
        shift_venta = getattr(v_m, "turno", None)
        if not shift_venta and v_m.branch_id:
            shift_venta = CashShift.query.filter(
                CashShift.branch_id == v_m.branch_id,
                CashShift.fecha_apertura <= v_m.fecha_venta,
                or_(CashShift.fecha_cierre >= v_m.fecha_venta, CashShift.fecha_cierre == None)
            ).first()

        asesores_venta_ids = shift_venta.lista_asesores_ids if shift_venta else ([v_m.asesor_id] if v_m.asesor_id else [])

    comision_retomas = Decimal('0.0')
    total_generado = comision_inventario
    # Pagos hasta este pago inclusive
    pagos_anteriores = CommissionPayment.query.filter(
        CommissionPayment.asesor_id == asesor.id,
        CommissionPayment.fecha_pago >= start_date,
        CommissionPayment.fecha_pago <= pago.fecha_pago
    ).all()
    total_abonado = sum(p.monto for p in pagos_anteriores)
    saldo_restante = max(Decimal('0.0'), total_generado - total_abonado)

    return render_template(
        'admin/comprobante_comision.html',
        pago=pago,
        asesor=asesor,
        sucursal=sucursal,
        monto_en_letras=monto_en_letras,
        saldo_restante=saldo_restante,
        comision_inventario=comision_inventario,
        comision_retomas=comision_retomas,
        total_generado=total_generado
    )


def get_next_asesor_code():
    from models import Asesor
    usados = set()
    for a in Asesor.query.all():
        cod = (a.codigo or '').strip().upper()
        if cod.startswith('NOV-'):
            part = cod.replace('NOV-', '').strip()
            if part.isdigit():
                usados.add(int(part))
    n = 1
    while n in usados:
        n += 1
    return f"NOV-{n:03d}"


@admin_bp.route('/asesores', methods=['GET', 'POST'])
@login_required
@admin_required
def asesores():
    from models import Asesor
    if request.method == 'POST':
        nombre = request.form.get('nombre')
        salario_base_raw = request.form.get('salario_base', '0')
        codigo = request.form.get('codigo', '').strip().upper()
        
        if not nombre or not nombre.strip():
            flash('Acción Denegada: El nombre del asesor no puede estar vacío.', 'danger')
        else:
            try:
                if not codigo:
                    codigo = get_next_asesor_code()
                elif Asesor.query.filter_by(codigo=codigo).first():
                    flash(f"Acción Denegada: El código '{codigo}' ya está asignado a otro asesor.", 'danger')
                    return redirect(url_for('admin_bp.asesores'))

                sal_clean = str(salario_base_raw).replace('$', '').replace('.', '').replace(',', '').strip()
                sal_num = Decimal(sal_clean) if sal_clean else Decimal('0.0')
                nuevo_asesor = Asesor(codigo=codigo, nombre=nombre.strip(), salario_base=sal_num, activo=True)
                db.session.add(nuevo_asesor)
                db.session.commit()
                flash(f"¡Asesor '{nombre.strip()}' [{codigo}] registrado exitosamente con salario base de ${sal_num:,.0f}!", "success")
            except Exception as e:
                db.session.rollback()
                flash(f'Ocurrió un error al registrar el asesor: {str(e)}', 'danger')
        return redirect(url_for('admin_bp.asesores'))
        
    lista_asesores = Asesor.query.order_by(Asesor.nombre).all()
    cambios = False
    for a in lista_asesores:
        if not a.codigo:
            a.codigo = get_next_asesor_code()
            db.session.flush()
            cambios = True
    if cambios:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    return render_template('admin/asesores.html', asesores=lista_asesores, next_codigo=get_next_asesor_code())


@admin_bp.route('/asesores/<int:id>/editar', methods=['POST'])
@login_required
@admin_required
def editar_asesor(id):
    from models import Asesor
    asesor = Asesor.query.get_or_404(id)
    nombre = request.form.get('nombre')
    salario_base_raw = request.form.get('salario_base', '0')
    codigo = request.form.get('codigo', '').strip().upper()

    if not nombre or not nombre.strip():
        flash('El nombre del asesor no puede estar vacío.', 'danger')
    else:
        try:
            if not codigo:
                codigo = asesor.codigo or get_next_asesor_code()
            else:
                existente = Asesor.query.filter((Asesor.id != id) & (Asesor.codigo == codigo)).first()
                if existente:
                    flash(f"Acción Denegada: El código '{codigo}' ya pertenece a otro asesor.", 'danger')
                    return redirect(url_for('admin_bp.asesores'))

            sal_clean = str(salario_base_raw).replace('$', '').replace('.', '').replace(',', '').strip()
            sal_num = Decimal(sal_clean) if sal_clean else Decimal('0.0')
            asesor.nombre = nombre.strip()
            asesor.salario_base = sal_num
            asesor.codigo = codigo
            db.session.commit()
            flash('Asesor, código y salario base actualizados correctamente.', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al actualizar el asesor: {str(e)}', 'danger')
    return redirect(url_for('admin_bp.asesores'))



def calcular_liquidacion_asesor(asesor_id, start_date, end_date, comision_fija_num=Decimal('20000')):
    """
    Función utilitaria centralizada para liquidar a un asesor en un rango de fechas:
    Devengado = Salario Base + Comisión Inventario (Fija) + Bolsa 15% Retomas
    Deducciones = Vales Aprobados + Anticipos
    Neto = Devengado - Deducciones
    """
    from models import Asesor, Sale, Retoma, CashShift, CommissionPayment, Vale
    
    asesor = Asesor.query.get(asesor_id)
    if not asesor:
        return None

    salario_base = Decimal(str(asesor.salario_base or 0))

    # 1. Comisiones de Inventario Compartidas por Turno
    todas_ventas_mes = Sale.query.filter(
        Sale.fecha_venta >= start_date,
        Sale.fecha_venta <= end_date
    ).all()

    total_monto_ventas = Decimal('0.0')
    comision_inventario = Decimal('0.0')
    items_inventario_count = 0

    for v in todas_ventas_mes:
        shift_obj = getattr(v, "turno", None)
        if not shift_obj and v.branch_id:
            shift_obj = CashShift.query.filter(
                CashShift.branch_id == v.branch_id,
                CashShift.fecha_apertura <= v.fecha_venta,
                or_(CashShift.fecha_cierre >= v.fecha_venta, CashShift.fecha_cierre == None)
            ).first()

        asesores_turno_ids = shift_obj.asesores_presentes_en_hora(v.fecha_venta) if shift_obj else []
        if not asesores_turno_ids and v.asesor_id:
            asesores_turno_ids = [v.asesor_id]

        if asesor_id in asesores_turno_ids:
            num_asesores = max(1, len(asesores_turno_ids))
            total_monto_ventas += v.monto_total

            for d in v.detalles:
                cant = d.cantidad_vendida or 1
                es_celular = _es_detalle_celular_comisionable(d)
                es_retoma = bool(d.producto and d.producto.retoma_origen)
                es_regalo = bool(getattr(d, 'es_obsequio', False) or (d.precio_venta_final or 0) == 0)
                if es_celular and not es_retoma and not es_regalo:
                    comision_item = comision_fija_num * Decimal(str(cant))
                    comision_inventario += comision_item / Decimal(str(num_asesores))
                    items_inventario_count += cant

    # 2. Comisiones por Retomas (15% utilidad neta)
    # Se computa ÚNICAMENTE si el equipo fue efectivamente VENDIDO.
    # Repartida entre turno de recepción + turno de venta.
    comision_retomas = Decimal('0.0')
    retomas_count = 0

    for v_mes in todas_ventas_mes:
        shift_venta = getattr(v_mes, "turno", None)
        if not shift_venta and v_mes.branch_id:
            shift_venta = CashShift.query.filter(
                CashShift.branch_id == v_mes.branch_id,
                CashShift.fecha_apertura <= v_mes.fecha_venta,
                or_(CashShift.fecha_cierre >= v_mes.fecha_venta, CashShift.fecha_cierre == None)
            ).first()

        asesores_venta_ids = shift_venta.asesores_presentes_en_hora(v_mes.fecha_venta) if shift_venta else []
        if not asesores_venta_ids and v_mes.asesor_id:
            asesores_venta_ids = [v_mes.asesor_id]

    comision_inventario = comision_inventario.quantize(Decimal('1'))
    comision_retomas = Decimal('0.0')
    total_comisiones = comision_inventario
    total_devengado = (salario_base + total_comisiones).quantize(Decimal('1'))

    # 3. Deducciones por Vales Aprobados en el Mes
    vales_mes = Vale.query.filter(
        Vale.asesor_id == asesor_id,
        Vale.estado == 'APROBADO',
        Vale.fecha_solicitud >= start_date,
        Vale.fecha_solicitud <= end_date
    ).all()
    total_vales = sum(Decimal(str(v.monto or 0)) for v in vales_mes) if vales_mes else Decimal('0.0')

    # 4. Anticipos de Comisiones y Liquidaciones Pagadas en el Mes
    pagos_comisiones = CommissionPayment.query.filter(
        CommissionPayment.asesor_id == asesor_id,
        CommissionPayment.fecha_pago >= start_date,
        CommissionPayment.fecha_pago <= end_date
    ).order_by(CommissionPayment.fecha_pago.desc()).all()

    # Backfill automático si hay pagos previos sin Expense
    default_tienda = Branch.query.filter_by(activa=True, tipo='tienda').order_by(Branch.id.asc()).first()
    changed_bf = False
    for pc in pagos_comisiones:
        if not pc.expense_id and default_tienda:
            b_obj = Branch.query.get(pc.branch_id) if pc.branch_id else default_tienda
            if not b_obj or b_obj.tipo != 'tienda':
                b_obj = default_tienda
            pc.branch_id = b_obj.id
            _sincronizar_gasto_comision_nomina(pc, b_obj, pc.metodo_pago or 'efectivo', pc.registrado_por_id or current_user.id)
            changed_bf = True
    if changed_bf:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    total_anticipos = Decimal('0.0')
    total_liquidado_previo = Decimal('0.0')
    pagos_liquidacion_list = []
    for p in pagos_comisiones:
        monto_p = Decimal(str(p.monto or 0))
        if p.tipo_pago == 'ANTICIPO':
            total_anticipos += monto_p
        else:
            total_liquidado_previo += monto_p
            pagos_liquidacion_list.append(p)

    total_deducciones = total_vales + total_anticipos
    neto_antes_liquidar = max(Decimal('0'), (total_devengado - total_deducciones).quantize(Decimal('1')))
    neto_a_pagar = max(Decimal('0'), (total_devengado - total_deducciones - total_liquidado_previo).quantize(Decimal('1')))

    return {
        'asesor': asesor,
        'salario_base': salario_base,
        'items_inventario_count': items_inventario_count,
        'comision_inventario': comision_inventario,
        'retomas_count': retomas_count,
        'comision_retomas': comision_retomas,
        'total_comisiones': total_comisiones,
        'total_devengado': total_devengado,
        'vales_count': len(vales_mes),
        'total_vales': total_vales,
        'total_anticipos': total_anticipos,
        'total_liquidado_previo': total_liquidado_previo,
        'total_deducciones': total_deducciones,
        'neto_antes_liquidar': neto_antes_liquidar,
        'neto_a_pagar': neto_a_pagar,
        'total_monto_ventas': total_monto_ventas,
        'pagos_mes': pagos_comisiones,
        'pagos_liquidacion': pagos_liquidacion_list
    }


@admin_bp.route('/nomina', methods=['GET'])
@login_required
@admin_required
def nomina():
    """
    Vista Ejecutiva de Nómina de Asesores:
    Consolida para cada asesor: Salario Base + Comisiones (Fijo Inventario + Bolsa 15% Retomas) - Vales Aprobados - Anticipos.
    Permite liquidar y pagar directamente seleccionando el Local y Método de Pago (mostrando saldos disponibles),
    generando el Gasto únicamente por el Neto desembolsado (sin duplicar los Vales que ya generaron gasto al aprobarse).
    """
    import calendar
    from datetime import datetime
    from models import Asesor
    from routes.vales import _calcular_saldos_por_local_y_metodo, METODOS_PAGO_VALE

    mes_seleccionado = request.args.get('mes', '').strip()
    if not mes_seleccionado:
        mes_seleccionado = obtener_hora_bogota().strftime('%Y-%m')

    comision_fija_str = request.args.get('comision_fija', '20000').strip()
    try:
        comision_fija_num = Decimal(str(comision_fija_str).replace('$', '').replace('.', '').replace(',', '').strip())
    except Exception:
        comision_fija_num = Decimal('20000')

    year, month = map(int, mes_seleccionado.split('-'))
    last_day = calendar.monthrange(year, month)[1]
    start_date = datetime(year, month, 1, 0, 0, 0)
    end_date = datetime(year, month, last_day, 23, 59, 59)

    asesores = Asesor.query.filter_by(activo=True).order_by(Asesor.nombre).all()
    resumen_nomina = []

    total_salarios_base = Decimal('0.0')
    total_comisiones_global = Decimal('0.0')
    total_vales_global = Decimal('0.0')
    total_anticipos_global = Decimal('0.0')
    total_liquidado_global = Decimal('0.0')
    total_neto_nomina = Decimal('0.0')

    for a in asesores:
        data = calcular_liquidacion_asesor(a.id, start_date, end_date, comision_fija_num)
        if data:
            resumen_nomina.append(data)
            total_salarios_base += data['salario_base']
            total_comisiones_global += data['total_comisiones']
            total_vales_global += data['total_vales']
            total_anticipos_global += data['total_anticipos']
            total_liquidado_global += data['total_liquidado_previo']
            total_neto_nomina += data['neto_a_pagar']

    locales_tienda, saldos_locales = _calcular_saldos_por_local_y_metodo()

    return render_template(
        'admin/nomina.html',
        mes_seleccionado=mes_seleccionado,
        comision_fija=int(comision_fija_num),
        resumen_nomina=resumen_nomina,
        total_salarios_base=total_salarios_base,
        total_comisiones_global=total_comisiones_global,
        total_vales_global=total_vales_global,
        total_anticipos_global=total_anticipos_global,
        total_liquidado_global=total_liquidado_global,
        total_neto_nomina=total_neto_nomina,
        locales_tienda=locales_tienda,
        saldos_locales=saldos_locales,
        metodos_pago_vale=METODOS_PAGO_VALE
    )


@admin_bp.route('/nomina/colilla/<int:asesor_id>', methods=['GET'])
@login_required
@admin_required
def colilla_nomina(asesor_id):
    """Genera la colilla/comprobante de pago de nómina de un asesor específico."""
    import calendar
    from datetime import datetime
    from models import Asesor, Branch, Vale, CommissionPayment

    asesor = Asesor.query.get_or_404(asesor_id)
    mes_seleccionado = request.args.get('mes', '').strip()
    if not mes_seleccionado:
        mes_seleccionado = obtener_hora_bogota().strftime('%Y-%m')

    comision_fija_str = request.args.get('comision_fija', '20000').strip()
    try:
        comision_fija_num = Decimal(str(comision_fija_str).replace('$', '').replace('.', '').replace(',', '').strip())
    except Exception:
        comision_fija_num = Decimal('20000')

    year, month = map(int, mes_seleccionado.split('-'))
    last_day = calendar.monthrange(year, month)[1]
    start_date = datetime(year, month, 1, 0, 0, 0)
    end_date = datetime(year, month, last_day, 23, 59, 59)

    data = calcular_liquidacion_asesor(asesor.id, start_date, end_date, comision_fija_num)

    # Detalle de vales del asesor en el mes
    vales_detalle = Vale.query.filter(
        Vale.asesor_id == asesor.id,
        Vale.estado == 'APROBADO',
        Vale.fecha_solicitud >= start_date,
        Vale.fecha_solicitud <= end_date
    ).order_by(Vale.fecha_solicitud.asc()).all()

    # Detalle de anticipos
    anticipos_detalle = CommissionPayment.query.filter(
        CommissionPayment.asesor_id == asesor.id,
        CommissionPayment.fecha_pago >= start_date,
        CommissionPayment.fecha_pago <= end_date
    ).order_by(CommissionPayment.fecha_pago.asc()).all()

    active_b_id = session.get('active_branch_id') or (current_user.branch_id if current_user.branch_id else 1)
    sucursal = Branch.query.get(active_b_id)
    if not sucursal:
        sucursal = Branch.query.first()

    monto_en_letras = numero_a_letras(data['neto_a_pagar'])

    return render_template(
        'admin/comprobante_nomina.html',
        asesor=asesor,
        data=data,
        mes_seleccionado=mes_seleccionado,
        comision_fija=int(comision_fija_num),
        vales_detalle=vales_detalle,
        anticipos_detalle=anticipos_detalle,
        sucursal=sucursal,
        monto_en_letras=monto_en_letras
    )


@admin_bp.route('/asesores/<int:id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle_asesor(id):
    from models import Asesor
    asesor = Asesor.query.get_or_404(id)
    try:
        asesor.activo = not asesor.activo
        db.session.commit()
        estado = "activado" if asesor.activo else "desactivado"
        flash(f"Asesor '{asesor.nombre}' {estado} correctamente.", "success")
    except Exception:
        db.session.rollback()
        flash('Error al cambiar el estado del asesor.', 'danger')
    return redirect(url_for('admin_bp.asesores'))

# ==========================================
# RUTAS DE GESTIÓN DE SUCURSALES (FASE 2)
# ==========================================

@admin_bp.route('/switch-branch', methods=['POST'])
@login_required
def switch_branch():
    """Cambia la sucursal activa en la sesión del administrador o coordinador, o restablece a vista global."""
    if current_user.rol not in ['admin', 'coordinador']:
        abort(403)
    branch_id_raw = request.form.get('branch_id')
    if not branch_id_raw or branch_id_raw == 'None' or branch_id_raw == 'all':
        session.pop('active_branch_id', None)
        flash("Modo de visualización cambiado a: 'Todas las Sedes (Global)'.", "info")
    else:
        try:
            branch_id = int(branch_id_raw)
            branch = Branch.query.get(branch_id)
            if branch:
                session['active_branch_id'] = branch.id
                flash(f"Modo de visualización cambiado a: '{branch.nombre}'.", "success")
            else:
                session.pop('active_branch_id', None)
        except (ValueError, TypeError):
            session.pop('active_branch_id', None)

    fallback_url = url_for('admin_bp.dashboard') if current_user.rol == 'admin' else url_for('celulares_bp.inventario')
    return redirect(request.referrer or fallback_url)

@admin_bp.route('/sucursales/siguiente-codigo')
@login_required
@admin_required
def siguiente_codigo():
    """Retorna vía JSON el siguiente código correlativo disponible según el tipo de sede."""
    tipo = request.args.get('tipo', 'tienda')
    return jsonify({'codigo': get_next_branch_code(tipo)})

@admin_bp.route('/sucursales', methods=['GET', 'POST'])
@login_required
@admin_required
def sucursales():
    """Listado y creación de sucursales con código automático y carga de logo."""
    if request.method == 'POST':
        nombre = request.form.get('nombre', '').strip()
        codigo = request.form.get('codigo', '').strip().upper()
        tipo = request.form.get('tipo', 'tienda').strip()
        direccion = request.form.get('direccion', '').strip()
        telefono = request.form.get('telefono', '').strip()
        nit = request.form.get('nit', '').strip()
        nombre_comercial = request.form.get('nombre_comercial', '').strip()
        resolucion_dian = request.form.get('resolucion_dian', '').strip()

        # Si el usuario no especificó código, auto-generarlo automáticamente
        if not codigo:
            codigo = get_next_branch_code(tipo)

        if not nombre or not codigo:
            flash("El nombre y el código de la sucursal son obligatorios.", "danger")
            return redirect(url_for('admin_bp.sucursales'))

        if Branch.query.filter(Branch.codigo == codigo).first():
            flash(f"Ya existe una sucursal con el código '{codigo}'. Por favor usa otro.", "danger")
            return redirect(url_for('admin_bp.sucursales'))

        try:
            nueva_sucursal = Branch(
                nombre=nombre,
                codigo=codigo,
                tipo=tipo,
                direccion=direccion or None,
                telefono=telefono or None,
                nit=nit or None,
                nombre_comercial=nombre_comercial or None,
                resolucion_dian=resolucion_dian or None,
                activa=True
            )
            db.session.add(nueva_sucursal)
            db.session.commit()
            flash(f"Sucursal '{nombre}' creada exitosamente con código {codigo}.", "success")
        except Exception as e:
            db.session.rollback()
            flash(f"Error al crear sucursal: {str(e)}", "danger")

        return redirect(url_for('admin_bp.sucursales'))

    lista_sucursales = Branch.query.order_by(Branch.tipo.desc(), Branch.nombre.asc()).all()
    next_loc_code = get_next_branch_code('tienda')
    next_bod_code = get_next_branch_code('bodega')
    return render_template('admin/sucursales.html', sucursales=lista_sucursales, next_loc_code=next_loc_code, next_bod_code=next_bod_code)

@admin_bp.route('/sucursales/<int:id>/editar', methods=['POST'])
@login_required
@admin_required
def editar_sucursal(id):
    """Edición de datos comerciales, operativos y logo de una sucursal."""
    branch = Branch.query.get_or_404(id)
    nombre = request.form.get('nombre', '').strip()
    codigo = request.form.get('codigo', '').strip().upper() or branch.codigo
    tipo = request.form.get('tipo', branch.tipo).strip()
    direccion = request.form.get('direccion', '').strip()
    telefono = request.form.get('telefono', '').strip()
    nit = request.form.get('nit', '').strip()
    nombre_comercial = request.form.get('nombre_comercial', '').strip()
    resolucion_dian = request.form.get('resolucion_dian', '').strip()

    if not nombre or not codigo:
        flash("El nombre y el código son obligatorios.", "danger")
        return redirect(url_for('admin_bp.sucursales'))

    existente = Branch.query.filter((Branch.id != id) & (Branch.codigo == codigo)).first()
    if existente:
        flash(f"Ya existe otra sucursal con el código '{codigo}'.", "danger")
        return redirect(url_for('admin_bp.sucursales'))

    try:
        branch.nombre = nombre
        branch.codigo = codigo
        branch.tipo = tipo
        branch.direccion = direccion or None
        branch.telefono = telefono or None
        branch.nit = nit or None
        branch.nombre_comercial = nombre_comercial or None
        branch.resolucion_dian = resolucion_dian or None
        db.session.commit()
        flash(f"Sucursal '{nombre}' actualizada correctamente.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error al actualizar sucursal: {str(e)}", "danger")

    return redirect(url_for('admin_bp.sucursales'))

@admin_bp.route('/sucursales/<int:id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle_sucursal(id):
    """Activa o desactiva una sucursal."""
    branch = Branch.query.get_or_404(id)
    try:
        branch.activa = not branch.activa
        db.session.commit()
        estado = "activada" if branch.activa else "desactivada"
        flash(f"Sucursal '{branch.nombre}' {estado} correctamente.", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Error al cambiar estado de sucursal: {str(e)}", "danger")

    return redirect(url_for('admin_bp.sucursales'))


@admin_bp.route('/auditoria', methods=['GET'])
@login_required
@admin_required
def auditoria():
    """Bitácora ejecutiva de decisiones administrativas de alto impacto y custodia."""
    page = request.args.get('page', 1, type=int)
    filtro_accion = request.args.get('accion', '').strip()
    filtro_usuario = request.args.get('usuario_id', type=int)
    filtro_fecha = request.args.get('fecha', '').strip()

    query = AuditLog.query

    if filtro_accion:
        query = query.filter(AuditLog.action == filtro_accion)
    if filtro_usuario:
        query = query.filter(AuditLog.user_id == filtro_usuario)
    if filtro_fecha:
        try:
            f_obj = datetime.strptime(filtro_fecha, '%Y-%m-%d').date()
            query = query.filter(db.func.date(AuditLog.timestamp) == f_obj)
        except ValueError:
            pass

    logs_paginados = query.order_by(AuditLog.timestamp.desc()).paginate(page=page, per_page=25, error_out=False)

    usuarios = User.query.filter(User.rol != 'eliminado').order_by(User.nombre.asc()).all()
    acciones_disponibles = [
        ('APROBACION_PRECIO_MINIMO', 'Aprobación de Precio Mínimo'),
        ('RECHAZO_PRECIO_MINIMO', 'Rechazo de Precio Mínimo'),
        ('CANCELACION_VENTA', 'Cancelación de Venta'),
        ('RECEPCION_TRASLADO', 'Recepción de Traslado'),
        ('RECHAZO_TRASLADO', 'Rechazo de Traslado'),
        ('ENTREGA_GARANTIA', 'Entrega de Garantía'),
        ('REAPERTURA_TURNO', 'Reapertura de Turno'),
        ('SOLICITUD_VALE', 'Solicitud de Vale'),
        ('APROBACION_VALE', 'Aprobación de Vale'),
        ('RECHAZO_VALE', 'Rechazo de Vale'),
        ('ELIMINACION_CELULAR', 'Eliminación de Celular'),
        ('ELIMINACION_CELULARES_LOTE', 'Eliminación de Celulares en Lote'),
        ('ENVIO_SOPORTE_LOTE', 'Envío a Soporte en Lote'),
        ('ELIMINACION_RETOMA', 'Eliminación de Retoma'),
        ('ELIMINACION_RETOMAS_LOTE', 'Eliminación de Retomas en Lote'),
        ('ENVIO_SOPORTE_RETOMAS_LOTE', 'Envío de Retomas a Soporte')
    ]

    return render_template(
        'admin/auditoria.html',
        logs=logs_paginados,
        usuarios=usuarios,
        acciones_disponibles=acciones_disponibles,
        filtro_accion=filtro_accion,
        filtro_usuario=filtro_usuario,
        filtro_fecha=filtro_fecha
    )


# ==============================================================================
# GESTIÓN DE COMBOS DE OBSEQUIOS (EVENTOS Y PROMOCIONES)
# ==============================================================================

@admin_bp.route('/gift-combos', methods=['GET', 'POST'])
@login_required
@admin_required
def gift_combos():
    from models import GiftCombo, GiftComboItem, Product
    if request.method == 'POST':
        nombre = request.form.get('nombre', '').strip()
        descripcion = request.form.get('descripcion', '').strip()
        product_ids = request.form.getlist('product_id[]')
        cantidades = request.form.getlist('cantidad[]')

        if not nombre:
            flash("El nombre del combo es obligatorio.", "danger")
            return redirect(url_for('admin_bp.gift_combos'))

        combo = GiftCombo(nombre=nombre, descripcion=descripcion, activo=True)
        db.session.add(combo)
        db.session.flush()

        for p_id, cant in zip(product_ids, cantidades):
            if p_id and cant:
                try:
                    c_num = int(cant)
                    if c_num > 0:
                        it = GiftComboItem(combo_id=combo.id, product_id=int(p_id), cantidad=c_num)
                        db.session.add(it)
                except ValueError:
                    pass

        db.session.commit()
        flash(f"Combo de obsequios '{nombre}' creado con éxito.", "success")
        return redirect(url_for('admin_bp.gift_combos'))

    combos = GiftCombo.query.order_by(GiftCombo.fecha_creacion.desc()).all()
    # Filtrar exclusivamente productos de tipo tienda / accesorios (Restricción estricta: NO celulares)
    productos = Product.query.filter(
        Product.tipo_inventario == 'tienda'
    ).order_by(Product.nombre.asc()).all()

    # Historial de obsequios efectivamente entregados en ventas
    from models import SaleDetail, Sale
    historial_entregas = (
        SaleDetail.query.join(Sale)
        .filter(SaleDetail.es_obsequio == True)
        .order_by(Sale.fecha_venta.desc())
        .limit(100)
        .all()
    )

    return render_template('admin/gift_combos.html', combos=combos, productos=productos, historial_entregas=historial_entregas)


@admin_bp.route('/gift-combos/<int:id>/editar', methods=['POST'])
@login_required
@admin_required
def editar_gift_combo(id):
    from models import GiftCombo, GiftComboItem
    combo = GiftCombo.query.get_or_404(id)
    nombre = request.form.get('nombre', '').strip()
    descripcion = request.form.get('descripcion', '').strip()
    product_ids = request.form.getlist('product_id[]')
    cantidades = request.form.getlist('cantidad[]')

    if not nombre:
        flash("El nombre del combo es obligatorio.", "danger")
        return redirect(url_for('admin_bp.gift_combos'))

    combo.nombre = nombre
    combo.descripcion = descripcion

    # Eliminar ítems anteriores y recrear
    GiftComboItem.query.filter_by(combo_id=combo.id).delete()

    for p_id, cant in zip(product_ids, cantidades):
        if p_id and cant:
            try:
                c_num = int(cant)
                if c_num > 0:
                    it = GiftComboItem(combo_id=combo.id, product_id=int(p_id), cantidad=c_num)
                    db.session.add(it)
            except ValueError:
                pass

    db.session.commit()
    flash(f"Combo '{nombre}' actualizado con éxito.", "success")
    return redirect(url_for('admin_bp.gift_combos'))


@admin_bp.route('/gift-combos/<int:id>/toggle', methods=['POST'])
@login_required
@admin_required
def toggle_gift_combo(id):
    from models import GiftCombo
    combo = GiftCombo.query.get_or_404(id)
    combo.activo = not combo.activo
    db.session.commit()
    estado = "activado" if combo.activo else "desactivado"
    flash(f"Combo '{combo.nombre}' {estado} correctamente.", "info")
    return redirect(url_for('admin_bp.gift_combos'))


@admin_bp.route('/gift-combos/<int:id>/eliminar', methods=['POST'])
@login_required
@admin_required
def eliminar_gift_combo(id):
    from models import GiftCombo
    combo = GiftCombo.query.get_or_404(id)
    db.session.delete(combo)
    db.session.commit()
    flash(f"Combo '{combo.nombre}' eliminado correctamente.", "warning")
    return redirect(url_for('admin_bp.gift_combos'))


@admin_bp.route('/comisiones-plazos', methods=['GET', 'POST'])
@login_required
@admin_required
def comisiones_plazos():
    """Módulo exclusivo de Administrador para configurar comisiones (%) y plazos por método de pago."""
    from models import PaymentCommissionConfig
    PaymentCommissionConfig.ensure_defaults()

    if request.method == 'POST':
        accion = (request.form.get('accion') or 'guardar_todos').strip()

        if accion == 'crear_metodo':
            codigo = (request.form.get('nuevo_codigo') or '').strip().lower()
            nombre = (request.form.get('nuevo_nombre') or '').strip()
            pct_raw = (request.form.get('nuevo_porcentaje') or '0').replace(',', '.').strip()
            tipo_plazo_val = PaymentCommissionConfig.normalize_tipo_plazo(request.form.get('nuevo_tipo_plazo') or 'dias_calendario')
            plazo_dias_raw = (request.form.get('nuevo_plazo_dias') or '0').strip()
            dia_sem_raw = (request.form.get('nuevo_dia_semana_plazo') or '').strip()

            codigo = PaymentCommissionConfig.normalize_codigo(codigo)
            if not codigo or not nombre:
                flash('Debes seleccionar el método de pago e indicar su nombre.', 'warning')
                return redirect(url_for('admin_bp.comisiones_plazos'))

            if PaymentCommissionConfig.query.filter_by(codigo=codigo).first():
                flash(f"El método '{nombre}' ya tiene una configuración registrada.", 'warning')
                return redirect(url_for('admin_bp.comisiones_plazos'))

            try:
                pct_val = max(Decimal('0.00'), min(Decimal('100.00'), Decimal(pct_raw or '0')))
                plazo_dias_val = max(0, int(plazo_dias_raw or 0))
            except Exception:
                flash('Valores numéricos inválidos en porcentaje o plazo.', 'danger')
                return redirect(url_for('admin_bp.comisiones_plazos'))

            dia_sem_val = None
            if tipo_plazo_val in ('inmediato', 'manual'):
                plazo_dias_val = 0
            elif tipo_plazo_val == 'dia_semana':
                dia_sem_val = int(dia_sem_raw) if (dia_sem_raw.isdigit() and 0 <= int(dia_sem_raw) <= 6) else 1
                plazo_dias_val = 7

            max_orden = db.session.query(func.coalesce(func.max(PaymentCommissionConfig.orden), 4)).scalar() or 4
            nuevo = PaymentCommissionConfig(
                codigo=codigo,
                nombre=nombre,
                porcentaje_comision=pct_val,
                plazo_dias=plazo_dias_val,
                tipo_plazo=tipo_plazo_val,
                dia_semana_plazo=dia_sem_val,
                plazo_descripcion=PaymentCommissionConfig.describe_plazo(codigo, plazo_dias_val, tipo_plazo=tipo_plazo_val, dia_semana_plazo=dia_sem_val),
                activo=True,
                orden=int(max_orden) + 1
            )
            db.session.add(nuevo)
            AuditLog.registrar(
                action='CREAR_COMISION_METODO',
                user_id=current_user.id,
                motivo=f"Creación de comisión para '{nombre}' ({codigo}): {pct_val}%, {nuevo.plazo_descripcion}.",
                target_type='PAYMENT_COMMISSION'
            )
            db.session.commit()
            flash(f"✅ Comisión y plazo creados para '{nombre}' ({pct_val}%).", 'success')
            return redirect(url_for('admin_bp.comisiones_plazos'))

        # Guardar actualización masiva de todas las filas
        configs = PaymentCommissionConfig.query.order_by(PaymentCommissionConfig.orden.asc(), PaymentCommissionConfig.id.asc()).all()
        cambios_log = []
        try:
            for cfg in configs:
                nombre_new = (request.form.get(f'nombre_{cfg.id}') or cfg.nombre).strip()
                pct_raw = (request.form.get(f'porcentaje_{cfg.id}') or '0').replace(',', '.').strip()
                tipo_plazo_raw = request.form.get(f'tipo_plazo_{cfg.id}')
                tipo_plazo_new = PaymentCommissionConfig.normalize_tipo_plazo(tipo_plazo_raw or getattr(cfg, 'tipo_plazo', 'dias_calendario'))
                plazo_dias_raw = (request.form.get(f'plazo_dias_{cfg.id}') or '0').strip()
                dia_sem_raw = (request.form.get(f'dia_semana_plazo_{cfg.id}') or '').strip()
                activo_new = (request.form.get(f'activo_{cfg.id}') == '1')
                cuenta_dest_raw = (request.form.get(f'cuenta_destino_{cfg.id}') or '').strip()
                cuenta_dest_new = int(cuenta_dest_raw) if cuenta_dest_raw.isdigit() else None

                pct_new = max(Decimal('0.00'), min(Decimal('100.00'), Decimal(pct_raw or '0'))).quantize(Decimal('0.01'))
                if cfg.es_modo_divisor:
                    pct_new = max(Decimal('0.01'), min(Decimal('0.99'), pct_new))
                plazo_dias_new = max(0, int(plazo_dias_raw or 0))
                dia_sem_new = None
                if tipo_plazo_new in ('inmediato', 'manual'):
                    plazo_dias_new = 0
                elif tipo_plazo_new == 'dia_semana':
                    dia_sem_new = int(dia_sem_raw) if (dia_sem_raw.isdigit() and 0 <= int(dia_sem_raw) <= 6) else (cfg.dia_semana_plazo if cfg.dia_semana_plazo is not None else 1)
                    plazo_dias_new = 7

                plazo_cambio = (
                    (getattr(cfg, 'tipo_plazo', 'dias_calendario') != tipo_plazo_new)
                    or (int(cfg.plazo_dias or 0) != plazo_dias_new)
                    or (cfg.dia_semana_plazo != dia_sem_new)
                )
                plazo_desc_new = PaymentCommissionConfig.describe_plazo(
                    cfg.codigo, plazo_dias_new, tipo_plazo=tipo_plazo_new, dia_semana_plazo=dia_sem_new
                )

                if (
                    cfg.nombre != nombre_new
                    or Decimal(str(cfg.porcentaje_comision or 0)).quantize(Decimal('0.01')) != pct_new
                    or plazo_cambio
                    or (cfg.plazo_descripcion or '') != plazo_desc_new
                    or bool(cfg.activo) != activo_new
                    or cfg.cuenta_destino_id != cuenta_dest_new
                ):
                    cambios_log.append(
                        f"{nombre_new}: {cfg.porcentaje_comision}% -> {pct_new}%, "
                        f"plazo -> {plazo_desc_new}, activo={'Sí' if activo_new else 'No'}"
                    )

                cfg.nombre = nombre_new
                cfg.porcentaje_comision = pct_new
                cfg.plazo_dias = plazo_dias_new
                cfg.tipo_plazo = tipo_plazo_new
                cfg.dia_semana_plazo = dia_sem_new
                cfg.plazo_descripcion = plazo_desc_new
                cfg.activo = activo_new
                cfg.cuenta_destino_id = cuenta_dest_new
                cfg.updated_at = obtener_hora_bogota()

                _sincronizar_estado_ingresos_por_plazo(cfg, user_id=current_user.id, forzar_recalculo=plazo_cambio)

            if cambios_log:
                AuditLog.registrar(
                    action='ACTUALIZAR_COMISIONES_PLAZOS',
                    user_id=current_user.id,
                    motivo="Actualización de comisiones y plazos: " + " | ".join(cambios_log),
                    target_type='PAYMENT_COMMISSION'
                )
            db.session.commit()
            flash('✅ Configuración de comisiones y plazos actualizada correctamente.', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al guardar la configuración: {str(e)}', 'danger')

        return redirect(url_for('admin_bp.comisiones_plazos'))

    configs = PaymentCommissionConfig.query.order_by(PaymentCommissionConfig.orden.asc(), PaymentCommissionConfig.id.asc()).all()
    for cfg in configs:
        _sincronizar_estado_ingresos_por_plazo(cfg, user_id=current_user.id, forzar_recalculo=False)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    codigos_existentes = {c.codigo for c in configs}
    metodos_pos_catalogo = [
        ('bold', 'Tarjeta (Bold / Datáfono)'),
        ('crediconvenio', 'Crediconvenio'),
        ('addi', 'Addi'),
        ('sistecredito', 'Sistecrédito'),
        ('nequi', 'Nequi'),
        ('bancolombia', 'Bancolombia'),
        ('davivienda', 'Davivienda'),
        ('daviplata', 'Daviplata'),
        ('abono_tercero', 'Abono a Terceros'),
    ]
    metodos_disponibles_agregar = [(cod, nom) for cod, nom in metodos_pos_catalogo if cod not in codigos_existentes]

    # Acumulado de comisiones generadas y resumen pendiente/consignado por método
    totales_comisiones = {
        c.codigo: {'total': Decimal('0.00'), 'conteo': 0, 'pendientes': 0, 'consignados': 0, 'ventas_netas': Decimal('0.00')}
        for c in configs
    }
    active_b = session.get('active_branch_id')
    pagos_com_q = db.session.query(SalePayment).join(Sale, SalePayment.sale_id == Sale.id)
    if active_b:
        pagos_com_q = pagos_com_q.filter(Sale.branch_id == int(active_b))
    for p_com in pagos_com_q.all():
        cod_norm = PaymentCommissionConfig.normalize_codigo(p_com.metodo_pago)
        if cod_norm not in totales_comisiones:
            continue
        com_val = Decimal(str(p_com.comision_monto or 0))
        venta_net = max(Decimal('0.00'), Decimal(str(p_com.monto or 0)) - com_val)
        totales_comisiones[cod_norm]['ventas_netas'] += venta_net
        if com_val > 0:
            totales_comisiones[cod_norm]['total'] += com_val
            totales_comisiones[cod_norm]['conteo'] += 1
        if (p_com.estado_consignacion or 'PENDIENTE').upper() == 'CONSIGNADO':
            totales_comisiones[cod_norm]['consignados'] += 1
        else:
            totales_comisiones[cod_norm]['pendientes'] += 1
    total_comisiones_global = sum((v['total'] for v in totales_comisiones.values()), Decimal('0.00'))

    from models import BankAccount
    cuentas_bancarias = BankAccount.query.filter_by(activo=True).order_by(BankAccount.id.asc()).all()

    return render_template(
        'admin/comisiones_plazos.html',
        configs=configs,
        metodos_disponibles_agregar=metodos_disponibles_agregar,
        totales_comisiones=totales_comisiones,
        total_comisiones_global=total_comisiones_global,
        cuentas_bancarias=cuentas_bancarias,
        dias_semana=PaymentCommissionConfig.DIAS_SEMANA_OPCIONES
    )


@admin_bp.route('/comisiones-plazos/restaurar', methods=['POST'])
@login_required
@admin_required
def restaurar_comisiones_plazos():
    """Restaura los porcentajes iniciales solicitados: Tarjeta 6%, Crediconvenio 4%, Addi 0.87%, Sistecrédito 0.87%."""
    from models import PaymentCommissionConfig
    try:
        for d in PaymentCommissionConfig.DEFAULTS:
            row = PaymentCommissionConfig.query.filter_by(codigo=d['codigo']).first()
            if not row:
                row = PaymentCommissionConfig(codigo=d['codigo'])
                db.session.add(row)
            row.nombre = d['nombre']
            row.porcentaje_comision = Decimal(str(d['porcentaje_comision']))
            row.plazo_dias = d['plazo_dias']
            row.tipo_plazo = d['tipo_plazo']
            row.dia_semana_plazo = d['dia_semana_plazo']
            row.plazo_descripcion = d['plazo_descripcion']
            row.activo = d['activo']
            row.orden = d['orden']
            row.updated_at = obtener_hora_bogota()
            _sincronizar_estado_ingresos_por_plazo(row, user_id=current_user.id, forzar_recalculo=True)

        AuditLog.registrar(
            action='RESTAURAR_COMISIONES_PLAZOS',
            user_id=current_user.id,
            motivo='Restauración de valores iniciales de comisiones y plazos (Tarjeta 6%, Crediconvenio 4%, Addi 0.87%, Sistecrédito 0.87%).',
            target_type='PAYMENT_COMMISSION'
        )
        db.session.commit()
        flash('🔄 Valores iniciales restaurados: Tarjeta 6%, Crediconvenio 4%, Addi ÷ 0.87 y Sistecrédito ÷ 0.87.', 'info')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al restaurar valores: {str(e)}', 'danger')
    return redirect(url_for('admin_bp.comisiones_plazos'))


def _codigos_equivalentes_comision(codigo):
    cod = (codigo or '').strip().lower()
    if cod == 'bold':
        return ['bold', 'bolt', 'tarjeta', 'tarjeta_credito']
    if cod == 'sistecredito':
        return ['sistecredito', 'sitecredito']
    return [cod]


def _restaurar_arqueo_si_corresponde(pago, monto_neto, user_id=None):
    """Si un pago fue consignado antes de cerrar arqueo (1 movimiento sin EGRESO en cuenta origen)
    y luego el arqueo ya cerró, restaura el crédito ARQUEO_CIERRE faltante en su cuenta origen antes de revertir."""
    from models import ArqueoCaja, BankTransaction
    from services.bank_service import normalizar_codigo_metodo, registrar_movimiento_banco

    venta = pago.venta
    if not (venta and venta.fecha_venta and venta.branch_id and monto_neto > Decimal('0.00')):
        return

    arqueo_obj = ArqueoCaja.query.filter_by(
        fecha_arqueo=venta.fecha_venta.date(),
        branch_id=venta.branch_id,
        tipo_arqueo='general'
    ).first()
    if not arqueo_obj:
        return

    txs_cons = BankTransaction.query.filter_by(
        origen='CONSIGNACION_INGRESO',
        referencia_id=pago.id
    ).all()
    tuvo_egreso_origen = any(tx.tipo_movimiento == 'EGRESO' for tx in txs_cons)
    if txs_cons and not tuvo_egreso_origen:
        src_codigo = normalizar_codigo_metodo(pago.metodo_pago)
        registrar_movimiento_banco(
            codigo_metodo=src_codigo,
            monto=monto_neto,
            tipo_movimiento='INGRESO',
            origen='ARQUEO_CIERRE',
            descripcion=f'Reintegro Arqueo #{arqueo_obj.id} ({venta.sucursal or "Principal"} - {venta.fecha_venta.date()})',
            referencia_id=arqueo_obj.id,
            usuario_id=user_id
        )


def _aplicar_movimiento_consignacion_pago(pago, cuenta_destino, user_id=None):
    """Registra en Bancos el ingreso del pago neto en la cuenta destino seleccionada al marcarlo CONSIGNADO."""
    from models import ArqueoCaja
    from services.bank_service import normalizar_codigo_metodo, registrar_movimiento_banco, revertir_movimiento_banco

    monto_neto = max(Decimal('0.00'), Decimal(str(pago.monto or 0)) - Decimal(str(pago.comision_monto or 0)))
    _restaurar_arqueo_si_corresponde(pago, monto_neto, user_id=user_id)
    revertir_movimiento_banco('CONSIGNACION_INGRESO', pago.id)

    if monto_neto > Decimal('0.00') and cuenta_destino:
        venta = pago.venta
        src_codigo = normalizar_codigo_metodo(pago.metodo_pago)
        arqueo_cerrado = False
        if venta and venta.fecha_venta and venta.branch_id:
            arqueo_cerrado = bool(ArqueoCaja.query.filter_by(
                fecha_arqueo=venta.fecha_venta.date(),
                branch_id=venta.branch_id,
                tipo_arqueo='general'
            ).first())

        ref_fac = venta.numero_factura if (venta and venta.numero_factura) else f"#{pago.sale_id}"
        if arqueo_cerrado:
            # Si el cierre de caja ya había acreditado a la cuenta del método origen, trasladar a la cuenta destino
            if src_codigo != cuenta_destino.codigo:
                registrar_movimiento_banco(
                    codigo_metodo=src_codigo,
                    monto=monto_neto,
                    tipo_movimiento='EGRESO',
                    origen='CONSIGNACION_INGRESO',
                    descripcion=f'Consignación Venta {ref_fac} hacia {cuenta_destino.nombre}',
                    referencia_id=pago.id,
                    usuario_id=user_id
                )
                registrar_movimiento_banco(
                    codigo_metodo=cuenta_destino.codigo,
                    monto=monto_neto,
                    tipo_movimiento='INGRESO',
                    origen='CONSIGNACION_INGRESO',
                    descripcion=f'Ingreso consignado Venta {ref_fac} ({src_codigo} -> {cuenta_destino.nombre})',
                    referencia_id=pago.id,
                    usuario_id=user_id
                )
        else:
            # Si aún no hay cierre de caja, acreditar directo a la cuenta destino y marcar consignado_en_banco
            registrar_movimiento_banco(
                codigo_metodo=cuenta_destino.codigo,
                monto=monto_neto,
                tipo_movimiento='INGRESO',
                origen='CONSIGNACION_INGRESO',
                descripcion=f'Ingreso consignado Venta {ref_fac} ({pago.metodo_pago} -> {cuenta_destino.nombre})',
                referencia_id=pago.id,
                usuario_id=user_id
            )
        pago.consignado_en_banco = True

    pago.cuenta_destino_id = cuenta_destino.id if cuenta_destino else pago.cuenta_destino_id
    pago.estado_consignacion = 'CONSIGNADO'
    if not pago.fecha_consignacion:
        pago.fecha_consignacion = obtener_hora_bogota()


def _revertir_consignacion_pago(pago):
    """Pasa un pago a estado PENDIENTE y revierte cualquier movimiento previo de consignación en Bancos."""
    from services.bank_service import revertir_movimiento_banco
    if getattr(pago, 'consignado_en_banco', False):
        monto_neto = max(Decimal('0.00'), Decimal(str(pago.monto or 0)) - Decimal(str(pago.comision_monto or 0)))
        _restaurar_arqueo_si_corresponde(pago, monto_neto, user_id=None)
        revertir_movimiento_banco('CONSIGNACION_INGRESO', pago.id)
        pago.consignado_en_banco = False
    pago.estado_consignacion = 'PENDIENTE'
    pago.fecha_consignacion = None


def _sincronizar_estado_ingresos_por_plazo(cfg, user_id=None, forzar_recalculo=False):
    """Evalúa las ventas de un método contra su regla de plazo (inmediato, días calendario, martes o manual) para actualizar a CONSIGNADO o PENDIENTE."""
    from models import BankAccount

    codigos = _codigos_equivalentes_comision(cfg.codigo)
    pagos = SalePayment.query.join(Sale, SalePayment.sale_id == Sale.id).filter(
        func.lower(SalePayment.metodo_pago).in_(codigos)
    ).all()

    ahora = obtener_hora_bogota()
    plazo = max(0, int(cfg.plazo_dias or 0))

    for p in pagos:
        if getattr(p, 'estado_consignacion_manual', False) and not forzar_recalculo:
            continue

        fecha_v = p.venta.fecha_venta if (p.venta and p.venta.fecha_venta) else ahora
        fecha_limite = cfg.calcular_fecha_estimada(fecha_v)

        if forzar_recalculo:
            p.estado_consignacion_manual = False

        if fecha_limite is None:
            # Validación manual (Crediconvenio sin fecha fija automática): nunca se auto-consigna
            if forzar_recalculo:
                _revertir_consignacion_pago(p)
            continue

        es_consignable = cfg.es_inmediato or (ahora.date() >= fecha_limite.date())

        if es_consignable:
            dest_id = p.cuenta_destino_id or cfg.cuenta_destino_id
            if dest_id:
                cta = BankAccount.query.get(dest_id)
                if cta and (not p.consignado_en_banco or p.cuenta_destino_id != cta.id or p.estado_consignacion != 'CONSIGNADO'):
                    _aplicar_movimiento_consignacion_pago(p, cta, user_id=user_id)
                else:
                    p.estado_consignacion = 'CONSIGNADO'
                    if not p.fecha_consignacion:
                        p.fecha_consignacion = ahora
            else:
                p.estado_consignacion = 'CONSIGNADO'
                if not p.fecha_consignacion:
                    p.fecha_consignacion = ahora
        else:
            _revertir_consignacion_pago(p)


@admin_bp.route('/comisiones-plazos/<string:codigo>/ingresos', methods=['GET', 'POST'])
@login_required
@admin_required
def ingresos_metodo_comision(codigo):
    """Listado de ventas recaudadas por un método de pago, selección de cuenta de ingreso y estado Consignado/Pendiente según plazo."""
    from datetime import timedelta
    from sqlalchemy.orm import joinedload
    from models import PaymentCommissionConfig, BankAccount

    PaymentCommissionConfig.ensure_defaults()
    cod_norm = PaymentCommissionConfig.normalize_codigo(codigo)
    cfg = PaymentCommissionConfig.query.filter_by(codigo=cod_norm).first_or_404()

    if request.method == 'POST':
        accion = (request.form.get('accion') or '').strip()

        if accion == 'actualizar_plazo_default':
            try:
                tipo_plazo_new = PaymentCommissionConfig.normalize_tipo_plazo(
                    request.form.get('tipo_plazo') or getattr(cfg, 'tipo_plazo', 'dias_calendario')
                )
                plazo_new = max(0, int((request.form.get('plazo_dias') or '0').strip()))
                dia_sem_raw = (request.form.get('dia_semana_plazo') or '').strip()
                dia_sem_new = None
                if tipo_plazo_new in ('inmediato', 'manual'):
                    plazo_new = 0
                elif tipo_plazo_new == 'dia_semana':
                    dia_sem_new = int(dia_sem_raw) if (dia_sem_raw.isdigit() and 0 <= int(dia_sem_raw) <= 6) else (cfg.dia_semana_plazo if cfg.dia_semana_plazo is not None else 1)
                    plazo_new = 7

                cuenta_raw = (request.form.get('cuenta_destino_default_id') or '').strip()
                cuenta_default_id = int(cuenta_raw) if cuenta_raw.isdigit() else None
                plazo_cambio = (
                    (getattr(cfg, 'tipo_plazo', 'dias_calendario') != tipo_plazo_new)
                    or (int(cfg.plazo_dias or 0) != plazo_new)
                    or (cfg.dia_semana_plazo != dia_sem_new)
                )

                cfg.tipo_plazo = tipo_plazo_new
                cfg.plazo_dias = plazo_new
                cfg.dia_semana_plazo = dia_sem_new
                cfg.plazo_descripcion = PaymentCommissionConfig.describe_plazo(
                    cfg.codigo, plazo_new, tipo_plazo=tipo_plazo_new, dia_semana_plazo=dia_sem_new
                )
                cfg.cuenta_destino_id = cuenta_default_id
                cfg.updated_at = obtener_hora_bogota()

                _sincronizar_estado_ingresos_por_plazo(cfg, user_id=current_user.id, forzar_recalculo=True if plazo_cambio else False)
                db.session.commit()
                flash(f"✅ Plazo ({cfg.regla_plazo_texto}) y cuenta por defecto actualizados. Estados recalculados.", 'success')
            except Exception as e:
                db.session.rollback()
                flash(f"Error al actualizar el plazo: {str(e)}", 'danger')
            return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))

        if accion == 'actualizar_pago':
            payment_id = request.form.get('payment_id', type=int)
            pago = SalePayment.query.get_or_404(payment_id)
            cuenta_raw = (request.form.get('cuenta_destino_id') or '').strip()
            estado_req = (request.form.get('estado_consignacion') or '').strip().upper()
            cuenta_id = int(cuenta_raw) if cuenta_raw.isdigit() else None

            try:
                if cuenta_id:
                    pago.cuenta_destino_id = cuenta_id

                if estado_req == 'CONSIGNADO':
                    if not (cuenta_id or pago.cuenta_destino_id or cfg.cuenta_destino_id):
                        flash('Selecciona la cuenta bancaria donde ingresa el dinero antes de consignar.', 'warning')
                        return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))
                    cta_dest = BankAccount.query.get(cuenta_id or pago.cuenta_destino_id or cfg.cuenta_destino_id)
                    pago.estado_consignacion_manual = True
                    _aplicar_movimiento_consignacion_pago(pago, cta_dest, user_id=current_user.id)
                    flash(f"✅ Ingreso de venta #{pago.sale_id} marcado como CONSIGNADO en {cta_dest.nombre}.", 'success')
                elif estado_req == 'PENDIENTE':
                    pago.estado_consignacion_manual = True
                    _revertir_consignacion_pago(pago)
                    flash(f"⏳ Ingreso de venta #{pago.sale_id} pasado a estado PENDIENTE.", 'info')
                else:
                    # Solo guardar cuenta destino; si ya estaba CONSIGNADO, actualizar el movimiento a la nueva cuenta
                    if (pago.estado_consignacion or 'PENDIENTE').upper() == 'CONSIGNADO' and cuenta_id:
                        cta_dest = BankAccount.query.get(cuenta_id)
                        if cta_dest:
                            _aplicar_movimiento_consignacion_pago(pago, cta_dest, user_id=current_user.id)
                    flash(f"✅ Cuenta de ingreso actualizada para la venta #{pago.sale_id}.", 'success')

                db.session.commit()
            except Exception as e:
                db.session.rollback()
                flash(f"Error al actualizar el ingreso: {str(e)}", 'danger')
            return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))

        if accion in ('consignar_lote', 'pendiente_lote', 'asignar_cuenta_lote'):
            ids_raw = request.form.getlist('payment_ids[]')
            payment_ids = [int(x) for x in ids_raw if str(x).isdigit()]
            cuenta_raw = (request.form.get('cuenta_lote_id') or '').strip()
            cuenta_lote_id = int(cuenta_raw) if cuenta_raw.isdigit() else cfg.cuenta_destino_id

            if not payment_ids:
                flash('Selecciona al menos una venta en la tabla para aplicar la acción.', 'warning')
                return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))

            try:
                pagos_lote = SalePayment.query.filter(SalePayment.id.in_(payment_ids)).all()
                if accion == 'consignar_lote':
                    if not cuenta_lote_id:
                        flash('Elige la cuenta donde ingresa el dinero para consignar las ventas seleccionadas.', 'warning')
                        return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))
                    cta_dest = BankAccount.query.get_or_404(cuenta_lote_id)
                    for p_l in pagos_lote:
                        p_l.estado_consignacion_manual = True
                        _aplicar_movimiento_consignacion_pago(p_l, cta_dest, user_id=current_user.id)
                    flash(f"✅ {len(pagos_lote)} venta(s) marcadas como CONSIGNADAS en {cta_dest.nombre}.", 'success')
                elif accion == 'pendiente_lote':
                    for p_l in pagos_lote:
                        p_l.estado_consignacion_manual = True
                        _revertir_consignacion_pago(p_l)
                    flash(f"⏳ {len(pagos_lote)} venta(s) cambiadas a PENDIENTE.", 'info')
                else:
                    if not cuenta_lote_id:
                        flash('Selecciona una cuenta bancaria.', 'warning')
                        return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))
                    cta_dest = BankAccount.query.get_or_404(cuenta_lote_id)
                    for p_l in pagos_lote:
                        p_l.cuenta_destino_id = cta_dest.id
                        if (p_l.estado_consignacion or 'PENDIENTE').upper() == 'CONSIGNADO':
                            _aplicar_movimiento_consignacion_pago(p_l, cta_dest, user_id=current_user.id)
                    flash(f"✅ Cuenta '{cta_dest.nombre}' asignada a {len(pagos_lote)} venta(s).", 'success')

                db.session.commit()
            except Exception as e:
                db.session.rollback()
                flash(f"Error al procesar lote: {str(e)}", 'danger')
            return redirect(url_for('admin_bp.ingresos_metodo_comision', codigo=cfg.codigo))

    # GET: Sincronizar estados por plazo automáticamente y listar ventas recaudadas por este método
    _sincronizar_estado_ingresos_por_plazo(cfg, user_id=current_user.id, forzar_recalculo=False)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    filtro_estado = (request.args.get('estado') or 'todos').strip().upper()
    fecha_inicio = (request.args.get('fecha_inicio') or '').strip()
    fecha_fin = (request.args.get('fecha_fin') or '').strip()
    active_b = session.get('active_branch_id')

    codigos_eq = _codigos_equivalentes_comision(cfg.codigo)
    query = SalePayment.query.options(
        joinedload(SalePayment.venta).joinedload(Sale.cliente),
        joinedload(SalePayment.venta).joinedload(Sale.branch),
        joinedload(SalePayment.cuenta_destino)
    ).join(Sale, SalePayment.sale_id == Sale.id).filter(
        func.lower(SalePayment.metodo_pago).in_(codigos_eq)
    )

    if active_b:
        query = query.filter(Sale.branch_id == int(active_b))
    if fecha_inicio:
        try:
            query = query.filter(Sale.fecha_venta >= datetime.strptime(fecha_inicio, '%Y-%m-%d'))
        except ValueError:
            pass
    if fecha_fin:
        try:
            query = query.filter(Sale.fecha_venta < datetime.strptime(fecha_fin, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass

    todos_pagos = query.order_by(Sale.fecha_venta.desc(), SalePayment.id.desc()).all()

    total_ventas_recaudadas = Decimal('0.00')
    total_comisiones = Decimal('0.00')
    total_pendiente = Decimal('0.00')
    total_consignado = Decimal('0.00')
    count_pendiente = 0
    count_consignado = 0

    filas = []
    for p in todos_pagos:
        com_val = Decimal(str(p.comision_monto or 0))
        venta_net = max(Decimal('0.00'), Decimal(str(p.monto or 0)) - com_val)
        estado_act = (p.estado_consignacion or 'PENDIENTE').upper()
        fecha_v = p.venta.fecha_venta if (p.venta and p.venta.fecha_venta) else obtener_hora_bogota()
        fecha_est = cfg.calcular_fecha_estimada(fecha_v)

        total_ventas_recaudadas += venta_net
        total_comisiones += com_val
        if estado_act == 'CONSIGNADO':
            total_consignado += venta_net
            count_consignado += 1
        else:
            total_pendiente += venta_net
            count_pendiente += 1

        if filtro_estado in ('PENDIENTE', 'CONSIGNADO') and estado_act != filtro_estado:
            continue

        filas.append({
            'pago': p,
            'venta': p.venta,
            'monto_venta': venta_net,
            'comision_monto': com_val,
            'estado': estado_act,
            'fecha_estimada': fecha_est,
            'cuenta_id_efectiva': p.cuenta_destino_id or cfg.cuenta_destino_id
        })

    cuentas_bancarias = BankAccount.query.filter_by(activo=True).order_by(BankAccount.id.asc()).all()

    return render_template(
        'admin/comisiones_ingresos.html',
        cfg=cfg,
        filas=filas,
        cuentas_bancarias=cuentas_bancarias,
        filtro_estado=filtro_estado,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        total_ventas_recaudadas=total_ventas_recaudadas,
        total_comisiones=total_comisiones,
        total_pendiente=total_pendiente,
        total_consignado=total_consignado,
        count_pendiente=count_pendiente,
        count_consignado=count_consignado,
        dias_semana=PaymentCommissionConfig.DIAS_SEMANA_OPCIONES
    )





