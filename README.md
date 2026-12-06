# CONAF Fire Monitor

Aplicación web de monitoreo de incendios forestales y alertas en tiempo real para **Chile**, conectada directamente con los servicios oficiales de **CONAF / GEPRIF (ArcGIS REST)**, **SIDCO (Resumen Nacional)**, **IGM / SIDCO (MapServer)** y **NASA FIRMS NRT (`VIIRS_NOAA20_NRT`)**.

> **Aviso importante:** Esta web es una herramienta informativa y **no reemplaza las alertas de SENAPRED ni de las autoridades**. Ante riesgo real, prioriza siempre los canales oficiales de emergencia.

![Interfaz Obsidian HUD de CONAF Fire Monitor](docs/captura_interfaz.png)

---

## Novedades `v1.1.0`

- **Backend ASGI Asíncrono (`FastAPI + Uvicorn + Pydantic`):**
  - Migración completa desde Flask + Waitress a **FastAPI + Uvicorn**, con validación estricta de payloads mediante **Pydantic**, middleware de cabeceras de seguridad (`CSP`, `X-Frame-Options: DENY`, `nosniff`), protección CSRF y límite de tamaño de peticiones (`8 KB`).
- **Instalador y Lanzador Automático (`iniciar_monitor.bat`):**
  - Verifica si Python está instalado (con instalación asistida vía `winget` si falta), crea el entorno virtual `.venv`, instala `requirements.txt` y abre automáticamente `http://127.0.0.1:5050` en el navegador.
- **Historial Completo + Filtros Avanzados + Ficha PDF SIDCO:**
  - Combina alertas históricas con todos los incendios registrados de la temporada (`data/incendios.db`).
  - Filtros por estado real (`En combate`, `En trayecto`, `Bajo observación`, `Controlado`, `Extinguido`), **Día (`01`–`31`)**, **Mes**, **Año**, **Región** y **Comuna**.
  - Botón **`PDF`** por cada fila para descargar la **Ficha Oficial de Siniestro SIDCO / CONAF** generada en A4 vía Edge/Chrome headless.

---

## Características principales (`v1.0.0`)

1. **Mapa Satelital + Capas Oficiales (`Satelital + Calles (Google)`, `Esri`, `Oscuro Detallado (OSM)`):**
   - Vista inicial enfocada en incendios **`En combate`** con ícono de fuego pulsante y simulación visual del área afectada (`L.circle` en metros cuadrados según hectáreas reportadas por CONAF).
   - Capas superponibles: **IGM / SIDCO (MapServer)** activa por defecto, **Focos de calor NASA FIRMS**, **Perímetros (`Perimetro_final`)**, **Botón Rojo (`Boton_Rojo_2feb`)** y **Puntos de Inicio (`Punto_de_Inicio`)**.
2. **Modelo Predictivo NASA FIRMS (Chile):**
   - Evalúa clústeres térmicos (`VIIRS_NOAA20_NRT`) combinando **FRP (MW)**, **confianza satelital**, **agrupación espacial** y cruce territorial con **Botón Rojo** / incendios activos.
   - Botón en la barra superior y tarjeta KPI **Predictivo FIRMS** con cambio automático a rojo neón animado cuando la probabilidad máxima supera el **70% (`ALTA`)**.
   - Al seleccionar un clúster térmico, muestra únicamente ese clúster en el mapa.
3. **Panel Lateral y Modal Unificado `Historial & SIDCO`:**
   - **Alertas activas**: muestra incendios vigentes del año en curso (`En combate` y `En trayecto`), botón de **Umbrales** regionales, hora de inicio, tiempo transcurrido y última sincronización.
   - **Incendios**: mantiene el registro operativo (vigentes + `Extinguido` últimos 30 días) ordenado por prioridad.
   - **Historial & SIDCO**: incluye el historial persistente de alertas y las 3 tablas oficiales de SIDCO (**Reporte del Día**, **Acumulado vs Quinquenio** e **Incendios de Magnitud**), cada una con exportación nativa a **Excel (`.xlsx`)** estilizado (`#0F172A`, bordes `#CBD5E1`, ancho automático y fechas `DD-MM-YYYY HH:MM:SS`).
4. **Alertas Sonoras, Notificaciones de Escritorio, Correo y WhatsApp:**
   - Sirena de bomberos sintetizada con **Web Audio API** (sin archivos externos).
   - Notificaciones de escritorio activas por defecto (con banner de autorización si falta permiso).
   - Suscripciones de alerta por correo multi-usuario en **SQLite WAL** (`SMTP TLS` / `Resend API`) y botones **Copiar datos** formateados para **WhatsApp**.
5. **Persistencia Local SQLite WAL + Caché cada 5 minutos:**
   - Sincronización automática en segundo plano cada **300 s** respetando los términos de uso de CONAF, con persistencia en `data/incendios.db` (`incendios`, `sync_snapshots`, `alerts_history`, `firms_hotspots`, `sidco_reporte_dia`).

---

## Instalación y ejecución local

### Opción 1: Automática en Windows (1 clic)
Haz doble clic en **`iniciar_monitor.bat`**. El script verifica Python, crea `.venv`, instala todas las dependencias de `requirements.txt`, inicia Uvicorn y abre el navegador en `http://127.0.0.1:5050`.

### Opción 2: Manual
```bash
pip install -r requirements.txt
python app.py
```

Por defecto escucha en `http://127.0.0.1:5050` (configurable vía `APP_HOST` y `APP_PORT`).

### Variables de entorno opcionales
- `FIRMS_MAP_KEY`: clave gratuita de NASA FIRMS para focos térmicos NRT en Chile (también soportada en `data/.firms_key`).
- `INCENDIOS_SYNC_INTERVAL`: intervalo de sincronización en segundos (por defecto `300`).
- `INCENDIOS_ADMIN_TOKEN`: token opcional si se expone fuera de `localhost`.
