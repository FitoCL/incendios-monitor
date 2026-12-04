"""
Servicio principal de monitoreo de incendios forestales (CONAF / GEPRIF / SIDCO).

Responsabilidades:
  - Scheduler en segundo plano (cada 300 s = 5 min por defecto, respetando términos CONAF).
  - Caché persistente en disco con escritura atómica (Windows-safe) y Lock global.
  - Resiliencia: si un endpoint falla, conserva el último estado válido y reporta estado por fuente.
  - Motor de alertas (CRITICO, ADVERTENCIA, PREVENTIVA) con historial persistente.
  - Exportación nativa a Excel (.xlsx) en memoria sin dependencias externas (solo stdlib).
"""

from __future__ import annotations

import html as html_lib
import io
import json
import logging
import math
import os
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from conaf_client import CHILE_TZ, ConafClient, REGIONES, REGION_ORDER
from incendios_db import IncendiosDB

log = logging.getLogger("conaf_service")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_FILE = os.path.join(DATA_DIR, "cache.json")
LAYERS_CACHE_FILE = os.path.join(DATA_DIR, "layers_cache.json")
ALERTS_HISTORY_FILE = os.path.join(DATA_DIR, "alerts_history.json")
THRESHOLDS_FILE = os.path.join(DATA_DIR, "thresholds.json")

SYNC_COOLDOWN_SEC = 30
MAX_HISTORY_ENTRIES = 5000


def _now_chile() -> datetime:
    return datetime.now(CHILE_TZ)


def _fmt_chile(dt: datetime | None = None) -> str:
    return (dt or _now_chile()).strftime("%d/%m/%Y %H:%M:%S")


def _atomic_write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.08 * (attempt + 1))
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _safe_load_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning("No se pudo leer caché %s: %s", path, e)
        return default


# ----------------------------------------------------------------------------- Exportación Excel nativa (.xlsx)
def _col_letter(idx: int) -> str:
    res = ""
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def build_xlsx_bytes(sheet_name: str, headers: list[str], rows: list[list[Any]]) -> bytes:
    """Genera un archivo .xlsx válido en memoria usando solo la biblioteca estándar de Python."""
    safe_sheet = (sheet_name or "Datos")[:31].replace("/", "-").replace("\\", "-")

    num_cols = max(len(headers), max((len(r) for r in rows), default=1))
    widths = [12] * num_cols
    for c_i, h in enumerate(headers):
        widths[c_i] = max(widths[c_i], min(len(str(h)) + 4, 42))
    for r in rows[:500]:
        for c_i, v in enumerate(r):
            widths[c_i] = max(widths[c_i], min(len(str(v if v is not None else "")) + 4, 42))
    cols_xml = "".join(
        f'<col min="{c_i + 1}" max="{c_i + 1}" width="{w}" customWidth="1"/>'
        for c_i, w in enumerate(widths)
    )

    xml_rows: list[str] = []
    # Cabecera (fila 1, estilo 1 = fondo oscuro #0F172A, texto claro #F8FAFC, negrita, borde)
    hdr_cells = []
    for c_idx, h in enumerate(headers, start=1):
        ref = f"{_col_letter(c_idx)}1"
        hdr_cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{xml_escape(str(h))}</t></is></c>')
    xml_rows.append(f'<row r="1">{"".join(hdr_cells)}</row>')

    for r_idx, row in enumerate(rows, start=2):
        cells_xml = []
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if val is None or val == "":
                cells_xml.append(f'<c r="{ref}" s="0"/>')
            elif isinstance(val, bool):
                cells_xml.append(f'<c r="{ref}" t="inlineStr" s="0"><is><t>{"Sí" if val else "No"}</t></is></c>')
            elif isinstance(val, (int, float)):
                cells_xml.append(f'<c r="{ref}" s="2"><v>{val}</v></c>')
            else:
                cells_xml.append(f'<c r="{ref}" t="inlineStr" s="0"><is><t>{xml_escape(str(val))}</t></is></c>')
        xml_rows.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<cols>{cols_xml}</cols>'
        f'<sheetData>{"".join(xml_rows)}</sheetData>'
        '</worksheet>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{xml_escape(safe_sheet)}" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFF8FAFC"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF0F172A"/></patternFill></fill>'
        '</fills>'
        '<borders count="2">'
        '<border><left/><right/><top/><bottom/><diagonal/></border>'
        '<border><left style="thin"><color rgb="FFCBD5E1"/></left>'
        '<right style="thin"><color rgb="FFCBD5E1"/></right>'
        '<top style="thin"><color rgb="FFCBD5E1"/></top>'
        '<bottom style="thin"><color rgb="FFCBD5E1"/></bottom></border>'
        '</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>'
        '</cellXfs>'
        '</styleSheet>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '</Types>'
    )
    rels_root = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '</Relationships>'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels_root)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


# ----------------------------------------------------------------------------- Servicio CONAF
class ConafMonitorService:
    def __init__(self) -> None:
        self.client = ConafClient()
        self._lock = threading.RLock()
        self._sync_thread: threading.Thread | None = None
        self._sync_in_progress = False
        self._last_manual_sync = 0.0
        self._sync_interval = 300

        # Estado en memoria (hidratado desde caché en disco si existe)
        os.makedirs(DATA_DIR, exist_ok=True)
        cached = _safe_load_json(CACHE_FILE, {})
        self.incendios: list[dict[str, Any]] = cached.get("incendios") or []
        self.ocurrencia: dict[str, Any] = cached.get("ocurrencia") or {
            "fecha_reporte": "",
            "reporte_dia": [],
            "totales_dia": {
                "total": 0, "bajo_observacion": 0, "en_combate": 0,
                "controlado": 0, "extinguido_hoy": 0, "superficie_ha": 0.0,
            },
            "resumen_acumulado": [],
            "totales_acumulado": {},
            "incendios_magnitud": [],
        }
        self.last_sync_iso: str | None = cached.get("last_sync_iso")
        self.last_sync_cl: str | None = cached.get("last_sync_cl")
        self.sources_status: dict[str, dict[str, Any]] = cached.get("sources_status") or {}

        layers = _safe_load_json(LAYERS_CACHE_FILE, {})
        empty_fc = {"type": "FeatureCollection", "features": []}
        self.firms_fc: dict[str, Any] = layers.get("firms") or empty_fc
        self.perimetros_fc: dict[str, Any] = layers.get("perimetros") or empty_fc
        self.boton_rojo_fc: dict[str, Any] = layers.get("boton_rojo") or empty_fc
        self.puntos_inicio_fc: dict[str, Any] = layers.get("puntos_inicio") or empty_fc

        self.alerts_history: list[dict[str, Any]] = _safe_load_json(ALERTS_HISTORY_FILE, [])
        self.thresholds: dict[str, dict[str, float]] = _safe_load_json(THRESHOLDS_FILE, {})
        self.db = IncendiosDB(os.path.join(DATA_DIR, "incendios.db"))
        self.on_alerts_callback = None
        self._active_alert_keys: set[str] = set()
        self.alertas: list[dict[str, Any]] = self._compute_alerts()

    # ----------------------------------------------------------------- Motor de alertas
    @staticmethod
    def _elapsed_label(ms: int | None) -> str:
        if not ms or ms <= 0:
            return ""
        try:
            dt = datetime.fromtimestamp(ms / 1000.0, tz=_now_chile().tzinfo)
            delta_sec = max(0, int((_now_chile() - dt).total_seconds()))
            if delta_sec < 60:
                return "hace <1 min"
            if delta_sec < 3600:
                return f"hace {delta_sec // 60} min"
            if delta_sec < 86400:
                h = delta_sec // 3600
                m = (delta_sec % 3600) // 60
                return f"hace {h}h {m}m"
            return f"hace {delta_sec // 86400}d"
        except Exception:
            return ""

    def _compute_alerts(self) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        now = _now_chile()
        now_cl = _fmt_chile(now)
        current_year = now.year

        # 1) Incendios de magnitud vigente (SIDCO)
        for m in self.ocurrencia.get("incendios_magnitud") or []:
            alerts.append({
                "id": f"mag-{m.get('nombre', '')}-{m.get('comuna', '')}",
                "nivel": "CRITICO",
                "tipo": "magnitud",
                "titulo": f"Incendio de Magnitud: {m.get('nombre', 'Sin nombre')}",
                "estado": m.get("estado", "En combate"),
                "region": m.get("region", ""),
                "region_codigo": m.get("region_codigo", ""),
                "comuna": m.get("comuna", ""),
                "provincia": m.get("provincia", ""),
                "ambito": m.get("ambito", "CONAF"),
                "superficie_ha": m.get("superficie_ha", 0.0),
                "detalle": f"Incendio de magnitud vigente ({m.get('superficie_ha', 0):.2f} ha) · Ámbito {m.get('ambito', 'CONAF')}",
                "fecha": m.get("fecha_inicio") or now_cl,
                "f_inicio_ms": int(now.timestamp() * 1000),
                "elapsed": "Vigente",
                "fire_id": None,
                "lat": None,
                "lon": None,
            })

        # 2) Incendios activos del año en curso desde ArcGIS incendios_base
        for f in self.incendios:
            estado = f.get("estado", "")
            sup = float(f.get("sup_total") or 0.0)
            snaspe = f.get("snaspe")

            # Excluir extinguidos y controlados (ya están controlados, no son alerta activa)
            if estado in ("Extinguido", "Controlado"):
                continue

            # Filtrar por año en curso si existe fecha de inicio
            f_ms = f.get("f_inicio_ms")
            if f_ms:
                try:
                    f_dt = datetime.fromtimestamp(f_ms / 1000.0, tz=CHILE_TZ)
                    if f_dt.year < current_year:
                        continue
                except Exception:
                    pass

            reg_code = str(f.get("region_codigo") or "")
            reg_rule = self.thresholds.get(reg_code) or {}
            ha_crit = reg_rule.get("ha_critico", 10.0)
            ha_adv = reg_rule.get("ha_advertencia", 5.0)

            if estado == "En combate" or sup >= ha_crit or snaspe:
                nivel = "CRITICO"
                extras = []
                if estado == "En combate":
                    extras.append("En combate activo")
                if sup >= ha_crit:
                    extras.append(f"Superficie >= {ha_crit:.1f} ha ({sup:.2f} ha)")
                if snaspe:
                    extras.append(f"SNASPE: {snaspe}")
                motivo = " · ".join(extras)
            elif estado == "En trayecto" or sup >= ha_adv:
                nivel = "ADVERTENCIA"
                motivo = f"{estado} · {sup:.2f} ha afectadas"
            elif estado == "Bajo observación":
                nivel = "PREVENTIVA"
                motivo = f"Bajo observación preventiva · {sup:.2f} ha"
            else:
                continue

            alerts.append({
                "id": f"fire-{f['id']}",
                "nivel": nivel,
                "tipo": "incendio",
                "titulo": f.get("nombre", "Sin nombre"),
                "estado": estado,
                "region": f.get("region", ""),
                "region_codigo": f.get("region_codigo", ""),
                "comuna": f.get("comuna", ""),
                "provincia": f.get("provincia", ""),
                "ambito": f.get("ambito", "CONAF"),
                "snaspe": snaspe,
                "comb_inicial": f.get("comb_inicial"),
                "superficie_ha": sup,
                "detalle": motivo,
                "fecha": f.get("f_inicio_cl", "--"),
                "f_inicio_ms": f_ms or 0,
                "elapsed": self._elapsed_label(f_ms),
                "fire_id": f["id"],
                "lat": f.get("lat"),
                "lon": f.get("lon"),
            })

        # 3) Focos satelitales FIRMS solo si son del año en curso y últimos 30 días
        cutoff_str = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        high_frp = []
        for feat in (self.firms_fc.get("features") or []):
            p = feat.get("properties") or {}
            acq = str(p.get("acq_date") or "")
            if not acq.startswith(str(current_year)) or acq < cutoff_str:
                continue
            frp = p.get("frp")
            if isinstance(frp, (int, float)) and frp >= 80.0:
                high_frp.append(p)
        high_frp.sort(key=lambda x: x.get("frp") or 0, reverse=True)
        for p in high_frp[:5]:
            alerts.append({
                "id": f"firms-{p.get('fid')}",
                "nivel": "ADVERTENCIA",
                "tipo": "firms",
                "titulo": f"Foco térmico satelital ({p.get('satellite', 'FIRMS')})",
                "estado": f"FRP {p.get('frp')} MW",
                "region": p.get("region", ""),
                "region_codigo": p.get("region_codigo", ""),
                "comuna": p.get("comuna", ""),
                "provincia": p.get("provincia", ""),
                "ambito": p.get("satellite", "FIRMS"),
                "superficie_ha": None,
                "detalle": f"Detección térmica alta intensidad (FRP {p.get('frp')} MW · Confianza {p.get('confidence') or 'N/D'})",
                "fecha": p.get("localtime") or p.get("acq_date") or "--",
                "f_inicio_ms": int(now.timestamp() * 1000),
                "elapsed": "Satelital",
                "fire_id": None,
                "lat": p.get("lat"),
                "lon": p.get("lon"),
            })

        order = {"CRITICO": 0, "ADVERTENCIA": 1, "PREVENTIVA": 2}
        alerts.sort(key=lambda a: (order.get(a["nivel"], 9), -(a.get("f_inicio_ms") or 0), -(a.get("superficie_ha") or 0.0)))
        return alerts

    def compute_firms_predictive(self) -> dict[str, Any]:
        """Modelo predictivo heurístico de posible siniestro a partir de focos NASA FIRMS + Botón Rojo."""
        feats = self.firms_fc.get("features") or []
        if not feats:
            return {
                "latest_date": "--",
                "is_stale": True,
                "total_hotspots": 0,
                "high_risk_count": 0,
                "max_frp": 0.0,
                "clusters": [],
            }

        br_comunas = {
            str((ft.get("properties") or {}).get("comuna") or "").strip().lower()
            for ft in (self.boton_rojo_fc.get("features") or [])
            if (ft.get("properties") or {}).get("comuna")
        }
        active_coords = [
            (f["lat"], f["lon"])
            for f in self.incendios
            if f.get("estado") != "Extinguido" and isinstance(f.get("lat"), (int, float)) and isinstance(f.get("lon"), (int, float))
        ]

        clusters_map: dict[tuple[float, float, str], dict[str, Any]] = {}
        latest_date = ""
        global_max_frp = 0.0

        for ft in feats:
            p = ft.get("properties") or {}
            lat = p.get("lat")
            lon = p.get("lon")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            acq = str(p.get("acq_date") or "").strip()
            if acq > latest_date:
                latest_date = acq
            frp = float(p.get("frp") or 0.0)
            if frp > global_max_frp:
                global_max_frp = frp

            try:
                conf_num = float(str(p.get("confidence") or "0").strip())
            except ValueError:
                c_low = str(p.get("confidence") or "").lower()
                conf_num = 85.0 if "h" in c_low else (50.0 if "n" in c_low else 30.0)

            comuna = str(p.get("comuna") or "Sin comuna").strip()
            region = str(p.get("region") or "").strip()
            grid_key = (round(lat / 0.03) * 0.03, round(lon / 0.03) * 0.03, comuna.lower())

            bucket = clusters_map.get(grid_key)
            if not bucket:
                bucket = {
                    "lat_sum": 0.0,
                    "lon_sum": 0.0,
                    "count": 0,
                    "max_frp": 0.0,
                    "conf_sum": 0.0,
                    "comuna": comuna,
                    "region": region,
                    "latest_time": str(p.get("localtime") or acq),
                    "satellite": str(p.get("satellite") or "FIRMS"),
                }
                clusters_map[grid_key] = bucket

            bucket["lat_sum"] += lat
            bucket["lon_sum"] += lon
            bucket["count"] += 1
            bucket["max_frp"] = max(bucket["max_frp"], frp)
            bucket["conf_sum"] += conf_num
            lt = str(p.get("localtime") or acq)
            if lt > bucket["latest_time"]:
                bucket["latest_time"] = lt

        clusters_out: list[dict[str, Any]] = []
        for b in clusters_map.values():
            cnt = b["count"]
            clat = round(b["lat_sum"] / cnt, 5)
            clon = round(b["lon_sum"] / cnt, 5)
            max_frp = round(b["max_frp"], 1)
            avg_conf = round(b["conf_sum"] / cnt, 1)

            in_br = b["comuna"].lower() in br_comunas
            near_fire = any(abs(clat - alat) <= 0.045 and abs(clon - alon) <= 0.045 for alat, alon in active_coords)

            frp_score = min(40.0, (max_frp / 60.0) * 40.0)
            conf_score = min(25.0, (avg_conf / 100.0) * 25.0)
            cluster_score = min(20.0, (cnt - 1) * 4.5 + 4.0)
            context_score = (10.0 if in_br else 0.0) + (5.0 if near_fire else 0.0)
            prob = round(min(99.0, frp_score + conf_score + cluster_score + context_score), 1)

            reg_label = b["region"]
            if not reg_label or "NASA FIRMS" in reg_label:
                if clat >= -20.9:
                    reg_label = "Arica / Tarapacá"
                elif clat >= -26.0:
                    reg_label = "Antofagasta / Atacama"
                elif clat >= -32.2:
                    reg_label = "Coquimbo"
                elif clat >= -33.2:
                    reg_label = "Valparaíso"
                elif clat >= -33.9:
                    reg_label = "Metropolitana"
                elif clat >= -34.8:
                    reg_label = "O'Higgins"
                elif clat >= -36.1:
                    reg_label = "Maule"
                elif clat >= -36.9:
                    reg_label = "Ñuble"
                elif clat >= -38.0:
                    reg_label = "Biobío"
                elif clat >= -39.5:
                    reg_label = "La Araucanía"
                elif clat >= -40.7:
                    reg_label = "Los Ríos"
                elif clat >= -44.0:
                    reg_label = "Los Lagos"
                else:
                    reg_label = "Aysén / Magallanes"

            nivel = "ALTA" if prob >= 70.0 else ("MEDIA" if prob >= 45.0 else "BAJA")
            clusters_out.append({
                "comuna": f"{reg_label} ({clat:.2f}, {clon:.2f})" if b["comuna"].startswith("Foco ") else b["comuna"],
                "region": reg_label,
                "lat": clat,
                "lon": clon,
                "count": cnt,
                "max_frp": max_frp,
                "avg_conf": avg_conf,
                "boton_rojo": in_br,
                "near_fire": near_fire,
                "probabilidad_pct": prob,
                "riesgo": nivel,
                "fecha": b["latest_time"],
                "satellite": b["satellite"],
            })

        clusters_out.sort(key=lambda x: (-x["probabilidad_pct"], -x["max_frp"], -x["count"]))
        high_risk = sum(1 for c in clusters_out if c["probabilidad_pct"] >= 70.0)

        current_year = str(_now_chile().year)
        is_stale = not latest_date.startswith(current_year)
        return {
            "latest_date": latest_date or "--",
            "is_stale": is_stale,
            "total_hotspots": len(feats),
            "high_risk_count": high_risk,
            "max_frp": round(global_max_frp, 1),
            "clusters": clusters_out[:8],
        }

    def _record_alerts_history(self, alerts: list[dict[str, Any]]) -> None:
        now = _now_chile()
        now_iso = now.isoformat()
        now_cl = _fmt_chile(now)
        new_keys: set[str] = set()
        added = False

        for a in alerts:
            if a.get("tipo") == "firms":
                continue
            key = f"{a['id']}|{a['nivel']}|{a['estado']}"
            new_keys.add(key)
            if key not in self._active_alert_keys:
                self.alerts_history.insert(0, {
                    "timestamp_iso": now_iso,
                    "fecha_cl": now_cl,
                    "nivel": a["nivel"],
                    "titulo": a["titulo"],
                    "estado": a["estado"],
                    "region": a["region"],
                    "comuna": a["comuna"],
                    "superficie_ha": a.get("superficie_ha"),
                    "detalle": a["detalle"],
                    "fire_id": a.get("fire_id"),
                })
                added = True

        self._active_alert_keys = new_keys
        if added:
            if len(self.alerts_history) > MAX_HISTORY_ENTRIES:
                self.alerts_history = self.alerts_history[:MAX_HISTORY_ENTRIES]
            try:
                _atomic_write_json(ALERTS_HISTORY_FILE, self.alerts_history)
            except OSError as e:
                log.warning("Error guardando historial de alertas: %s", e)

    # ----------------------------------------------------------------- Sincronización
    def sync_all(self, include_heavy_layers: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._sync_in_progress:
                return {"status": "busy"}
            self._sync_in_progress = True

        t0 = time.monotonic()
        status_updates: dict[str, dict[str, Any]] = {}
        new_incendios = None
        new_ocurrencia = None
        new_firms = None
        new_perimetros = None
        new_boton_rojo = None
        new_puntos_inicio = None

        try:
            # 1) Incendios base (crítico)
            try:
                fetched_inc = self.client.fetch_incendios_base()
                if fetched_inc or not self.incendios:
                    new_incendios = fetched_inc
                    status_updates["incendios_base"] = {"ok": True, "count": len(fetched_inc), "error": None}
                else:
                    log.warning("ArcGIS incendios_base devolvió 0 registros; conservando caché de %d incendios", len(self.incendios))
                    status_updates["incendios_base"] = {"ok": True, "count": len(self.incendios), "error": None}
            except Exception as e:
                log.warning("Fallo sincronizando incendios_base: %s", e)
                status_updates["incendios_base"] = {"ok": False, "count": len(self.incendios), "error": str(e)}

            # 2) Ocurrencia nacional SIDCO HTML (crítico)
            try:
                new_ocurrencia = self.client.fetch_ocurrencia_nacional()
                status_updates["ocurrencia_nacional"] = {
                    "ok": True,
                    "fecha_reporte": new_ocurrencia.get("fecha_reporte"),
                    "error": None,
                }
            except Exception as e:
                log.warning("Fallo sincronizando ocurrencia-nacional.htm: %s", e)
                status_updates["ocurrencia_nacional"] = {"ok": False, "error": str(e)}

            # 3) Capas geoespaciales complementarias
            if include_heavy_layers or not self.firms_fc.get("features"):
                for key, fn in (
                    ("firms", self.client.fetch_firms),
                    ("perimetros", self.client.fetch_perimetros),
                    ("boton_rojo", self.client.fetch_boton_rojo),
                    ("puntos_inicio", self.client.fetch_puntos_inicio),
                ):
                    try:
                        fc = fn()
                        if key == "firms":
                            new_firms = fc
                        elif key == "perimetros":
                            new_perimetros = fc
                        elif key == "boton_rojo":
                            new_boton_rojo = fc
                        elif key == "puntos_inicio":
                            new_puntos_inicio = fc
                        status_updates[key] = {"ok": True, "count": len(fc.get("features", [])), "error": None}
                    except Exception as e:
                        log.warning("Fallo sincronizando capa %s: %s", key, e)
                        status_updates[key] = {"ok": False, "error": str(e)}

            now = _now_chile()
            with self._lock:
                if new_incendios is not None:
                    self.incendios = new_incendios
                if new_ocurrencia is not None:
                    self.ocurrencia = new_ocurrencia
                if new_firms is not None:
                    self.firms_fc = new_firms
                if new_perimetros is not None:
                    self.perimetros_fc = new_perimetros
                if new_boton_rojo is not None:
                    self.boton_rojo_fc = new_boton_rojo
                if new_puntos_inicio is not None:
                    self.puntos_inicio_fc = new_puntos_inicio

                self.sources_status.update(status_updates)
                self.last_sync_iso = now.isoformat()
                self.last_sync_cl = _fmt_chile(now)
                self.alertas = self._compute_alerts()
                self._record_alerts_history(self.alertas)
                if self.on_alerts_callback:
                    try:
                        self.on_alerts_callback(self.alertas)
                    except Exception:
                        log.exception("Error en callback de alertas por correo")

                try:
                    _atomic_write_json(CACHE_FILE, {
                        "incendios": self.incendios,
                        "ocurrencia": self.ocurrencia,
                        "last_sync_iso": self.last_sync_iso,
                        "last_sync_cl": self.last_sync_cl,
                        "sources_status": self.sources_status,
                    })
                    if any(x is not None for x in (new_firms, new_perimetros, new_boton_rojo, new_puntos_inicio)):
                        _atomic_write_json(LAYERS_CACHE_FILE, {
                            "firms": self.firms_fc,
                            "perimetros": self.perimetros_fc,
                            "boton_rojo": self.boton_rojo_fc,
                            "puntos_inicio": self.puntos_inicio_fc,
                        })
                except OSError as e:
                    log.error("Error persistiendo caché en disco: %s", e)

                try:
                    snap_kpis = self.summary()["kpis"]
                    self.db.save_sync(
                        self.incendios,
                        self.last_sync_iso,
                        self.last_sync_cl,
                        snap_kpis,
                        self.ocurrencia.get("totales_dia") or {},
                        alerts_history=self.alerts_history,
                        firms_features=self.firms_fc.get("features") or [],
                        ocurrencia=self.ocurrencia,
                    )
                except Exception as e:
                    log.error("Error persistiendo snapshot en SQLite: %s", e)

            elapsed = round(time.monotonic() - t0, 2)
            log.info(
                "Sincronización CONAF completada en %.2fs (incendios=%d, alertas=%d, firms=%d, perimetros=%d)",
                elapsed,
                len(self.incendios),
                len(self.alertas),
                len(self.firms_fc.get("features", [])),
                len(self.perimetros_fc.get("features", [])),
            )
            return {"status": "ok", "elapsed_sec": elapsed, "sources": status_updates}
        finally:
            with self._lock:
                self._sync_in_progress = False

    def start_scheduler(self, interval_sec: int = 300) -> None:
        self._sync_interval = max(60, int(interval_sec))
        if self._sync_thread and self._sync_thread.is_alive():
            return

        def _loop() -> None:
            # Primera sincronización inmediata en background
            try:
                self.sync_all(include_heavy_layers=True)
            except Exception:
                log.exception("Error en sincronización inicial CONAF")

            cycle = 0
            while True:
                time.sleep(self._sync_interval)
                cycle += 1
                try:
                    # Capas pesadas cada 2 ciclos (10 min) o si están vacías
                    self.sync_all(include_heavy_layers=(cycle % 2 == 0))
                except Exception:
                    log.exception("Error en ciclo de sincronización CONAF")

        self._sync_thread = threading.Thread(target=_loop, name="conaf-sync", daemon=True)
        self._sync_thread.start()

    def request_manual_sync(self) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            if self._sync_in_progress:
                return False, "Ya hay una sincronización en curso."
            rem = SYNC_COOLDOWN_SEC - (now - self._last_manual_sync)
            if rem > 0:
                return False, f"Espera {int(rem) + 1} s antes de volver a sincronizar (protección servidores CONAF)."
            self._last_manual_sync = now

        threading.Thread(target=self.sync_all, kwargs={"include_heavy_layers": True}, daemon=True).start()
        return True, "Sincronización con CONAF iniciada en segundo plano."

    # ----------------------------------------------------------------- Consultas API
    def is_syncing(self) -> bool:
        with self._lock:
            return self._sync_in_progress

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok",
                "syncing": self._sync_in_progress,
                "last_sync_cl": self.last_sync_cl,
                "last_sync_iso": self.last_sync_iso,
                "sync_interval_sec": self._sync_interval,
                "incendios_count": len(self.incendios),
                "sources": self.sources_status,
            }

    def summary(self) -> dict[str, Any]:
        with self._lock:
            en_combate = 0
            en_trayecto = 0
            bajo_obs = 0
            controlados = 0
            extinguidos = 0
            sup_total_temporada = 0.0
            sup_activos = 0.0

            for f in self.incendios:
                est = f.get("estado", "")
                sup = float(f.get("sup_total") or 0.0)
                sup_total_temporada += sup
                if est == "En combate":
                    en_combate += 1
                    sup_activos += sup
                elif est == "En trayecto":
                    en_trayecto += 1
                    sup_activos += sup
                elif est == "Bajo observación":
                    bajo_obs += 1
                    sup_activos += sup
                elif est == "Controlado":
                    controlados += 1
                    sup_activos += sup
                elif est == "Extinguido":
                    extinguidos += 1

            criticas = sum(1 for a in self.alertas if a["nivel"] == "CRITICO")
            advertencias = sum(1 for a in self.alertas if a["nivel"] == "ADVERTENCIA")
            preventivas = sum(1 for a in self.alertas if a["nivel"] == "PREVENTIVA")

            return {
                "kpis": {
                    "en_combate": en_combate,
                    "en_trayecto_obs": en_trayecto + bajo_obs,
                    "en_trayecto": en_trayecto,
                    "bajo_observacion": bajo_obs,
                    "controlados": controlados,
                    "extinguidos": extinguidos,
                    "activos_total": en_combate + en_trayecto + bajo_obs + controlados,
                    "temporada_total": len(self.incendios),
                    "superficie_activos_ha": round(sup_activos, 2),
                    "superficie_temporada_ha": round(sup_total_temporada, 2),
                    "firms_count": len(self.firms_fc.get("features", [])),
                    "perimetros_count": len(self.perimetros_fc.get("features", [])),
                    "boton_rojo_count": len(self.boton_rojo_fc.get("features", [])),
                    "puntos_inicio_count": len(self.puntos_inicio_fc.get("features", [])),
                    "alertas_criticas": criticas,
                    "alertas_advertencias": advertencias,
                    "alertas_preventivas": preventivas,
                    "historial_count": len(self.alerts_history),
                },
                "ocurrencia": self.ocurrencia,
                "firms_predictive": self.compute_firms_predictive(),
                "last_sync_cl": self.last_sync_cl,
                "last_sync_iso": self.last_sync_iso,
                "syncing": self._sync_in_progress,
                "sync_interval_sec": self._sync_interval,
                "sources": self.sources_status,
            }

    def get_incendios(self, region: str = "all", estado: str = "all", q: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self.incendios)

        if region and region != "all":
            items = [f for f in items if f.get("region_codigo") == region]

        if estado and estado != "all":
            low = estado.lower()
            if low == "activos":
                cutoff_ms = int((_now_chile() - timedelta(days=30)).timestamp() * 1000)
                items = [
                    f for f in items
                    if f.get("estado") != "Extinguido"
                    or (f.get("f_inicio_ms") or 0) >= cutoff_ms
                ]
            elif low == "combate":
                items = [f for f in items if f.get("estado") == "En combate"]
            elif low == "trayecto":
                items = [f for f in items if f.get("estado") in ("En trayecto", "Bajo observación")]
            elif low == "controlados":
                items = [f for f in items if f.get("estado") == "Controlado"]
            elif low == "extinguidos":
                items = [f for f in items if f.get("estado") == "Extinguido"]

        prio = {
            "En combate": 0,
            "En trayecto": 1,
            "Bajo observación": 2,
            "Controlado": 3,
            "Extinguido": 4,
        }
        items.sort(key=lambda f: (
            prio.get(f.get("estado", ""), 9),
            -(f.get("f_inicio_ms") or 0),
            -(float(f.get("sup_total") or 0.0)),
        ))

        if q:
            ql = q.strip().lower()
            items = [
                f for f in items
                if ql in (f.get("nombre") or "").lower()
                or ql in (f.get("comuna") or "").lower()
                or ql in (f.get("provincia") or "").lower()
                or ql in (f.get("region") or "").lower()
                or ql in str(f.get("id") or "").lower()
            ]
        return items

    def get_incendio_by_id(self, fire_id: str) -> dict[str, Any] | None:
        with self._lock:
            for f in self.incendios:
                if str(f.get("id")) == fire_id:
                    return dict(f)
        return None

    def get_umbrales(self) -> dict[str, dict[str, float]]:
        with self._lock:
            return dict(self.thresholds)

    def update_umbral(self, region_code: str, ha_advertencia: float | None, ha_critico: float | None) -> dict[str, Any]:
        with self._lock:
            if ha_advertencia is None and ha_critico is None:
                self.thresholds.pop(region_code, None)
            else:
                self.thresholds[region_code] = {
                    "ha_advertencia": ha_advertencia if ha_advertencia is not None else 5.0,
                    "ha_critico": ha_critico if ha_critico is not None else 10.0,
                }
            _atomic_write_json(THRESHOLDS_FILE, self.thresholds)
            self.alertas = self._compute_alerts()
            return self.thresholds.get(region_code, {})

    def get_alertas(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.alertas)

    def get_alerts_history(
        self,
        periodo: str = "30d",
        nivel: str | None = None,
        dia: str | None = None,
        mes: str | None = None,
        anio: str | None = None,
        region: str | None = None,
        comuna: str | None = None,
    ) -> list[dict[str, Any]]:
        days_map = {"24h": 1, "7d": 7, "30d": 30, "90d": 90, "365d": 365}
        cutoff = _now_chile() - timedelta(days=days_map.get(periodo, 30))
        estado_alias = {
            "CRITICO": "En combate",
            "EN COMBATE": "En combate",
            "ADVERTENCIA": "En trayecto",
            "EN TRAYECTO": "En trayecto",
            "PREVENTIVA": "Bajo observación",
            "BAJO OBSERVACION": "Bajo observación",
            "CONTROLADO": "Controlado",
            "EXTINGUIDO": "Extinguido",
        }
        target_estado = estado_alias.get(nivel.upper()) if nivel else None

        with self._lock:
            fire_map = {str(f.get("id")): f for f in self.incendios}
            seen_fire_ids: set[str] = set()
            combined: list[dict[str, Any]] = []

            for item in self.alerts_history:
                enriched = dict(item)
                fid = str(item.get("fire_id") or "")
                if fid:
                    seen_fire_ids.add(fid)
                if fid and fid in fire_map:
                    fobj = fire_map[fid]
                    enriched["f_control_cl"] = fobj.get("f_control_cl") or "--"
                    if fobj.get("estado"):
                        enriched["estado"] = fobj["estado"]
                    if fobj.get("f_inicio_iso"):
                        enriched["timestamp_iso"] = fobj["f_inicio_iso"]
                        enriched["fecha_cl"] = fobj.get("f_inicio_cl") or enriched.get("fecha_cl")
                else:
                    enriched.setdefault("f_control_cl", "--")
                combined.append(enriched)

            # Incluir todos los incendios registrados de la temporada (SQLite/caché CONAF) que no estaban en alerts_history
            for fobj in self.incendios:
                fid = str(fobj.get("id") or "")
                if not fid or fid in seen_fire_ids:
                    continue
                seen_fire_ids.add(fid)
                ts_iso = fobj.get("f_inicio_iso") or ""
                if not ts_iso:
                    continue
                est = fobj.get("estado") or "Sin estado"
                sup = float(fobj.get("sup_total") or 0.0)
                nivel = "CRITICO" if est == "En combate" else ("ADVERTENCIA" if est == "En trayecto" else "PREVENTIVA")
                combined.append({
                    "timestamp_iso": ts_iso,
                    "fecha_cl": fobj.get("f_inicio_cl") or "--",
                    "nivel": nivel,
                    "titulo": fobj.get("nombre") or "Sin nombre",
                    "estado": est,
                    "f_control_cl": fobj.get("f_control_cl") or "--",
                    "region": fobj.get("region") or "",
                    "comuna": fobj.get("comuna") or "",
                    "superficie_ha": sup,
                    "detalle": f"{est} · {sup:.2f} ha · Ámbito {fobj.get('ambito') or 'CONAF'}",
                    "fire_id": fid,
                })

            out = []
            for enriched in combined:
                if target_estado:
                    est_val = (enriched.get("estado") or "").strip().lower()
                    if est_val != target_estado.lower():
                        continue

                if region and region != "all":
                    reg_target = REGIONES.get(region, region).strip().lower()
                    reg_val = (enriched.get("region") or "").strip().lower()
                    if reg_target not in reg_val and reg_val != region.lower():
                        continue

                if comuna:
                    com_val = (enriched.get("comuna") or "").strip().lower()
                    if comuna.strip().lower() not in com_val:
                        continue

                try:
                    dt = datetime.fromisoformat(enriched["timestamp_iso"])
                    if not dia and not mes and not anio and dt < cutoff:
                        continue
                    if dia and dt.day != int(dia):
                        continue
                    if mes and dt.month != int(mes):
                        continue
                    if anio and dt.year != int(anio):
                        continue
                except (KeyError, ValueError):
                    if dia or mes or anio:
                        continue

                out.append(enriched)

            out.sort(key=lambda x: x.get("timestamp_iso") or "", reverse=True)
            return out

    def get_layer(self, name: str, region: str = "all") -> dict[str, Any]:
        with self._lock:
            mapping = {
                "firms": self.firms_fc,
                "perimetros": self.perimetros_fc,
                "boton_rojo": self.boton_rojo_fc,
                "puntos_inicio": self.puntos_inicio_fc,
            }
            fc = mapping.get(name, {"type": "FeatureCollection", "features": []})
            feats = fc.get("features") or []
            if region and region != "all":
                feats = [ft for ft in feats if (ft.get("properties") or {}).get("region_codigo") == region]
            return {"type": "FeatureCollection", "features": feats}

    @staticmethod
    def _fmt_xlsx_date(val: Any) -> str:
        s = str(val or "").strip()
        if not s or s == "--":
            return "--"
        # Normaliza DD/MM/YYYY HH:MM:SS -> DD-MM-YYYY HH:MM:SS
        if len(s) >= 10 and s[2] == "/" and s[5] == "/":
            return f"{s[:2]}-{s[3:5]}-{s[6:]}"
        # Normaliza ISO YYYY-MM-DD... -> DD-MM-YYYY HH:MM:SS
        try:
            dt = datetime.fromisoformat(s)
            return dt.strftime("%d-%m-%Y %H:%M:%S")
        except ValueError:
            return s

    def export_incendios_xlsx(self, region: str = "all", estado: str = "all") -> bytes:
        items = self.get_incendios(region=region, estado=estado)
        headers = [
            "ID", "Nombre", "Estado", "Superficie (ha)", "Región", "Provincia", "Comuna",
            "Ámbito", "Fecha Inicio (CL)", "Fecha Control (CL)", "Fecha Extinción (CL)",
            "Latitud", "Longitud", "SNASPE", "Fuente"
        ]
        rows = [
            [
                f.get("id"), f.get("nombre"), f.get("estado"), f.get("sup_total"),
                f.get("region"), f.get("provincia"), f.get("comuna"), f.get("ambito"),
                self._fmt_xlsx_date(f.get("f_inicio_cl")),
                self._fmt_xlsx_date(f.get("f_control_cl")),
                self._fmt_xlsx_date(f.get("f_extincion_cl")),
                f.get("lat"), f.get("lon"), f.get("snaspe") or "", f.get("fuente"),
            ]
            for f in items
        ]
        return build_xlsx_bytes("Incendios CONAF", headers, rows)

    def export_sidco_xlsx(self, tab: str = "dia") -> bytes:
        with self._lock:
            oc = dict(self.ocurrencia)

        if tab == "acum":
            headers = ["Región", "Inc. 2026-27", "Inc. 2025-26", "Prom. Quinquenio", "Ha 2026-27", "Ha 2025-26", "Ha Quinquenio"]
            rows = [
                [
                    r.get("region"),
                    r.get("incendios_actual"),
                    (r.get("incendios_anterior") or {}).get("raw", "--"),
                    (r.get("incendios_quinquenio") or {}).get("raw", "--"),
                    r.get("superficie_actual"),
                    (r.get("superficie_anterior") or {}).get("raw", "--"),
                    (r.get("superficie_quinquenio") or {}).get("raw", "--"),
                ]
                for r in (oc.get("resumen_acumulado") or [])
            ]
            ta = oc.get("totales_acumulado") or {}
            if ta.get("region"):
                rows.append([
                    "TOTAL NACIONAL",
                    ta.get("incendios_actual"),
                    (ta.get("incendios_anterior") or {}).get("raw", "--"),
                    (ta.get("incendios_quinquenio") or {}).get("raw", "--"),
                    ta.get("superficie_actual"),
                    (ta.get("superficie_anterior") or {}).get("raw", "--"),
                    (ta.get("superficie_quinquenio") or {}).get("raw", "--"),
                ])
            return build_xlsx_bytes("SIDCO Acumulado", headers, rows)

        if tab == "mag":
            headers = ["Región", "Provincia", "Comuna", "Nombre", "Ámbito", "Fecha Inicio", "Superficie (ha)", "Estado"]
            mag = oc.get("incendios_magnitud") or []
            rows = [
                [m.get("region"), m.get("provincia"), m.get("comuna"), m.get("nombre"), m.get("ambito"), m.get("fecha_inicio"), m.get("superficie_ha"), m.get("estado")]
                for m in mag
            ] or [["Sin incendios de magnitud vigentes", "", "", "", "", "", "", ""]]
            return build_xlsx_bytes("SIDCO Magnitud", headers, rows)

        # Por defecto: reporte del día
        headers = ["Región", "Total", "Bajo Obs.", "En Combate", "Controlado", "Extinguido Hoy", "Superficie (ha)"]
        rows = [
            [r.get("region"), r.get("total"), r.get("bajo_observacion"), r.get("en_combate"), r.get("controlado"), r.get("extinguido_hoy"), r.get("superficie_ha")]
            for r in (oc.get("reporte_dia") or [])
        ]
        td = oc.get("totales_dia") or {}
        rows.append(["TOTAL NACIONAL", td.get("total", 0), td.get("bajo_observacion", 0), td.get("en_combate", 0), td.get("controlado", 0), td.get("extinguido_hoy", 0), td.get("superficie_ha", 0.0)])
        return build_xlsx_bytes("SIDCO Reporte Dia", headers, rows)

    @staticmethod
    def _find_headless_browser() -> str | None:
        candidates = (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        )
        for path in candidates:
            if os.path.exists(path):
                return path
        return None

    def build_fire_ficha_pdf(self, fire_id: str) -> bytes | None:
        """Genera una ficha PDF oficial del siniestro SIDCO/CONAF usando Edge/Chrome headless."""
        with self._lock:
            fire = next((dict(f) for f in self.incendios if str(f.get("id")) == str(fire_id)), None)
            if not fire:
                hist = next((h for h in self.alerts_history if str(h.get("fire_id") or "") == str(fire_id)), None)
                if not hist:
                    return None
                fire = {
                    "id": fire_id,
                    "nombre": hist.get("titulo") or "Sin nombre",
                    "estado": hist.get("estado") or "--",
                    "sup_total": hist.get("superficie_ha") or 0.0,
                    "region": hist.get("region") or "--",
                    "provincia": "--",
                    "comuna": hist.get("comuna") or "--",
                    "ambito": "CONAF",
                    "f_inicio_cl": hist.get("fecha_cl") or "--",
                    "f_control_cl": "--",
                    "f_extincion_cl": "--",
                    "lat": None,
                    "lon": None,
                    "fuente": "CONAF / SIDCO (Historial)",
                }

            nombre_up = str(fire.get("nombre") or "").strip().upper()
            perim = next(
                (
                    ft.get("properties") or {}
                    for ft in (self.perimetros_fc.get("features") or [])
                    if nombre_up and nombre_up in str((ft.get("properties") or {}).get("id_if") or "").upper()
                ),
                None,
            )
            inicio_pt = next(
                (
                    ft.get("properties") or {}
                    for ft in (self.puntos_inicio_fc.get("features") or [])
                    if nombre_up and nombre_up in str((ft.get("properties") or {}).get("id_if") or "").upper()
                ),
                None,
            )
            reg_sidco = next(
                (
                    r for r in (self.ocurrencia.get("reporte_dia") or [])
                    if str(r.get("region") or "").strip().lower() == str(fire.get("region") or "").strip().lower()
                ),
                None,
            )
            sidco_stamp = self.ocurrencia.get("fecha_reporte") or "--"

        browser = self._find_headless_browser()
        if not browser:
            raise RuntimeError("No se encontró Microsoft Edge ni Google Chrome para generar el PDF.")

        e = lambda v: html_lib.escape(str(v if v not in (None, "") else "--"))
        sup = float(fire.get("sup_total") or 0.0)
        radius_m = round(math.sqrt((sup * 10000.0) / math.pi), 1) if sup > 0 else 0.0
        estado = str(fire.get("estado") or "--")
        est_low = estado.lower()
        badge_bg = "#dc2626" if "combate" in est_low else ("#d97706" if "trayecto" in est_low else ("#0284c7" if "control" in est_low else "#059669"))

        lat, lon = fire.get("lat"), fire.get("lon")
        coords_str = f"{lat}, {lon}" if (lat is not None and lon is not None) else "No informadas"
        gmaps_url = f"https://www.google.com/maps?q={lat},{lon}&t=k" if (lat is not None and lon is not None) else ""
        gen_time = _fmt_chile()

        perim_html = ""
        if perim:
            perim_html = (
                "<div class='section'><h3>Datos de Perímetro (GEPRIF)</h3><div class='grid'>"
                f"<div class='cell'><span>ID Perímetro</span><strong>{e(perim.get('id_if'))}</strong></div>"
                f"<div class='cell'><span>Superficie Polígono</span><strong>{e(perim.get('superficie_ha'))} ha</strong></div>"
                f"<div class='cell'><span>Nivel Complejidad</span><strong>{e(perim.get('nivel_complejidad'))}</strong></div>"
                f"<div class='cell'><span>Patrón Propagación</span><strong>{e(perim.get('patron_propagacion'))}</strong></div>"
                f"<div class='cell'><span>Fuego de Copas</span><strong>{e(perim.get('fuego_copas'))}</strong></div>"
                f"<div class='cell'><span>Actualización Perímetro</span><strong>{e(perim.get('fecha_actualizacion'))}</strong></div>"
                "</div></div>"
            )

        inicio_html = ""
        if inicio_pt:
            inicio_html = (
                "<div class='section'><h3>Investigación Punto de Inicio</h3><div class='grid'>"
                f"<div class='cell'><span>Causa Estimada</span><strong>{e(inicio_pt.get('causa_estimada'))}</strong></div>"
                f"<div class='cell'><span>Predio</span><strong>{e(inicio_pt.get('predio'))}</strong></div>"
                f"<div class='cell' style='grid-column:span 2'><span>Observaciones</span><strong>{e(inicio_pt.get('observaciones'))}</strong></div>"
                "</div></div>"
            )

        sidco_html = ""
        if reg_sidco:
            sidco_html = (
                "<div class='section'><h3>Contexto Regional del Día (SIDCO)</h3>"
                f"<p class='subnote'>Reporte oficial: {e(sidco_stamp)}</p><div class='grid grid-5'>"
                f"<div class='cell'><span>Total Día</span><strong>{e(reg_sidco.get('total'))}</strong></div>"
                f"<div class='cell'><span>En Combate</span><strong>{e(reg_sidco.get('en_combate'))}</strong></div>"
                f"<div class='cell'><span>Controlados</span><strong>{e(reg_sidco.get('controlado'))}</strong></div>"
                f"<div class='cell'><span>Extinguidos Hoy</span><strong>{e(reg_sidco.get('extinguido_hoy'))}</strong></div>"
                f"<div class='cell'><span>Sup. Regional Hoy</span><strong>{e(reg_sidco.get('superficie_ha'))} ha</strong></div>"
                "</div></div>"
            )

        html_doc = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<style>
  @page {{ size: A4; margin: 14mm; }}
  body {{ font-family: 'Segoe UI', Arial, sans-serif; color: #0f172a; margin: 0; font-size: 12px; line-height: 1.45; }}
  .header {{ background: #070b12; color: #f8fafc; padding: 18px 22px; border-radius: 10px; border-bottom: 4px solid #f97316; display: flex; justify-content: space-between; align-items: center; }}
  .header h1 {{ margin: 0 0 4px 0; font-size: 20px; letter-spacing: -0.02em; }}
  .header .sub {{ color: #94a3b8; font-size: 11px; }}
  .badge {{ display: inline-block; background: {badge_bg}; color: #fff; padding: 5px 12px; border-radius: 99px; font-weight: 700; font-size: 12px; }}
  .hero {{ margin-top: 14px; background: #f8fafc; border: 1px solid #cbd5e1; border-left: 5px solid {badge_bg}; border-radius: 8px; padding: 14px 18px; display: flex; justify-content: space-between; align-items: center; }}
  .hero h2 {{ margin: 0; font-size: 19px; color: #0f172a; }}
  .hero .loc {{ color: #475569; font-size: 12px; margin-top: 2px; }}
  .hero .sup {{ text-align: right; }}
  .hero .sup .num {{ font-size: 24px; font-weight: 800; color: #ea580c; }}
  .hero .sup .rad {{ font-size: 11px; color: #64748b; }}
  .section {{ margin-top: 14px; }}
  .section h3 {{ font-size: 13px; text-transform: uppercase; letter-spacing: 0.04em; color: #0f172a; border-bottom: 1.5px solid #cbd5e1; padding-bottom: 4px; margin: 0 0 8px 0; }}
  .subnote {{ font-size: 10.5px; color: #64748b; margin: 0 0 8px 0; }}
  .grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }}
  .grid-5 {{ grid-template-columns: repeat(5, 1fr); }}
  .cell {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 7px 10px; }}
  .cell span {{ display: block; font-size: 10px; color: #64748b; text-transform: uppercase; }}
  .cell strong {{ display: block; font-size: 12px; color: #0f172a; margin-top: 2px; }}
  .footer {{ margin-top: 20px; padding-top: 10px; border-top: 1px solid #cbd5e1; font-size: 10px; color: #475569; display: flex; justify-content: space-between; }}
  .warn {{ margin-top: 10px; padding: 8px 12px; background: #fffbeb; border: 1px solid #fcd34d; border-radius: 6px; font-size: 10.5px; color: #92400e; }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <h1>FICHA OFICIAL DE SINIESTRO — SIDCO / CONAF</h1>
      <div class="sub">Sistema de Monitoreo de Incendios Forestales en Tiempo Real · ID Siniestro #{e(fire.get('id'))}</div>
    </div>
    <span class="badge">{e(estado)}</span>
  </div>

  <div class="hero">
    <div>
      <h2>{e(fire.get('nombre'))}</h2>
      <div class="loc">{e(fire.get('comuna'))}, Provincia de {e(fire.get('provincia'))} · Región de {e(fire.get('region'))}</div>
    </div>
    <div class="sup">
      <div class="num">{sup:.2f} ha</div>
      <div class="rad">Radio estimado equivalente: ~{radius_m} m</div>
    </div>
  </div>

  <div class="section">
    <h3>Identificación y Cronología Operativa</h3>
    <div class="grid">
      <div class='cell'><span>ID CONAF / ObjectID</span><strong>{e(fire.get('id'))} / {e(fire.get('object_id'))}</strong></div>
      <div class='cell'><span>Número Regional / Ámbito</span><strong>#{e(fire.get('num_reg'))} · {e(fire.get('ambito'))}</strong></div>
      <div class='cell'><span>Fecha y Hora de Inicio (Chile)</span><strong>{e(fire.get('f_inicio_cl'))} ({e(fire.get('dia_nom'))})</strong></div>
      <div class='cell'><span>Fecha y Hora de Control (Chile)</span><strong>{e(fire.get('f_control_cl'))}</strong></div>
      <div class='cell'><span>Fecha y Hora de Extinción (Chile)</span><strong>{e(fire.get('f_extincion_cl'))}</strong></div>
      <div class='cell'><span>Combustible Inicial / SNASPE</span><strong>{e(fire.get('comb_inicial') or 'No informado')} · {e(fire.get('snaspe') or 'No')}</strong></div>
      <div class='cell'><span>Coordenadas Geográficas</span><strong>{e(coords_str)}</strong></div>
      <div class='cell'><span>Enlace Satelital</span><strong>{e(gmaps_url or 'No disponible')}</strong></div>
    </div>
  </div>

  {perim_html}
  {inicio_html}
  {sidco_html}

  <div class="warn">
    <strong>Aviso:</strong> Documento generado a partir de los servicios públicos oficiales de CONAF / SIDCO / GEPRIF. No reemplaza los comunicados ni alertas oficiales de SENAPRED.
  </div>
  <div class="footer">
    <span>Fuente: {e(fire.get('fuente') or 'CONAF / GEPRIF / SIDCO')}</span>
    <span>Generado: {e(gen_time)} (America/Santiago)</span>
  </div>
</body>
</html>"""

        fd_html, html_path = tempfile.mkstemp(prefix="ficha_", suffix=".html", dir=DATA_DIR)
        fd_pdf, pdf_path = tempfile.mkstemp(prefix="ficha_", suffix=".pdf", dir=DATA_DIR)
        os.close(fd_pdf)
        try:
            with os.fdopen(fd_html, "w", encoding="utf-8") as f:
                f.write(html_doc)
            file_uri = "file:///" + html_path.replace("\\", "/")
            subprocess.run(
                [
                    browser,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--no-pdf-header-footer",
                    f"--print-to-pdf={pdf_path}",
                    file_uri,
                ],
                check=True,
                timeout=25,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(pdf_path, "rb") as pf:
                return pf.read()
        finally:
            for p in (html_path, pdf_path):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def export_alerts_history_xlsx(
        self,
        periodo: str = "30d",
        nivel: str | None = None,
        dia: str | None = None,
        mes: str | None = None,
        anio: str | None = None,
        region: str | None = None,
        comuna: str | None = None,
    ) -> bytes:
        items = self.get_alerts_history(
            periodo=periodo, nivel=nivel, dia=dia, mes=mes, anio=anio, region=region, comuna=comuna
        )
        headers = ["Fecha Registro (CL)", "Nivel", "Incendio / Evento", "Estado", "Fecha Control (CL)", "Región", "Comuna", "Superficie (ha)", "Detalle"]
        rows = [
            [
                self._fmt_xlsx_date(a.get("fecha_cl")),
                a.get("nivel"),
                a.get("titulo"),
                a.get("estado"),
                self._fmt_xlsx_date(a.get("f_control_cl")),
                a.get("region"),
                a.get("comuna"),
                a.get("superficie_ha"),
                a.get("detalle"),
            ]
            for a in items
        ]
        return build_xlsx_bytes("Historial Alertas", headers, rows)


service = ConafMonitorService()
