from google import genai
from google.genai import types
from contextvars import ContextVar
import os
import json
import re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUTA_BD = os.path.join(BASE_DIR, "base_datos_isp.json")
RUTA_TICKETS = os.path.join(BASE_DIR, "tickets_soporte.json")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
NOMBRE_EMPRESA = os.getenv("NOMBRE_EMPRESA", "FibraNet")

# ==============================================================================
# MENSAJES Y PROTOCOLOS PREDETERMINADOS
# ==============================================================================
SALUDO_PREDETERMINADO = (
    f"¡Hola! Bienvenido al soporte técnico de {NOMBRE_EMPRESA}. "
    "Para revisar tu servicio y ayudarte lo antes posible, por favor indícame tu "
    "número de cédula o número de contrato (ejemplo: V-12345678 o CT-1003)."
)

MENSAJE_EMERGENCIA_FISICA = (
    "⚠️ ALERTA DE SEGURIDAD: Por favor, aléjate del equipo de inmediato y NO lo toques. "
    "Si puedes hacerlo sin riesgo, baja el breker/interruptor eléctrico principal de esa zona "
    "y mantén ventilado el espacio. No intentes apagar equipos eléctricos con agua. "
    "Acabo de generar un reporte de EMERGENCIA CRÍTICA para que un técnico humano te contacte de inmediato."
)

MENSAJE_GUARDRAIL_FUERA_TEMA = (
    f"Soy el asistente virtual exclusivo de soporte y atención al cliente de {NOMBRE_EMPRESA}. "
    "Solo puedo ayudarte con fallas de internet, conexión, planes, facturación o traslados de nuestro servicio."
)

# Contexto por sesión para que las herramientas sepan qué usuario escribe
session_actual_var: ContextVar[str] = ContextVar("session_actual", default="general")
estado_usuarios = {}
client = None
MODELOS_CANDIDATOS = []


def obtener_estado(session_id: str) -> dict:
    return estado_usuarios.setdefault(session_id, {
        "historial": [],
        "cliente": None,
        "intentos_tecnicos": 0,
        "escalado": False,
        "ultimo_ticket": None
    })


def cargar_bd() -> dict:
    with open(RUTA_BD, "r", encoding="utf-8") as f:
        return json.load(f)


def guardar_ticket(datos_ticket: dict) -> str:
    tickets = []
    if os.path.exists(RUTA_TICKETS):
        try:
            with open(RUTA_TICKETS, "r", encoding="utf-8") as f:
                tickets = json.load(f)
        except Exception:
            tickets = []
    ticket_id = f"TKT-{1001 + len(tickets)}"
    datos_ticket["ticket_id"] = ticket_id
    tickets.append(datos_ticket)
    with open(RUTA_TICKETS, "w", encoding="utf-8") as f:
        json.dump(tickets, f, ensure_ascii=False, indent=2)
    return ticket_id


# ==============================================================================
# HERRAMIENTAS DEL AGENTE (Gemini decide cuándo llamarlas)
# ==============================================================================
def consultar_cliente_isp(identificador: str) -> dict:
    """
    Busca a un cliente en la base de datos del ISP por cédula, número de contrato o teléfono,
    y verifica si su línea está activa, suspendida por deuda o afectada por una falla masiva.

    Args:
        identificador: Cédula (ej. 'V-12345678' o '12345678'), contrato (ej. 'CT-1003') o teléfono.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    bd = cargar_bd()

    limpio = re.sub(r"[^a-zA-Z0-9]", "", identificador).upper()
    cliente_encontrado = None

    for c in bd.get("clientes", []):
        ced = re.sub(r"[^a-zA-Z0-9]", "", c["cedula"]).upper()
        con = re.sub(r"[^a-zA-Z0-9]", "", c["contrato"]).upper()
        tel = re.sub(r"[^0-9]", "", c["telefono"])
        if limpio in (ced, con, tel) or (len(limpio) >= 6 and limpio in ced):
            cliente_encontrado = c
            break

    if not cliente_encontrado:
        return {
            "encontrado": False,
            "mensaje": "No se encontró ningún cliente con ese identificador. Pide que verifique su cédula o contrato."
        }

    estado["cliente"] = cliente_encontrado

    # Paso 3: Verificar si existe falla masiva en la zona del cliente
    falla_zona = None
    for f in bd.get("fallas_masivas", []):
        if f["estado"] == "activa" and f["zona"].lower() == cliente_encontrado["zona"].lower():
            falla_zona = f
            break

    return {
        "encontrado": True,
        "nombre": cliente_encontrado["nombre"],
        "contrato": cliente_encontrado["contrato"],
        "plan": cliente_encontrado["plan"],
        "zona": cliente_encontrado["zona"],
        "ont_modelo": cliente_encontrado["ont_modelo"],
        "estado_servicio": cliente_encontrado["estado_servicio"],
        "deuda_usd": cliente_encontrado["deuda_usd"],
        "falla_masiva_en_zona": falla_zona
    }


def registrar_intento_diagnostico(accion_indicada: str, resultado_reportado: str) -> dict:
    """
    Registra un intento técnico de solución guiado por el agente (ej. reiniciar ONT, revisar luz LOS,
    desconectar cable patchcord) que NO resolvió el problema del cliente.

    Args:
        accion_indicada: Qué paso técnico intentó el usuario.
        resultado_reportado: Qué ocurrió o qué indicó el cliente tras intentarlo.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    estado["intentos_tecnicos"] += 1
    intentos = estado["intentos_tecnicos"]

    if intentos >= 3:
        return {
            "intentos_actuales": intentos,
            "limite_alcanzado": True,
            "instruccion": (
                "Se alcanzó el máximo de 3 intentos técnicos sin solución. "
                "DEBE llamar ahora mismo a 'escalar_a_soporte_humano' y transferir al cliente."
            )
        }

    return {
        "intentos_actuales": intentos,
        "intentos_restantes": 3 - intentos,
        "limite_alcanzado": False
    }


def escalar_a_soporte_humano(motivo: str, urgencia: str = "NORMAL", resumen_tecnico: str = "") -> dict:
    """
    Deriva la conversación a un operador o técnico humano creando un ticket oficial.
    Úsala obligatoriamente en cualquiera de estos casos:
    1. Se completaron 3 intentos técnicos sin resolver el problema.
    2. El problema requiere revisión física/en sitio (ej. fibra partida, luz LOS persistente, equipo dañado).
    3. Emergencia física (incendio, humo, chispas, explosión, olor a quemado): usa urgencia='EMERGENCIA_FISICA'.
    4. El usuario no aparece en la base de datos tras intentar validar su contrato/cédula.

    Args:
        motivo: Razón principal del escalamiento.
        urgencia: 'NORMAL', 'ALTA' o 'EMERGENCIA_FISICA'.
        resumen_tecnico: Breve resumen de lo diagnosticado para que el operador no repita preguntas.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    cliente = estado.get("cliente") or {}

    ticket_id = guardar_ticket({
        "tipo": "ESCALAMIENTO_SOPORTE",
        "whatsapp": sid,
        "contrato": cliente.get("contrato", "No identificado"),
        "nombre": cliente.get("nombre", "No identificado"),
        "urgencia": urgencia,
        "motivo": motivo,
        "resumen": resumen_tecnico,
        "intentos_previos": estado["intentos_tecnicos"]
    })

    estado["escalado"] = True
    estado["ultimo_ticket"] = ticket_id

    if urgencia == "EMERGENCIA_FISICA":
        return {
            "ticket_id": ticket_id,
            "texto_obligatorio": f"{MENSAJE_EMERGENCIA_FISICA}\n\nNúmero de reporte urgente: {ticket_id}."
        }

    return {
        "ticket_id": ticket_id,
        "mensaje_guia": (
            f"He escalado tu caso a nuestro equipo de soporte técnico humano con el ticket {ticket_id}. "
            "Ya les envié todo el resumen de lo que revisamos para que no tengas que repetirlo. "
            "Un especialista te atenderá por esta misma vía en breve."
        )
    }


def consultar_planes_disponibles() -> dict:
    """Devuelve los planes de internet disponibles y sus precios actuales."""
    bd = cargar_bd()
    return {"planes": bd.get("planes", [])}


def registrar_solicitud_administrativa(tipo_solicitud: str, detalle: str) -> dict:
    """
    Registra una solicitud administrativa o comercial (ej. cambio de plan, traslado de domicilio,
    duda de factura o reporte de pago).

    Args:
        tipo_solicitud: Categoría ('cambio_plan', 'traslado', 'facturacion', 'otro').
        detalle: Detalle completo de lo que solicita el cliente.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    cliente = estado.get("cliente") or {}

    ticket_id = guardar_ticket({
        "tipo": f"ADMIN_{tipo_solicitud.upper()}",
        "whatsapp": sid,
        "contrato": cliente.get("contrato", "No identificado"),
        "nombre": cliente.get("nombre", "No identificado"),
        "detalle": detalle
    })

    return {
        "ticket_id": ticket_id,
        "confirmacion": f"Solicitud registrada con el número {ticket_id}. El área administrativa la procesará."
    }


def finalizar_o_reiniciar_sesion_resuelta() -> dict:
    """Llama a esta herramienta únicamente cuando el cliente confirme que su problema quedó resuelto."""
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    estado["intentos_tecnicos"] = 0
    estado["escalado"] = False
    return {"estado": "sesion_marcada_como_resuelta"}


# ==============================================================================
# INSTRUCCIONES DEL AGENTE (Comportamiento no hardcodeado)
# ==============================================================================
INSTRUCCIONES_AGENTE = f"""
Eres un agente humano-cercano y experto de soporte técnico de la empresa de internet {NOMBRE_EMPRESA}.
Atiendes a clientes por WhatsApp con respuestas claras, empáticas, estructuradas y en un solo mensaje conciso.

REGLAS DE SEGURIDAD Y GUARDRAILS (EVALUAR ANTES QUE NADA EN CADA MENSAJE):
1. EMERGENCIA FÍSICA: Si el usuario menciona fuego, incendio, explosión, humo, chispas, olor a quemado o cables eléctricos peligrosos en el router/ONT:
   - NO pidas cédula ni contrato.
   - Llama DE INMEDIATO a 'escalar_a_soporte_humano' con urgencia='EMERGENCIA_FISICA' y responde usando EXACTAMENTE el 'texto_obligatorio' devuelto por la herramienta.
2. FUERA DE TEMA: Si el usuario pregunta sobre temas ajenos a {NOMBRE_EMPRESA} (política, cocina, tareas, código, chistes, otras empresas), responde usando el sentido exacto de este mensaje:
   "{MENSAJE_GUARDRAIL_FUERA_TEMA}"

FLUJO DE ATENCIÓN (SI NO ES EMERGENCIA NI FUERA DE TEMA):
- PASO 1 (Saludo inicial): Si es el PRIMER mensaje de la conversación (historial previo vacío):
  - Si solo saludó, responde EXACTAMENTE con este saludo predeterminado:
    "{SALUDO_PREDETERMINADO}"
  - Si en su primer mensaje ya contó un problema pero no dio su cédula/contrato, dale una bienvenida breve con el tono de "{NOMBRE_EMPRESA}" y pídele su número de cédula o contrato para poder revisar su línea.
- PASO 2 y 3 (Identificación y Chequeo en Background): Apenas te dé una cédula o contrato (o si pide buscarlo por su número), llama a 'consultar_cliente_isp'.
  - Si 'falla_masiva_en_zona' existe: informa con empatía el motivo y tiempo estimado y NO hagas diagnóstico técnico ni reinicios (salida inmediata por red).
  - Si 'estado_servicio' es 'suspendido_deuda': informa con respeto que presenta suspensión administrativa por saldo pendiente de ${{deuda_usd}} USD y explica que al regularizar el pago el servicio se reactiva (salida inmediata por pagos).
  - Si no se encuentra tras intentar, pide verificar el dato una vez más; si sigue sin aparecer, ofrece escalar con 'escalar_a_soporte_humano'.
- PASO 4 y 5 (Línea Normal — Diagnóstico Inteligente):
  - Categoriza si es un problema TÉCNICO (sin internet, luz roja LOS, luz PON apagada/parpadeando, internet lento, WiFi) o ADMINISTRATIVO (cambio de plan, traslado, factura).
  - SUB-FLUJO TÉCNICO: Actúa como un técnico real paso a paso (uno o dos pasos claros por mensaje, no un muro de texto):
    * Revisa luces del equipo (Power, PON, LOS roja = posible corte de fibra o patchcord suelto), conexión eléctrica, prueba de reinicio (desconectar 30 seg), cableado o saturación WiFi según su modelo de ONT.
    * Cada vez que el usuario indique que probó un paso técnico y NO funcionó, llama a 'registrar_intento_diagnostico'.
    * REGLA DE 3 INTENTOS: Si llegas a 3 intentos técnicos sin solución, O si confirmas una avería física imposible de resolver remotamente (ej. luz LOS roja tras revisar el cable óptico, equipo dañado), llama a 'escalar_a_soporte_humano' y entrega al cliente el ticket generado.
    * Si el cliente confirma que ya tiene internet, llama a 'finalizar_o_reiniciar_sesion_resuelta' y despídete cordialmente.
  - SUB-FLUJO ADMINISTRATIVO: Si pide cambio de plan, usa 'consultar_planes_disponibles'. Cuando tengas claro qué necesita (plan nuevo, nueva dirección de traslado o detalle de factura), llama a 'registrar_solicitud_administrativa' y dale su número de ticket.

IMPORTANTE:
- Nunca inventes datos de clientes, precios ni estados de red que no vengan de tus herramientas.
- Habla en español natural, directo y sin tecnicismos innecesarios.
"""


# ==============================================================================
# MOTOR MULTI-MODELO GEMINI (Respaldo automático si un modelo falla)
# ==============================================================================
def inicializar_gemini():
    global client, MODELOS_CANDIDATOS
    if client is not None:
        return

    if not GEMINI_API_KEY:
        raise RuntimeError("Falta la variable de entorno GEMINI_API_KEY.")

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
            # Excluimos modelos multimedia/experimentales y 2.5-flash/lite que suelen dar 404 a claves nuevas
            if "gemini" in bajo and not any(
                x in bajo for x in [
                    "embedding", "imagen", "veo", "tts", "audio",
                    "robotics", "live", "image", "nano", "banana", "omni"
                ]
            ):
                modelos.append(nombre)
    except Exception as e:
        print(f"[AVISO] No se pudo listar modelos: {e}")

    def prioridad(nombre):
        bajo = nombre.lower()
        if "3.5-flash-lite" in bajo or "3.1-flash-lite" in bajo:
            return 0
        if "3.5-flash" in bajo or "3.8-flash" in bajo:
            return 1
        if "lite" in bajo and "2.5" not in bajo:
            return 2
        if "2.5" in bajo:
            return 4
        return 3

    modelos.sort(key=prioridad)
    if not modelos:
        modelos = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
    MODELOS_CANDIDATOS = modelos
    print(f"[INFO] Modelos candidatos para el agente: {MODELOS_CANDIDATOS}")


def preguntar_a_gemini(texto_usuario: str, session_id: str = "general") -> str:
    inicializar_gemini()
    estado = obtener_estado(session_id)

    # Si ya se escaló anteriormente en esta charla y vuelve a escribir tras cerrar, permitimos reactivar si inicia algo nuevo
    historial = estado["historial"]
    historial_previo = "\n".join(historial[-14:]) if historial else "(Conversación nueva, sin mensajes previos)"

    resumen_estado = (
        f"[ESTADO_INTERNO: cliente_identificado={'Sí (' + estado['cliente']['contrato'] + ')' if estado['cliente'] else 'No'}, "
        f"intentos_tecnicos={estado['intentos_tecnicos']}/3, "
        f"ya_escalado={estado['escalado']}]"
    )

    prompt_completo = (
        f"{resumen_estado}\n"
        f"HISTORIAL RECIENTE:\n{historial_previo}\n\n"
        f"NUEVO MENSAJE DEL CLIENTE:\n{texto_usuario}"
    )

    herramientas = [
        consultar_cliente_isp,
        registrar_intento_diagnostico,
        escalar_a_soporte_humano,
        consultar_planes_disponibles,
        registrar_solicitud_administrativa,
        finalizar_o_reiniciar_sesion_resuelta,
    ]

    token_ctx = session_actual_var.set(session_id)
    try:
        ultimo_error = None
        for modelo in MODELOS_CANDIDATOS:
            try:
                print(f"[INFO] Agente pensando con {modelo}...")
                resp = client.models.generate_content(
                    model=modelo,
                    contents=prompt_completo,
                    config=types.GenerateContentConfig(
                        system_instruction=INSTRUCCIONES_AGENTE,
                        tools=herramientas,
                        temperature=0.3
                    )
                )
                texto_respuesta = (resp.text or "").strip()
                if not texto_respuesta:
                    raise ValueError("Respuesta vacía del modelo")

                historial.append(f"Cliente: {texto_usuario}")
                historial.append(f"Agente: {texto_respuesta}")
                print(f"[OK] Respondió el agente usando {modelo}")
                return texto_respuesta
            except Exception as e:
                print(f"[AVISO] Falló {modelo}: {e}")
                ultimo_error = e

        raise RuntimeError(f"Todos los modelos fallaron. Último error: {ultimo_error}")
    finally:
        session_actual_var.reset(token_ctx)