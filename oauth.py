# oauth.py — acceso a NetSuite
#
# Dos métodos, según la variable NETSUITE_AUTH:
#   refresh  (por defecto) refresh token de 30 días, que se renueva a mano.
#            Usa NETSUITE_CLIENT_SECRET y NETSUITE_REFRESH_TOKEN.
#   m2m      equipo a equipo, con certificado. No se renueva a mano.
#            Usa NETSUITE_CERT_ID, NETSUITE_PRIVATE_KEY y NETSUITE_CERT_VENCE.
# Los dos usan NETSUITE_ACCOUNT_ID y NETSUITE_CLIENT_ID. Para volver al método
# anterior alcanza con cambiar NETSUITE_AUTH y hacer Redeploy.
import base64
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

ACCOUNT_ID = os.getenv("NETSUITE_ACCOUNT_ID")
CLIENT_ID = os.getenv("NETSUITE_CLIENT_ID")
CLIENT_SECRET = os.getenv("NETSUITE_CLIENT_SECRET")
REDIRECT_URI = os.getenv("NETSUITE_REDIRECT_URI")

METODO = os.getenv("NETSUITE_AUTH", "refresh").strip().lower() or "refresh"
CERT_ID = os.getenv("NETSUITE_CERT_ID", "").strip()
PRIVATE_KEY = os.getenv("NETSUITE_PRIVATE_KEY", "")
CERT_VENCE = os.getenv("NETSUITE_CERT_VENCE", "").strip()  # AAAA-MM-DD

TOKEN_URL = f"https://{ACCOUNT_ID}.suitetalk.api.netsuite.com/services/rest/auth/oauth2/v2/token"
TOKEN_URL_M2M = f"https://{ACCOUNT_ID}.suitetalk.api.netsuite.com/services/rest/auth/oauth2/v1/token"
TIMEOUT = 30

_token_cache = {
    "access_token": None,
    "expires_at": 0,
    "refresh_token": os.getenv("NETSUITE_REFRESH_TOKEN")  # guardado en Coolify
}


class ErrorAutenticacion(Exception):
    """NetSuite no entregó el token de acceso."""


# 🔹 CONFIGURACIÓN M2M
def _normalizar_pem(texto):
    """
    Reconstruye la clave aunque llegue deformada desde la variable de entorno:
    con comillas, con "\\n" literales, en una sola línea o con espacios.
    """
    texto = texto.strip().strip('"').strip("'").replace("\\n", "\n").replace("\r", "")
    m = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", texto, re.S)
    if not m:
        raise RuntimeError("NETSUITE_PRIVATE_KEY no tiene el formato de una clave privada PEM.")
    cuerpo = re.sub(r"[^A-Za-z0-9+/=]", "", m.group(2))
    lineas = [cuerpo[i:i + 64] for i in range(0, len(cuerpo), 64)]
    return f"-----BEGIN {m.group(1)}-----\n" + "\n".join(lineas) + f"\n-----END {m.group(1)}-----\n"


def _firmar(clave):
    import jwt  # sólo hace falta en modo m2m

    ahora = int(time.time())
    return jwt.encode(
        {
            "iss": CLIENT_ID,
            "scope": ["rest_webservices"],
            "aud": TOKEN_URL_M2M,
            "iat": ahora,
            "exp": ahora + 3000,  # NetSuite acepta como máximo 60 minutos
            "jti": str(uuid.uuid4()),
        },
        clave,
        algorithm="PS256",
        headers={"kid": CERT_ID, "typ": "JWT"},
    )


def _preparar():
    """
    Controla la configuración al arrancar. Si algo falta o la clave no sirve, el
    servicio no levanta y Coolify deja corriendo la versión anterior: es mejor
    que descubrirlo con la primera cita.
    """
    if METODO == "refresh":
        return None
    if METODO != "m2m":
        raise RuntimeError(f"NETSUITE_AUTH={METODO!r} no es válido: usar 'refresh' o 'm2m'.")
    faltan = [n for n, v in (
        ("NETSUITE_ACCOUNT_ID", ACCOUNT_ID),
        ("NETSUITE_CLIENT_ID", CLIENT_ID),
        ("NETSUITE_CERT_ID", CERT_ID),
        ("NETSUITE_PRIVATE_KEY", PRIVATE_KEY.strip()),
        ("NETSUITE_CERT_VENCE", CERT_VENCE),
    ) if not v]
    if faltan:
        raise RuntimeError(f"NETSUITE_AUTH=m2m, pero falta configurar: {', '.join(faltan)}.")
    try:
        datetime.strptime(CERT_VENCE, "%Y-%m-%d")
    except ValueError:
        raise RuntimeError("NETSUITE_CERT_VENCE tiene que tener el formato AAAA-MM-DD.") from None
    clave = _normalizar_pem(PRIVATE_KEY)
    _firmar(clave)
    return clave


_CLAVE = _preparar()


# 🔹 SOLO UNA VEZ (manual)
def exchange_code_for_tokens(auth_code: str):
    response = requests.post(
        TOKEN_URL,
        auth=(CLIENT_ID, CLIENT_SECRET),
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": REDIRECT_URI
        },
        timeout=TIMEOUT
    )

    response.raise_for_status()
    return response.json()


# 🔹 USO PRODUCTIVO
def _pedir_token():
    if METODO == "m2m":
        return requests.post(
            TOKEN_URL_M2M,
            data={
                "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": _firmar(_CLAVE),
            },
            timeout=TIMEOUT,
        )
    return requests.post(
        TOKEN_URL,
        auth=(CLIENT_ID, CLIENT_SECRET),
        data={
            "grant_type": "refresh_token",
            "refresh_token": _token_cache["refresh_token"]
        },
        timeout=TIMEOUT,
    )


def get_netsuite_token():
    now = time.time()

    if _token_cache["access_token"] and now < _token_cache["expires_at"]:
        return _token_cache["access_token"]

    response = _pedir_token()
    if response.status_code != 200:
        raise ErrorAutenticacion(f"HTTP {response.status_code} al pedir el token: {response.text[:300]}")
    data = response.json()

    expires_in = int(data.get("expires_in", 3600))

    _token_cache["access_token"] = data["access_token"]
    _token_cache["expires_at"] = now + expires_in - 60

    return _token_cache["access_token"]


# 🔹 VENCIMIENTO DE LA CREDENCIAL
def vencimiento_credencial():
    """
    Fecha de vencimiento (epoch, segundos) de lo que hay que renovar: el
    certificado en modo m2m, el refresh token en modo refresh. Devuelve None si
    no se puede leer.
    """
    if METODO == "m2m":
        dia = datetime.strptime(CERT_VENCE, "%Y-%m-%d")
        return int(dia.replace(tzinfo=timezone(timedelta(hours=-3))).timestamp())

    # El refresh token es un JWT y trae el campo "exp". No se valida la firma,
    # sólo se lee la fecha.
    token = _token_cache["refresh_token"] or ""
    try:
        parte = token.split(".")[1]
        parte += "=" * (-len(parte) % 4)
        return int(json.loads(base64.urlsafe_b64decode(parte))["exp"])
    except Exception:
        return None
