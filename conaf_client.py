"""
Cliente HTTP puro para las fuentes oficiales de monitoreo de incendios forestales en Chile:
  1. ArcGIS REST (CONAF / GEPRIF): incendios_base, firms, Perimetro_final, Boton_Rojo_2feb, Punto_de_Inicio.
  2. CONAF SIDCO HTML estático: ocurrencia-nacional.htm (3 tablas de resumen nacional cada 5 min).
  3. IGM / SIDCO MapServer: metadatos del servicio cartográfico.

Buenas prácticas:
  - requests.Session() con HTTPAdapter y Retry (backoff exponencial).
  - verify=True siempre (nunca deshabilitar TLS).
  - Timeouts explícitos (connect, read).
  - Validación y normalización numérica con math.isfinite().
"""

from __future__ import annotations

import csv
import io
import logging
import math
import os
import re
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("conaf_client")

CHILE_TZ = ZoneInfo("America/Santiago")

ARCGIS_ROOT = "https://services5.arcgis.com/A1ELWse9bRAi2JiV/ArcGIS/rest/services"
CONAF_OCURRENCIA_URL = "https://www.conaf.cl/mapas-incendios-forestales/ocurrencia-nacional.htm"
IGM_SIDCO_MAPSERVER = "https://gis.inv.igm.cl/vector/rest/services/sidco10/MapServer"

# Catálogo oficial de 16 regiones de Chile (código numérico -> nombre estándar)
REGIONES: dict[str, str] = {
    "15": "Arica y Parinacota",
    "1": "Tarapacá",
    "2": "Antofagasta",
    "3": "Atacama",
    "4": "Coquimbo",
    "5": "Valparaíso",
    "13": "Metropolitana",
    "6": "O'Higgins",
    "7": "Maule",
    "16": "Ñuble",
    "8": "Biobío",
    "9": "La Araucanía",
    "14": "Los Ríos",
    "10": "Los Lagos",
    "11": "Aysén",
    "12": "Magallanes",
}

REGION_ORDER: list[str] = [
    "15", "1", "2", "3", "4", "5", "13", "6", "7", "16", "8", "9", "14", "10", "11", "12"
]

_REGION_NAME_TO_CODE: dict[str, str] = {
    "arica y parinacota": "15",
    "tarapaca": "1",
    "tarapacá": "1",
    "antofagasta": "2",
    "atacama": "3",
    "coquimbo": "4",
    "valparaiso": "5",
    "valparaíso": "5",
    "metropolitana": "13",
    "metropolitana de santiago": "13",
    "o'higgins": "6",
    "ohiggins": "6",
    "libertador general bernardo o'higgins": "6",
    "maule": "7",
    "nuble": "16",
    "ñuble": "16",
    "biobio": "8",
    "biobío": "8",
    "la araucania": "9",
    "la araucanía": "9",
    "araucania": "9",
    "araucanía": "9",
    "los rios": "14",
    "los ríos": "14",
    "los lagos": "10",
    "aysen": "11",
    "aysén": "11",
    "magallanes": "12",
    "magallanes y de la antartica chilena": "12",
    # Abreviaturas nom_minrel usadas por CONAF/GEPRIF
    "arica": "15",
    "tarap": "1",
    "antof": "2",
    "ataca": "3",
    "coqui": "4",
    "valpo": "5",
    "rm": "13",
    "ohigg": "6",
    "maul": "7",
    "nubl": "16",
    "biob": "8",
    "arauc": "9",
    "rios": "14",
    "lagos": "10",
    "ayse": "11",
    "magal": "12",
}


def finite_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        if isinstance(val, str):
            cleaned = val.strip().replace(" ", "")
            # Manejar separador decimal coma o punto
            if "," in cleaned and "." in cleaned:
                cleaned = cleaned.replace(".", "").replace(",", ".")
            elif "," in cleaned:
                cleaned = cleaned.replace(",", ".")
            num = float(cleaned)
        else:
            num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def safe_int(val: Any) -> int | None:
    f = finite_float(val)
    if f is None:
        return None
    return int(round(f))


def epoch_ms_to_chile(ms: Any) -> tuple[str | None, str | None]:
    """Convierte epoch UTC real en milisegundos (EditDate/CreationDate) a hora de Chile."""
    f = finite_float(ms)
    if f is None or f <= 0:
        return None, None
    try:
        dt = datetime.fromtimestamp(f / 1000.0, tz=timezone.utc).astimezone(CHILE_TZ)
        return dt.isoformat(), dt.strftime("%d/%m/%Y %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return None, None


def arcgis_local_ms_to_chile(ms: Any) -> tuple[str | None, str | None, int | None]:
    """CONAF incendios_base almacena hora local de Chile codificada como epoch UTC; interpreta directo en America/Santiago."""
    f = finite_float(ms)
    if f is None or f <= 0:
        return None, None, None
    try:
        dt_cl = datetime.fromtimestamp(f / 1000.0, tz=timezone.utc).replace(tzinfo=None).replace(tzinfo=CHILE_TZ)
        return dt_cl.isoformat(), dt_cl.strftime("%d/%m/%Y %H:%M:%S"), int(dt_cl.timestamp() * 1000)
    except (OSError, OverflowError, ValueError):
        return None, None, None


def normalize_region_code(reg_id: Any = None, region_name: str | None = None) -> str:
    if reg_id is not None and str(reg_id).strip() in REGIONES:
        return str(reg_id).strip()
    if region_name:
        key = str(region_name).strip().lower()
        if key in _REGION_NAME_TO_CODE:
            return _REGION_NAME_TO_CODE[key]
        for k, code in _REGION_NAME_TO_CODE.items():
            if k in key:
                return code
    return ""


def normalize_estado(raw: Any) -> str:
    text = str(raw or "").strip()
    low = text.lower()
    if "combate" in low:
        return "En combate"
    if "trayecto" in low:
        return "En trayecto"
    if "observa" in low:
        return "Bajo observación"
    if "control" in low:
        return "Controlado"
    if "exting" in low:
        return "Extinguido"
    return text or "Sin estado"


def _parse_int_cell(text: str) -> int:
    cleaned = re.sub(r"[^\d-]", "", text or "")
    try:
        return int(cleaned) if cleaned else 0
    except ValueError:
        return 0


def _parse_float_cell(text: str) -> float:
    m = re.search(r"-?\d+(?:[.,]\d+)?", (text or "").replace(" ", ""))
    if not m:
        return 0.0
    f = finite_float(m.group(0))
    return round(f, 2) if f is not None else 0.0


def _parse_comparison_cell(text: str) -> dict[str, Any]:
    """Parsea celdas como '(+180%) 5' o '(-34%) 61.11'."""
    raw = (text or "").strip()
    pct = None
    m_pct = re.search(r"\(([+-]?\d+(?:[.,]\d+)?)%\)", raw)
    if m_pct:
        pct = finite_float(m_pct.group(1))
    after = re.sub(r"\([^)]*\)", "", raw).strip()
    val = finite_float(after)
    return {"raw": raw, "valor": val, "variacion_pct": pct}


class ConafClient:
    """Cliente HTTP resiliente para ArcGIS REST (CONAF/GEPRIF) y SIDCO HTML."""

    def __init__(self, timeout: tuple[int, int] = (10, 25)) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "CONAF-Fire-Monitor/1.0 (ObsidianHUD; contacto-local)",
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
        })
        retry = Retry(
            total=3,
            backoff_factor=0.8,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def _query_arcgis_geojson(
        self,
        service_name: str,
        where: str = "1=1",
        out_fields: str = "*",
        order_by: str | None = None,
        max_records: int = 1000,
        paginate: bool = False,
        max_allowable_offset: float | None = None,
    ) -> dict[str, Any]:
        url = f"{ARCGIS_ROOT}/{service_name}/FeatureServer/0/query"
        all_features: list[dict[str, Any]] = []
        offset = 0
        page_size = min(max_records, 1000)

        while True:
            params: dict[str, Any] = {
                "where": where,
                "outFields": out_fields,
                "f": "geojson",
                "resultRecordCount": page_size,
                "resultOffset": offset,
            }
            if order_by:
                params["orderByFields"] = order_by
            if max_allowable_offset is not None:
                params["maxAllowableOffset"] = max_allowable_offset

            resp = self.session.get(url, params=params, timeout=self.timeout, verify=True)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and "error" in payload:
                err = payload["error"]
                raise RuntimeError(f"ArcGIS error en {service_name}: {err.get('message', err)}")

            feats = payload.get("features") or []
            all_features.extend(feats)

            if not paginate or len(feats) < page_size or len(all_features) >= max_records:
                break
            offset += len(feats)

        return {"type": "FeatureCollection", "features": all_features[:max_records]}

    # ----------------------------------------------------------------- Incendios base
    def fetch_incendios_base(self, max_records: int = 2500) -> list[dict[str, Any]]:
        fc = self._query_arcgis_geojson(
            "incendios_base",
            where="1=1",
            out_fields="*",
            order_by="f_inicio DESC",
            max_records=max_records,
            paginate=True,
        )
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for feat in fc.get("features", []):
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") if geom.get("type") == "Point" else None

            lon = finite_float(props.get("lon"))
            lat = finite_float(props.get("lat"))
            if (lon is None or lat is None) and isinstance(coords, list) and len(coords) >= 2:
                lon = finite_float(coords[0])
                lat = finite_float(coords[1])

            # Validar rango geográfico de Chile
            if lat is not None and lon is not None:
                if not (-60.0 <= lat <= -17.0 and -112.0 <= lon <= -65.0):
                    lat, lon = None, None

            raw_id = props.get("id") or props.get("ObjectId") or props.get("OBJECTID")
            fire_id = str(raw_id) if raw_id is not None else f"obj-{len(items)}"
            if fire_id in seen_ids:
                continue
            seen_ids.add(fire_id)

            reg_code = normalize_region_code(props.get("reg_id"), props.get("region"))
            reg_name = REGIONES.get(reg_code) or str(props.get("region") or "").strip() or "Sin región"
            estado = normalize_estado(props.get("estado"))
            sup = finite_float(props.get("sup_total"))
            sup_ha = round(sup, 2) if sup is not None and sup >= 0 else 0.0

            inicio_iso, inicio_cl, inicio_ms_cl = arcgis_local_ms_to_chile(props.get("f_inicio"))
            control_iso, control_cl, _ = arcgis_local_ms_to_chile(props.get("f_control"))
            ext_iso, ext_cl, _ = arcgis_local_ms_to_chile(props.get("f_extincion"))

            items.append({
                "id": fire_id,
                "object_id": safe_int(props.get("ObjectId") or props.get("OBJECTID")),
                "nombre": str(props.get("nombre") or "Sin nombre").strip(),
                "estado": estado,
                "sup_total": sup_ha,
                "lat": round(lat, 6) if lat is not None else None,
                "lon": round(lon, 6) if lon is not None else None,
                "region_codigo": reg_code,
                "region": reg_name,
                "provincia": str(props.get("provincia") or "").strip(),
                "comuna": str(props.get("comuna") or "").strip(),
                "ambito": str(props.get("ambito") or "CONAF").strip(),
                "comb_inicial": str(props.get("comb_inicial") or "").strip() or None,
                "snaspe": str(props.get("snaspe") or "").strip() or None,
                "num_reg": safe_int(props.get("num_reg")),
                "f_inicio_ms": inicio_ms_cl,
                "f_inicio_iso": inicio_iso,
                "f_inicio_cl": inicio_cl or "--",
                "f_control_iso": control_iso,
                "f_control_cl": control_cl or "--",
                "f_extincion_iso": ext_iso,
                "f_extincion_cl": ext_cl or "--",
                "dia_nom": str(props.get("dia_nom") or "").strip(),
                "rango_hora": safe_int(props.get("rango_hora")),
                "fuente": "CONAF / GEPRIF (incendios_base)",
            })

        return items

    # ----------------------------------------------------------------- Focos de calor FIRMS
    @staticmethod
    def _load_firms_key() -> str:
        env_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
        if env_key:
            return env_key
        key_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", ".firms_key")
        if os.path.exists(key_path):
            try:
                with open(key_path, "r", encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                pass
        return ""

    def fetch_firms(self, max_records: int = 400) -> dict[str, Any]:
        map_key = self._load_firms_key()
        if map_key:
            try:
                url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{map_key}/VIIRS_NOAA20_NRT/-76,-56,-66,-17/2"
                resp = self.session.get(url, timeout=self.timeout, verify=True)
                resp.raise_for_status()
                text = resp.text.strip()
                if text and not text.startswith("Invalid"):
                    reader = csv.DictReader(io.StringIO(text))
                    clean_nrt: list[dict[str, Any]] = []
                    for idx, row in enumerate(reader):
                        lat = finite_float(row.get("latitude"))
                        lon = finite_float(row.get("longitude"))
                        if lat is None or lon is None:
                            continue
                        acq_date = str(row.get("acq_date") or "").strip()
                        acq_time = str(row.get("acq_time") or "").strip().zfill(4)
                        local_str = f"{acq_date} {acq_time[:2]}:{acq_time[2:]}"
                        try:
                            dt_utc = datetime.strptime(f"{acq_date} {acq_time}", "%Y-%m-%d %H%M").replace(tzinfo=timezone.utc)
                            local_str = dt_utc.astimezone(CHILE_TZ).strftime("%d-%m-%Y %H:%M")
                        except ValueError:
                            pass
                        frp = finite_float(row.get("frp"))
                        clean_nrt.append({
                            "type": "Feature",
                            "geometry": {"type": "Point", "coordinates": [round(lon, 5), round(lat, 5)]},
                            "properties": {
                                "fid": idx + 1,
                                "lat": round(lat, 5),
                                "lon": round(lon, 5),
                                "acq_date": acq_date,
                                "acq_time": acq_time,
                                "localtime": local_str,
                                "satellite": str(row.get("satellite") or "VIIRS_SNPP_NRT").strip(),
                                "instrument": str(row.get("instrument") or "VIIRS").strip(),
                                "confidence": str(row.get("confidence") or "").strip(),
                                "frp": round(frp, 2) if frp is not None else None,
                                "daynight": str(row.get("daynight") or "").strip(),
                                "region": "Chile (NASA FIRMS NRT)",
                                "region_codigo": "",
                                "provincia": "",
                                "comuna": f"Foco {round(lat, 2)}, {round(lon, 2)}",
                            },
                        })
                    clean_nrt.sort(key=lambda ft: (ft["properties"]["acq_date"], ft["properties"]["acq_time"]), reverse=True)
                    return {"type": "FeatureCollection", "features": clean_nrt[:max_records]}
            except Exception as e:
                log.warning("Fallo consultando NASA FIRMS NRT, usando respaldo CONAF: %s", e)

        fc = self._query_arcgis_geojson(
            "firms",
            where="1=1",
            out_fields="FID,latitude,longitude,acq_date,acq_time,satellite,instrument,confidence,frp,daynight,datetime,localtime,reg,prov,com,nom_minrel",
            order_by="FID DESC",
            max_records=max_records,
            paginate=False,
        )
        clean_features: list[dict[str, Any]] = []
        for feat in fc.get("features", []):
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") if geom.get("type") == "Point" else None
            lat = finite_float(props.get("latitude"))
            lon = finite_float(props.get("longitude"))
            if (lat is None or lon is None) and isinstance(coords, list) and len(coords) >= 2:
                lon = finite_float(coords[0])
                lat = finite_float(coords[1])
            if lat is None or lon is None:
                continue
            frp = finite_float(props.get("frp"))
            reg_code = normalize_region_code(None, props.get("reg") or props.get("nom_minrel"))
            clean_features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 5), round(lat, 5)]},
                "properties": {
                    "fid": safe_int(props.get("FID")),
                    "lat": round(lat, 5),
                    "lon": round(lon, 5),
                    "acq_date": str(props.get("acq_date") or "").strip(),
                    "acq_time": str(props.get("acq_time") or "").strip(),
                    "localtime": str(props.get("localtime") or props.get("datetime") or "").strip(),
                    "satellite": str(props.get("satellite") or "FIRMS").strip(),
                    "instrument": str(props.get("instrument") or "").strip(),
                    "confidence": str(props.get("confidence") or "").strip(),
                    "frp": round(frp, 2) if frp is not None else None,
                    "daynight": str(props.get("daynight") or "").strip(),
                    "region": str(props.get("reg") or REGIONES.get(reg_code, "")).strip(),
                    "region_codigo": reg_code,
                    "provincia": str(props.get("prov") or "").strip(),
                    "comuna": str(props.get("com") or "").strip(),
                },
            })
        return {"type": "FeatureCollection", "features": clean_features}

    # ----------------------------------------------------------------- Perímetros finales / en curso
    def fetch_perimetros(self, max_records: int = 200) -> dict[str, Any]:
        fc = self._query_arcgis_geojson(
            "Perimetro_final",
            where="1=1",
            out_fields="OBJECTID,ID_IF,REGION,Superficie_hectareas,Nivel_complejidad,Patron_propagacion,Fuego_copas,Columna_humo,Vel_propagacion_media,Vel_propagacion_max,CreationDate,EditDate",
            order_by="EditDate DESC",
            max_records=max_records,
            paginate=False,
            max_allowable_offset=0.0004,
        )
        clean_features: list[dict[str, Any]] = []
        for feat in fc.get("features", []):
            geom = feat.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            props = feat.get("properties") or {}
            sup = finite_float(props.get("Superficie_hectareas"))
            _, edit_cl = epoch_ms_to_chile(props.get("EditDate") or props.get("CreationDate"))
            reg_code = normalize_region_code(None, props.get("REGION"))
            clean_features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "object_id": safe_int(props.get("OBJECTID")),
                    "id_if": str(props.get("ID_IF") or "Perímetro sin ID").strip(),
                    "region": REGIONES.get(reg_code) or str(props.get("REGION") or "").strip(),
                    "region_codigo": reg_code,
                    "superficie_ha": round(sup, 2) if sup is not None else None,
                    "nivel_complejidad": str(props.get("Nivel_complejidad") or "").strip() or None,
                    "patron_propagacion": str(props.get("Patron_propagacion") or "").strip() or None,
                    "fuego_copas": str(props.get("Fuego_copas") or "").strip() or None,
                    "columna_humo": str(props.get("Columna_humo") or "").strip() or None,
                    "fecha_actualizacion": edit_cl or "--",
                },
            })
        return {"type": "FeatureCollection", "features": clean_features}

    # ----------------------------------------------------------------- Botón Rojo
    def fetch_boton_rojo(self, max_records: int = 500) -> dict[str, Any]:
        fc = self._query_arcgis_geojson(
            "Boton_Rojo_2feb",
            where="1=1",
            out_fields="FID,date,com_id,SUM_br_ha,horas,reg,prov,com,nom_minrel,com_ha,proportion",
            order_by="SUM_br_ha DESC",
            max_records=max_records,
            paginate=False,
            max_allowable_offset=0.002,
        )
        clean_features: list[dict[str, Any]] = []
        for feat in fc.get("features", []):
            geom = feat.get("geometry")
            if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            props = feat.get("properties") or {}
            br_ha = finite_float(props.get("SUM_br_ha"))
            prop = finite_float(props.get("proportion"))
            reg_code = normalize_region_code(None, props.get("reg") or props.get("nom_minrel"))
            clean_features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "fid": safe_int(props.get("FID")),
                    "fecha": str(props.get("date") or "").strip(),
                    "comuna": str(props.get("com") or "").strip(),
                    "provincia": str(props.get("prov") or "").strip(),
                    "region": str(props.get("reg") or REGIONES.get(reg_code, "")).strip(),
                    "region_codigo": reg_code,
                    "superficie_br_ha": round(br_ha, 2) if br_ha is not None else None,
                    "horas": safe_int(props.get("horas")),
                    "proporcion_pct": round(prop * 100.0, 1) if prop is not None else None,
                },
            })
        return {"type": "FeatureCollection", "features": clean_features}

    # ----------------------------------------------------------------- Puntos de Inicio
    def fetch_puntos_inicio(self, max_records: int = 250) -> dict[str, Any]:
        fc = self._query_arcgis_geojson(
            "Punto_de_Inicio",
            where="ID_IF IS NOT NULL",
            out_fields="OBJECTID,ID_IF,REGION,Causa_Estimada,Observaciones,Predio,CreationDate,EditDate",
            order_by="EditDate DESC",
            max_records=max_records,
            paginate=False,
        )
        clean_features: list[dict[str, Any]] = []
        for feat in fc.get("features", []):
            geom = feat.get("geometry")
            if not geom or geom.get("type") != "Point":
                continue
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            lon = finite_float(coords[0])
            lat = finite_float(coords[1])
            if lat is None or lon is None:
                continue
            props = feat.get("properties") or {}
            _, edit_cl = epoch_ms_to_chile(props.get("EditDate") or props.get("CreationDate"))
            reg_code = normalize_region_code(None, props.get("REGION"))
            clean_features.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 5), round(lat, 5)]},
                "properties": {
                    "object_id": safe_int(props.get("OBJECTID")),
                    "id_if": str(props.get("ID_IF") or "Sin ID").strip(),
                    "region": REGIONES.get(reg_code) or str(props.get("REGION") or "").strip(),
                    "region_codigo": reg_code,
                    "causa_estimada": str(props.get("Causa_Estimada") or "En investigación").strip(),
                    "observaciones": str(props.get("Observaciones") or "").strip(),
                    "predio": str(props.get("Predio") or "").strip(),
                    "fecha": edit_cl or "--",
                },
            })
        return {"type": "FeatureCollection", "features": clean_features}

    # ----------------------------------------------------------------- SIDCO HTML (Ocurrencia Nacional)
    def fetch_ocurrencia_nacional(self) -> dict[str, Any]:
        resp = self.session.get(CONAF_OCURRENCIA_URL, timeout=self.timeout, verify=True)
        resp.raise_for_status()
        # CONAF sirve UTF-8 sin charset en cabecera HTTP; decodificar UTF-8 con reemplazo seguro
        html = resp.content.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")

        fecha_reporte = ""
        for h in soup.find_all(["h2", "h3"]):
            txt = h.get_text(" ", strip=True)
            m = re.search(r"A las\s+\d{1,2}:\d{2}\s+horas\s+del\s+.+", txt, re.IGNORECASE)
            if m:
                fecha_reporte = m.group(0).strip()
                break

        tables = soup.find_all("table")
        reporte_dia: list[dict[str, Any]] = []
        totales_dia: dict[str, Any] = {
            "total": 0,
            "bajo_observacion": 0,
            "en_combate": 0,
            "controlado": 0,
            "extinguido_hoy": 0,
            "superficie_ha": 0.0,
        }
        resumen_acumulado: list[dict[str, Any]] = []
        totales_acumulado: dict[str, Any] = {}
        incendios_magnitud: list[dict[str, Any]] = []

        for tbl in tables:
            rows = tbl.find_all("tr")
            if not rows:
                continue
            header_cells = [c.get_text(" ", strip=True) for c in rows[0].find_all(["th", "td"])]
            header_joined = " ".join(header_cells).lower()

            # Tabla 1: Reporte del día
            if "total incendios" in header_joined and "en combate" in header_joined:
                for row in rows[1:]:
                    cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
                    if len(cells) < 7:
                        continue
                    reg = cells[0].strip()
                    if not reg:
                        continue
                    entry = {
                        "region": reg,
                        "region_codigo": normalize_region_code(None, reg),
                        "total": _parse_int_cell(cells[1]),
                        "bajo_observacion": _parse_int_cell(cells[2]),
                        "en_combate": _parse_int_cell(cells[3]),
                        "controlado": _parse_int_cell(cells[4]),
                        "extinguido_hoy": _parse_int_cell(cells[5]),
                        "superficie_ha": _parse_float_cell(cells[6]),
                    }
                    if reg.lower() == "total":
                        totales_dia = {k: v for k, v in entry.items() if k not in ("region", "region_codigo")}
                    else:
                        reporte_dia.append(entry)

            # Tabla 2: Resumen acumulado vs quinquenio
            elif "número de incendios" in header_joined or "numero de incendios" in header_joined:
                # Extraer etiquetas de periodo desde la fila 1 si existe
                period_labels = []
                if len(rows) > 1:
                    period_labels = [c.get_text(" ", strip=True) for c in rows[1].find_all(["th", "td"])]
                for row in rows[2:]:
                    cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
                    if len(cells) < 7:
                        continue
                    reg = cells[0].strip()
                    if not reg:
                        continue
                    # Columnas: [0]Región, [1]Actual N, [2]Ant N, [3]Quinq N, [4]vacía, [5]Actual Ha, [6]Ant Ha, [7]Quinq Ha
                    # Manejo flexible si hay 7 u 8 celdas
                    if len(cells) >= 8:
                        n_act, n_ant, n_qui = cells[1], cells[2], cells[3]
                        h_act, h_ant, h_qui = cells[5], cells[6], cells[7]
                    else:
                        n_act, n_ant, n_qui = cells[1], cells[2], cells[3]
                        h_act, h_ant, h_qui = cells[4], cells[5], cells[6]

                    entry = {
                        "region": reg,
                        "region_codigo": normalize_region_code(None, reg),
                        "incendios_actual": _parse_int_cell(n_act),
                        "incendios_anterior": _parse_comparison_cell(n_ant),
                        "incendios_quinquenio": _parse_comparison_cell(n_qui),
                        "superficie_actual": _parse_float_cell(h_act),
                        "superficie_anterior": _parse_comparison_cell(h_ant),
                        "superficie_quinquenio": _parse_comparison_cell(h_qui),
                    }
                    if reg.lower() == "total":
                        totales_acumulado = entry
                    else:
                        resumen_acumulado.append(entry)

            # Tabla 3: Incendios de magnitud vigente
            elif "provincia" in header_joined and "comuna" in header_joined and "estado" in header_joined:
                for row in rows[1:]:
                    cells = [c.get_text(" ", strip=True) for c in row.find_all(["th", "td"])]
                    if len(cells) < 8 or not any(cells):
                        continue
                    incendios_magnitud.append({
                        "region": cells[0],
                        "region_codigo": normalize_region_code(None, cells[0]),
                        "provincia": cells[1],
                        "comuna": cells[2],
                        "nombre": cells[3],
                        "ambito": cells[4],
                        "fecha_inicio": cells[5],
                        "superficie_ha": _parse_float_cell(cells[6]),
                        "estado": normalize_estado(cells[7]),
                    })

        return {
            "fecha_reporte": fecha_reporte,
            "reporte_dia": reporte_dia,
            "totales_dia": totales_dia,
            "resumen_acumulado": resumen_acumulado,
            "totales_acumulado": totales_acumulado,
            "incendios_magnitud": incendios_magnitud,
            "fuente": CONAF_OCURRENCIA_URL,
        }
