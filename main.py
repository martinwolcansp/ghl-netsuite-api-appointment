# main.py
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from datetime import datetime, timedelta, timezone
import hmac
import json
import os
import re
import threading
import time

from oauth import ErrorAutenticacion, METODO, get_netsuite_token, vencimiento_credencial
from netsuite import create_lead, ghl_contact_exists, CUSTOMER_URL
from mapper import build_netsuite_lead
import registro_eventos

app = FastAPI()

# =========================
# MIGRACIÓN AL SERVIDOR LOCAL (Parte II)
# =========================
# Interruptores apagados por defecto: sin estas variables el servicio se
# comporta igual que en Render.

# MODO_SIMULACION=true -> hace las lecturas reales (token de NetSuite y
# consulta SuiteQL de duplicados) pero NO crea el Customer: registra en el
# log, con el prefijo [SIMULACION], el alta exacta que habría hecho.
MODO_SIMULACION = os.getenv("MODO_SIMULACION", "false").strip().lower() in (
    "true", "1", "si", "sí", "yes"
)

# WEBHOOK_SECRET con valor -> exige el header X-Integration-Secret (o el
# parámetro ?token=) y rechaza con 401 lo que no lo traiga. Vacío -> no
# exige nada.
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

# Qué credencial de NetSuite se controla y cómo se renueva, según el método
# de acceso (NETSUITE_AUTH, ver oauth.py).
if METODO == "m2m":
    CREDENCIAL = "El certificado de NetSuite"
    COMO_RENOVAR = (
        "Generar uno nuevo, subirlo a NetSuite y actualizar en Coolify NETSUITE_CERT_ID, "
        "NETSUITE_PRIVATE_KEY y NETSUITE_CERT_VENCE con Redeploy."
    )
    AVISO_TOKEN_DIAS = int(os.getenv("AVISO_CERT_DIAS", "60"))
else:
    CREDENCIAL = "El refresh token de NetSuite"
    COMO_RENOVAR = "Renovarlo y cargarlo en Coolify (NETSUITE_REFRESH_TOKEN) con Redeploy."
    AVISO_TOKEN_DIAS = int(os.getenv("AVISO_TOKEN_DIAS", "5"))
# Cada cuánto se controla el vencimiento aunque no lleguen citas.
CONTROL_TOKEN_HORAS = 6

ZONA_AR = timezone(timedelta(hours=-3))

print(
    f"Arranque: MODO_SIMULACION={MODO_SIMULACION} | "
    f"NETSUITE_AUTH={METODO} | "
    f"WEBHOOK_SECRET={'configurado' if WEBHOOK_SECRET else 'vacío (no se exige)'} | "
    f"REGISTRO_EVENTOS={registro_eventos.descripcion()}"
)


# =========================
# Vencimiento de la credencial de NetSuite
# =========================
def estado_token():
    vence = vencimiento_credencial()
    if vence is None:
        return {"vence_en": None, "dias_restantes": None, "estado": "desconocido", "metodo": METODO}
    restante = vence - time.time()
    dias = restante / 86400
    if restante <= 0:
        estado = "vencido"
    elif dias <= AVISO_TOKEN_DIAS:
        estado = "por_vencer"
    else:
        estado = "ok"
    return {
        "vence_en": datetime.fromtimestamp(vence, tz=ZONA_AR).isoformat(),
        "dias_restantes": round(dias, 1),
        "estado": estado,
        "aviso_desde_dias": AVISO_TOKEN_DIAS,
        "metodo": METODO,
    }


def controlar_token():
    est = estado_token()
    if est["estado"] == "desconocido":
        print(f"⚠️ {CREDENCIAL}: no se pudo leer el vencimiento")
    elif est["estado"] == "ok":
        print(f"🔑 {CREDENCIAL} vence el {est['vence_en'][:16]} (faltan {est['dias_restantes']} días)")
    else:
        texto = (
            f"{CREDENCIAL} VENCIÓ el {est['vence_en'][:16]}"
            if est["estado"] == "vencido"
            else f"{CREDENCIAL} vence el {est['vence_en'][:16]} (faltan {est['dias_restantes']} días)"
        )
        print(f"⚠️ {texto}. {COMO_RENOVAR}")
        registro_eventos.registrar(
            etapa="sistema",
            origen="servicio",
            resultado="aviso",
            referencia_id="netsuite_refresh_token",
            detalle=f"{texto}. {COMO_RENOVAR}",
            respuesta=est,
        )
    # La clave no cambia de nombre: es la que lee la tarjeta de En vivo.
    registro_eventos.guardar_estado("netsuite_refresh_token", est)
    return est


def _control_periodico():
    while True:
        try:
            controlar_token()
        except Exception as e:
            print(f"⚠️ Error controlando el vencimiento del token: {e}")
        time.sleep(CONTROL_TOKEN_HORAS * 3600)


threading.Thread(target=_control_periodico, daemon=True).start()


# =========================
# Health check (Coolify)
# =========================
@app.get("/health")
def health():
    return {"status": "ok"}


# =========================
# Estado de la credencial de NetSuite
# =========================
@app.get("/token-status")
def token_status():
    return estado_token()


def _detalle_excepcion(e):
    texto = str(e)
    if isinstance(e, ErrorAutenticacion):
        if METODO == "m2m":
            return (
                "NetSuite rechazó el certificado. Revisar en NetSuite que la integración esté "
                "habilitada y el certificado vigente, y en Coolify NETSUITE_CERT_ID y "
                f"NETSUITE_PRIVATE_KEY. Detalle: {texto}"
            )
        return f"NetSuite rechazó el refresh token (vencido o inválido). {COMO_RENOVAR} Detalle: {texto}"
    return texto


@app.post("/ghl/appointment-created")
async def receive_appointment(request: Request):

    inicio = time.monotonic()
    payload = None

    # =========================
    # Registro de eventos (pestaña En vivo)
    # =========================
    def registrar(resultado, respuesta=None, detalle=None):
        referencia = payload.get("contact_id") if isinstance(payload, dict) else None
        registro_eventos.registrar(
            etapa="lead",
            origen="ghl",
            resultado=resultado,
            referencia_id=referencia,
            detalle=detalle,
            payload=payload,
            respuesta=respuesta,
            duracion_ms=int((time.monotonic() - inicio) * 1000),
        )

    # =========================
    # Secreto compartido (servidor local)
    # =========================
    if WEBHOOK_SECRET:
        recibido = (
            request.headers.get("X-Integration-Secret")
            or request.query_params.get("token")
            or ""
        )
        if not hmac.compare_digest(recibido, WEBHOOK_SECRET):
            print("⛔ Webhook rechazado: secreto ausente o inválido")
            registrar("rechazado", detalle="Secreto ausente o inválido")
            return JSONResponse(status_code=401, content={"error": "unauthorized"})

    try:
        payload = await request.json()

        print("🟢 WEBHOOK GHL RECIBIDO")
        #print(json.dumps(payload, indent=2))

        # =========================
        # Datos clave del payload
        # =========================
        # Los IDs de GHL son alfanuméricos: se descarta cualquier otro carácter.
        # Se corrige en el payload para que el lead se cree en NetSuite con el
        # ID limpio (mapper) y para que la búsqueda SuiteQL no reciba comillas.
        contact_id_original = payload.get("contact_id")
        contact_id = re.sub(r"[^A-Za-z0-9]", "", str(contact_id_original or ""))
        if contact_id != (contact_id_original or ""):
            print(f"⚠️ contact_id con caracteres inválidos: {contact_id_original!r} → {contact_id!r}")
        payload["contact_id"] = contact_id
        calendar = payload.get("calendar", {}) or {}
        appointment_id = calendar.get("appointmentId")
        appointment_status = calendar.get("appoinmentStatus")

        if not contact_id or not appointment_id:
            print("❌ Payload incompleto: falta contact_id o appointment_id")
            contenido = {
                "status": "invalid_payload",
                "reason": "missing contact_id or appointment_id"
            }
            registrar("error", contenido, "Payload incompleto: falta contact_id o appointmentId")
            # Aviso de falla: código de error real para que se vea en el
            # historial del Workflow de GHL.
            return JSONResponse(status_code=400, content=contenido)

        print(f"👤 GHL Contact ID: {contact_id}")
        print(f"📅 Appointment ID: {appointment_id}")
        print(f"📌 Appointment Status: {appointment_status}")

        # =========================
        # Construcción del Lead
        # =========================
        lead_payload = build_netsuite_lead(payload)

        print("📦 Payload NetSuite:")
        print(json.dumps(lead_payload, indent=2))

        # =========================
        # Autenticación NetSuite
        # =========================
        token = get_netsuite_token()

        # =========================
        # Validación de duplicados
        # =========================
        if ghl_contact_exists(token, contact_id):
            print(f"⏭️ Lead ya existe en NetSuite para GHL Contact ID {contact_id}")
            contenido = {
                "status": "skipped",
                "reason": "lead already exists",
                "ghl_contact_id": contact_id
            }
            registrar("skipped", contenido, "El contacto ya tiene Lead en NetSuite")
            return contenido

        # =========================
        # Modo simulación (servidor local)
        # =========================
        if MODO_SIMULACION:
            print(f"[SIMULACION] POST {CUSTOMER_URL}")
            print(f"[SIMULACION] Payload: {json.dumps(lead_payload, ensure_ascii=False)}")
            contenido = {
                "status": "ok",
                "netsuite_status": 204,
                "simulado": True
            }
            registrar("simulado", contenido)
            return contenido

        # =========================
        # Creación del Lead
        # =========================
        status, body = create_lead(token, lead_payload)

        print(f"📤 NetSuite response status: {status}")
        print(f"📤 NetSuite response body: {body}")

        if status >= 400:
            # Aviso de falla: antes respondía 200 aunque NetSuite rechazara
            # el alta, y GHL nunca veía el error.
            contenido = {
                "status": "error",
                "netsuite_status": status,
                "message": (body or "")[:1000]
            }
            registrar("error", contenido, f"NetSuite rechazó el alta (HTTP {status}): {(body or '')[:500]}")
            return JSONResponse(status_code=502, content=contenido)

        contenido = {
            "status": "ok",
            "netsuite_status": status
        }
        registrar("created", contenido)
        return contenido

    except Exception as e:
        print("🔥 ERROR EN WEBHOOK")
        print(str(e))

        contenido = {
            "status": "error",
            "message": str(e)
        }
        registrar("error", contenido, _detalle_excepcion(e))
        # Aviso de falla: código de error real (antes 200).
        return JSONResponse(status_code=500, content=contenido)
