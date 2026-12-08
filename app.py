
import os
from dotenv import load_dotenv
load_dotenv()
from smartpass import actualizar_vencidos, validar
import re
import secrets
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlparse
from io import BytesIO
import qrcode

from flask import (
    Flask, render_template, request, redirect,
    send_file,
    url_for, abort, jsonify, session, flash
)
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from bson import ObjectId
from werkzeug.exceptions import HTTPException
from werkzeug.security import (
    generate_password_hash, check_password_hash
)

from reservas_temporales import (
    reservar_carrito,
    cancelar_carrito,
    confirmar_carrito,
    liberar_reservas_vencidas,
    ahora
)


app = Flask(__name__)

app.secret_key = os.environ.get("SECRET_KEY") or (
    secrets.token_hex(32)
    if not os.environ.get("RENDER")
    else ""
)

if not app.secret_key:
    raise RuntimeError("Configura SECRET_KEY en Render.")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER"))
)

mongo_uri = os.environ.get("MONGO_URI")

if not mongo_uri:
    if os.environ.get("RENDER"):
        raise RuntimeError("Configura MONGO_URI en Render.")
    mongo_uri = os.environ.get("MONGO_URI")

cliente = MongoClient(
    mongo_uri,
    serverSelectionTimeoutMS=10000
)

base_datos = cliente["game_shop"]

juegos = base_datos["videojuegos"]
usuarios = base_datos["usuarios"]
pedidos = base_datos["pedidos"]
reservas = base_datos["reservas"]
movimientos_stock = base_datos["movimientos_stock"]

RESERVA_SEGUNDOS = 300

CATEGORIAS = [
    "Acción", "Aventura", "Terror", "Carreras",
    "Deportes", "Estrategia", "RPG",
    "Simulación", "Multijugador", "Otros"
]


def validar_imagen(url):
    if not url:
        return ""

    p = urlparse(url)

    if p.scheme not in ("https", "http") or not p.netloc:
        abort(
            400,
            description="La imagen debe ser una URL válida."
        )

    return url


def leer_datos(origen):
    nombre = str(origen.get("nombre", "")).strip()
    categoria = str(origen.get("categoria", "")).strip()
    descripcion = str(origen.get("descripcion", "")).strip()
    desarrollador = str(
        origen.get("desarrollador", "")
    ).strip()
    imagen = str(origen.get("imagen", "")).strip()
    banner = str(origen.get("banner", "")).strip()

    try:
        precio = float(origen.get("precio", 0))
        stock = int(origen.get("stock", 0))
    except (TypeError, ValueError):
        abort(
            400,
            description="Precio y stock deben ser números válidos."
        )

    if not nombre or not categoria:
        abort(400, description="Completa nombre y categoría.")

    if (
        len(nombre) > 100
        or len(categoria) > 40
        or len(descripcion) > 2000
        or len(desarrollador) > 100
    ):
        abort(
            400,
            description="Uno de los campos supera el máximo permitido."
        )

    if (
        precio < 0 or stock < 0
        or precio > 1000000
        or stock > 1000000
    ):
        abort(
            400,
            description="Precio y stock deben ser válidos."
        )

    if len(imagen) > 1000 or len(banner) > 1000:
        abort(
            400,
            description="La URL de imagen es demasiado larga."
        )

    return {
        "nombre": nombre,
        "categoria": categoria,
        "descripcion": descripcion,
        "desarrollador": desarrollador,
        "precio": precio,
        "stock": stock,
        "imagen": validar_imagen(imagen),
        "banner": validar_imagen(banner)
    }


def buscar_juego(id):
    if not ObjectId.is_valid(id):
        abort(404, description="ID inválido.")

    juego = juegos.find_one({"_id": ObjectId(id)})

    if not juego:
        abort(
            404,
            description="Videojuego no encontrado."
        )

    return juego


def serializar(j):
    campos = (
        "nombre", "categoria", "descripcion",
        "desarrollador", "precio", "stock",
        "imagen", "banner"
    )

    resultado = {"id": str(j["_id"])}

    for campo in campos:
        defecto = 0 if campo in ("precio", "stock") else ""
        resultado[campo] = j.get(campo, defecto)

    return resultado


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("usuario_id"):
            flash(
                "Inicia sesión para continuar.",
                "info"
            )
            return redirect(url_for("login"))

        return fn(*args, **kwargs)

    return wrapper


def es_administrador():
    correo_admin = os.environ.get(
        "ADMIN_EMAIL", ""
    ).strip().lower()

    usuario_id = session.get("usuario_id", "")

    if not correo_admin or not ObjectId.is_valid(usuario_id):
        return False

    usuario = usuarios.find_one({
        "_id": ObjectId(usuario_id)
    })

    return bool(
        usuario
        and usuario.get(
            "correo", ""
        ).strip().lower() == correo_admin
    )


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("usuario_id"):
            flash(
                "Inicia sesión como administrador.",
                "info"
            )
            return redirect(url_for("login"))

        if not es_administrador():
            abort(
                403,
                description="Acceso exclusivo del administrador."
            )

        return fn(*args, **kwargs)

    return wrapper


@app.before_request
def proteger_api_admin():
    if (
        request.path.startswith("/api/videojuegos")
        and request.method in (
            "POST", "PUT", "PATCH", "DELETE"
        )
    ):
        if not es_administrador():
            return jsonify(
                error="Acceso exclusivo del administrador."
            ), 403


@app.before_request
def proteger_formularios():
    if (
        request.method == "POST"
        and not request.path.startswith("/api/")
    ):
        token = session.get("csrf_token")

        if not token or not secrets.compare_digest(
            request.form.get("_csrf", ""),
            token
        ):
            abort(
                400,
                description=(
                    "Formulario caducado. "
                    "Actualiza la página."
                )
            )


@app.context_processor
def csrf_template():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(24)

    return {"csrf_token": session["csrf_token"]}


@app.context_processor
def datos_sesion():
    carrito = session.get("carrito", {})

    return {
        "usuario_actual": session.get("usuario_nombre"),
        "carrito_cantidad": sum(carrito.values()),
        "es_admin": es_administrador()
    }


def reserva_activa():
    usuario_id = session.get("usuario_id")

    if not usuario_id or not ObjectId.is_valid(usuario_id):
        return None

    return reservas.find_one({
        "usuario_id": ObjectId(usuario_id),
        "estado": "reservada",
        "vence_en": {"$gt": ahora()}
    })


def limpiar_vencidas():
    return liberar_reservas_vencidas(
        juegos,
        reservas
    )


@app.route("/crear-cuenta", methods=["GET", "POST"])
def crear_cuenta():
    if request.method == "POST":
        nombre = request.form.get(
            "nombre", ""
        ).strip()

        correo = request.form.get(
            "correo", ""
        ).strip().lower()

        clave = request.form.get("clave", "")

        if (
            not (2 <= len(nombre) <= 80)
            or not (5 <= len(correo) <= 254)
            or "@" not in correo
            or not (8 <= len(clave) <= 128)
        ):
            flash(
                "Revisa los datos. La contraseña "
                "debe tener al menos 8 caracteres.",
                "error"
            )

        elif usuarios.find_one({"correo": correo}):
            flash(
                "Ese correo ya está registrado.",
                "error"
            )

        else:
            usuarios.create_index(
                "correo",
                unique=True
            )

            from pymongo.errors import DuplicateKeyError

            try:
                doc = usuarios.insert_one({
                    "nombre": nombre,
                    "correo": correo,
                    "clave_hash": generate_password_hash(clave),
                    "creado": datetime.now(timezone.utc)
                })

                session.clear()
                session["usuario_id"] = str(
                    doc.inserted_id
                )
                session["usuario_nombre"] = nombre

                flash(
                    "¡Cuenta creada correctamente!",
                    "ok"
                )

                return redirect(url_for("carrito"))

            except DuplicateKeyError:
                flash(
                    "Ese correo ya está registrado.",
                    "error"
                )

    return render_template("crear_cuenta.html")


@app.route("/iniciar-sesion", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        correo = request.form.get(
            "correo", ""
        ).strip().lower()

        usuario = usuarios.find_one({
            "correo": correo
        })

        if (
            usuario
            and check_password_hash(
                usuario["clave_hash"],
                request.form.get("clave", "")
            )
        ):
            carrito_guardado = session.get(
                "carrito", {}
            )

            session.clear()

            session["usuario_id"] = str(
                usuario["_id"]
            )
            session["usuario_nombre"] = usuario["nombre"]
            session["carrito"] = carrito_guardado

            flash(
                "¡Bienvenido a Game Shop!",
                "ok"
            )

            return redirect(url_for("carrito"))

        flash(
            "Correo o contraseña incorrectos.",
            "error"
        )

    return render_template("login.html")


@app.route("/cerrar-sesion", methods=["POST"])
def logout():
    session.clear()

    flash(
        "Sesión cerrada.",
        "ok"
    )

    return redirect(url_for("inicio"))


@app.route("/carrito/agregar/<id>", methods=["POST"])
def carrito_agregar(id):
    limpiar_vencidas()

    if reserva_activa():
        flash(
            "Primero confirma o cancela tu reserva.",
            "error"
        )
        return redirect(url_for("carrito"))

    juego = buscar_juego(id)

    carrito = dict(
        session.get("carrito", {})
    )

    cantidad_actual = int(
        carrito.get(id, 0)
    )

    disponibles = int(
        juego.get("stock", 0)
    )

    if disponibles <= cantidad_actual:
        flash(
            "No hay suficientes unidades disponibles.",
            "error"
        )

    else:
        carrito[id] = cantidad_actual + 1
        session["carrito"] = carrito

        flash(
            "Videojuego agregado al carrito.",
            "ok"
        )

    return redirect(url_for("carrito"))


@app.route("/carrito")
def carrito():
    limpiar_vencidas()

    activa = reserva_activa()

    elementos = []
    total = 0

    for id, cantidad in session.get(
        "carrito", {}
    ).items():

        if not ObjectId.is_valid(id):
            continue

        juego = juegos.find_one({
            "_id": ObjectId(id)
        })

        if juego:
            subtotal = round(
                float(juego["precio"]) * int(cantidad),
                2
            )

            total += subtotal

            elementos.append({
                "juego": juego,
                "cantidad": cantidad,
                "subtotal": subtotal
            })

    return render_template(
        "carrito.html",
        elementos=elementos,
        total=round(total, 2),
        reserva=activa,
        ahora_utc=ahora()
    )


@app.route("/carrito/quitar/<id>", methods=["POST"])
def carrito_quitar(id):
    limpiar_vencidas()

    if reserva_activa():
        flash(
            "Cancela tu reserva antes de quitar productos.",
            "error"
        )
        return redirect(url_for("carrito"))

    carrito = dict(
        session.get("carrito", {})
    )

    carrito.pop(id, None)

    session["carrito"] = carrito

    return redirect(url_for("carrito"))


@app.route("/carrito/reservar", methods=["POST"])
@login_required
def carrito_reservar():
    limpiar_vencidas()

    if reserva_activa():
        flash(
            "Ya tienes una reserva activa.",
            "info"
        )
        return redirect(url_for("carrito"))

    reserva_id, error = reservar_carrito(
        juegos,
        reservas,
        session["usuario_id"],
        session.get("carrito", {})
    )

    if error:
        flash(error, "error")
    else:
        flash(
            "Carrito reservado durante 5 minutos.",
            "ok"
        )

    return redirect(url_for("carrito"))


@app.route("/carrito/cancelar", methods=["POST"])
@login_required
def carrito_cancelar():
    limpiar_vencidas()

    reserva_id = request.form.get(
        "reserva_id", ""
    )

    cancelada = cancelar_carrito(
        juegos,
        reservas,
        session["usuario_id"],
        reserva_id
    )

    if cancelada:
        flash(
            "Reserva cancelada. Existencias devueltas.",
            "ok"
        )
    else:
        flash(
            "La reserva ya no está activa.",
            "error"
        )

    return redirect(url_for("carrito"))


@app.route("/comprar", methods=["POST"])
@login_required
def comprar():
    limpiar_vencidas()

    reserva_id = request.form.get(
        "reserva_id", ""
    )

    confirmada = confirmar_carrito(
        juegos,
        reservas,
        pedidos,
        session["usuario_id"],
        reserva_id
    )

    if confirmada:
        session["carrito"] = {}

        flash(
            "¡Compra simulada confirmada! "
            "No se realizó ningún cobro.",
            "ok"
        )

        return redirect(url_for("mis_compras"))

    flash(
        "La reserva venció o no es válida. "
        "Reserva nuevamente.",
        "error"
    )

    return redirect(url_for("carrito"))


@app.route("/carrito/estado")
@login_required
def carrito_estado():
    limpiar_vencidas()

    activa = reserva_activa()

    if not activa:
        return jsonify(
            activa=False,
            segundos=0
        )

    vencimiento = activa["vence_en"]

    if vencimiento.tzinfo is None:
        vencimiento = vencimiento.replace(
            tzinfo=timezone.utc
        )

    restante = max(
        0,
        int(
            (vencimiento - ahora()).total_seconds()
            + 0.999
        )
    )

    return jsonify(
        activa=True,
        segundos=restante
    )


@app.route("/mis-compras")
@login_required
def mis_compras():
    actualizar_vencidos(pedidos)
    lista = list(
        pedidos.find({
            "usuario_id": ObjectId(
                session["usuario_id"]
            )
        }).sort("fecha", -1)
    )

    return render_template(
        "mis_compras.html",
        pedidos=lista
    )


@app.route("/pedido/qr/<token>")
def pedido_qr(token):
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        abort(404)
    pedido = pedidos.find_one({
        "qr_token": token
    })
    if not pedido:
        abort(404)
    enlace = url_for("verificar_pedido", token=token, _external=True)
    imagen = qrcode.make(enlace)
    salida = BytesIO()
    imagen.save(salida, format="PNG")
    salida.seek(0)
    respuesta = send_file(salida, mimetype="image/png")
    respuesta.headers["Cache-Control"] = "private, no-store"
    return respuesta


@app.route("/verificar-pedido/<token>")
def verificar_pedido(token):
    actualizar_vencidos(pedidos)
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        abort(404)
    pedido = pedidos.find_one({"qr_token": token})
    if not pedido:
        abort(404)
    return render_template("verificar_pedido.html", pedido=pedido)


@app.route("/")
def inicio():
    q = request.args.get(
        "q", ""
    ).strip()

    categoria = request.args.get(
        "categoria", ""
    ).strip()

    filtro = {}

    if q:
        filtro["nombre"] = {
            "$regex": re.escape(q),
            "$options": "i"
        }

    if categoria:
        filtro["categoria"] = categoria

    lista = list(
        juegos.find(filtro).sort("nombre", 1)
    )

    return render_template(
        "index.html",
        juegos=lista,
        categorias=CATEGORIAS,
        q=q,
        categoria=categoria
    )


@app.route("/juego/<id>")
def detalle(id):
    return render_template(
        "detalle.html",
        juego=buscar_juego(id)
    )


@app.route("/registrar")
@admin_required
def registrar():
    return render_template(
        "registrar.html",
        categorias=CATEGORIAS
    )


@app.route("/agregar", methods=["POST"])
@admin_required
def agregar():
    juegos.insert_one(
        leer_datos(request.form)
    )

    return redirect(url_for("inicio"))


@app.route("/lista")
@admin_required
def lista():
    lista_juegos = list(
        juegos.find().sort("nombre", 1)
    )

    return render_template(
        "lista.html",
        juegos=lista_juegos
    )


@app.route("/editar/<id>", methods=["GET", "POST"])
@admin_required
def editar(id):
    limpiar_vencidas()

    juego = buscar_juego(id)

    if request.method == "POST":
        if reservas.find_one({
            "estado": "reservada",
            "items.juego_id": juego["_id"]
        }):
            flash(
                "No se puede editar un videojuego "
                "mientras tiene reservas activas.",
                "error"
            )

            return redirect(
                url_for("detalle", id=id)
            )

        juegos.update_one(
            {"_id": juego["_id"]},
            {"$set": leer_datos(request.form)}
        )

        return redirect(
            url_for("detalle", id=id)
        )

    return render_template(
        "editar.html",
        juego=juego,
        categorias=CATEGORIAS
    )


@app.route("/eliminar/<id>", methods=["POST"])
@admin_required
def eliminar(id):
    limpiar_vencidas()

    juego = buscar_juego(id)

    if reservas.find_one({
        "estado": "reservada",
        "items.juego_id": juego["_id"]
    }):
        flash(
            "No se puede eliminar un videojuego "
            "con reservas activas.",
            "error"
        )

        return redirect(url_for("lista"))

    juegos.delete_one({
        "_id": juego["_id"]
    })

    return redirect(url_for("lista"))


@app.route("/ayuda")
def ayuda():
    return render_template(
        "ayuda.html",
        fecha=datetime.now().strftime("%d/%m/%Y")
    )


@app.route("/api/videojuegos", methods=["GET", "POST"])
def api_videojuegos():
    if request.method == "GET":
        return jsonify([
            serializar(j)
            for j in juegos.find().sort("nombre", 1)
        ])

    datos = request.get_json(silent=True)

    if not isinstance(datos, dict):
        return jsonify(
            error="Envía un objeto JSON."
        ), 400

    doc = leer_datos(datos)

    resultado = juegos.insert_one(doc)

    doc["_id"] = resultado.inserted_id

    return jsonify(
        mensaje="Videojuego registrado correctamente.",
        videojuego=serializar(doc)
    ), 201


@app.route(
    "/api/videojuegos/<id>",
    methods=["GET", "PUT", "DELETE"]
)
def api_videojuego(id):
    juego = buscar_juego(id)

    if request.method == "GET":
        return jsonify(
            serializar(juego)
        )

    limpiar_vencidas()

    if reservas.find_one({
        "estado": "reservada",
        "items.juego_id": juego["_id"]
    }):
        return jsonify(
            error="Videojuego con reservas activas."
        ), 409

    if request.method == "DELETE":
        juegos.delete_one({
            "_id": juego["_id"]
        })

        return jsonify(
            mensaje="Videojuego eliminado correctamente."
        )

    datos = request.get_json(silent=True)

    if not isinstance(datos, dict):
        return jsonify(
            error="Envía un objeto JSON."
        ), 400

    nuevo = leer_datos(datos)

    juegos.update_one(
        {"_id": juego["_id"]},
        {"$set": nuevo}
    )

    nuevo["_id"] = juego["_id"]

    return jsonify(
        mensaje="Videojuego actualizado correctamente.",
        videojuego=serializar(nuevo)
    )


@app.errorhandler(PyMongoError)
def error_mongo(error):
    app.logger.error(
        "Error al consultar MongoDB: %s",
        type(error).__name__
    )

    if request.path.startswith("/api/"):
        return jsonify(
            error="No fue posible conectar con MongoDB."
        ), 503

    return render_template(
        "error.html",
        mensaje="No fue posible conectar con MongoDB."
    ), 503


@app.errorhandler(HTTPException)
def error_http(error):
    if request.path.startswith("/api/"):
        return jsonify(
            error=error.description
        ), error.code

    return render_template(
        "error.html",
        mensaje=error.description
    ), error.code


@app.route('/escaner')
@admin_required
def escaner():
    return render_template('escaner.html')

@app.post('/api/validar-pase')
def validar_pase():
    if not es_administrador():
        return jsonify(estado='ACCESO DENEGADO'),403
    token=session.get('csrf_token','')
    if not token or not secrets.compare_digest(request.headers.get('X-CSRF-Token',''),token):
        return jsonify(estado='CSRF INVALIDO'),400
    datos=request.get_json(silent=True) or {}
    valor=datos.get('valor','') if isinstance(datos,dict) else ''
    if not isinstance(valor,str):
        return jsonify(estado='INVALIDO'),400
    resultado,codigo=validar(pedidos,valor,session['usuario_id'])
    return jsonify(resultado),codigo

@app.post('/pase/cancelar/<token>')
@admin_required
def cancelar_pase(token):
    actualizar_vencidos(pedidos)
    resultado=pedidos.update_one({'qr_token':token,'estado_pase':'ACTIVO','pase_vence_en':{'$gt':ahora()}},{'$set':{'estado_pase':'CANCELADO','cancelado_en':ahora()}})
    flash('Pase cancelado; la compra permanece registrada.' if resultado.modified_count else 'El pase no está activo.','info')
    return redirect(url_for('tablero'))

@app.get('/tablero')
@admin_required
def tablero():
    actualizar_vencidos(pedidos)
    estados={e:pedidos.count_documents({'estado_pase':e}) for e in ['ACTIVO','UTILIZADO','CANCELADO','VENCIDO']}
    ultimos=list(pedidos.find({'estado_pase':'UTILIZADO'}).sort('validado_en',-1).limit(20))
    activos=list(pedidos.find({'estado_pase':'ACTIVO'}).sort('fecha',-1).limit(50))
    return render_template('tablero.html',estados=estados,total=sum(estados.values()),ultimos=ultimos,activos=activos)

@app.get('/sw.js')
def service_worker():
    respuesta=app.send_static_file('sw.js')
    respuesta.headers['Cache-Control']='no-cache'
    return respuesta

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False
    )
