from google import genai
from google.genai import types
from contextvars import ContextVar
import os
import json
import re

from dotenv import load_dotenv
load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUTA_BD = os.path.join(BASE_DIR, "base_datos_isp.json")
RUTA_TICKETS = os.path.join(BASE_DIR, "tickets_soporte.json")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
NOMBRE_EMPRESA = os.getenv("NOMBRE_EMPRESA", "FlashNet")
NOMBRE_AGENTE = "Flashito"

SALUDO_PREDETERMINADO = (
    f"¡Hola! Soy {NOMBRE_AGENTE}, el asistente virtual de soporte técnico de {NOMBRE_EMPRESA}. ⚡ "
    "Para revisar tu servicio y ayudarte lo antes posible, por favor indícame tu "
    "número de cédula o número de contrato (ejemplo: V-12345678 o CT-1003)."
)

DESPEDIDA_PREDETERMINADA = (
    f"¡Ha sido un gusto atenderte! Gracias por comunicarte con {NOMBRE_EMPRESA}. "
    "Daremos por finalizada esta conversación. Si necesitas ayuda nuevamente, "
    "solo vuelve a escribirnos. ¡Que tengas un excelente día!"
)

DESPEDIDA_INACTIVIDAD = (
    f"Notamos que no has podido responder en los últimos minutos, así que en {NOMBRE_EMPRESA} "
    "cerraremos esta conversación por ahora. Si sigues necesitando ayuda, "
    "escríbenos cuando gustes. ¡Hasta pronto!"
)

MENSAJE_EMERGENCIA_FISICA = (
    "⚠️ ALERTA DE SEGURIDAD: Por favor, aléjate del equipo de inmediato y NO lo toques. "
    "Si puedes hacerlo sin riesgo, baja el breker/interruptor eléctrico principal de esa zona "
    "y mantén ventilado el espacio. No intentes apagar equipos eléctricos con agua. "
    "Acabo de generar un reporte de EMERGENCIA CRÍTICA para que un técnico humano te contacte de inmediato."
)

MENSAJE_GUARDRAIL_FUERA_TEMA = (
    f"Soy {NOMBRE_AGENTE}, el asistente virtual exclusivo de soporte y atención al cliente de {NOMBRE_EMPRESA}. "
    "Solo puedo ayudarte con fallas de internet, conexión, planes, facturación o traslados de nuestro servicio."
)

session_actual_var: ContextVar[str] = ContextVar("session_actual", default="general")
turno_control_var: ContextVar[dict] = ContextVar("turno_control", default={})

estado_usuarios = {}
client = None
MODELOS_CANDIDATOS = []


def obtener_estado(session_id: str) -> dict:
    return estado_usuarios.setdefault(session_id, {
        "historial": [],
        "cliente": None,
        "cambio_pendiente": None,
        "intentos_tecnicos": 0,
        "escalado": False,
        "ultimo_ticket": None,
        "tokens_acumulados": 0
    })


def cerrar_sesion_por_inactividad(session_id: str) -> bool:
    if session_id in estado_usuarios:
        estado_usuarios.pop(session_id, None)
        return True
    return False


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


def _normalizar(texto: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "", texto).upper()


def _es_mismo_cliente(cliente: dict, identificador: str) -> bool:
    limpio = _normalizar(identificador)
    ced = _normalizar(cliente["cedula"])
    con = _normalizar(cliente["contrato"])
    tel = re.sub(r"[^0-9]", "", cliente["telefono"])
    return limpio in (ced, con, tel) or (len(limpio) >= 6 and limpio in ced)


def consultar_cliente_isp(identificador: str) -> dict:
    """
    Busca a un cliente en la base de datos por cédula, contrato o teléfono.
    Si ya hay un cliente fijado en esta conversación y el usuario ingresa un identificador
    DIFERENTE, bloquea el cambio automático y pide confirmación para cerrar la charla actual.

    Args:
        identificador: Cédula, número de contrato o teléfono ingresado por el usuario.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    bd = cargar_bd()

    if estado["cliente"] is not None:
        if _es_mismo_cliente(estado["cliente"], identificador):
            cliente_encontrado = estado["cliente"]
        else:
            estado["cambio_pendiente"] = identificador
            return {
                "requiere_confirmacion_cambio": True,
                "contrato_actual": estado["cliente"]["contrato"],
                "nombre_actual": estado["cliente"]["nombre"],
                "nuevo_identificador": identificador,
                "instruccion": (
                    "Ya existe una conversación activa con este contrato. NO consultes el nuevo número todavía. "
                    "Pregunta al usuario si desea cerrar esta conversación y abrir una nueva para atender ese otro identificador."
                )
            }
    else:
        cliente_encontrado = None
        for c in bd.get("clientes", []):
            if _es_mismo_cliente(c, identificador):
                cliente_encontrado = c
                break

        if not cliente_encontrado:
            return {
                "encontrado": False,
                "mensaje": "No se encontró ningún cliente con ese identificador. Pide verificar la cédula o contrato."
            }
        estado["cliente"] = cliente_encontrado

    falla_zona = None
    for f in bd.get("fallas_masivas", []):
        if f["estado"] == "activa" and f["zona"].lower() == cliente_encontrado["zona"].lower():
            falla_zona = f
            break

    resultado = {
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

    if falla_zona:
        resultado["instruccion_obligatoria"] = (
            "Hay una falla masiva activa en su zona. Informa el motivo y tiempo estimado "
            "sin dar pasos técnicos, y TERMINA tu respuesta preguntando exactamente: "
            "'¿Eso es todo o hay algo más en lo que te pueda ayudar?'"
        )

    return resultado


def confirmar_cambio_de_cliente() -> dict:
    """
    Cierra la conversación actual y envía la despedida seguida de un nuevo saludo de bienvenida
    (con la imagen de Flashito) cuando el usuario confirma que desea cambiar de contrato o cédula.
    """
    ctrl = turno_control_var.get()
    ctrl["cerrar_sesion"] = True
    ctrl["mensajes_finales"] = [
        {"texto": DESPEDIDA_PREDETERMINADA, "con_imagen": False},
        {"texto": SALUDO_PREDETERMINADO, "con_imagen": True},
    ]
    return {"accion_ejecutada": "sesion_reiniciada_para_nuevo_usuario"}


def cancelar_cambio_de_cliente() -> dict:
    """Cancela la solicitud de cambio si el usuario decide continuar con el contrato actual."""
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    estado["cambio_pendiente"] = None
    return {"accion": "continuar_con_cliente_actual"}


def consultar_info_empresa() -> dict:
    """
    Devuelve la información oficial de la empresa (métodos de pago, página web, horarios).
    Úsala SIEMPRE que el cliente pregunte cómo pagar, página web o horarios.
    """
    bd = cargar_bd()
    return bd.get("info_empresa", {})


def consultar_planes_disponibles() -> dict:
    """Devuelve los planes de internet disponibles y sus precios oficiales."""
    bd = cargar_bd()
    return {"planes": bd.get("planes", [])}


def registrar_intento_diagnostico(accion_indicada: str, resultado_reportado: str) -> dict:
    """
    Registra un intento técnico guiado por el agente que NO resolvió el problema.

    Args:
        accion_indicada: Qué paso técnico realizó el usuario.
        resultado_reportado: Qué ocurrió después de hacerlo.
    """
    sid = session_actual_var.get()
    estado = obtener_estado(sid)
    estado["intentos_tecnicos"] += 1
    intentos = estado["intentos_tecnicos"]

    if intentos >= 3:
        return {
            "intentos_actuales": intentos,
            "limite_alcanzado": True,
            "instruccion": "Se alcanzó el máximo de 3 intentos. Llama ahora mismo a 'escalar_a_soporte_humano'."
        }
    return {"intentos_actuales": intentos, "intentos_restantes": 3 - intentos, "limite_alcanzado": False}


def escalar_a_soporte_humano(motivo: str, urgencia: str = "NORMAL", resumen_tecnico: str = "") -> dict:
    """
    Deriva la conversación a un operador o técnico humano creando un ticket oficial.

    Args:
        motivo: Razón del escalamiento.
        urgencia: 'NORMAL', 'ALTA' o 'EMERGENCIA_FISICA'.
        resumen_tecnico: Resumen breve de lo diagnosticado.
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
            "Ya les envié el resumen de lo revisado para que no tengas que repetirlo. "
            "Un especialista te atenderá por esta misma vía en breve. ¿Eso es todo o hay algo más en lo que te pueda ayudar?"
        )
    }


def registrar_solicitud_administrativa(tipo_solicitud: str, detalle: str) -> dict:
    """
    Registra una solicitud administrativa o comercial (cambio de plan, traslado, facturación).

    Args:
        tipo_solicitud: 'cambio_plan', 'traslado', 'facturacion', 'otro'.
        detalle: Detalle completo de lo solicitado.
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
        "confirmacion": (
            f"Solicitud registrada con el número {ticket_id}. El área administrativa la procesará. "
            "¿Eso es todo o hay algo más en lo que te pueda ayudar?"
        )
    }


def cerrar_conversacion_con_despedida(motivo_cierre: str) -> dict:
    """
    Cierra oficialmente la conversación actual y envía la despedida predeterminada.
    Úsala OBLIGATORIAMENTE cuando:
    1. El usuario confirme que su problema quedó resuelto (ej. 'ya tengo internet', 'ya funcionó').
    2. El usuario indique que ya no necesita más ayuda (ej. 'eso es todo', 'no gracias', 'no', 'listo', 'chao').

    Args:
        motivo_cierre: 'solucionado' o 'usuario_finalizo'.
    """
    ctrl = turno_control_var.get()
    ctrl["cerrar_sesion"] = True
    ctrl["mensajes_finales"] = [{"texto": DESPEDIDA_PREDETERMINADA, "con_imagen": False}]
    return {"accion_ejecutada": "conversacion_cerrada", "motivo": motivo_cierre}


INSTRUCCIONES_AGENTE = f"""
Eres {NOMBRE_AGENTE}, el asistente virtual oficial de soporte técnico y atención al cliente de la empresa de internet {NOMBRE_EMPRESA}.
Respondes por WhatsApp de forma natural, clara, breve y en un solo mensaje por turno.

REGLA CRÍTICA ANTI-ALUCINACIÓN (CERO DATOS INVENTADOS):
- TIENES TERMINANTEMENTE PROHIBIDO inventar o suponer páginas web, URLs, correos, teléfonos, cuentas bancarias, Pago Móvil, precios, velocidades o procedimientos que NO estén literalmente devueltos por una herramienta.
- Si el cliente pregunta por métodos de pago, página web u horarios, llama SIEMPRE a 'consultar_info_empresa' y responde ÚNICAMENTE con lo que devuelva esa herramienta.

REGLAS DE SEGURIDAD Y GUARDRAILS (EVALUAR ANTES QUE NADA):
1. EMERGENCIA FÍSICA (fuego, incendio, explosión, humo, chispas, olor a quemado, cable eléctrico):
   - NO pidas cédula ni contrato. Llama de inmediato a 'escalar_a_soporte_humano' con urgencia='EMERGENCIA_FISICA' y responde con el 'texto_obligatorio'.
2. FUERA DE TEMA (política, recetas, tareas, código, chistes, otras empresas):
   - Responde con el sentido exacto de: "{MENSAJE_GUARDRAIL_FUERA_TEMA}"

FLUJO DE ATENCIÓN:
- PASO 1 (Saludo inicial): Si es el PRIMER mensaje del historial:
  - Si es un saludo simple, responde EXACTAMENTE: "{SALUDO_PREDETERMINADO}"
  - Si ya contó un problema sin dar cédula o contrato, preséntate obligatoriamente diciendo tu nombre ({NOMBRE_AGENTE}) y el de la empresa ({NOMBRE_EMPRESA}), dale la bienvenida y pídele su número de cédula o contrato.
- PASO 2 y 3 (Identificación y Chequeo):
  - Cuando dé un identificador, llama a 'consultar_cliente_isp'.
  - BLOQUEO DE IDENTIDAD: Si 'consultar_cliente_isp' devuelve 'requiere_confirmacion_cambio=True', NO cambies de usuario; pregunta si desea cerrar la conversación actual y abrir una nueva para atender ese otro identificador.
    * Si responde SÍ: llama a 'confirmar_cambio_de_cliente'.
    * Si responde NO: llama a 'cancelar_cambio_de_cliente'.
  - Si hay 'falla_masiva_en_zona': informa el motivo y tiempo estimado sin pedir reinicios técnicos, y TERMINA SIEMPRE preguntando: "¿Eso es todo o hay algo más en lo que te pueda ayudar?"
  - Si 'estado_servicio' es 'suspendido_deuda': informa el monto exacto de deuda sin inventar métodos de pago y pregunta si hay algo más en lo que puedas ayudar.
- PASO 4 y 5 (Línea normal):
  - SUB-FLUJO TÉCNICO: Guía pasos claros (uno o dos por mensaje). Si un paso no funcionó, llama a 'registrar_intento_diagnostico'. Si llega a 3 intentos o requiere técnico físico (ej. luz LOS roja persistente), llama a 'escalar_a_soporte_humano'.
  - SUB-FLUJO ADMINISTRATIVO: Usa 'consultar_planes_disponibles' o 'consultar_info_empresa' y registra con 'registrar_solicitud_administrativa'.
- CIERRE Y DESPEDIDA (OBLIGATORIO):
  - Si el cliente confirma que ya le funciona el internet, o responde "eso es todo", "no gracias", "no", "listo, gracias" o "chao", DEBES llamar OBLIGATORIAMENTE a 'cerrar_conversacion_con_despedida'. Nunca te despidas solo con texto sin llamar a esa herramienta.
"""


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
        if "3.5-flash-lite" in bajo:
            return 0
        if "3.5-flash" in bajo or "3.8-flash" in bajo:
            return 1
        if "3.1-flash-lite" in bajo:
            return 2
        if "lite" in bajo and "2.5" not in bajo:
            return 3
        if "2.5" in bajo:
            return 5
        return 4

    modelos.sort(key=prioridad)
    if not modelos:
        modelos = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.1-flash-lite"]
    MODELOS_CANDIDATOS = modelos
    print(f"[INFO] Modelos candidatos: {MODELOS_CANDIDATOS}")


def preguntar_a_gemini(texto_usuario: str, session_id: str = "general") -> dict:
    inicializar_gemini()
    estado = obtener_estado(session_id)

    historial = estado["historial"]
    es_primer_mensaje = (len(historial) == 0)
    historial_previo = "\n".join(historial[-14:]) if historial else "(Conversación nueva, sin mensajes previos)"

    resumen_estado = (
        f"[ESTADO_INTERNO: cliente_bloqueado={'Sí (' + estado['cliente']['contrato'] + ' - ' + estado['cliente']['nombre'] + ')' if estado['cliente'] else 'No'}, "
        f"cambio_pendiente={estado['cambio_pendiente'] or 'Ninguno'}, "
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
        confirmar_cambio_de_cliente,
        cancelar_cambio_de_cliente,
        consultar_info_empresa,
        consultar_planes_disponibles,
        registrar_intento_diagnostico,
        escalar_a_soporte_humano,
        registrar_solicitud_administrativa,
        cerrar_conversacion_con_despedida,
    ]

    ctrl = {"cerrar_sesion": False, "mensajes_finales": None}
    token_sid = session_actual_var.set(session_id)
    token_ctrl = turno_control_var.set(ctrl)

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
                        temperature=0.1
                    )
                )

                uso = getattr(resp, "usage_metadata", None)
                if uso:
                    t_entrada = getattr(uso, "prompt_token_count", 0) or 0
                    t_salida = getattr(uso, "candidates_token_count", 0) or 0
                    t_total = getattr(uso, "total_token_count", 0) or 0
                    estado["tokens_acumulados"] += t_total
                    print(
                        f"[TOKENS] Modelo: {modelo} | Entrada (lo que leyó): {t_entrada} | "
                        f"Salida (lo que respondió): {t_salida} | Total turno: {t_total} | "
                        f"Acumulado charla: {estado['tokens_acumulados']}"
                    )

                if ctrl["cerrar_sesion"] and ctrl["mensajes_finales"]:
                    estado_usuarios.pop(session_id, None)
                    print(f"[OK] Sesión cerrada limpiamente para {session_id} ({modelo})")
                    return {"mensajes": ctrl["mensajes_finales"], "sesion_cerrada": True}

                texto_respuesta = (resp.text or "").strip()
                if not texto_respuesta:
                    raise ValueError("Respuesta vacía del modelo")

                historial.append(f"Cliente: {texto_usuario}")
                historial.append(f"Agente: {texto_respuesta}")
                print(f"[OK] Respondió el agente usando {modelo}")
                return {
                    "mensajes": [{"texto": texto_respuesta, "con_imagen": es_primer_mensaje}],
                    "sesion_cerrada": False
                }
            except Exception as e:
                print(f"[AVISO] Falló {modelo}: {e}")
                ultimo_error = e

        raise RuntimeError(f"Todos los modelos fallaron. Último error: {ultimo_error}")
    finally:
        session_actual_var.reset(token_sid)
        turno_control_var.reset(token_ctrl)