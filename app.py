"""
CONAF Fire Monitor - Servidor web Flask + Waitress.

Seguridad:
  * Escucha por defecto en 127.0.0.1:5050 (configurable vía APP_HOST / APP_PORT).
  * Endpoints POST protegidos con token CSRF persistente + verificación de Origin/Referer.
  * Token de administrador opcional (INCENDIOS_ADMIN_TOKEN) si se expone fuera de localhost.
  * CSP estricta (sin scripts inline), X-Frame-Options: DENY, X-Content-Type-Options: nosniff.
  * Caché intermedio en backend cada 5 minutos (300 s) por buenas prácticas y términos de uso CONAF.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
from datetime import datetime
from urllib.parse import urlparse

from flask import Flask, Response, abort, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from conaf_client import IGM_SIDCO_MAPSERVER, REGIONES, REGION_ORDER, finite_float
from conaf_service import DATA_DIR, service
from email_alerts import EmailAlertManager

email_manager = EmailAlertManager(os.path.join(DATA_DIR, "email_subscriptions.db"))
service.on_alerts_callback = email_manager.process_alerts

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=8 * 1024,
    JSON_SORT_KEYS=False,
    TEMPLATES_AUTO_RELOAD=True,
)


def _load_or_create_csrf() -> str:
    path = os.path.join(DATA_DIR, ".csrf_token")
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                tok = f.read().strip()
            if len(tok) >= 32:
                return tok
        except OSError:
            pass
    tok = secrets.token_urlsafe(32)
    with open(path, "w", encoding="utf-8") as f:
        f.write(tok)
    return tok


CSRF_TOKEN = _load_or_create_csrf()
ADMIN_TOKEN = os.environ.get("INCENDIOS_ADMIN_TOKEN", "").strip() or None
SYNC_INTERVAL = max(60, int(os.environ.get("INCENDIOS_SYNC_INTERVAL", "300")))

REGION_PARAM = set(REGIONES) | {"all"}
ESTADO_PARAM = {"all", "activos", "combate", "trayecto", "controlados", "extinguidos"}
VALID_PERIODS = {"24h", "7d", "30d", "90d", "365d"}
VALID_LEVELS = {
    "ALL", "CRITICO", "ADVERTENCIA", "PREVENTIVA",
    "EN COMBATE", "EN TRAYECTO", "BAJO OBSERVACION", "CONTROLADO", "EXTINGUIDO",
}
FIRE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https: http:",
    "font-src 'self'",
    "connect-src 'self' https: http:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


# ----------------------------------------------------------------------------- Seguridad
@app.after_request
def security_headers(resp: Response) -> Response:
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers.pop("Server", None)
    return resp


def _same_origin() -> bool:
    origin = request.headers.get("Origin") or request.headers.get("Referer")
    if not origin:
        return False
    o = urlparse(origin)
    return o.scheme in ("http", "https") and o.netloc == request.host


def require_write_access() -> None:
    if not _same_origin():
        abort(403, description="Origen no permitido.")
    sent = request.headers.get("X-CSRF-Token", "")
    if not hmac.compare_digest(sent, CSRF_TOKEN):
        abort(403, description="Token CSRF inválido. Recarga la página.")
    if ADMIN_TOKEN:
        admin = request.headers.get("X-Admin-Token", "")
        if not hmac.compare_digest(admin, ADMIN_TOKEN):
            abort(401, description="Se requiere token de administrador.")


@app.errorhandler(HTTPException)
def http_error(e: HTTPException):
    return jsonify({"error": e.name, "mensaje": e.description}), e.code


@app.errorhandler(Exception)
def unhandled(e: Exception):
    log.exception("Error no controlado")
    return jsonify({"error": "Error interno", "mensaje": "Ocurrió un error inesperado."}), 500


# ----------------------------------------------------------------------------- Vistas y API
@app.route("/")
def index():
    regiones_ordenadas = [(code, REGIONES[code]) for code in REGION_ORDER]
    return render_template(
        "index.html",
        csrf_token=CSRF_TOKEN,
        admin_required=bool(ADMIN_TOKEN),
        regiones=regiones_ordenadas,
        igm_mapserver=IGM_SIDCO_MAPSERVER,
    )


@app.route("/api/health")
def api_health():
    return jsonify(service.health())


@app.route("/api/summary")
def api_summary():
    return jsonify(service.summary())


@app.route("/api/incendios")
def api_incendios():
    region = request.args.get("region", "all").strip()
    estado = request.args.get("estado", "all").strip().lower()
    q = request.args.get("q", "").strip()[:80]
    if region not in REGION_PARAM:
        abort(400, description="Región inválida.")
    if estado not in ESTADO_PARAM:
        abort(400, description="Filtro de estado inválido.")
    resp = jsonify(service.get_incendios(region=region, estado=estado, q=q))
    resp.headers["X-CONAF-Syncing"] = "true" if service.is_syncing() else "false"
    return resp


@app.route("/api/incendios/<fire_id>")
def api_incendio_detalle(fire_id: str):
    if not FIRE_ID_RE.match(fire_id):
        abort(400, description="ID de incendio inválido.")
    item = service.get_incendio_by_id(fire_id)
    if not item:
        abort(404, description="Incendio no encontrado.")
    return jsonify(item)


@app.route("/api/incendios/<fire_id>/ficha-pdf")
def api_incendio_ficha_pdf(fire_id: str):
    if not FIRE_ID_RE.match(fire_id):
        abort(400, description="ID de incendio inválido.")
    pdf_bytes = service.build_fire_ficha_pdf(fire_id)
    if not pdf_bytes:
        abort(404, description="No se encontró información del siniestro.")
    filename = f"ficha_siniestro_sidco_{fire_id}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/capas/<capa>")
def api_capa(capa: str):
    layer_map = {
        "firms": "firms",
        "perimetros": "perimetros",
        "boton-rojo": "boton_rojo",
        "puntos-inicio": "puntos_inicio",
    }
    if capa not in layer_map:
        abort(404, description="Capa geoespacial desconocida.")
    region = request.args.get("region", "all").strip()
    if region not in REGION_PARAM:
        abort(400, description="Región inválida.")
    return jsonify(service.get_layer(layer_map[capa], region=region))


@app.route("/api/alertas")
def api_alertas():
    return jsonify(service.get_alertas())


@app.route("/api/alertas/historial")
def api_alertas_historial():
    periodo = request.args.get("periodo", "30d").strip()
    nivel = request.args.get("nivel", "ALL").strip().upper()
    dia = request.args.get("dia", "").strip() or None
    mes = request.args.get("mes", "").strip() or None
    anio = request.args.get("anio", "").strip() or None
    region = request.args.get("region", "all").strip()
    comuna = request.args.get("comuna", "").strip()[:60] or None
    if periodo not in VALID_PERIODS:
        abort(400, description="Periodo inválido.")
    if nivel not in VALID_LEVELS:
        abort(400, description="Estado/Nivel inválido.")
    if region not in REGION_PARAM:
        abort(400, description="Región inválida.")
    return jsonify(service.get_alerts_history(
        periodo=periodo,
        nivel=None if nivel == "ALL" else nivel,
        dia=dia,
        mes=mes,
        anio=anio,
        region=region,
        comuna=comuna,
    ))


@app.route("/api/alertas/historial/export")
def api_alertas_historial_export():
    periodo = request.args.get("periodo", "30d").strip()
    nivel = request.args.get("nivel", "ALL").strip().upper()
    dia = request.args.get("dia", "").strip() or None
    mes = request.args.get("mes", "").strip() or None
    anio = request.args.get("anio", "").strip() or None
    region = request.args.get("region", "all").strip()
    comuna = request.args.get("comuna", "").strip()[:60] or None
    if periodo not in VALID_PERIODS or nivel not in VALID_LEVELS or region not in REGION_PARAM:
        abort(400, description="Parámetros de exportación inválidos.")
    xlsx_bytes = service.export_alerts_history_xlsx(
        periodo=periodo,
        nivel=None if nivel == "ALL" else nivel,
        dia=dia,
        mes=mes,
        anio=anio,
        region=region,
        comuna=comuna,
    )
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_historial_alertas_{periodo}_{stamp}.xlsx"
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/export/incendios")
def api_export_incendios():
    region = request.args.get("region", "all").strip()
    estado = request.args.get("estado", "all").strip().lower()
    if region not in REGION_PARAM or estado not in ESTADO_PARAM:
        abort(400, description="Parámetros de exportación inválidos.")
    xlsx_bytes = service.export_incendios_xlsx(region=region, estado=estado)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_incendios_{region}_{estado}_{stamp}.xlsx"
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/export/sidco")
def api_export_sidco():
    tab = request.args.get("tab", "dia").strip().lower()
    if tab not in ("dia", "acum", "mag"):
        abort(400, description="Segmentador SIDCO inválido.")
    xlsx_bytes = service.export_sidco_xlsx(tab=tab)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_sidco_{tab}_{stamp}.xlsx"
    return Response(
        xlsx_bytes,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/sync", methods=["POST"])
def api_sync():
    require_write_access()
    ok, msg = service.request_manual_sync()
    return jsonify({"status": "ok" if ok else "rechazado", "mensaje": msg}), (202 if ok else 429)


@app.route("/api/umbrales", methods=["GET"])
def api_get_umbrales():
    return jsonify(service.get_umbrales())


@app.route("/api/umbrales", methods=["POST"])
def api_post_umbrales():
    require_write_access()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, description="Se esperaba un cuerpo JSON.")
    region = str(data.get("region", "")).strip()
    if region not in REGIONES:
        abort(400, description="Región inválida.")
    ha_adv = finite_float(data.get("ha_advertencia"))
    ha_crit = finite_float(data.get("ha_critico"))
    if (ha_adv is not None and ha_adv < 0) or (ha_crit is not None and ha_crit < 0):
        abort(400, description="Los umbrales en hectáreas deben ser >= 0.")
    if ha_adv is not None and ha_crit is not None and ha_adv >= ha_crit:
        abort(400, description="El umbral de advertencia debe ser menor que el crítico.")
    regla = service.update_umbral(region, ha_adv, ha_crit)
    return jsonify({"status": "ok", "regla": regla})


@app.route("/api/suscripciones", methods=["POST"])
def api_create_subscription():
    require_write_access()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, description="Cuerpo JSON inválido.")
    email = str(data.get("email", "")).strip()
    raw_regions = data.get("regions") or ["all"]
    raw_levels = data.get("levels") or ["CRITICO", "ADVERTENCIA"]
    if not isinstance(raw_regions, list) or not isinstance(raw_levels, list):
        abort(400, description="Formato de regiones o niveles inválido.")
    regions = [str(r).strip() for r in raw_regions if str(r).strip() in REGION_PARAM]
    ok, msg, pending = email_manager.subscribe(email, regions or ["all"], raw_levels, base_url=request.host_url)
    if not ok:
        abort(400, description=msg)
    return jsonify({"status": "ok", "mensaje": msg, "pendiente_confirmacion": pending})


@app.route("/api/suscripciones/estado")
def api_subscription_status():
    email = request.args.get("email", "").strip()
    return jsonify(email_manager.get_subscription(email))


@app.route("/api/suscripciones/pausar", methods=["POST"])
def api_pause_subscription():
    require_write_access()
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip()
    paused = bool(data.get("paused", True))
    ok, msg = email_manager.set_paused(email, paused)
    if not ok:
        abort(400, description=msg)
    return jsonify({"status": "ok", "mensaje": msg, "paused": paused})


@app.route("/api/suscripciones/desactivar", methods=["POST"])
def api_deactivate_subscription():
    require_write_access()
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip()
    ok, msg = email_manager.deactivate(email)
    if not ok:
        abort(400, description=msg)
    return jsonify({"status": "ok", "mensaje": msg})


@app.route("/api/suscripciones/confirmar")
def api_confirm_subscription():
    token = request.args.get("token", "").strip()
    ok, msg = email_manager.confirm_token(token)
    return Response(
        f"<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:40px;text-align:center'>"
        f"<h2>{'Suscripción confirmada' if ok else 'Aviso'}</h2><p>{msg}</p>"
        f"<p><a href='/' style='color:#f97316'>Volver a CONAF Fire Monitor</a></p></body></html>",
        status=200 if ok else 400,
        mimetype="text/html",
    )


@app.route("/api/suscripciones/baja")
def api_unsubscribe_subscription():
    token = request.args.get("token", "").strip()
    ok, msg = email_manager.unsubscribe_token(token)
    return Response(
        f"<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:40px;text-align:center'>"
        f"<h2>{'Suscripción cancelada' if ok else 'Aviso'}</h2><p>{msg}</p>"
        f"<p><a href='/' style='color:#f97316'>Volver a CONAF Fire Monitor</a></p></body></html>",
        status=200 if ok else 400,
        mimetype="text/html",
    )


# ----------------------------------------------------------------------------- Arranque
def main() -> None:
    host = os.environ.get("APP_HOST", "127.0.0.1")
    port = int(os.environ.get("APP_PORT", "5050"))
    if host not in ("127.0.0.1", "localhost") and not ADMIN_TOKEN:
        log.warning(
            "El servidor se expone en %s SIN INCENDIOS_ADMIN_TOKEN. Define la variable para proteger /api/sync.",
            host,
        )
    service.start_scheduler(SYNC_INTERVAL)
    log.info("CONAF Fire Monitor en http://%s:%d (caché/sincronización cada %d s)", host, port, SYNC_INTERVAL)
    try:
        from waitress import serve
        serve(app, host=host, port=port, threads=8, ident=None)
    except ImportError:
        log.warning("waitress no instalado; usando servidor Flask de desarrollo.")
        app.run(host=host, port=port, debug=False)


if __name__ == "__main__":
    main()
