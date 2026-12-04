from fastapi import FastAPI, Request, Response, BackgroundTasks, HTTPException
from pydantic import BaseModel
import requests
import os
import threading
import time
from collections import deque

from dotenv import load_dotenv
load_dotenv()

from agente import (
    preguntar_a_gemini,
    cerrar_sesion_por_inactividad,
    DESPEDIDA_INACTIVIDAD,
)

app = FastAPI()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "Caracas")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
GRAPH_API_VERSION = "v26.0"

TIEMPO_INACTIVIDAD_SEGUNDOS = 14 * 60

mensajes_procesados = deque(maxlen=500)
temporizadores = {}
lock_timers = threading.Lock()

media_id_flashito = None
lock_media = threading.Lock()


class Peticion(BaseModel):
    pregunta: str
    session_id: str = "general"


@app.get("/")
def inicio():
    return {"estado": "Bot de FlashNet (Flashito) activo"}


@app.post("/chat")
def endpoint_chat(datos: Peticion):
    res = preguntar_a_gemini(datos.pregunta, datos.session_id)
    texto_unido = "\n\n".join(m["texto"] for m in res["mensajes"])
    return {"respuesta": texto_unido, "sesion_cerrada": res["sesion_cerrada"]}


def obtener_media_id_flashito() -> str | None:
    """Busca flashito.jpg / flashito.png y la sube a los servidores de Meta una sola vez."""
    global media_id_flashito
    with lock_media:
        if media_id_flashito:
            return media_id_flashito

        candidatos = [
            ("flashito.jpg", "image/jpeg"),
            ("flashito.jpeg", "image/jpeg"),
            ("flashito.png", "image/png"),
        ]
        ruta_encontrada = None
        nombre_archivo = None
        mime_type = None

        for nombre, mime in candidatos:
            posible = os.path.join(BASE_DIR, nombre)
            if os.path.exists(posible):
                ruta_encontrada = posible
                nombre_archivo = nombre
                mime_type = mime
                break

        if not ruta_encontrada:
            print("[AVISO] No se encontró flashito.jpg ni flashito.png en la carpeta. Se enviará solo texto.")
            return None

        url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/media"
        headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
        try:
            with open(ruta_encontrada, "rb") as img_file:
                res = requests.post(
                    url,
                    headers=headers,
                    data={"messaging_product": "whatsapp", "type": mime_type},
                    files={"file": (nombre_archivo, img_file, mime_type)},
                    timeout=20
                )
            if res.status_code in (200, 201):
                media_id_flashito = res.json().get("id")
                print(f"[OK] Imagen de Flashito subida a Meta (media_id={media_id_flashito})")
                return media_id_flashito
            else:
                print(f"[ERROR SUBIENDO IMAGEN] {res.status_code}: {res.text}")
        except Exception as e:
            print(f"[ERROR SUBIENDO IMAGEN]: {e}")
        return None


def enviar_whatsapp(numero_destino: str, texto: str, con_imagen: bool = False):
    global media_id_flashito
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("[ERROR] Faltan WHATSAPP_TOKEN o PHONE_NUMBER_ID.")
        return

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }

    if con_imagen and len(texto) <= 1024:
        mid = obtener_media_id_flashito()
        if mid:
            payload_img = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": numero_destino,
                "type": "image",
                "image": {"id": mid, "caption": texto}
            }
            try:
                res = requests.post(url, headers=headers, json=payload_img, timeout=15)
                if res.status_code in (200, 201):
                    print(f"[OK] Imagen + saludo enviados a WhatsApp ({numero_destino})")
                    return
                else:
                    print(f"[AVISO META IMAGEN] {res.status_code}: {res.text}")
                    with lock_media:
                        media_id_flashito = None
            except Exception as e:
                print(f"[AVISO RED IMAGEN]: {e}")

    # Envío normal de texto (o respaldo si falló la imagen)
    payload_txt = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": numero_destino,
        "type": "text",
        "text": {"preview_url": False, "body": texto}
    }
    try:
        res = requests.post(url, headers=headers, json=payload_txt, timeout=15)
        if res.status_code in (200, 201):
            print(f"[OK] Enviado a WhatsApp ({numero_destino})")
        else:
            print(f"[ERROR META] {res.status_code}: {res.text}")
    except Exception as e:
        print(f"[ERROR RED WHATSAPP]: {e}")


def cancelar_inactividad(numero_cliente: str):
    with lock_timers:
        timer = temporizadores.pop(numero_cliente, None)
        if timer:
            timer.cancel()


def cierre_automatico_por_inactividad(numero_cliente: str):
    with lock_timers:
        temporizadores.pop(numero_cliente, None)
    if cerrar_sesion_por_inactividad(numero_cliente):
        print(f"[INACTIVIDAD] Cerrando sesión por inactividad de {numero_cliente}")
        enviar_whatsapp(numero_cliente, DESPEDIDA_INACTIVIDAD, con_imagen=False)


def programar_inactividad(numero_cliente: str):
    cancelar_inactividad(numero_cliente)
    timer = threading.Timer(
        TIEMPO_INACTIVIDAD_SEGUNDOS,
        cierre_automatico_por_inactividad,
        args=[numero_cliente]
    )
    timer.daemon = True
    with lock_timers:
        temporizadores[numero_cliente] = timer
    timer.start()


def flujo_completo(numero_cliente: str, texto_cliente: str):
    cancelar_inactividad(numero_cliente)
    try:
        resultado = preguntar_a_gemini(texto_cliente, session_id=numero_cliente)
        mensajes = resultado["mensajes"]
        sesion_cerrada = resultado["sesion_cerrada"]
    except Exception as e:
        print(f"[ERROR AGENTE]: {e}")
        mensajes = [{"texto": "Disculpa, tuve un problema técnico procesando tu consulta.", "con_imagen": False}]
        sesion_cerrada = False

    for i, item in enumerate(mensajes):
        if i > 0:
            time.sleep(0.8)
        enviar_whatsapp(numero_cliente, item["texto"], con_imagen=item.get("con_imagen", False))

    if not sesion_cerrada:
        programar_inactividad(numero_cliente)


@app.get("/webhook")
def verificar_webhook(request: Request):
    params = request.query_params
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == VERIFY_TOKEN:
        print("[OK] Webhook verificado por Meta.")
        return Response(content=params.get("hub.challenge"), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Token incorrecto")


@app.post("/webhook")
async def recibir_whatsapp(request: Request, background_tasks: BackgroundTasks):
    body = await request.json()
    try:
        value = body["entry"][0]["changes"][0]["value"]
        if "messages" not in value:
            return {"status": "ok"}

        mensaje = value["messages"][0]
        msg_id = mensaje.get("id")
        if msg_id in mensajes_procesados:
            return {"status": "duplicate"}
        mensajes_procesados.append(msg_id)

        numero = mensaje["from"]
        if mensaje.get("type") == "text":
            texto = mensaje["text"]["body"]
            print(f"\n---> WhatsApp de {numero}: {texto}")
            background_tasks.add_task(flujo_completo, numero, texto)
        else:
            background_tasks.add_task(enviar_whatsapp, numero, "Por ahora solo leo mensajes de texto.", False)
    except (KeyError, IndexError):
        pass
    return {"status": "ok"}