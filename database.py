from flask import Flask, jsonify, request, redirect, url_for, session
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from flask_sqlalchemy import SQLAlchemy
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from flask_marshmallow import Marshmallow
from marshmallow import fields
from authlib.integrations.flask_client import OAuth
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from config import Config
from sqlalchemy import func
import os
import secrets
import time
import json
from datetime import datetime, timedelta

# import redis

app = Flask(__name__)
app.config.from_object(Config)

# Configurar CORS para permitir peticiones desde Next.js
CORS(app, origins=app.config['CORS_ORIGINS'], supports_credentials=True)

# Configurar SQLAlchemy
db = SQLAlchemy(app)

# Inicializar Marshmallow
ma = Marshmallow(app)

# Inicializar JWT Manager
jwt = JWTManager(app)

# Configurar Rate Limiting
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://"  # En producción usar Redis: "redis://localhost:6379"
)

# ==================== CONFIGURACIÓN DE REDIS ====================
# Descomenta estas líneas cuando tengas Redis instalado y configurado
# redis_client = redis.Redis(
#     host=app.config.get('REDIS_HOST', 'localhost'),
#     port=app.config.get('REDIS_PORT', 6379),
#     db=0,
#     decode_responses=True
# )

# Almacenamiento temporal de códigos de autenticación
# NOTA: En producción, usar Redis en lugar de memoria
# Estructura: {code: {'token': token, 'user': user_dict, 'expires_at': timestamp, 'created_at': timestamp}}
auth_codes = {}

# Configuración para Google OAuth
oauth = OAuth(app)

google = oauth.register(
    name='google',
    client_id=app.config['GOOGLE_CLIENT_ID'],
    client_secret=app.config['GOOGLE_CLIENT_SECRET'],
    server_metadata_url=app.config['GOOGLE_DISCOVERY_URL'],
    client_kwargs={'scope': 'openid profile email'}
)


# ==================== MODELOS DE BASE DE DATOS ====================

class User(db.Model):
    """User Model

    Args:
        db (_type_): Model from SQL Alchemy

    Returns:
        string: Only check_password returns, else used to store user info
    """
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    password_hash = db.Column(db.String(150), nullable=True, default=None)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login = db.Column(db.DateTime, nullable=True)

    def set_password(self, password):
        """Establece el hash de la contraseña"""
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        """Verifica la contraseña contra el hash almacenado"""
        if self.password_hash is None:
            return False
        return check_password_hash(self.password_hash, password)

    def to_dict(self):
        """Convierte el usuario a diccionario para JSON"""
        return {
            'id': self.id,
            'username': self.username,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }

    def update_last_login(self):
        """Actualiza el timestamp del último login"""
        self.last_login = datetime.utcnow()
        db.session.commit()


class Task(db.Model):
    """Task Model"""
    id = db.Column(db.Integer, primary_key=True)
    user = db.Column(db.String(200), nullable=False)
    title = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __init__(self, user, title, description=None):
        self.user = user
        self.title = title
        self.description = description

    def to_dict(self):
        """Convierte la tarea a diccionario para JSON"""
        return {
            'id': self.id,
            'user': self.user,
            'title': self.title,
            'description': self.description,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }


# ==================== SCHEMAS DE MARSHMALLOW ====================

class UserSchema(ma.Schema):
    id = fields.Integer()
    username = fields.String()
    created_at = fields.DateTime()


user_schema = UserSchema()
users_schema = UserSchema(many=True)


class TaskSchema(ma.Schema):
    id = fields.Integer()
    user = fields.String()
    title = fields.String()
    description = fields.String(allow_none=True)
    created_at = fields.DateTime(allow_none=True)


task_schema = TaskSchema()
tasks_schema = TaskSchema(many=True)


# ==================== FUNCIONES AUXILIARES ====================

def _clean_expired_codes():
    """Limpia los códigos de autenticación expirados del almacenamiento en memoria"""
    current_time = time.time()
    expired_codes = [
        code for code, data in auth_codes.items()
        if data['expires_at'] < current_time
    ]
    for code in expired_codes:
        auth_codes.pop(code, None)
    
    if expired_codes:
        app.logger.info(f"Limpiados {len(expired_codes)} códigos expirados")


def _store_auth_code(code, token, user_dict):
    """Almacena un código de autenticación temporal
    
    Args:
        code: Código temporal único
        token: JWT token
        user_dict: Diccionario con datos del usuario
    """
    expires_at = time.time() + 300  # 5 minutos
    
    # OPCIÓN 1: Usando Redis (descomenta cuando tengas Redis)
    # code_data = {
    #     'token': token,
    #     'user': user_dict,
    #     'created_at': time.time()
    # }
    # redis_client.setex(
    #     f"auth_code:{code}",
    #     300,  # 5 minutos de expiración
    #     json.dumps(code_data)
    # )
    
    # OPCIÓN 2: Usando memoria (actual, solo para desarrollo)
    auth_codes[code] = {
        'token': token,
        'user': user_dict,
        'expires_at': expires_at,
        'created_at': time.time()
    }
    
    # Limpiar códigos expirados periódicamente
    _clean_expired_codes()


def _retrieve_auth_code(code):
    """Recupera y elimina un código de autenticación
    
    Args:
        code: Código temporal a recuperar
        
    Returns:
        dict: Datos del código o None si no existe/expiró
    """
    # OPCIÓN 1: Usando Redis (descomenta cuando tengas Redis)
    # redis_key = f"auth_code:{code}"
    # code_data_str = redis_client.get(redis_key)
    # 
    # if not code_data_str:
    #     return None
    # 
    # try:
    #     code_data = json.loads(code_data_str)
    #     # Eliminar el código inmediatamente (one-time use)
    #     redis_client.delete(redis_key)
    #     return code_data
    # except json.JSONDecodeError:
    #     app.logger.error("Código corrupto en Redis")
    #     redis_client.delete(redis_key)
    #     return None
    
    # OPCIÓN 2: Usando memoria (actual, solo para desarrollo)
    if code not in auth_codes:
        return None
    
    code_data = auth_codes[code]
    
    # Verificar expiración
    if code_data['expires_at'] < time.time():
        auth_codes.pop(code, None)
        return None
    
    # Eliminar el código después de recuperarlo (one-time use)
    auth_codes.pop(code, None)
    
    return code_data


def _validate_oauth_state(state):
    """Valida el parámetro state de OAuth para prevenir CSRF
    
    Args:
        state: State recibido del proveedor OAuth
        
    Returns:
        bool: True si el state es válido, False en caso contrario
    """
    session_state = session.get('oauth_state')
    state_time = session.get('oauth_state_time', 0)
    
    # Verificar que el state coincida
    if not state or not session_state or state != session_state:
        app.logger.warning(f"Invalid OAuth state parameter from IP: {request.remote_addr}")
        return False
    
    # Verificar que el state no sea muy antiguo (10 minutos)
    if time.time() - state_time > 600:
        app.logger.warning("OAuth state expired")
        return False
    
    return True


def _clear_oauth_state():
    """Limpia el state de OAuth de la sesión"""
    session.pop('oauth_state', None)
    session.pop('oauth_state_time', None)


# ==================== RUTAS DE AUTENTICACIÓN JWT ====================

@app.route('/api/register', methods=['POST'])
@limiter.limit("5 per minute")
def register():
    """Registra un nuevo usuario en la base de datos

    Returns:
        json: Token JWT y datos del usuario o mensaje de error
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': 'No se proporcionaron datos'}), 400
        
        username = data.get('username', '').strip()
        password = data.get('password', '')
        
        # Validaciones de entrada
        if not username or not password:
            return jsonify({'error': 'Username y password son requeridos'}), 400
        
        if len(username) < 3:
            return jsonify({'error': 'El username debe tener al menos 3 caracteres'}), 400
        
        if len(password) < 6:
            return jsonify({'error': 'La contraseña debe tener al menos 6 caracteres'}), 400
        
        # Verificar si el usuario ya existe
        user = User.query.filter_by(username=username).first()
        if user:
            return jsonify({'error': 'El username ya existe'}), 409
        
        # Crear nuevo usuario
        new_user = User(username=username)
        new_user.set_password(password)
        new_user.update_last_login()
        
        db.session.add(new_user)
        db.session.commit()
        
        # Crear token JWT
        access_token = create_access_token(identity=username)
        
        app.logger.info(f"Usuario registrado exitosamente: {username}")
        
        return jsonify({
            'message': 'Usuario registrado exitosamente',
            'access_token': access_token,
            'user': new_user.to_dict()
        }), 201
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error en registro: {type(e).__name__}')
        return jsonify({'error': 'Error al registrar usuario'}), 500


@app.route('/api/login', methods=['POST'])
@limiter.limit("10 per minute")
def login():
    """Autentica un usuario y retorna un token JWT

    Returns:
        json: Token JWT y datos del usuario o mensaje de error
    """
    try:
        data = request.get_json()
        
        if not data:
            return jsonify({'error': 'No se proporcionaron datos'}), 400
        
        username = data.get('username', '').strip()
        password = data.get('password', '')
        
        if not username or not password:
            return jsonify({'error': 'Username y password son requeridos'}), 400
        
        user = User.query.filter_by(username=username).first()
        
        if user and user.check_password(password):
            # Actualizar último login
            user.update_last_login()
            
            # Crear token JWT
            access_token = create_access_token(identity=username)
            
            app.logger.info(f"Login exitoso: {username}")
            
            return jsonify({
                'message': 'Login exitoso',
                'access_token': access_token,
                'user': user.to_dict()
            }), 200
        else:
            app.logger.warning(f"Intento de login fallido para: {username} desde IP: {request.remote_addr}")
            return jsonify({'error': 'Username o password inválidos'}), 401
            
    except Exception as e:
        app.logger.error(f'Error en login: {type(e).__name__}')
        return jsonify({'error': 'Error al iniciar sesión'}), 500


@app.route('/api/protected', methods=['GET'])
@jwt_required()
def protected():
    """Ruta protegida que requiere un token JWT válido

    Returns:
        json: Información del usuario autenticado
    """
    try:
        current_username = get_jwt_identity()
        user = User.query.filter_by(username=current_username).first()
        
        if not user:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        
        return jsonify({
            'message': 'Acceso autorizado',
            'user': user.to_dict()
        }), 200
        
    except Exception as e:
        app.logger.error(f'Error en ruta protegida: {type(e).__name__}')
        return jsonify({'error': 'Error al acceder a la ruta protegida'}), 500


@app.route('/api/user/profile', methods=['GET'])
@jwt_required()
def get_profile():
    """Obtiene el perfil del usuario autenticado

    Returns:
        json: Datos del perfil del usuario
    """
    try:
        current_username = get_jwt_identity()
        user = User.query.filter_by(username=current_username).first()
        
        if not user:
            return jsonify({'error': 'Usuario no encontrado'}), 404
        
        return jsonify({
            'user': user.to_dict()
        }), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener perfil: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener perfil'}), 500


# ==================== RUTAS DE AUTENTICACIÓN GOOGLE OAUTH ====================

@app.route('/api/login/google', methods=['GET'])
def google_login():
    """Inicia el proceso de autenticación con Google OAuth
    
    Genera un state token para CSRF protection y redirige a Google
    
    Returns:
        redirect: Redirige a Google para autenticación
    """
    try:
        # Generar state token para protección CSRF
        state = secrets.token_urlsafe(32)
        session['oauth_state'] = state
        session['oauth_state_time'] = time.time()
        
        redirect_uri = url_for('authorize_google', _external=True)
        
        app.logger.info(f"Iniciando OAuth con Google desde IP: {request.remote_addr}")
        
        return google.authorize_redirect(redirect_uri, state=state)
        
    except Exception as e:
        app.logger.error(f"Error en Google login: {type(e).__name__}")
        return jsonify({'error': 'Error al iniciar sesión con Google'}), 500


@app.route('/authorize/google', methods=['GET'])
def authorize_google():
    """Callback de Google OAuth que genera un código temporal seguro
    
    Valida el state parameter, obtiene información del usuario de Google,
    crea o actualiza el usuario en la BD y genera un código temporal
    
    Returns:
        redirect: Redirige al frontend con un código temporal (no el token JWT)
    """
    try:
        frontend_url = app.config['CORS_ORIGINS'][0] if app.config['CORS_ORIGINS'] else 'http://localhost:3000'
        
        # Verificar state para protección CSRF
        state = request.args.get('state')
        if not _validate_oauth_state(state):
            _clear_oauth_state()
            app.logger.warning("OAuth state validation failed")
            return redirect(f'{frontend_url}/auth/google/callback?error=invalid_state')
        
        # Limpiar state de la sesión
        _clear_oauth_state()
        
        # Obtener el token de acceso de Google
        token = google.authorize_access_token()
        
        if not token:
            app.logger.error("No se recibió token de Google")
            return redirect(f'{frontend_url}/auth/google/callback?error=no_token')
        
        # Obtener información del usuario desde Google
        userinfo_endpoint = google.server_metadata['userinfo_endpoint']
        resp = google.get(userinfo_endpoint)
        user_info = resp.json()
        
        # Validar email
        username = user_info.get('email')
        email_verified = user_info.get('email_verified')
        
        if not username:
            app.logger.warning("No se recibió email de Google")
            return redirect(f'{frontend_url}/auth/google/callback?error=no_email')
        
        # Buscar usuario existente o crear uno nuevo (sin contraseña para OAuth)
        user = User.query.filter_by(username=username).first()
        if not user:
            user = User(username=username, password_hash=None)
            db.session.add(user)
            db.session.commit()
            app.logger.info(f"Nuevo usuario OAuth creado: {username}")
        
        # Actualizar último login
        user.update_last_login()
        
        # Crear token JWT para el usuario
        access_token = create_access_token(identity=username)
        
        # Generar código temporal único y seguro (24 bytes = ~32 caracteres)
        auth_code = secrets.token_urlsafe(24)
        
        # Almacenar el código (expira en 5 minutos)
        _store_auth_code(auth_code, access_token, user.to_dict())
        
        app.logger.info(f"Código de autorización generado para: {username}")
        
        # Redirigir al frontend con el código (NO el token JWT)
        return redirect(f'{frontend_url}/auth/google/callback?code={auth_code}')
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error en autorización de Google: {type(e).__name__}')
        frontend_url = app.config['CORS_ORIGINS'][0] if app.config['CORS_ORIGINS'] else 'http://localhost:3000'
        return redirect(f'{frontend_url}/auth/google/callback?error=auth_failed')


@app.route('/api/auth/google/exchange', methods=['POST'])
@limiter.limit("10 per minute")
def exchange_google_code():
    """Intercambia un código temporal por un token JWT
    
    Este endpoint permite al frontend intercambiar el código temporal
    por el token JWT real de forma segura
    
    Request Body:
        json: {"code": "código_temporal"}
    
    Returns:
        json: Token JWT y datos del usuario
    """
    try:
        data = request.get_json()
        
        if not data or 'code' not in data:
            return jsonify({'error': 'Código requerido'}), 400
        
        code = data.get('code', '').strip()
        
        if not code:
            return jsonify({'error': 'Código vacío'}), 400
        
        # Recuperar el código (esto también lo elimina)
        code_data = _retrieve_auth_code(code)
        
        if not code_data:
            app.logger.warning(f"Intento de uso de código inválido/expirado desde IP: {request.remote_addr}")
            return jsonify({'error': 'Código inválido o expirado'}), 401
        
        # Obtener el token y datos del usuario
        access_token = code_data.get('token')
        user_data = code_data.get('user')
        
        if not access_token or not user_data:
            app.logger.error("Datos de código corruptos")
            return jsonify({'error': 'Código corrupto'}), 500
        
        app.logger.info(f"Código intercambiado exitosamente para usuario: {user_data.get('username')}")
        
        return jsonify({
            'message': 'Autenticación con Google exitosa',
            'access_token': access_token,
            'user': user_data
        }), 200
        
    except Exception as e:
        app.logger.error(f'Error al intercambiar código: {type(e).__name__}')
        return jsonify({'error': 'Error al procesar la autenticación'}), 500


# ==================== RUTAS CRUD DE TASKS ====================

@app.route('/api/tasks', methods=['POST'])
@jwt_required()
@limiter.limit("20 per minute")
def create_task():
    """Crea una nueva tarea
    
    Returns:
        json: Datos de la tarea creada
    """
    try:
        current_username = get_jwt_identity()
        data = request.get_json()
        
        if not data:
            return jsonify({'error': 'No se proporcionaron datos'}), 400
        
        user = data.get('user', '').strip()
        title = data.get('title', '').strip()
        description = data.get('description', '').strip()
        
        # Validaciones
        if not user or not title:
            return jsonify({'error': 'User y title son requeridos'}), 400
        
        # Verificar que el usuario autenticado coincida con el user de la tarea
        if user != current_username:
            return jsonify({'error': 'No autorizado para crear tareas de otro usuario'}), 403
        
        new_task = Task(user=user, title=title, description=description)
        db.session.add(new_task)
        db.session.commit()
        
        app.logger.info(f"Tarea creada: {title} para usuario: {user}")
        
        return task_schema.jsonify(new_task), 201
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error al crear tarea: {type(e).__name__}')
        return jsonify({'error': 'Error al crear tarea'}), 500


@app.route('/api/tasks', methods=['GET'])
@jwt_required()
def get_tasks():
    """Obtiene todas las tareas
    
    Returns:
        json: Lista de todas las tareas
    """
    try:
        all_tasks = Task.query.all()
        result = tasks_schema.dump(all_tasks)
        return jsonify(result), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener tareas: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener tareas'}), 500


@app.route('/api/tasks/user/<user>', methods=['GET'])
@jwt_required()
def get_tasks_by_user(user):
    """Obtiene todas las tareas de un usuario específico
    
    Args:
        user: Username del usuario
        
    Returns:
        json: Lista de tareas del usuario
    """
    try:
        current_username = get_jwt_identity()
        
        # Verificar que el usuario autenticado coincida
        if user != current_username:
            return jsonify({'error': 'No autorizado para ver tareas de otro usuario'}), 403
        
        tasks = Task.query.filter_by(user=user).all()
        return tasks_schema.jsonify(tasks), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener tareas del usuario: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener tareas del usuario'}), 500


@app.route('/api/tasks/<int:id>', methods=['GET'])
@jwt_required()
def get_task_by_id(id):
    """Obtiene una tarea específica por ID y usuario
    
    Args:
        id: ID de la tarea
        
    Returns:
        json: Datos de la tarea
    """
    try:
        current_username = get_jwt_identity()
        user = request.args.get('user', current_username)
        
        task = Task.query.filter_by(id=id, user=user).first()
        
        if not task:
            return jsonify({'error': 'Tarea no encontrada'}), 404
        
        # Verificar autorización
        if task.user != current_username:
            return jsonify({'error': 'No autorizado para ver esta tarea'}), 403
        
        return task_schema.jsonify(task), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener tarea: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener tarea'}), 500


@app.route('/api/tasks/<int:id>', methods=['PUT'])
@jwt_required()
@limiter.limit("20 per minute")
def update_task(id):
    """Actualiza una tarea existente
    
    Args:
        id: ID de la tarea
        
    Returns:
        json: Datos de la tarea actualizada
    """
    try:
        current_username = get_jwt_identity()
        data = request.get_json()
        
        if not data:
            return jsonify({'error': 'No se proporcionaron datos'}), 400
        
        task = Task.query.get(id)
        
        if not task:
            return jsonify({'error': 'Tarea no encontrada'}), 404
        
        # Verificar autorización
        if task.user != current_username:
            return jsonify({'error': 'No autorizado para actualizar esta tarea'}), 403
        
        user = data.get('user', '').strip()
        title = data.get('title', '').strip()
        description = data.get('description', '').strip()
        
        if user:
            task.user = user
        if title:
            task.title = title
        if description is not None:
            task.description = description
        
        db.session.commit()
        
        app.logger.info(f"Tarea actualizada: {id} para usuario: {current_username}")
        
        return task_schema.jsonify(task), 200
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error al actualizar tarea: {type(e).__name__}')
        return jsonify({'error': 'Error al actualizar tarea'}), 500


@app.route('/api/tasks/<int:id>', methods=['DELETE'])
@jwt_required()
@limiter.limit("20 per minute")
def delete_task(id):
    """Elimina una tarea
    
    Args:
        id: ID de la tarea
        
    Returns:
        json: Datos de la tarea eliminada
    """
    try:
        current_username = get_jwt_identity()
        task = Task.query.get(id)
        
        if not task:
            return jsonify({'error': 'Tarea no encontrada'}), 404
        
        # Verificar autorización
        if task.user != current_username:
            return jsonify({'error': 'No autorizado para eliminar esta tarea'}), 403
        
        db.session.delete(task)
        db.session.commit()
        
        app.logger.info(f"Tarea eliminada: {id} para usuario: {current_username}")
        
        return task_schema.jsonify(task), 200
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error al eliminar tarea: {type(e).__name__}')
        return jsonify({'error': 'Error al eliminar tarea'}), 500


@app.route('/api/tasks/user/<user>/deleteall', methods=['DELETE'])
@jwt_required()
@limiter.limit("5 per minute")
def delete_all_tasks_by_user(user):
    """Elimina todas las tareas de un usuario
    
    Args:
        user: Username del usuario
        
    Returns:
        json: Lista de tareas eliminadas
    """
    try:
        current_username = get_jwt_identity()
        
        # Verificar autorización
        if user != current_username:
            return jsonify({'error': 'No autorizado para eliminar tareas de otro usuario'}), 403
        
        tasks = Task.query.filter_by(user=user).all()
        
        if not tasks:
            return jsonify({'message': 'No hay tareas para eliminar', 'tasks': []}), 200
        
        for task in tasks:
            db.session.delete(task)
        
        db.session.commit()
        
        app.logger.info(f"Todas las tareas eliminadas para usuario: {user}")
        
        return tasks_schema.jsonify(tasks), 200
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error al eliminar todas las tareas: {type(e).__name__}')
        return jsonify({'error': 'Error al eliminar todas las tareas'}), 500


# ==================== RUTAS DE FILTROS ESPECIALES ====================

@app.route('/api/tasks/countsames/<user>', methods=['GET'])
@jwt_required()
def get_same_count(user):
    """Obtiene el conteo de usuarios que tienen los mismos títulos que el usuario especificado
    
    Args:
        user: Username del usuario
        
    Returns:
        json: Lista con conteo de títulos duplicados
    """
    try:
        current_username = get_jwt_identity()
        
        # Verificar autorización
        if user != current_username:
            return jsonify({'error': 'No autorizado'}), 403
        
        # Obtener títulos únicos del usuario
        user_titles_query = db.session.query(Task.title).filter_by(user=user).distinct()
        user_titles = [row[0] for row in user_titles_query.all()]
        
        if not user_titles:
            return jsonify({
                'message': 'No tienes tareas creadas.',
                'results': []
            }), 200
        
        # Contar cuántos usuarios distintos tienen cada título del usuario
        query = db.session.query(
            func.count(func.distinct(Task.user)).label('Number of titles'),
            Task.title
        ).filter(
            Task.title.in_(user_titles),
            Task.user != user
        ).group_by(Task.title).all()
        
        if not query:
            return jsonify({
                'message': 'Ningún título coincide con otros usuarios.',
                'results': []
            }), 200
        
        result = [{'Number of titles': count, 'title': title} for count, title in query]
        
        return jsonify({'results': result}), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener conteo de títulos: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener conteo de títulos'}), 500


@app.route('/api/tasks/countsame/<user>', methods=['GET'])
@jwt_required()
def get_same_title_email(user):
    """Obtiene los emails de usuarios que tienen los mismos títulos que el usuario especificado
    
    Args:
        user: Username del usuario
        
    Returns:
        json: Lista con títulos y emails de usuarios que coinciden
    """
    try:
        current_username = get_jwt_identity()
        
        # Verificar autorización
        if user != current_username:
            return jsonify({'error': 'No autorizado'}), 403
        
        # Obtener títulos del usuario
        user_titles_subquery = db.session.query(Task.title).filter_by(user=user).subquery()
        
        # Obtener tareas de otros usuarios que tienen los mismos títulos
        # y agrupar por título con los usernames (emails)
        tasks_with_same_titles = db.session.query(
            Task.title,
            Task.user
        ).filter(
            Task.title.in_(user_titles_subquery),
            Task.user != user
        ).all()
        
        if not tasks_with_same_titles:
            return jsonify({
                'message': 'Ningún título coincide con otros usuarios.',
                'results': []
            }), 200
        
        # Agrupar por título y recopilar emails
        title_to_emails = {}
        for title, email in tasks_with_same_titles:
            if title not in title_to_emails:
                title_to_emails[title] = []
            if email not in title_to_emails[title]:
                title_to_emails[title].append(email)
        
        results = [{'title': title, 'emails': emails} for title, emails in title_to_emails.items()]
        
        return jsonify({'results': results}), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener emails de títulos: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener emails de títulos'}), 500


# ==================== RUTAS ADICIONALES ====================

@app.route('/api/health', methods=['GET'])
def health():
    """Endpoint de salud para verificar que la API está funcionando
    
    Returns:
        json: Estado de la API y conexión a la base de datos
    """
    try:
        # Verificar conexión a la base de datos
        db.session.execute('SELECT 1')
        db_status = 'connected'
    except Exception as e:
        db_status = 'disconnected'
        app.logger.error(f'Error en health check DB: {type(e).__name__}')
    
    return jsonify({
        'status': 'ok',
        'message': 'API Flask funcionando correctamente',
        'database': db_status,
        'timestamp': datetime.utcnow().isoformat()
    }), 200


@app.route('/api/stats', methods=['GET'])
@jwt_required()
def get_stats():
    """Obtiene estadísticas básicas del sistema (solo para usuarios autenticados)
    
    Returns:
        json: Estadísticas del sistema
    """
    try:
        total_users = User.query.count()
        active_codes = len(auth_codes)  # Para versión con memoria
        
        # Para versión con Redis, descomenta:
        # active_codes = len(redis_client.keys("auth_code:*"))
        
        return jsonify({
            'total_users': total_users,
            'active_auth_codes': active_codes,
            'timestamp': datetime.utcnow().isoformat()
        }), 200
        
    except Exception as e:
        app.logger.error(f'Error al obtener estadísticas: {type(e).__name__}')
        return jsonify({'error': 'Error al obtener estadísticas'}), 500


# ==================== MANEJO DE ERRORES JWT ====================

@jwt.expired_token_loader
def expired_token_callback(jwt_header, jwt_payload):
    """Maneja tokens JWT expirados"""
    app.logger.warning(f"Token expirado usado desde IP: {request.remote_addr}")
    return jsonify({
        'error': 'El token ha expirado',
        'message': 'Por favor inicia sesión nuevamente'
    }), 401


@jwt.invalid_token_loader
def invalid_token_callback(error):
    """Maneja tokens JWT inválidos"""
    app.logger.warning(f"Token inválido desde IP: {request.remote_addr}")
    return jsonify({
        'error': 'Token inválido',
        'message': 'El token proporcionado no es válido'
    }), 401


@jwt.unauthorized_loader
def missing_token_callback(error):
    """Maneja peticiones sin token JWT"""
    return jsonify({
        'error': 'Token de autorización requerido',
        'message': 'Debes proporcionar un token de autenticación válido'
    }), 401


# ==================== MANEJO DE ERRORES GENERALES ====================

@app.errorhandler(404)
def not_found(error):
    """Maneja errores 404"""
    return jsonify({'error': 'Ruta no encontrada'}), 404


@app.errorhandler(405)
def method_not_allowed(error):
    """Maneja errores 405"""
    return jsonify({'error': 'Método no permitido'}), 405


@app.errorhandler(500)
def internal_error(error):
    """Maneja errores 500"""
    db.session.rollback()
    app.logger.error(f'Error interno del servidor: {str(error)}')
    return jsonify({'error': 'Error interno del servidor'}), 500


@app.errorhandler(429)
def ratelimit_handler(e):
    """Maneja errores de rate limiting"""
    app.logger.warning(f"Rate limit excedido desde IP: {request.remote_addr}")
    return jsonify({
        'error': 'Demasiadas peticiones',
        'message': 'Has excedido el límite de peticiones. Por favor intenta más tarde.'
    }), 429


# ==================== INICIALIZACIÓN ====================

def init_app():
    """Inicializa la aplicación y crea las tablas de la base de datos"""
    with app.app_context():
        # Crear todas las tablas
        db.create_all()
        app.logger.info("Base de datos inicializada correctamente")
        
        # Verificar configuración de SECRET_KEY
        if app.config['SECRET_KEY'] == 'dev-secret-key-change-in-production':
            app.logger.warning("⚠️  ADVERTENCIA: Usando SECRET_KEY por defecto. Cambia esto en producción!")
        
        # Verificar configuración de JWT
        if not app.config.get('JWT_SECRET_KEY'):
            app.logger.warning("⚠️  ADVERTENCIA: JWT_SECRET_KEY no configurado!")
        
        # Información de Redis
        app.logger.info("💡 Redis comentado - usando almacenamiento en memoria")
        app.logger.info("💡 Para producción, descomenta las secciones de Redis")


if __name__ == '__main__':
    # Inicializar la aplicación
    init_app()
    
    # Mensaje de inicio
    print("\n" + "="*60)
    print("🚀 API Flask de Autenticación - Versión Segura")
    print("="*60)
    print("✅ Servidor iniciando en http://0.0.0.0:5000")
    print("✅ CORS configurado para:", app.config['CORS_ORIGINS'])
    print("✅ Rate Limiting activo")
    print("💡 Redis en modo comentado (usando memoria)")
    print("⚠️  No usar en producción sin configurar Redis y SECRET_KEY")
    print("="*60 + "\n")
    
    # Ejecutar la aplicación
    # En producción, usar un servidor WSGI como Gunicorn
    app.run(
        debug=app.config.get('DEBUG', True),
        host='0.0.0.0',
        port=5000
    )