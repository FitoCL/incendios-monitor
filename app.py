"""
CONAF Fire Monitor - Servidor web ASGI asíncrono (FastAPI + Uvicorn).

Seguridad:
  * Escucha por defecto en 127.0.0.1:5050 (configurable vía APP_HOST / APP_PORT).
  * Endpoints POST protegidos con token CSRF persistente + verificación de Origin/Referer.
  * Token de administrador opcional (INCENDIOS_ADMIN_TOKEN) si se expone fuera de localhost.
  * CSP estricta (sin scripts inline), X-Frame-Options: DENY, X-Content-Type-Options: nosniff.
  * Validación tipada con Pydantic y límite de tamaño de petición (8 KB).
  * Caché intermedio en backend cada 5 minutos (300 s) por buenas prácticas y términos de uso CONAF.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from conaf_client import IGM_SIDCO_MAPSERVER, REGIONES, REGION_ORDER, finite_float
from conaf_service import DATA_DIR, service
from email_alerts import EmailAlertManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
email_manager = EmailAlertManager(os.path.join(DATA_DIR, "email_subscriptions.db"))
service.on_alerts_callback = email_manager.process_alerts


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
MAX_BODY_BYTES = 8 * 1024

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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    service.start_scheduler(SYNC_INTERVAL)
    yield


app = FastAPI(title="CONAF Fire Monitor", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")

templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


def _flask_compat_url_for(endpoint: str, **values: Any) -> str:
    if endpoint == "static":
        filename = str(values.pop("filename", "")).lstrip("/")
        v = values.pop("v", None)
        return f"/static/{filename}?v={v}" if v is not None else f"/static/{filename}"
    return "/"


templates.env.globals["url_for"] = _flask_compat_url_for


# ----------------------------------------------------------------------------- Seguridad y Middlewares
@app.middleware("http")
async def security_and_size_middleware(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > MAX_BODY_BYTES:
            return JSONResponse({"error": "Payload Too Large", "mensaje": "Cuerpo excede 8 KB."}, status_code=413)
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    return JSONResponse({"error": "Error", "mensaje": exc.detail}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    log.exception("Error no controlado: %s", exc)
    return JSONResponse({"error": "Error interno", "mensaje": "Ocurrió un error inesperado."}, status_code=500)


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return False
    o = urlparse(origin)
    host_hdr = request.headers.get("host", "")
    return o.scheme in ("http", "https") and o.netloc == host_hdr


def require_write_access(request: Request) -> None:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="Origen no permitido.")
    sent = request.headers.get("x-csrf-token", "")
    if not hmac.compare_digest(sent, CSRF_TOKEN):
        raise HTTPException(status_code=403, detail="Token CSRF inválido. Recarga la página.")
    if ADMIN_TOKEN:
        admin = request.headers.get("x-admin-token", "")
        if not hmac.compare_digest(admin, ADMIN_TOKEN):
            raise HTTPException(status_code=401, detail="Se requiere token de administrador.")


# ----------------------------------------------------------------------------- Modelos Pydantic
class UmbralPayload(BaseModel):
    region: str
    ha_advertencia: float | None = None
    ha_critico: float | None = None


class SubscriptionPayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    regions: list[str] = Field(default_factory=lambda: ["all"])
    levels: list[str] = Field(default_factory=lambda: ["CRITICO", "ADVERTENCIA"])


class PausePayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)
    paused: bool = True


class DeactivatePayload(BaseModel):
    email: str = Field(..., min_length=3, max_length=120)


class FirmsKeyPayload(BaseModel):
    map_key: str = Field(..., min_length=16, max_length=64)


# ----------------------------------------------------------------------------- Vistas y API
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    regiones_ordenadas = [(code, REGIONES[code]) for code in REGION_ORDER]
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "csrf_token": CSRF_TOKEN,
            "admin_required": bool(ADMIN_TOKEN),
            "regiones": regiones_ordenadas,
            "igm_mapserver": IGM_SIDCO_MAPSERVER,
        },
    )


@app.get("/api/health")
async def api_health():
    return service.health()


@app.get("/api/summary")
async def api_summary():
    return service.summary()


@app.get("/api/incendios")
async def api_incendios(
    region: str = Query("all"),
    estado: str = Query("all"),
    q: str = Query("", max_length=80),
):
    reg = region.strip()
    est = estado.strip().lower()
    if reg not in REGION_PARAM:
        raise HTTPException(status_code=400, detail="Región inválida.")
    if est not in ESTADO_PARAM:
        raise HTTPException(status_code=400, detail="Filtro de estado inválido.")
    data = service.get_incendios(region=reg, estado=est, q=q.strip())
    return JSONResponse(
        content=data,
        headers={"X-CONAF-Syncing": "true" if service.is_syncing() else "false"},
    )


@app.get("/api/incendios/{fire_id}")
async def api_incendio_detalle(fire_id: str):
    if not FIRE_ID_RE.match(fire_id):
        raise HTTPException(status_code=400, detail="ID de incendio inválido.")
    item = service.get_incendio_by_id(fire_id)
    if not item:
        raise HTTPException(status_code=404, detail="Incendio no encontrado.")
    return item


@app.get("/api/incendios/{fire_id}/ficha-pdf")
async def api_incendio_ficha_pdf(fire_id: str):
    if not FIRE_ID_RE.match(fire_id):
        raise HTTPException(status_code=400, detail="ID de incendio inválido.")
    pdf_bytes = service.build_fire_ficha_pdf(fire_id)
    if not pdf_bytes:
        raise HTTPException(status_code=404, detail="No se encontró información del siniestro.")
    filename = f"ficha_siniestro_sidco_{fire_id}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/capas/{capa}")
async def api_capa(capa: str, region: str = Query("all")):
    layer_map = {
        "firms": "firms",
        "perimetros": "perimetros",
        "boton-rojo": "boton_rojo",
        "puntos-inicio": "puntos_inicio",
    }
    if capa not in layer_map:
        raise HTTPException(status_code=404, detail="Capa geoespacial desconocida.")
    reg = region.strip()
    if reg not in REGION_PARAM:
        raise HTTPException(status_code=400, detail="Región inválida.")
    return service.get_layer(layer_map[capa], region=reg)


@app.get("/api/alertas")
async def api_alertas():
    return service.get_alertas()


@app.get("/api/alertas/historial")
async def api_alertas_historial(
    periodo: str = Query("30d"),
    nivel: str = Query("ALL"),
    dia: str = Query(""),
    mes: str = Query(""),
    anio: str = Query(""),
    region: str = Query("all"),
    comuna: str = Query("", max_length=60),
):
    per = periodo.strip()
    niv = nivel.strip().upper()
    reg = region.strip()
    if per not in VALID_PERIODS:
        raise HTTPException(status_code=400, detail="Periodo inválido.")
    if niv not in VALID_LEVELS:
        raise HTTPException(status_code=400, detail="Estado/Nivel inválido.")
    if reg not in REGION_PARAM:
        raise HTTPException(status_code=400, detail="Región inválida.")
    return service.get_alerts_history(
        periodo=per,
        nivel=None if niv == "ALL" else niv,
        dia=dia.strip() or None,
        mes=mes.strip() or None,
        anio=anio.strip() or None,
        region=reg,
        comuna=comuna.strip() or None,
    )


@app.get("/api/alertas/historial/export")
async def api_alertas_historial_export(
    periodo: str = Query("30d"),
    nivel: str = Query("ALL"),
    dia: str = Query(""),
    mes: str = Query(""),
    anio: str = Query(""),
    region: str = Query("all"),
    comuna: str = Query("", max_length=60),
):
    per = periodo.strip()
    niv = nivel.strip().upper()
    reg = region.strip()
    if per not in VALID_PERIODS or niv not in VALID_LEVELS or reg not in REGION_PARAM:
        raise HTTPException(status_code=400, detail="Parámetros de exportación inválidos.")
    xlsx_bytes = service.export_alerts_history_xlsx(
        periodo=per,
        nivel=None if niv == "ALL" else niv,
        dia=dia.strip() or None,
        mes=mes.strip() or None,
        anio=anio.strip() or None,
        region=reg,
        comuna=comuna.strip() or None,
    )
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_historial_alertas_{per}_{stamp}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/incendios")
async def api_export_incendios(region: str = Query("all"), estado: str = Query("all")):
    reg = region.strip()
    est = estado.strip().lower()
    if reg not in REGION_PARAM or est not in ESTADO_PARAM:
        raise HTTPException(status_code=400, detail="Parámetros de exportación inválidos.")
    xlsx_bytes = service.export_incendios_xlsx(region=reg, estado=est)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_incendios_{reg}_{est}_{stamp}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/sidco")
async def api_export_sidco(tab: str = Query("dia")):
    t = tab.strip().lower()
    if t not in ("dia", "acum", "mag"):
        raise HTTPException(status_code=400, detail="Segmentador SIDCO inválido.")
    xlsx_bytes = service.export_sidco_xlsx(tab=t)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    filename = f"conaf_sidco_{t}_{stamp}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/sync", dependencies=[Depends(require_write_access)])
async def api_sync():
    ok, msg = service.request_manual_sync()
    return JSONResponse(
        content={"status": "ok" if ok else "rechazado", "mensaje": msg},
        status_code=202 if ok else 429,
    )


@app.post("/api/config/firms-key", dependencies=[Depends(require_write_access)])
async def api_set_firms_key(payload: FirmsKeyPayload):
    key = payload.map_key.strip()
    if not re.match(r"^[A-Za-z0-9_-]{16,64}$", key):
        raise HTTPException(status_code=400, detail="Formato de MAP_KEY inválido.")
    os.makedirs(DATA_DIR, exist_ok=True)
    key_path = os.path.join(DATA_DIR, ".firms_key")
    with open(key_path, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    ok, msg = service.request_manual_sync()
    return {"status": "ok", "mensaje": "MAP_KEY NASA FIRMS guardada. Sincronizando focos en tiempo real...", "sync": ok}


@app.get("/api/umbrales")
async def api_get_umbrales():
    return service.get_umbrales()


@app.post("/api/umbrales", dependencies=[Depends(require_write_access)])
async def api_post_umbrales(payload: UmbralPayload):
    region = payload.region.strip()
    if region not in REGIONES:
        raise HTTPException(status_code=400, detail="Región inválida.")
    ha_adv = finite_float(payload.ha_advertencia)
    ha_crit = finite_float(payload.ha_critico)
    if (ha_adv is not None and ha_adv < 0) or (ha_crit is not None and ha_crit < 0):
        raise HTTPException(status_code=400, detail="Los umbrales en hectáreas deben ser >= 0.")
    if ha_adv is not None and ha_crit is not None and ha_adv >= ha_crit:
        raise HTTPException(status_code=400, detail="El umbral de advertencia debe ser menor que el crítico.")
    regla = service.update_umbral(region, ha_adv, ha_crit)
    return {"status": "ok", "regla": regla}


@app.post("/api/suscripciones", dependencies=[Depends(require_write_access)])
async def api_create_subscription(payload: SubscriptionPayload, request: Request):
    regions = [str(r).strip() for r in payload.regions if str(r).strip() in REGION_PARAM]
    ok, msg, pending = email_manager.subscribe(
        payload.email, regions or ["all"], payload.levels, base_url=str(request.base_url)
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg, "pendiente_confirmacion": pending}


@app.get("/api/suscripciones/estado")
async def api_subscription_status(email: str = Query("")):
    return email_manager.get_subscription(email.strip())


@app.post("/api/suscripciones/pausar", dependencies=[Depends(require_write_access)])
async def api_pause_subscription(payload: PausePayload):
    ok, msg = email_manager.set_paused(payload.email, payload.paused)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg, "paused": payload.paused}


@app.post("/api/suscripciones/desactivar", dependencies=[Depends(require_write_access)])
async def api_deactivate_subscription(payload: DeactivatePayload):
    ok, msg = email_manager.deactivate(payload.email)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "mensaje": msg}


@app.get("/api/suscripciones/confirmar", response_class=HTMLResponse)
async def api_confirm_subscription(token: str = Query("")):
    ok, msg = email_manager.confirm_token(token.strip())
    html_out = (
        f"<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:40px;text-align:center'>"
        f"<h2>{'Suscripción confirmada' if ok else 'Aviso'}</h2><p>{msg}</p>"
        f"<p><a href='/' style='color:#f97316'>Volver a CONAF Fire Monitor</a></p></body></html>"
    )
    return HTMLResponse(content=html_out, status_code=200 if ok else 400)


@app.get("/api/suscripciones/baja", response_class=HTMLResponse)
async def api_unsubscribe_subscription(token: str = Query("")):
    ok, msg = email_manager.unsubscribe_token(token.strip())
    html_out = (
        f"<!doctype html><html lang='es'><body style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:40px;text-align:center'>"
        f"<h2>{'Suscripción cancelada' if ok else 'Aviso'}</h2><p>{msg}</p>"
        f"<p><a href='/' style='color:#f97316'>Volver a CONAF Fire Monitor</a></p></body></html>"
    )
    return HTMLResponse(content=html_out, status_code=200 if ok else 400)


# ----------------------------------------------------------------------------- Arranque
def main() -> None:
    host = os.environ.get("APP_HOST", "127.0.0.1")
    port = int(os.environ.get("APP_PORT", "5050"))
    if host not in ("127.0.0.1", "localhost") and not ADMIN_TOKEN:
        log.warning(
            "El servidor se expone en %s SIN INCENDIOS_ADMIN_TOKEN. Define la variable para proteger /api/sync.",
            host,
        )
    log.info("CONAF Fire Monitor (FastAPI + Uvicorn ASGI) en http://%s:%d (caché cada %d s)", host, port, SYNC_INTERVAL)
    uvicorn.run(app, host=host, port=port, server_header=False, log_level="info")


if __name__ == "__main__":
    main()
