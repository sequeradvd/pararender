from google import genai
from google.genai import types
import os

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

INSTRUCCIONES = """
Eres un agente amable de atención al cliente de una empresa de internet.
Ayudas con fallas básicas (reiniciar router/ONU, revisar cables o luz roja LOS),
horarios y reportes. Responde de forma breve, clara y en un solo mensaje.
"""

historial_por_usuario = {}
client = None
MODELOS_CANDIDATOS = []


def inicializar_gemini():
    global client, MODELOS_CANDIDATOS
    if client is not None:
        return

    if not GEMINI_API_KEY:
        raise RuntimeError("Falta la variable de entorno GEMINI_API_KEY en Render.")

    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(attempts=1)
        )
    )

    modelos = []
    try:
        for m in client.models.list():
            nombre = m.name.replace("models/", "")
            acciones = getattr(m, "supported_actions", None) or []
            if "generateContent" not in acciones:
                continue
            bajo = nombre.lower()
            if "gemini" in bajo and not any(
                x in bajo for x in ["embedding", "imagen", "veo", "tts", "audio", "robotics", "live", "image"]
            ):
                modelos.append(nombre)
    except Exception as e:
        print(f"[AVISO] No se pudo listar modelos: {e}")

    def prioridad(nombre):
        bajo = nombre.lower()
        if "lite" in bajo:
            return 0
        if "pro" in bajo:
            return 1
        if nombre != "gemini-3.8-flash":
            return 2
        return 3

    modelos.sort(key=prioridad)
    if not modelos:
        modelos = ["gemini-3.8-flash-lite", "gemini-3.8-pro", "gemini-3.8-flash"]
    MODELOS_CANDIDATOS = modelos
    print(f"[INFO] Modelos disponibles: {MODELOS_CANDIDATOS}")


def preguntar_a_gemini(texto_usuario: str, session_id: str = "general") -> str:
    inicializar_gemini()

    historial = historial_por_usuario.setdefault(session_id, [])
    historial.append(f"Cliente: {texto_usuario}")
    contexto = "\n".join(historial[-10:])

    ultimo_error = None
    for modelo in MODELOS_CANDIDATOS:
        try:
            print(f"[INFO] Probando modelo: {modelo}...")
            resp = client.models.generate_content(
                model=modelo,
                contents=contexto,
                config=types.GenerateContentConfig(
                    system_instruction=INSTRUCCIONES
                )
            )
            texto_respuesta = resp.text
            historial.append(f"Agente: {texto_respuesta}")
            print(f"[OK] Respondió el modelo: {modelo}")
            return texto_respuesta
        except Exception as e:
            print(f"[AVISO] Falló {modelo}: {e}")
            ultimo_error = e

    historial.pop()
    raise RuntimeError(f"Todos los modelos fallaron. Último error: {ultimo_error}")