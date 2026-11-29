from fastapi import FastAPI, Request, Response, BackgroundTasks, HTTPException
from pydantic import BaseModel
import requests
import os
from collections import deque
from agente import preguntar_a_gemini

app = FastAPI()

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "Caracas")
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
PHONE_NUMBER_ID = os.getenv("PHONE_NUMBER_ID", "")
GRAPH_API_VERSION = "v26.0"

mensajes_procesados = deque(maxlen=500)


class Peticion(BaseModel):
    pregunta: str
    session_id: str = "general"


@app.get("/")
def inicio():
    return {"estado": "Bot de WhatsApp activo"}


@app.post("/chat")
def endpoint_chat(datos: Peticion):
    respuesta = preguntar_a_gemini(datos.pregunta, datos.session_id)
    return {"respuesta": respuesta}


def enviar_whatsapp(numero_destino: str, texto: str):
    if not WHATSAPP_TOKEN or not PHONE_NUMBER_ID:
        print("[ERROR] Faltan WHATSAPP_TOKEN o PHONE_NUMBER_ID en las variables de entorno.")
        return

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": numero_destino,
        "type": "text",
        "text": {"preview_url": False, "body": texto}
    }
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=15)
        if res.status_code in (200, 201):
            print(f"[OK] Enviado a WhatsApp ({numero_destino})")
        else:
            print(f"[ERROR META] {res.status_code}: {res.text}")
    except Exception as e:
        print(f"[ERROR RED WHATSAPP]: {e}")


def flujo_completo(numero_cliente: str, texto_cliente: str):
    try:
        respuesta = preguntar_a_gemini(texto_cliente, session_id=numero_cliente)
    except Exception as e:
        print(f"[ERROR AGENTE]: {e}")
        respuesta = "Disculpa, tuve un problema técnico procesando tu consulta."
    enviar_whatsapp(numero_cliente, respuesta)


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
            background_tasks.add_task(enviar_whatsapp, numero, "Por ahora solo leo mensajes de texto.")
    except (KeyError, IndexError):
        pass
    return {"status": "ok"}