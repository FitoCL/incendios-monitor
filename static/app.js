/* CONAF Fire Monitor — Obsidian HUD Frontend (Vanilla JS, CSP-safe, zero unescaped innerHTML) */
(() => {
  "use strict";

  const CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const IGM_MAPSERVER = document.querySelector('meta[name="igm-mapserver"]')?.content || "";

  const state = {
    region: "all",
    estado: "combate",
    search: "",
    basemap: "google_hybrid",
    soundEnabled: true,
    notifyEnabled: false,
    incendios: [],
    alertas: [],
    summary: null,
    knownCriticalIds: new Set(),
    initialLoadDone: false,
    activeLayers: {
      firms: false,
      perimetros: false,
      boton_rojo: false,
      puntos_inicio: false,
      igm: true,
    },
    selectedPoint: null,
  };

  // --------------------------------------------------------------------------- DOM helpers (seguridad XSS)
  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined) continue;
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, String(v));
    }
    for (const c of children) {
      if (c === null || c === undefined) continue;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }

  function showToast(msg, durationMs = 3600) {
    const t = $("toast");
    t.textContent = msg;
    t.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => t.classList.add("hidden"), durationMs);
  }

  async function copyForWhatsApp(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      }
      showToast("Datos copiados al portapapeles para enviar por WhatsApp.");
    } catch (err) {
      showToast("No se pudo copiar automáticamente.");
    }
  }

  // --------------------------------------------------------------------------- Reloj oficial de Chile
  function startChileClock() {
    const fmtTime = new Intl.DateTimeFormat("es-CL", {
      timeZone: "America/Santiago",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
    const fmtDate = new Intl.DateTimeFormat("es-CL", {
      timeZone: "America/Santiago",
      weekday: "short",
      day: "numeric",
      month: "short",
      year: "numeric",
    });
    const tick = () => {
      const now = new Date();
      $("chile-clock-time").textContent = fmtTime.format(now);
      $("chile-clock-date").textContent = fmtDate.format(now);
    };
    tick();
    setInterval(tick, 1000);
  }

  // --------------------------------------------------------------------------- Web Audio API (sin archivos externos)
  function playAlertSound(level = "CRITICO") {
    if (!state.soundEnabled) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const now = ctx.currentTime;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.connect(gain);
      gain.connect(ctx.destination);

      if (level === "CRITICO") {
        // Sirena de bomberos (wail dual con filtro pasa-bajos)
        const osc2 = ctx.createOscillator();
        const filter = ctx.createBiquadFilter();
        filter.type = "lowpass";
        filter.frequency.setValueAtTime(2200, now);

        osc.type = "sawtooth";
        osc2.type = "triangle";

        // Ciclo 1: subida y bajada clásica de sirena de bomberos
        osc.frequency.setValueAtTime(420, now);
        osc.frequency.exponentialRampToValueAtTime(980, now + 0.45);
        osc.frequency.exponentialRampToValueAtTime(440, now + 0.90);
        osc.frequency.exponentialRampToValueAtTime(980, now + 1.35);
        osc.frequency.exponentialRampToValueAtTime(420, now + 1.80);

        osc2.frequency.setValueAtTime(423, now);
        osc2.frequency.exponentialRampToValueAtTime(986, now + 0.45);
        osc2.frequency.exponentialRampToValueAtTime(443, now + 0.90);
        osc2.frequency.exponentialRampToValueAtTime(986, now + 1.35);
        osc2.frequency.exponentialRampToValueAtTime(423, now + 1.80);

        gain.gain.setValueAtTime(0.001, now);
        gain.gain.linearRampToValueAtTime(0.11, now + 0.08);
        gain.gain.setValueAtTime(0.11, now + 1.55);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 1.85);

        osc.disconnect();
        osc.connect(filter);
        osc2.connect(filter);
        filter.connect(gain);

        osc.start(now);
        osc2.start(now);
        osc.stop(now + 1.86);
        osc2.stop(now + 1.86);
        setTimeout(() => ctx.close().catch(() => {}), 2000);
        return;
      } else {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(520, now);
        gain.gain.setValueAtTime(0.06, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.25);
        osc.start(now);
        osc.stop(now + 0.26);
      }
      setTimeout(() => ctx.close().catch(() => {}), 700);
    } catch (_) {
      // Ignorar si el navegador bloquea autoplay antes de interacción
    }
  }

  function sendDesktopNotification(title, body) {
    if (!state.notifyEnabled || !("Notification" in window) || Notification.permission !== "granted") return;
    try {
      new Notification(title, { body, icon: "/static/logo.svg" });
    } catch (_) {}
  }

  // --------------------------------------------------------------------------- Mapa Leaflet
  const map = L.map("map", {
    center: [-35.6751, -71.543],
    zoom: 6,
    zoomControl: false,
    preferCanvas: true,
  });
  L.control.zoom({ position: "bottomleft" }).addTo(map);

  const BASEMAPS = {
    google_hybrid: L.tileLayer("https://mt1.google.com/vt/lyrs=y&x={x}&y={y}&z={z}", {
      attribution: "Imagery &copy; Google | Datos: CONAF",
      maxZoom: 20,
    }),
    sat: L.layerGroup([
      L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
        attribution: "Imagery &copy; Esri | Datos: CONAF",
        maxZoom: 18,
      }),
      L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}", {
        maxZoom: 18,
      }),
      L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}", {
        maxZoom: 18,
      }),
    ]),
    dark_osm: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap | Datos: CONAF",
      maxZoom: 19,
      className: "dark-osm-tiles",
    }),
    esri_dark: L.layerGroup([
      L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}", {
        attribution: "Tiles &copy; Esri | Datos: CONAF",
        maxZoom: 16,
      }),
      L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}", {
        maxZoom: 16,
      }),
    ]),
    topo: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}", {
      attribution: "Tiles &copy; Esri | Datos: CONAF",
      maxZoom: 18,
    }),
    light: L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap | Datos: CONAF",
      maxZoom: 19,
    }),
  };

  let currentBasemap = BASEMAPS.google_hybrid.addTo(map);

  const firesLayer = L.layerGroup().addTo(map);
  const selectedFirmsLayer = L.layerGroup().addTo(map);
  const overlayLayers = {
    firms: L.layerGroup(),
    perimetros: L.layerGroup(),
    boton_rojo: L.layerGroup(),
    puntos_inicio: L.layerGroup(),
    igm: null,
  };

  function statusStyle(estado) {
    const low = (estado || "").toLowerCase();
    if (low.includes("combate")) return { key: "combate", color: "#ef4444", fill: "#ef4444", radius: 9 };
    if (low.includes("trayecto") || low.includes("observa")) return { key: "trayecto", color: "#f59e0b", fill: "#f59e0b", radius: 8 };
    if (low.includes("control")) return { key: "controlado", color: "#06b6d4", fill: "#06b6d4", radius: 7 };
    return { key: "extinguido", color: "#10b981", fill: "#10b981", radius: 5.5 };
  }

  function renderFiresOnMap(items) {
    firesLayer.clearLayers();
    const bounds = [];

    for (const f of items) {
      if (typeof f.lat !== "number" || typeof f.lon !== "number") continue;
      const st = statusStyle(f.estado);
      bounds.push([f.lat, f.lon]);

      let marker;
      if (st.key === "combate") {
        const icon = L.divIcon({
          className: "fire-pulse-icon",
          html: '<div class="fire-pulse-flame"><i class="fa-solid fa-fire-flame-curved"></i></div>',
          iconSize: [24, 24],
          iconAnchor: [12, 12],
        });
        marker = L.marker([f.lat, f.lon], { icon });
      } else {
        marker = L.circleMarker([f.lat, f.lon], {
          radius: st.radius,
          color: "#0b1220",
          weight: 1.5,
          fillColor: st.fill,
          fillOpacity: st.key === "extinguido" ? 0.65 : 0.9,
        });
      }

      marker.bindTooltip(`${f.nombre} (${f.estado} · ${f.sup_total} ha)`, { direction: "top", offset: [0, -6] });
      marker.on("click", () => openFireInspector(f));
      marker.addTo(firesLayer);

      // Simular zona afectada en metros cuadrados según hectáreas reportadas por CONAF (1 ha = 10.000 m²)
      const supHa = Number(f.sup_total || 0);
      if (supHa > 0) {
        const radiusMeters = Math.sqrt((supHa * 10000) / Math.PI);
        const zone = L.circle([f.lat, f.lon], {
          radius: radiusMeters,
          color: st.color,
          weight: 1.8,
          dashArray: "5 4",
          fillColor: st.fill,
          fillOpacity: st.key === "combate" ? 0.26 : (st.key === "extinguido" ? 0.12 : 0.18),
          interactive: true,
        });
        zone.bindTooltip(
          `${f.nombre} · Área estimada: ${supHa.toFixed(2)} ha (radio ~${Math.round(radiusMeters)} m)`,
          { sticky: true }
        );
        zone.on("click", () => openFireInspector(f));
        zone.addTo(firesLayer);
      }
    }

    if (state.region !== "all" && bounds.length > 0) {
      map.fitBounds(bounds, { padding: [45, 45], maxZoom: 11 });
    }
  }

  function renderFirmsMarker(p, targetGroup) {
    const frp = Number(p.frp || 0);
    const m = L.circleMarker([p.lat, p.lon], {
      radius: frp >= 50 ? 7 : 5.5,
      color: "#fef08a",
      weight: 1.5,
      fillColor: frp >= 50 ? "#ef4444" : "#f97316",
      fillOpacity: 0.92,
    });
    m.bindTooltip(`FIRMS (${p.satellite}) · FRP: ${p.frp ?? "--"} MW · ${p.comuna || p.region}`, { direction: "top" });
    m.on("click", () => openGenericInspector({
      title: `Foco Térmico Satelital (${p.satellite || "FIRMS"})`,
      subtitle: `${p.comuna || "--"}, ${p.region || "--"}`,
      badge: "NASA FIRMS",
      accent: "trayecto",
      heroVal: p.frp !== null && p.frp !== undefined ? String(p.frp) : "--",
      heroUnit: "MW (FRP)",
      lat: p.lat,
      lon: p.lon,
      source: "Fuente: NASA FIRMS / CONAF GEPRIF",
      specs: [
        ["Fecha / Hora Local", p.localtime || p.acq_date || "--"],
        ["Satélite / Instrumento", `${p.satellite || "--"} / ${p.instrument || "--"}`],
        ["Confianza", p.confidence || "--"],
        ["Día / Noche", p.daynight || "--"],
        ["Provincia", p.provincia || "--"],
        ["Coordenadas", `${p.lat}, ${p.lon}`],
      ],
    }));
    m.addTo(targetGroup);
  }

  async function showSelectedFirmsCluster(cluster) {
    selectedFirmsLayer.clearLayers();
    try {
      const resp = await fetch("/api/capas/firms?region=all");
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const fc = await resp.json();
      let matched = 0;
      for (const ft of fc.features || []) {
        const p = ft.properties || {};
        if (typeof p.lat !== "number" || typeof p.lon !== "number") continue;
        if (Math.abs(p.lat - cluster.lat) <= 0.035 && Math.abs(p.lon - cluster.lon) <= 0.035) {
          renderFirmsMarker(p, selectedFirmsLayer);
          matched += 1;
        }
      }
      if (matched === 0) {
        renderFirmsMarker({
          lat: cluster.lat,
          lon: cluster.lon,
          frp: cluster.max_frp,
          satellite: cluster.satellite,
          localtime: cluster.fecha,
          confidence: cluster.avg_conf,
          comuna: cluster.comuna,
          region: cluster.region,
        }, selectedFirmsLayer);
      }
      flyToPoint(cluster.lat, cluster.lon, 13);
    } catch (err) {
      showToast(`No se pudo mostrar el foco seleccionado: ${err.message}`);
    }
  }

  // --------------------------------------------------------------------------- Capas geoespaciales opcionales
  async function loadOverlayLayer(layerKey) {
    if (layerKey === "igm") {
      if (state.activeLayers.igm && IGM_MAPSERVER) {
        if (!overlayLayers.igm) {
          // Overlay dinámico vía ArcGIS MapServer export
          overlayLayers.igm = L.tileLayer.wms(`${IGM_MAPSERVER}/export`, {
            format: "png32",
            transparent: true,
            opacity: 0.65,
            attribution: "IGM / SIDCO",
          });
        }
        overlayLayers.igm.addTo(map);
      } else if (overlayLayers.igm) {
        map.removeLayer(overlayLayers.igm);
      }
      return;
    }

    const group = overlayLayers[layerKey];
    if (!group) return;
    group.clearLayers();

    if (!state.activeLayers[layerKey]) {
      map.removeLayer(group);
      return;
    }

    const urlSlug = layerKey.replace("_", "-");
    try {
      const resp = await fetch(`/api/capas/${urlSlug}?region=${encodeURIComponent(state.region)}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const fc = await resp.json();

      if (layerKey === "firms") {
        selectedFirmsLayer.clearLayers();
        for (const ft of fc.features || []) {
          const p = ft.properties || {};
          if (typeof p.lat !== "number" || typeof p.lon !== "number") continue;
          renderFirmsMarker(p, group);
        }
      } else if (layerKey === "perimetros") {
        L.geoJSON(fc, {
          style: { color: "#f97316", weight: 2, fillColor: "#ef4444", fillOpacity: 0.25 },
          onEachFeature: (ft, layer) => {
            const p = ft.properties || {};
            layer.bindTooltip(`Perímetro: ${p.id_if} (${p.superficie_ha ?? "--"} ha)`);
            layer.on("click", () => {
              const c = layer.getBounds().getCenter();
              openGenericInspector({
                title: `Perímetro: ${p.id_if || "Sin ID"}`,
                subtitle: p.region || "--",
                badge: "PERÍMETRO",
                accent: "combate",
                heroVal: p.superficie_ha !== null ? String(p.superficie_ha) : "--",
                heroUnit: "ha",
                lat: c.lat,
                lon: c.lng,
                source: "Fuente: CONAF / GEPRIF (Perimetro_final)",
                specs: [
                  ["ID Incendio", p.id_if || "--"],
                  ["Región", p.region || "--"],
                  ["Complejidad", p.nivel_complejidad || "--"],
                  ["Patrón propagación", p.patron_propagacion || "--"],
                  ["Fuego de copas", p.fuego_copas || "--"],
                  ["Actualización", p.fecha_actualizacion || "--"],
                ],
              });
            });
          },
        }).addTo(group);
      } else if (layerKey === "boton_rojo") {
        L.geoJSON(fc, {
          style: { color: "#dc2626", weight: 1.2, fillColor: "#dc2626", fillOpacity: 0.22 },
          onEachFeature: (ft, layer) => {
            const p = ft.properties || {};
            layer.bindTooltip(`Botón Rojo: ${p.comuna || p.region} (${p.superficie_br_ha ?? "--"} ha)`);
            layer.on("click", () => {
              const c = layer.getBounds().getCenter();
              openGenericInspector({
                title: `Alerta Botón Rojo — ${p.comuna || "Comuna"}`,
                subtitle: `${p.provincia || "--"}, ${p.region || "--"}`,
                badge: "BOTÓN ROJO",
                accent: "combate",
                heroVal: p.proporcion_pct !== null ? `${p.proporcion_pct}%` : "--",
                heroUnit: "comuna",
                lat: c.lat,
                lon: c.lng,
                source: "Fuente: CONAF / GEPRIF (Botón Rojo: ignición >=70%, viento >=20 km/h)",
                specs: [
                  ["Fecha referencia", p.fecha || "--"],
                  ["Superficie en riesgo", `${p.superficie_br_ha ?? "--"} ha`],
                  ["Horas críticas", p.horas ?? "--"],
                  ["Comuna", p.comuna || "--"],
                  ["Provincia", p.provincia || "--"],
                  ["Región", p.region || "--"],
                ],
              });
            });
          },
        }).addTo(group);
      } else if (layerKey === "puntos_inicio") {
        for (const ft of fc.features || []) {
          const coords = ft.geometry?.coordinates || [];
          const p = ft.properties || {};
          if (coords.length < 2) continue;
          const m = L.circleMarker([coords[1], coords[0]], {
            radius: 5,
            color: "#38bdf8",
            weight: 1.5,
            fillColor: "#0ea5e9",
            fillOpacity: 0.85,
          });
          m.bindTooltip(`Punto de Inicio: ${p.id_if} (${p.causa_estimada})`);
          m.on("click", () => openGenericInspector({
            title: `Punto de Inicio: ${p.id_if || "Sin ID"}`,
            subtitle: p.region || "--",
            badge: "PUNTO INICIO",
            accent: "controlado",
            heroVal: "Origen",
            heroUnit: "",
            lat: coords[1],
            lon: coords[0],
            source: "Fuente: CONAF / GEPRIF (Punto_de_Inicio)",
            specs: [
              ["Causa estimada", p.causa_estimada || "--"],
              ["Predio", p.predio || "--"],
              ["Observaciones", p.observaciones || "--"],
              ["Fecha registro", p.fecha || "--"],
              ["Coordenadas", `${coords[1]}, ${coords[0]}`],
            ],
          }));
          m.addTo(group);
        }
      }

      group.addTo(map);
    } catch (err) {
      showToast(`No se pudo cargar la capa ${layerKey}: ${err.message}`);
    }
  }

  // --------------------------------------------------------------------------- Renderizadores UI
  function renderSummary(data) {
    state.summary = data;
    const k = data.kpis || {};
    const dia = data.ocurrencia?.totales_dia || {};

    $("kpi-combate").textContent = k.en_combate ?? 0;
    $("kpi-card-combate")?.classList.toggle("has-alert", (k.en_combate || 0) > 0);
    document.querySelector('[data-kpi-filter="combate"]')?.classList.toggle("has-alert", (k.en_combate || 0) > 0);

    $("kpi-trayecto").textContent = k.en_trayecto_obs ?? 0;
    $("kpi-controlados").textContent = k.controlados ?? 0;
    $("kpi-extinguidos").textContent = k.extinguidos ?? 0;

    const supTemp = Number(k.superficie_temporada_ha || 0).toLocaleString("es-CL", { maximumFractionDigits: 2 });
    const supHoy = Number(dia.superficie_ha || 0).toLocaleString("es-CL", { maximumFractionDigits: 2 });
    $("kpi-superficie").textContent = supTemp;
    $("kpi-superficie-sub").textContent = `Hoy: ${supHoy} ha · Activos: ${k.superficie_activos_ha ?? 0} ha`;

    $("history-badge").textContent = k.historial_count ?? 0;

    if (data.last_sync_cl) {
      const parts = data.last_sync_cl.split(" ");
      $("kpi-sync-time").textContent = parts[1] || data.last_sync_cl;
      $("kpi-sync-sub").textContent = `${parts[0] || ""} · caché ${Math.round((data.sync_interval_sec || 300) / 60)} min`;
      $("sync-status").textContent = data.syncing ? "Sincronizando..." : "En vivo · CONAF";
    } else {
      $("sync-status").textContent = data.syncing ? "Sincronizando..." : "Esperando datos";
    }

    renderSidcoSidebar(data.ocurrencia);
    renderFirmsPredictive(data.firms_predictive, k.firms_count ?? 0);
  }

  function renderFirmsPredictive(fp, totalFocos = 0) {
    if (!fp) return;
    const clusters = fp.clusters || [];
    const maxProb = clusters.length ? Number(clusters[0].probabilidad_pct || 0) : 0;
    const topLabel = clusters.length ? clusters[0].comuna : "Sin focos";
    const isCritical = maxProb >= 70.0;

    // KPI Card + Navbar Pill
    $("kpi-firms").textContent = clusters.length ? `${maxProb}%` : "0%";
    $("kpi-firms-sub").textContent = `${fp.total_hotspots ?? totalFocos} focos · ${topLabel}`;
    $("nav-firms-prob").textContent = clusters.length ? `${maxProb}%` : "0%";

    $("kpi-card-firms")?.classList.toggle("kpi-firms-critical", isCritical);
    $("btn-firms-pred")?.classList.toggle("btn-firms-critical", isCritical);
    const iconEl = $("kpi-firms-icon");
    if (iconEl) {
      iconEl.className = `kpi-icon ${isCritical ? "red" : "violet"}`;
    }

    // Modal Predictivo FIRMS
    $("fp-hotspots").textContent = fp.total_hotspots ?? 0;
    $("fp-high-risk").textContent = fp.high_risk_count ?? 0;
    $("fp-max-frp").textContent = fp.max_frp ?? 0;
    $("firms-pred-stamp").textContent = fp.is_stale
      ? `Sin MAP_KEY NASA FIRMS (respaldo CONAF: ${fp.latest_date})`
      : `NASA FIRMS NRT en línea · ${fp.latest_date}`;
    $("firms-key-box")?.classList.toggle("hidden", !fp.is_stale);
    $("firms-pred-accent").className = `inspector-accent ${isCritical ? "accent-combate" : "accent-trayecto"}`;

    const list = $("firms-pred-list");
    list.textContent = "";
    if (!clusters.length) {
      list.appendChild(el("div", { className: "card-meta", text: "Sin focos FIRMS cargados." }));
      return;
    }
    for (const c of clusters) {
      const brTag = c.boton_rojo ? " · Botón Rojo" : "";
      const riskClass = c.riesgo === "ALTA"
        ? "sp-CRITICO"
        : (c.riesgo === "MEDIA" ? "sp-ADVERTENCIA" : "sp-PREVENTIVA");
      list.appendChild(el("div", {
        className: "source-hud-row",
        style: "cursor:pointer;",
        title: "Clic para mostrar solo este foco térmico en el mapa",
        onclick: async () => {
          $("modal-firms-pred").classList.add("hidden");
          await showSelectedFirmsCluster(c);
        },
      }, [
        el("div", {}, [
          el("div", { className: "source-hud-name", text: `${c.comuna} (${c.count} focos · FRP máx ${c.max_frp} MW${brTag})` }),
          el("div", { className: "source-hud-detail", text: `Fecha: ${c.fecha} · Satélite ${c.satellite} · Confianza ${c.avg_conf}%` }),
        ]),
        el("span", {
          className: `status-pill ${riskClass}`,
          text: `${c.probabilidad_pct}% ${c.riesgo}`,
        }),
      ]));
    }
  }

  function renderSidcoSidebar(oc) {
    const container = $("sidco-day-list");
    container.textContent = "";
    $("sidco-stamp").textContent = oc?.fecha_reporte
      ? `SIDCO: ${oc.fecha_reporte}`
      : "SIDCO: sin reporte cargado aún";

    const rows = oc?.reporte_dia || [];
    const activeRegions = rows.filter((r) => r.total > 0);
    if (activeRegions.length === 0) {
      container.appendChild(el("div", { className: "empty-state" }, [
        el("i", { className: "fa-solid fa-check-double" }),
        el("p", { text: "Sin ocurrencia registrada hoy en regiones." }),
      ]));
      return;
    }

    for (const r of activeRegions) {
      const row = el("div", {
        className: "sidco-row",
        onclick: () => {
          if (r.region_codigo) {
            $("select-region").value = r.region_codigo;
            state.region = r.region_codigo;
            refreshFiresAndLayers();
          }
        },
      }, [
        el("div", {}, [
          el("strong", { text: r.region }),
          el("div", { className: "card-meta", text: `Superficie hoy: ${r.superficie_ha} ha` }),
        ]),
        el("div", { className: "sidco-row-nums" }, [
          el("span", { className: "status-pill sp-combate", text: `Comb: ${r.en_combate}` }),
          el("span", { className: "status-pill sp-controlado", text: `Ctrl: ${r.controlado}` }),
          el("span", { className: "status-pill sp-extinguido", text: `Ext: ${r.extinguido_hoy}` }),
        ]),
      ]);
      container.appendChild(row);
    }
  }

  function renderAlertas(items) {
    state.alertas = items;
    $("alert-counter").textContent = items.length;
    const list = $("alertas-list");
    list.textContent = "";

    // Detectar nuevas alertas críticas para sonido y notificación
    const currentCrit = new Set(items.filter((a) => a.nivel === "CRITICO").map((a) => a.id));
    if (state.initialLoadDone) {
      for (const a of items) {
        if (a.nivel === "CRITICO" && !state.knownCriticalIds.has(a.id)) {
          playAlertSound("CRITICO");
          sendDesktopNotification(`Alerta Crítica CONAF: ${a.titulo}`, `${a.comuna}, ${a.region} — ${a.detalle}`);
          break;
        }
      }
    }
    state.knownCriticalIds = currentCrit;

    if (!items.length) {
      list.appendChild(el("div", { className: "empty-state" }, [
        el("i", { className: "fa-solid fa-shield-halved" }),
        el("p", { text: "No hay alertas activas en este momento." }),
      ]));
      return;
    }

    for (const a of items) {
      const supText = (a.superficie_ha !== null && a.superficie_ha !== undefined)
        ? `${Number(a.superficie_ha).toFixed(2)} ha`
        : "N/D";
      const coordsText = (typeof a.lat === "number" && typeof a.lon === "number")
        ? `${a.lat.toFixed(4)}, ${a.lon.toFixed(4)}`
        : "Sin coord.";
      const locParts = [a.comuna, a.provincia, a.region].filter(Boolean).join(" · ");

      const card = el("div", {
        className: `item-card lvl-${a.nivel}`,
        onclick: () => {
          if (a.fire_id) {
            const match = state.incendios.find((x) => String(x.id) === String(a.fire_id));
            if (match && typeof match.lat === "number" && typeof match.lon === "number") {
              flyToPoint(match.lat, match.lon);
              return;
            }
          }
          if (typeof a.lat === "number" && typeof a.lon === "number") {
            flyToPoint(a.lat, a.lon);
          }
        },
      }, [
        el("div", { className: "card-top" }, [
          el("span", { className: "card-title", text: a.titulo }),
          el("span", {
            className: `status-pill sp-${a.nivel}`,
            text: a.tipo === "firms"
              ? "Foco FIRMS"
              : (a.nivel === "CRITICO" ? "En combate" : (a.nivel === "ADVERTENCIA" ? "En trayecto" : (a.estado || a.nivel))),
          }),
        ]),
        el("div", { className: "card-tags" }, [
          el("span", { className: "card-tag", text: `Estado: ${a.estado || "--"}` }),
          el("span", { className: "card-tag tag-ha", text: `Sup: ${supText}` }),
          el("span", { className: "card-tag", text: a.ambito || "CONAF" }),
          a.snaspe ? el("span", { className: "card-tag tag-snaspe", text: `SNASPE: ${a.snaspe}` }) : null,
        ]),
        el("div", { className: "card-meta", text: a.detalle }),
        el("div", { className: "card-meta card-loc", text: `${locParts || "--"} · (${coordsText})` }),
        el("div", { className: "card-footer" }, [
          el("span", { text: `Inicio: ${a.fecha || "--"}` }),
          el("span", { className: "card-elapsed", text: `${a.elapsed ? a.elapsed + " · " : ""}Sinc: ${state.summary?.last_sync_cl?.split(" ")[1] || "--"}` }),
        ]),
      ]);
      list.appendChild(card);
    }
  }

  function renderIncendiosList(items) {
    $("fire-counter").textContent = items.length;
    $("filtered-count").textContent = items.length;
    const list = $("incendios-list");
    list.textContent = "";

    if (!items.length) {
      list.appendChild(el("div", { className: "empty-state" }, [
        el("i", { className: "fa-solid fa-fire-extinguisher" }),
        el("p", { text: "No se encontraron incendios con el filtro actual." }),
      ]));
      return;
    }

    for (const f of items.slice(0, 250)) {
      const st = statusStyle(f.estado);
      const locParts = [f.comuna, f.provincia, f.region].filter(Boolean).join(" · ");
      const coordsText = (typeof f.lat === "number" && typeof f.lon === "number")
        ? `${f.lat.toFixed(4)}, ${f.lon.toFixed(4)}`
        : "Sin coord.";

      const card = el("div", {
        className: `item-card st-${st.key}`,
        onclick: () => {
          flyToPoint(f.lat, f.lon);
        },
      }, [
        el("div", { className: "card-top" }, [
          el("span", { className: "card-title", text: f.nombre }),
          el("span", { className: `status-pill sp-${st.key}`, text: f.estado }),
        ]),
        el("div", { className: "card-tags" }, [
          el("span", { className: "card-tag tag-ha", text: `Sup: ${Number(f.sup_total || 0).toFixed(2)} ha` }),
          el("span", { className: "card-tag", text: f.ambito || "CONAF" }),
          f.snaspe ? el("span", { className: "card-tag tag-snaspe", text: `SNASPE: ${f.snaspe}` }) : null,
        ]),
        el("div", { className: "card-meta card-loc", text: `${locParts || "--"} · (${coordsText})` }),
        el("div", { className: "card-footer" }, [
          el("span", { text: `Inicio: ${f.f_inicio_cl}` }),
          el("span", { text: f.f_control_cl && f.f_control_cl !== "--" ? `Control: ${f.f_control_cl}` : (f.dia_nom || "") }),
        ]),
      ]);
      list.appendChild(card);
    }
  }

  // --------------------------------------------------------------------------- Inspector Modal
  function flyToPoint(lat, lon, zoom = null) {
    if (typeof lat === "number" && typeof lon === "number") {
      const targetZoom = zoom !== null ? zoom : (map.getMaxZoom() || 18);
      map.flyTo([lat, lon], targetZoom, { duration: 0.9 });
    }
  }

  function openFireInspector(f) {
    const st = statusStyle(f.estado);
    openGenericInspector({
      title: f.nombre,
      subtitle: `${f.comuna || "--"}, ${f.provincia || "--"} · ${f.region || "--"}`,
      badge: f.estado,
      accent: st.key,
      heroVal: String(f.sup_total ?? 0),
      heroUnit: "ha",
      lat: f.lat,
      lon: f.lon,
      source: `Fuente: ${f.fuente || "CONAF / GEPRIF"} · ID #${f.id}`,
      specs: [
        ["Estado actual", f.estado],
        ["Superficie afectada", `${f.sup_total ?? 0} ha`],
        ["Región", f.region || "--"],
        ["Provincia / Comuna", `${f.provincia || "--"} / ${f.comuna || "--"}`],
        ["Fecha de inicio (CL)", f.f_inicio_cl || "--"],
        ["Fecha de control (CL)", f.f_control_cl || "--"],
        ["Fecha de extinción (CL)", f.f_extincion_cl || "--"],
        ["Ámbito / SNASPE", `${f.ambito || "CONAF"}${f.snaspe ? " · " + f.snaspe : ""}`],
        ["Combustible inicial", f.comb_inicial || "No informado"],
        ["Coordenadas", (f.lat !== null && f.lon !== null) ? `${f.lat}, ${f.lon}` : "Sin coordenadas"],
      ],
    });
  }

  function openGenericInspector(cfg) {
    state.selectedPoint = (typeof cfg.lat === "number" && typeof cfg.lon === "number")
      ? { lat: cfg.lat, lon: cfg.lon }
      : null;
    state.selectedInspector = cfg;

    $("modal-accent-bar").className = `inspector-accent accent-${cfg.accent || "combate"}`;
    const badge = $("modal-badge");
    badge.className = `status-pill sp-${cfg.accent || "combate"}`;
    badge.textContent = cfg.badge || "";

    $("modal-title").textContent = cfg.title || "--";
    $("modal-subtitle").textContent = cfg.subtitle || "--";
    $("modal-hero-val").textContent = cfg.heroVal ?? "--";
    $("modal-hero-unit").textContent = cfg.heroUnit || "";
    $("modal-source").textContent = cfg.source || "Fuente: CONAF";

    const specs = $("modal-specs");
    specs.textContent = "";
    for (const [k, v] of cfg.specs || []) {
      specs.appendChild(el("div", { className: "spec-row" }, [
        el("div", { className: "spec-key", text: k }),
        el("div", { className: "spec-val", text: v ?? "--" }),
      ]));
    }

    $("modal-btn-fly").disabled = !state.selectedPoint;
    $("modal-btn-sat").disabled = !state.selectedPoint;
    $("modal-inspector").classList.remove("hidden");
  }

  // --------------------------------------------------------------------------- Modal Resumen Nacional SIDCO
  function buildTable(tableEl, headers, rows, totalRowIndex = -1) {
    tableEl.textContent = "";
    const thead = el("thead", {}, [
      el("tr", {}, headers.map((h) => el("th", { text: h }))),
    ]);
    const tbody = el("tbody");
    rows.forEach((r, idx) => {
      const tr = el(
        "tr",
        { className: idx === totalRowIndex ? "total-row" : "" },
        r.map((c) => {
          if (c instanceof Node) return el("td", {}, [c]);
          return el("td", { text: c ?? "--" });
        })
      );
      tbody.appendChild(tr);
    });
    tableEl.appendChild(thead);
    tableEl.appendChild(tbody);
  }

  function openNationalModal() {
    const oc = state.summary?.ocurrencia || {};
    $("national-stamp").textContent = oc.fecha_reporte
      ? `Reporte SIDCO: ${oc.fecha_reporte}`
      : "Fuente: conaf.cl/mapas-incendios-forestales/ocurrencia-nacional.htm";

    // Tabla 1: Reporte del día
    const diaRows = (oc.reporte_dia || []).map((r) => [
      r.region, r.total, r.bajo_observacion, r.en_combate, r.controlado, r.extinguido_hoy, r.superficie_ha,
    ]);
    const td = oc.totales_dia || {};
    diaRows.push(["TOTAL NACIONAL", td.total ?? 0, td.bajo_observacion ?? 0, td.en_combate ?? 0, td.controlado ?? 0, td.extinguido_hoy ?? 0, td.superficie_ha ?? 0]);
    buildTable(
      $("tbl-dia"),
      ["Región", "Total", "Bajo Obs.", "En Combate", "Controlado", "Extinguido Hoy", "Superficie (ha)"],
      diaRows,
      diaRows.length - 1
    );

    // Tabla 2: Acumulado vs Quinquenio
    const acRows = (oc.resumen_acumulado || []).map((r) => [
      r.region,
      r.incendios_actual,
      r.incendios_anterior?.raw || "--",
      r.incendios_quinquenio?.raw || "--",
      r.superficie_actual,
      r.superficie_anterior?.raw || "--",
      r.superficie_quinquenio?.raw || "--",
    ]);
    const ta = oc.totales_acumulado;
    if (ta && ta.region) {
      acRows.push([
        "TOTAL NACIONAL",
        ta.incendios_actual,
        ta.incendios_anterior?.raw || "--",
        ta.incendios_quinquenio?.raw || "--",
        ta.superficie_actual,
        ta.superficie_anterior?.raw || "--",
        ta.superficie_quinquenio?.raw || "--",
      ]);
    }
    buildTable(
      $("tbl-acum"),
      ["Región", "Inc. 2026-27", "Inc. 2025-26", "Prom. Quinquenio", "Ha 2026-27", "Ha 2025-26", "Ha Quinquenio"],
      acRows,
      ta && ta.region ? acRows.length - 1 : -1
    );

    // Tabla 3: Magnitud vigente
    const mag = oc.incendios_magnitud || [];
    const magRows = mag.length
      ? mag.map((m) => [m.region, m.provincia, m.comuna, m.nombre, m.ambito, m.fecha_inicio, m.superficie_ha, m.estado])
      : [["Sin incendios de magnitud vigentes reportados por SIDCO en este momento.", "", "", "", "", "", "", ""]];
    buildTable(
      $("tbl-mag"),
      ["Región", "Provincia", "Comuna", "Nombre", "Ámbito", "Fecha Inicio", "Superficie (ha)", "Estado"],
      magRows
    );

    $("modal-history").classList.remove("hidden");
    document.querySelectorAll("#modal-history .mtab-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.ntab === "ntab-dia");
    });
    document.querySelectorAll("#modal-history .ntab-content").forEach((c) => {
      c.classList.toggle("active", c.id === "ntab-dia");
    });
  }

  // --------------------------------------------------------------------------- Modal Historial Alertas
  function getHistoryFilterParams() {
    const qs = new URLSearchParams({
      periodo: $("history-period").value,
      nivel: $("history-level").value,
    });
    const dia = $("history-day")?.value?.trim();
    const mes = $("history-month")?.value?.trim();
    const anio = $("history-year")?.value?.trim();
    const region = $("history-region")?.value?.trim();
    const comuna = $("history-comuna")?.value?.trim();
    if (dia) qs.set("dia", dia);
    if (mes) qs.set("mes", mes);
    if (anio) qs.set("anio", anio);
    if (region && region !== "all") qs.set("region", region);
    if (comuna) qs.set("comuna", comuna);
    return qs;
  }

  async function loadHistoryTable() {
    try {
      const qs = getHistoryFilterParams();
      const resp = await fetch(`/api/alertas/historial?${qs.toString()}`);
      const items = await resp.json();
      const estadoLabel = (a) => {
        if (a.estado) return a.estado;
        if (a.nivel === "CRITICO") return "En combate";
        if (a.nivel === "ADVERTENCIA") return "En trayecto";
        if (a.nivel === "PREVENTIVA") return "Bajo observación";
        return a.nivel || "--";
      };
      const makePdfBtn = (a) => {
        if (!a.fire_id) return "--";
        return el("a", {
          className: "btn-mini",
          href: `/api/incendios/${encodeURIComponent(a.fire_id)}/ficha-pdf`,
          title: `Descargar ficha PDF SIDCO de ${a.titulo}`,
          style: "text-decoration:none;display:inline-flex;align-items:center;gap:4px;background:rgba(239,68,68,0.16);color:#fca5a5;border-color:rgba(239,68,68,0.45);",
        }, [
          el("i", { className: "fa-solid fa-file-pdf" }),
          "PDF",
        ]);
      };
      const rows = items.length
        ? items.map((a) => [a.fecha_cl, estadoLabel(a), a.titulo, a.estado, a.f_control_cl || "--", a.region, a.comuna, a.superficie_ha ?? "--", a.detalle, makePdfBtn(a)])
        : [["Sin registros con los filtros seleccionados.", "", "", "", "", "", "", "", "", ""]];
      buildTable($("tbl-history"), ["Fecha (CL)", "Estado", "Incendio", "Estado CONAF", "Fecha Control (CL)", "Región", "Comuna", "Ha", "Detalle", "Ficha"], rows);
    } catch (err) {
      showToast(`Error cargando historial: ${err.message}`);
    }
  }

  // --------------------------------------------------------------------------- Fetch & Polling
  async function refreshFiresAndLayers() {
    $("map-loading").classList.remove("hidden");
    try {
      const apiEstado = state.estado === "combate" ? "activos" : state.estado;
      const params = new URLSearchParams({
        region: state.region,
        estado: apiEstado,
        q: state.search,
      });
      const resp = await fetch(`/api/incendios?${params.toString()}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const items = await resp.json();
      state.incendios = items;
      const mapItems = state.estado === "combate"
        ? items.filter((f) => f.estado === "En combate")
        : items;
      renderFiresOnMap(mapItems);

      // Si el filtro activo deja vacía la lista lateral (ej. 0 en combate), mantener visible el registro de monitoreo/temporada en el panel
      if (!items.length && state.estado !== "activos") {
        const fbParams = new URLSearchParams({ region: state.region, estado: "activos", q: state.search });
        const fbResp = await fetch(`/api/incendios?${fbParams.toString()}`);
        if (fbResp.ok) {
          const fbItems = await fbResp.json();
          state.incendios = fbItems;
          renderIncendiosList(fbItems);
        } else {
          renderIncendiosList(items);
        }
      } else {
        renderIncendiosList(items);
      }

      // Recargar capas activas si cambió la región
      for (const [k, active] of Object.entries(state.activeLayers)) {
        if (active && k !== "igm") {
          loadOverlayLayer(k);
        }
      }
    } catch (err) {
      showToast(`Error cargando incendios: ${err.message}`);
    } finally {
      $("map-loading").classList.add("hidden");
    }
  }

  async function refreshAll() {
    try {
      const [sumResp, alResp] = await Promise.all([
        fetch("/api/summary"),
        fetch("/api/alertas"),
      ]);
      if (sumResp.ok) renderSummary(await sumResp.json());
      if (alResp.ok) renderAlertas(await alResp.json());
      await refreshFiresAndLayers();
      state.initialLoadDone = true;
    } catch (err) {
      $("sync-status").textContent = "Reconectando...";
    }
  }

  function schedulePoll() {
    // Continúa activo incluso cuando document.hidden === true para notificaciones en segundo plano
    setInterval(refreshAll, 60000);
  }

  // --------------------------------------------------------------------------- Eventos UI
  function bindEvents() {
    $("select-region").addEventListener("change", (e) => {
      state.region = e.target.value;
      if (state.region === "all") map.setView([-35.6751, -71.543], 6);
      refreshFiresAndLayers();
    });

    $("select-basemap").addEventListener("change", (e) => {
      const key = e.target.value;
      if (BASEMAPS[key]) {
        map.removeLayer(currentBasemap);
        currentBasemap = BASEMAPS[key].addTo(map);
      }
    });

    // Pills de estado
    document.querySelectorAll("#estado-pills .pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        setEstadoFilter(btn.dataset.estado);
      });
    });

    // KPI cards clickeables
    document.querySelectorAll(".kpi-card[data-kpi-filter]").forEach((card) => {
      card.addEventListener("click", () => setEstadoFilter(card.dataset.kpiFilter));
    });

    $("kpi-card-firms").addEventListener("click", () => {
      $("modal-firms-pred").classList.remove("hidden");
    });
    $("btn-firms-pred")?.addEventListener("click", () => {
      $("modal-firms-pred").classList.remove("hidden");
    });
    $("firms-pred-close")?.addEventListener("click", () => {
      $("modal-firms-pred").classList.add("hidden");
    });
    $("btn-save-firms-key")?.addEventListener("click", async () => {
      const map_key = $("firms-key-input")?.value?.trim() || "";
      if (map_key.length < 16) return showToast("Ingresa una MAP_KEY válida de NASA FIRMS.");
      const r = await fetch("/api/config/firms-key", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ map_key }),
      });
      const d = await r.json();
      showToast(d.mensaje || d.error || "Error guardando MAP_KEY");
      if (r.ok) {
        setTimeout(refreshAll, 3500);
      }
    });

    // Layer toggles
    document.querySelectorAll("#layer-toggles .layer-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.layer;
        state.activeLayers[key] = !state.activeLayers[key];
        btn.classList.toggle("active", state.activeLayers[key]);
        loadOverlayLayer(key);
      });
    });

    // Búsqueda con sugerencias
    const searchInput = $("search-input");
    const sugBox = $("search-suggestions");
    let searchTimer = null;
    searchInput.addEventListener("input", () => {
      clearTimeout(searchTimer);
      state.search = searchInput.value.trim();
      searchTimer = setTimeout(() => {
        refreshFiresAndLayers();
        renderSuggestions(state.search);
      }, 240);
    });
    document.addEventListener("click", (e) => {
      if (!e.target.closest(".search-group")) sugBox.classList.add("hidden");
    });

    // Sidebar tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-content").forEach((c) => c.classList.remove("active"));
        btn.classList.add("active");
        $(btn.dataset.tab).classList.add("active");
      });
    });

    // Modal tabs (Resumen SIDCO)
    document.querySelectorAll(".mtab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".mtab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".ntab-content").forEach((c) => c.classList.remove("active"));
        btn.classList.add("active");
        $(btn.dataset.ntab).classList.add("active");
      });
    });

    // Botones modales
    $("btn-open-national-inline").addEventListener("click", openNationalModal);

    $("btn-history").addEventListener("click", () => {
      openNationalModal();
      document.querySelectorAll("#modal-history .mtab-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.ntab === "ntab-hist");
      });
      document.querySelectorAll("#modal-history .ntab-content").forEach((c) => {
        c.classList.toggle("active", c.id === "ntab-hist");
      });
      loadHistoryTable();
    });
    $("history-close").addEventListener("click", () => $("modal-history").classList.add("hidden"));

    // Salud de fuentes modal
    $("live-pill").addEventListener("click", () => {
      const sources = state.summary?.sources || {};
      const fp = state.summary?.firms_predictive || {};
      $("sources-sync-stamp").textContent = `Última sincronización exitosa: ${state.summary?.last_sync_cl || "--"}`;
      const labels = {
        incendios_base: "CONAF ArcGIS (incendios_base)",
        ocurrencia_nacional: "CONAF SIDCO (ocurrencia-nacional.htm)",
        firms: "NASA FIRMS NRT (VIIRS_NOAA20_NRT)",
        perimetros: "CONAF Perímetros (Perimetro_final)",
        boton_rojo: "CONAF Botón Rojo (Boton_Rojo_2feb)",
        puntos_inicio: "CONAF Puntos de Inicio (Punto_de_Inicio)",
      };
      const list = $("sources-list");
      list.textContent = "";
      for (const [k, label] of Object.entries(labels)) {
        const st = sources[k] || {};
        const ok = Boolean(st.ok);
        let detail = st.count !== undefined ? `${st.count} registros` : (st.fecha_reporte || st.error || "--");
        if (k === "firms" && fp.latest_date && fp.latest_date !== "--") {
          detail += ` · Últ. dato: ${fp.latest_date}`;
        }
        list.appendChild(el("div", { className: "source-hud-row" }, [
          el("div", {}, [
            el("div", { className: "source-hud-name", text: label }),
            el("div", { className: "source-hud-detail", text: detail }),
          ]),
          el("span", {
            className: `status-pill ${ok ? "source-badge-ok" : "source-badge-err"}`,
            text: ok ? "EN LÍNEA" : (st.error ? "ERROR" : "PENDIENTE"),
          }),
        ]));
      }
      $("modal-sources").classList.remove("hidden");
    });
    $("sources-close").addEventListener("click", () => $("modal-sources").classList.add("hidden"));

    // Email alerts modal
    $("btn-email-alerts").addEventListener("click", () => $("modal-email").classList.remove("hidden"));
    $("email-close").addEventListener("click", () => $("modal-email").classList.add("hidden"));
    $("btn-email-check").addEventListener("click", async () => {
      const email = $("email-input").value.trim();
      if (!email) return showToast("Ingresa un correo.");
      const r = await fetch(`/api/suscripciones/estado?email=${encodeURIComponent(email)}`);
      const d = await r.json();
      if (!d.exists) {
        $("email-status-box").textContent = "Sin suscripción registrada para este correo.";
        $("btn-email-pause").classList.add("hidden");
        $("btn-email-delete").classList.add("hidden");
        return;
      }
      $("email-region").value = (d.regions && d.regions[0]) || "all";
      document.querySelectorAll(".email-lvl").forEach((cb) => {
        cb.checked = (d.levels || []).includes(cb.value);
      });
      $("email-status-box").textContent = `Estado: ${d.verified ? "Verificada" : "Pendiente"} · ${d.paused ? "Pausada" : "Activa"}`;
      $("btn-email-pause").textContent = d.paused ? "Reanudar" : "Pausar";
      $("btn-email-pause").dataset.paused = String(!d.paused);
      $("btn-email-pause").classList.remove("hidden");
      $("btn-email-delete").classList.remove("hidden");
    });
    $("btn-email-save").addEventListener("click", async () => {
      const email = $("email-input").value.trim();
      const regions = [$("email-region").value];
      const levels = Array.from(document.querySelectorAll(".email-lvl:checked")).map((c) => c.value);
      const r = await fetch("/api/suscripciones", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ email, regions, levels }),
      });
      const d = await r.json();
      showToast(d.mensaje || d.error || "Actualizado");
      if (r.ok) $("btn-email-check").click();
    });
    $("btn-email-pause").addEventListener("click", async () => {
      const email = $("email-input").value.trim();
      const paused = $("btn-email-pause").dataset.paused === "true";
      const r = await fetch("/api/suscripciones/pausar", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ email, paused }),
      });
      const d = await r.json();
      showToast(d.mensaje || d.error || "Actualizado");
      if (r.ok) $("btn-email-check").click();
    });
    $("btn-email-delete").addEventListener("click", async () => {
      const email = $("email-input").value.trim();
      const r = await fetch("/api/suscripciones/desactivar", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ email }),
      });
      const d = await r.json();
      showToast(d.mensaje || d.error || "Eliminada");
      if (r.ok) $("btn-email-check").click();
    });

    // Thresholds modal
    async function refreshThresholds() {
      const r = await fetch("/api/umbrales");
      const data = await r.json();
      const entries = Object.entries(data);
      $("thresh-list").textContent = entries.length
        ? "Reglas activas: " + entries.map(([reg, v]) => `Región ${reg} (Adv >= ${v.ha_advertencia} ha, Crít >= ${v.ha_critico} ha)`).join(" | ")
        : "Sin reglas personalizadas (por defecto: Adv >= 5 ha, Crít >= 10 ha).";
    }
    $("btn-thresholds").addEventListener("click", () => {
      $("modal-thresholds").classList.remove("hidden");
      refreshThresholds();
    });
    $("thresh-close").addEventListener("click", () => $("modal-thresholds").classList.add("hidden"));
    $("btn-thresh-save").addEventListener("click", async () => {
      const region = $("thresh-region").value;
      const ha_advertencia = $("thresh-adv").value ? Number($("thresh-adv").value) : null;
      const ha_critico = $("thresh-crit").value ? Number($("thresh-crit").value) : null;
      const r = await fetch("/api/umbrales", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ region, ha_advertencia, ha_critico }),
      });
      const d = await r.json();
      showToast(r.ok ? "Umbral regional guardado." : (d.mensaje || "Error"));
      if (r.ok) {
        refreshThresholds();
        refreshAll();
      }
    });
    $("btn-thresh-clear").addEventListener("click", async () => {
      const region = $("thresh-region").value;
      const r = await fetch("/api/umbrales", {
        method: "POST",
        headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
        body: JSON.stringify({ region, ha_advertencia: null, ha_critico: null }),
      });
      if (r.ok) {
        $("thresh-adv").value = "";
        $("thresh-crit").value = "";
        showToast("Umbral restablecido.");
        refreshThresholds();
        refreshAll();
      }
    });
    $("history-period").addEventListener("change", loadHistoryTable);
    $("history-level").addEventListener("change", loadHistoryTable);
    $("history-day")?.addEventListener("change", loadHistoryTable);
    $("history-month")?.addEventListener("change", loadHistoryTable);
    $("history-year")?.addEventListener("change", loadHistoryTable);
    $("history-region")?.addEventListener("change", loadHistoryTable);
    $("history-comuna")?.addEventListener("input", loadHistoryTable);

    $("modal-close").addEventListener("click", () => $("modal-inspector").classList.add("hidden"));
    $("modal-btn-fly").addEventListener("click", () => {
      if (state.selectedPoint) {
        $("modal-inspector").classList.add("hidden");
        flyToPoint(state.selectedPoint.lat, state.selectedPoint.lon);
      }
    });
    $("modal-btn-sat").addEventListener("click", () => {
      if (state.selectedPoint) {
        window.open(`https://www.google.com/maps?q=${state.selectedPoint.lat},${state.selectedPoint.lon}&t=k`, "_blank", "noopener");
      }
    });
    $("modal-btn-copy").addEventListener("click", () => {
      const c = state.selectedInspector;
      if (!c) return;
      const lines = [
        `🔥 *${c.title}* (${c.badge || "--"})`,
        `📍 *Ubicación:* ${c.subtitle || "--"}`,
        `📐 *Medición:* ${c.heroVal ?? "--"} ${c.heroUnit || ""}`.trim(),
        ...(c.specs || []).slice(0, 6).map(([k, v]) => `• *${k}:* ${v}`),
      ];
      if (state.selectedPoint) {
        lines.push(`🗺️ *Mapa:* https://www.google.com/maps?q=${state.selectedPoint.lat},${state.selectedPoint.lon}`);
      }
      lines.push(`_${c.source || "Fuente: CONAF Fire Monitor"}_`);
      copyForWhatsApp(lines.join("\n"));
    });
    $("btn-copy-firms-wa")?.addEventListener("click", () => {
      const fp = state.summary?.firms_predictive;
      if (!fp || !(fp.clusters || []).length) {
        showToast("Sin clústeres FIRMS para copiar.");
        return;
      }
      const lines = [
        `🛰️ *CONAF Fire Monitor — Modelo Predictivo NASA FIRMS*`,
        `📊 *Focos analizados:* ${fp.total_hotspots} | *FRP máx:* ${fp.max_frp} MW`,
        "",
        ...fp.clusters.slice(0, 5).map((cl, i) => (
          `${i + 1}. *${cl.comuna}* — *${cl.probabilidad_pct}% ${cl.riesgo}* (${cl.count} focos, ${cl.max_frp} MW)\n   🗺️ https://www.google.com/maps?q=${cl.lat},${cl.lon}`
        )),
      ];
      copyForWhatsApp(lines.join("\n"));
    });

    // Cerrar modales al hacer click fuera o ESC
    document.querySelectorAll(".modal-backdrop").forEach((m) => {
      m.addEventListener("click", (e) => {
        if (e.target === m) m.classList.add("hidden");
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        document.querySelectorAll(".modal-backdrop").forEach((m) => m.classList.add("hidden"));
      }
    });

    // Exportación Excel historial y SIDCO según segmentador activo
    document.querySelectorAll(".btn-export-sidco-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tab = btn.dataset.sidcoTab || "dia";
        window.location.href = `/api/export/sidco?tab=${encodeURIComponent(tab)}`;
      });
    });
    $("btn-export-history").addEventListener("click", () => {
      const qs = getHistoryFilterParams();
      window.location.href = `/api/alertas/historial/export?${qs.toString()}`;
    });

    // Sincronización manual
    $("btn-sync").addEventListener("click", async () => {
      const spinner = $("sync-spinner");
      spinner.classList.add("fa-spin");
      try {
        const resp = await fetch("/api/sync", {
          method: "POST",
          headers: { "X-CSRF-Token": CSRF_TOKEN, "Content-Type": "application/json" },
          body: "{}",
        });
        const data = await resp.json();
        showToast(data.mensaje || "Sincronización solicitada.");
        if (resp.ok) setTimeout(refreshAll, 3500);
      } catch (err) {
        showToast(`Error solicitando sincronización: ${err.message}`);
      } finally {
        setTimeout(() => spinner.classList.remove("fa-spin"), 1200);
      }
    });

    // Sonido y notificaciones
    $("btn-sound").addEventListener("click", () => {
      state.soundEnabled = !state.soundEnabled;
      $("btn-sound").classList.toggle("active", state.soundEnabled);
      $("btn-sound").setAttribute("aria-pressed", String(state.soundEnabled));
      if (state.soundEnabled) playAlertSound("CRITICO");
      showToast(state.soundEnabled ? "Alertas sonoras activadas." : "Alertas sonoras silenciadas.");
    });

    $("btn-notify").addEventListener("click", async () => {
      if (!("Notification" in window)) {
        showToast("Este navegador no soporta notificaciones de escritorio.");
        return;
      }
      if (!state.notifyEnabled) {
        const perm = await Notification.requestPermission();
        if (perm === "granted") {
          state.notifyEnabled = true;
          $("btn-notify").classList.add("active");
          $("btn-notify").setAttribute("aria-pressed", "true");
          showToast("Notificaciones del navegador activadas.");
        } else {
          showToast("Permiso de notificaciones denegado.");
        }
      } else {
        state.notifyEnabled = false;
        $("btn-notify").classList.remove("active");
        $("btn-notify").setAttribute("aria-pressed", "false");
        showToast("Notificaciones del navegador desactivadas.");
      }
    });
  }

  function setEstadoFilter(estado) {
    state.estado = estado;
    document.querySelectorAll("#estado-pills .pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.estado === estado);
    });
    document.querySelectorAll(".kpi-card[data-kpi-filter]").forEach((c) => {
      c.classList.toggle("active-kpi", c.dataset.kpiFilter === estado);
    });
    refreshFiresAndLayers();
  }

  function renderSuggestions(q) {
    const box = $("search-suggestions");
    box.textContent = "";
    if (!q || q.length < 2) {
      box.classList.add("hidden");
      return;
    }
    const matches = state.incendios.slice(0, 8);
    if (!matches.length) {
      box.classList.add("hidden");
      return;
    }
    for (const f of matches) {
      box.appendChild(el("div", {
        className: "suggestion-item",
        onclick: () => {
          box.classList.add("hidden");
          flyToPoint(f.lat, f.lon, 12);
          openFireInspector(f);
        },
      }, [
        el("strong", { text: f.nombre }),
        el("div", { className: "card-meta", text: `${f.comuna || "--"}, ${f.region || "--"} · ${f.estado} (${f.sup_total} ha)` }),
      ]));
    }
    box.classList.remove("hidden");
  }

  function initDesktopNotifications() {
    if (!("Notification" in window)) return;
    if (Notification.permission === "granted") {
      state.notifyEnabled = true;
      $("btn-notify").classList.add("active");
      $("btn-notify").setAttribute("aria-pressed", "true");
      $("notify-prompt-banner")?.classList.add("hidden");
    } else if (Notification.permission === "default") {
      $("notify-prompt-banner")?.classList.remove("hidden");
    }
  }

  function initHistoryDateDefaults() {
    const daySel = $("history-day");
    if (daySel && daySel.options.length <= 1) {
      for (let d = 1; d <= 31; d++) {
        daySel.appendChild(el("option", { value: String(d), text: String(d).padStart(2, "0") }));
      }
    }
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "America/Santiago",
      year: "numeric",
      month: "numeric",
      day: "numeric",
    }).formatToParts(new Date());
    const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
    if ($("history-day")) $("history-day").value = String(Number(map.day));
    if ($("history-month")) $("history-month").value = String(Number(map.month));
    if ($("history-year")) $("history-year").value = map.year;
  }

  // --------------------------------------------------------------------------- Arranque
  startChileClock();
  bindEvents();
  initHistoryDateDefaults();
  initDesktopNotifications();
  loadOverlayLayer("igm");
  $("btn-notify-allow")?.addEventListener("click", async () => {
    const perm = await Notification.requestPermission();
    if (perm === "granted") {
      initDesktopNotifications();
      showToast("Notificaciones de escritorio activadas.");
    } else {
      $("notify-prompt-banner")?.classList.add("hidden");
      showToast("Permiso de notificaciones denegado.");
    }
  });
  $("btn-notify-dismiss")?.addEventListener("click", () => {
    $("notify-prompt-banner")?.classList.add("hidden");
  });
  refreshAll();
  schedulePoll();
})();
