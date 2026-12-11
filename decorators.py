from functools import wraps
from flask import abort, request
from flask_login import current_user

# Mapa de endpoints protegidos con @admin_required que pueden ser habilitados por permiso granular a otros perfiles
ENDPOINT_PERMISSION_MAP = {
    'admin_bp.dashboard': 'dashboard_admin',
    'admin_bp.gift_combos': 'combos_obsequios',
    'admin_bp.editar_gift_combo': 'combos_obsequios',
    'admin_bp.toggle_gift_combo': 'combos_obsequios',
    'admin_bp.eliminar_gift_combo': 'combos_obsequios',
    'admin_bp.sucursales': 'sucursales',
    'admin_bp.editar_sucursal': 'sucursales',
    'admin_bp.toggle_sucursal': 'sucursales',
    'admin_bp.siguiente_codigo': 'sucursales',
    'admin_bp.api_siguiente_codigo_sede': 'sucursales',
    'admin_bp.asesores': 'asesores',
    'admin_bp.editar_asesor': 'asesores',
    'admin_bp.toggle_asesor': 'asesores',
    'admin_bp.nomina': 'nomina',
    'admin_bp.colilla_nomina': 'nomina',
    'admin_bp.liquidar_nomina_asesor': 'nomina',
    'admin_bp.ventas_vendedores': 'rendimiento_asesores',
    'admin_bp.registrar_pago_comision': 'rendimiento_asesores',
    'admin_bp.aprobaciones': 'aprobaciones',
    'admin_bp.auditoria': 'auditoria',
    'celulares_bp.alertas_estancados': 'alerta_equipos',
    'celulares_bp.trazabilidad': 'trazabilidad_imei',
    'retomas_bp.cuarentena': 'retomas',
    'retomas_bp.importar_masivo': 'retomas',
}

def admin_required(f):
    """
    Decorador para proteger rutas del administrador o usuarios a quienes el administrador
    les haya otorgado explícitamente el permiso correspondiente al módulo.
    La gestión de Perfiles y Usuarios (/admin/vendedores) es siempre exclusiva del rol 'admin'.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.rol == 'admin':
            return f(*args, **kwargs)
        endpoint = request.endpoint or ''
        perm_code = ENDPOINT_PERMISSION_MAP.get(endpoint)
        if perm_code and hasattr(current_user, 'tiene_permiso') and current_user.tiene_permiso(perm_code):
            return f(*args, **kwargs)
        abort(403)
    return decorated_function

def bodega_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.rol in ['bodega', 'admin'] or (hasattr(current_user, 'tiene_permiso') and current_user.tiene_permiso('bodega_mayorista')):
            return f(*args, **kwargs)
        abort(403)
    return decorated_function

def admin_or_bodega_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.rol in ['admin', 'bodega'] or (hasattr(current_user, 'tiene_permiso') and (current_user.tiene_permiso('inventario_accesorios') or current_user.tiene_permiso('traslados'))):
            return f(*args, **kwargs)
        abort(403)
    return decorated_function

def any_bodega_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if current_user.rol in ['admin', 'bodega', 'vendedor_bodega'] or (hasattr(current_user, 'tiene_permiso') and current_user.tiene_permiso('bodega_mayorista')):
            return f(*args, **kwargs)
        abort(403)
    return decorated_function
