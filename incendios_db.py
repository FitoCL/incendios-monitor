"""
Persistencia local en SQLite (WAL) para los registros de incendios y snapshots cada 5 minutos.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from typing import Any


class IncendiosDB:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS incendios (
                    id TEXT PRIMARY KEY,
                    nombre TEXT NOT NULL,
                    estado TEXT NOT NULL,
                    sup_total REAL NOT NULL DEFAULT 0,
                    lat REAL,
                    lon REAL,
                    region_codigo TEXT,
                    region TEXT,
                    provincia TEXT,
                    comuna TEXT,
                    ambito TEXT,
                    f_inicio_cl TEXT,
                    f_control_cl TEXT,
                    f_extincion_cl TEXT,
                    snaspe TEXT,
                    updated_at_iso TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sync_iso TEXT NOT NULL,
                    sync_cl TEXT NOT NULL,
                    total_temporada INTEGER NOT NULL,
                    en_combate INTEGER NOT NULL,
                    en_trayecto INTEGER NOT NULL,
                    bajo_observacion INTEGER NOT NULL,
                    controlados INTEGER NOT NULL,
                    extinguidos INTEGER NOT NULL,
                    superficie_activos_ha REAL NOT NULL,
                    superficie_temporada_ha REAL NOT NULL,
                    sidco_total_dia INTEGER NOT NULL DEFAULT 0,
                    sidco_superficie_dia REAL NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alerts_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp_iso TEXT NOT NULL,
                    fecha_cl TEXT NOT NULL,
                    nivel TEXT NOT NULL,
                    titulo TEXT NOT NULL,
                    estado TEXT NOT NULL,
                    region TEXT,
                    comuna TEXT,
                    superficie_ha REAL,
                    detalle TEXT,
                    fire_id TEXT,
                    UNIQUE(timestamp_iso, titulo, nivel, estado)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS firms_hotspots (
                    uid TEXT PRIMARY KEY,
                    acq_date TEXT,
                    acq_time TEXT,
                    localtime TEXT,
                    satellite TEXT,
                    instrument TEXT,
                    confidence TEXT,
                    frp REAL,
                    daynight TEXT,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    region TEXT,
                    comuna TEXT,
                    updated_at_iso TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sidco_reporte_dia (
                    region TEXT PRIMARY KEY,
                    fecha_reporte TEXT,
                    total INTEGER NOT NULL DEFAULT 0,
                    bajo_observacion INTEGER NOT NULL DEFAULT 0,
                    en_combate INTEGER NOT NULL DEFAULT 0,
                    controlado INTEGER NOT NULL DEFAULT 0,
                    extinguido_hoy INTEGER NOT NULL DEFAULT 0,
                    superficie_ha REAL NOT NULL DEFAULT 0,
                    updated_at_iso TEXT NOT NULL
                )
            """)
            conn.commit()

    def save_sync(
        self,
        incendios: list[dict[str, Any]],
        sync_iso: str,
        sync_cl: str,
        kpis: dict[str, Any],
        totales_dia: dict[str, Any],
        alerts_history: list[dict[str, Any]] | None = None,
        firms_features: list[dict[str, Any]] | None = None,
        ocurrencia: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, self._conn() as conn:
            conn.executemany(
                """
                INSERT INTO incendios (
                    id, nombre, estado, sup_total, lat, lon, region_codigo, region,
                    provincia, comuna, ambito, f_inicio_cl, f_control_cl, f_extincion_cl,
                    snaspe, updated_at_iso
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    nombre = excluded.nombre,
                    estado = excluded.estado,
                    sup_total = excluded.sup_total,
                    lat = excluded.lat,
                    lon = excluded.lon,
                    region_codigo = excluded.region_codigo,
                    region = excluded.region,
                    provincia = excluded.provincia,
                    comuna = excluded.comuna,
                    ambito = excluded.ambito,
                    f_inicio_cl = excluded.f_inicio_cl,
                    f_control_cl = excluded.f_control_cl,
                    f_extincion_cl = excluded.f_extincion_cl,
                    snaspe = excluded.snaspe,
                    updated_at_iso = excluded.updated_at_iso
                """,
                [
                    (
                        str(f.get("id")),
                        f.get("nombre") or "",
                        f.get("estado") or "",
                        float(f.get("sup_total") or 0.0),
                        f.get("lat"),
                        f.get("lon"),
                        f.get("region_codigo") or "",
                        f.get("region") or "",
                        f.get("provincia") or "",
                        f.get("comuna") or "",
                        f.get("ambito") or "",
                        f.get("f_inicio_cl") or "",
                        f.get("f_control_cl") or "",
                        f.get("f_extincion_cl") or "",
                        f.get("snaspe") or "",
                        sync_iso,
                    )
                    for f in incendios
                ],
            )
            conn.execute(
                """
                INSERT INTO sync_snapshots (
                    sync_iso, sync_cl, total_temporada, en_combate, en_trayecto,
                    bajo_observacion, controlados, extinguidos, superficie_activos_ha,
                    superficie_temporada_ha, sidco_total_dia, sidco_superficie_dia
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sync_iso,
                    sync_cl,
                    int(kpis.get("temporada_total", 0)),
                    int(kpis.get("en_combate", 0)),
                    int(kpis.get("en_trayecto", 0)),
                    int(kpis.get("bajo_observacion", 0)),
                    int(kpis.get("controlados", 0)),
                    int(kpis.get("extinguidos", 0)),
                    float(kpis.get("superficie_activos_ha", 0.0)),
                    float(kpis.get("superficie_temporada_ha", 0.0)),
                    int(totales_dia.get("total", 0)),
                    float(totales_dia.get("superficie_ha", 0.0)),
                ),
            )
            if alerts_history:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO alerts_history (
                        timestamp_iso, fecha_cl, nivel, titulo, estado,
                        region, comuna, superficie_ha, detalle, fire_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            a.get("timestamp_iso") or sync_iso,
                            a.get("fecha_cl") or sync_cl,
                            a.get("nivel") or "",
                            a.get("titulo") or "",
                            a.get("estado") or "",
                            a.get("region") or "",
                            a.get("comuna") or "",
                            a.get("superficie_ha"),
                            a.get("detalle") or "",
                            str(a.get("fire_id") or ""),
                        )
                        for a in alerts_history
                    ],
                )
            if firms_features:
                conn.executemany(
                    """
                    INSERT INTO firms_hotspots (
                        uid, acq_date, acq_time, localtime, satellite, instrument,
                        confidence, frp, daynight, lat, lon, region, comuna, updated_at_iso
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(uid) DO UPDATE SET
                        frp = excluded.frp,
                        confidence = excluded.confidence,
                        updated_at_iso = excluded.updated_at_iso
                    """,
                    [
                        (
                            f"{p.get('acq_date','')}_{p.get('acq_time','')}_{p.get('lat')}_{p.get('lon')}",
                            p.get("acq_date") or "",
                            p.get("acq_time") or "",
                            p.get("localtime") or "",
                            p.get("satellite") or "",
                            p.get("instrument") or "",
                            str(p.get("confidence") or ""),
                            float(p.get("frp") or 0.0),
                            p.get("daynight") or "",
                            float(p.get("lat") or 0.0),
                            float(p.get("lon") or 0.0),
                            p.get("region") or "",
                            p.get("comuna") or "",
                            sync_iso,
                        )
                        for ft in firms_features
                        for p in [ft.get("properties") or {}]
                        if isinstance(p.get("lat"), (int, float)) and isinstance(p.get("lon"), (int, float))
                    ],
                )
            if ocurrencia and ocurrencia.get("reporte_dia"):
                fecha_rep = ocurrencia.get("fecha_reporte") or ""
                conn.executemany(
                    """
                    INSERT INTO sidco_reporte_dia (
                        region, fecha_reporte, total, bajo_observacion, en_combate,
                        controlado, extinguido_hoy, superficie_ha, updated_at_iso
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(region) DO UPDATE SET
                        fecha_reporte = excluded.fecha_reporte,
                        total = excluded.total,
                        bajo_observacion = excluded.bajo_observacion,
                        en_combate = excluded.en_combate,
                        controlado = excluded.controlado,
                        extinguido_hoy = excluded.extinguido_hoy,
                        superficie_ha = excluded.superficie_ha,
                        updated_at_iso = excluded.updated_at_iso
                    """,
                    [
                        (
                            r.get("region") or "",
                            fecha_rep,
                            int(r.get("total") or 0),
                            int(r.get("bajo_observacion") or 0),
                            int(r.get("en_combate") or 0),
                            int(r.get("controlado") or 0),
                            int(r.get("extinguido_hoy") or 0),
                            float(r.get("superficie_ha") or 0.0),
                            sync_iso,
                        )
                        for r in ocurrencia["reporte_dia"]
                        if r.get("region")
                    ],
                )
            conn.commit()
