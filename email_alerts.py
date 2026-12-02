"""
Módulo de suscripciones de alertas por correo electrónico (multi-usuario) para CONAF Fire Monitor.
Persistencia en SQLite WAL (data/email_subscriptions.db) con verificación por token,
cooldown anti-spam y soporte para SMTP estándar (TLS) o Resend API (HTTPS).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any

import requests

log = logging.getLogger("email_alerts")

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
SEVERITY_ORDER = {"PREVENTIVA": 1, "ADVERTENCIA": 2, "CRITICO": 3}
COOLDOWN_SECONDS = int(os.environ.get("INCENDIOS_EMAIL_COOLDOWN", "1800"))


class EmailAlertManager:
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
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT UNIQUE NOT NULL,
                    regions_json TEXT NOT NULL,
                    levels_json TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    paused INTEGER NOT NULL DEFAULT 0,
                    token TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS notification_log (
                    email TEXT NOT NULL,
                    alert_key TEXT NOT NULL,
                    last_sent_ts REAL NOT NULL,
                    last_level TEXT NOT NULL,
                    PRIMARY KEY (email, alert_key)
                )
            """)
            conn.commit()

    def _key_path(self) -> str:
        return os.path.join(os.path.dirname(self.db_path), ".email_key")

    def _config_path(self) -> str:
        return os.path.join(os.path.dirname(self.db_path), "email_config.json")

    def _load_or_create_key(self) -> bytes:
        kp = self._key_path()
        if os.path.exists(kp):
            with open(kp, "rb") as f:
                raw = f.read().strip()
            if len(raw) >= 32:
                return raw
        key = secrets.token_bytes(32)
        with open(kp, "wb") as f:
            f.write(key)
        return key

    def _encrypt_secret(self, plaintext: str) -> str:
        key = self._load_or_create_key()
        nonce = secrets.token_bytes(16)
        data = plaintext.encode("utf-8")
        stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 10000, dklen=len(data))
        cipher = bytes(a ^ b for a, b in zip(data, stream))
        mac = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
        return base64.b64encode(nonce + mac + cipher).decode("ascii")

    def _decrypt_secret(self, token_b64: str) -> str:
        try:
            raw = base64.b64decode(token_b64.encode("ascii"))
            if len(raw) < 48:
                return ""
            nonce, mac, cipher = raw[:16], raw[16:48], raw[48:]
            key = self._load_or_create_key()
            expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(mac, expected):
                return ""
            stream = hashlib.pbkdf2_hmac("sha256", key, nonce, 10000, dklen=len(cipher))
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
        except Exception:
            return ""

    def _load_mail_config(self) -> dict[str, Any]:
        cp = self._config_path()
        if not os.path.exists(cp):
            return {}
        try:
            with open(cp, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def is_configured(self) -> bool:
        cfg = self._load_mail_config()
        return bool(
            (cfg.get("smtp_host") and cfg.get("smtp_user") and cfg.get("smtp_pass_enc"))
            or (cfg.get("resend_api_key_enc") and cfg.get("from_addr"))
            or os.environ.get("RESEND_API_KEY")
            or (os.environ.get("SMTP_HOST") and os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASS"))
        )

    def _send_email(self, to_email: str, subject: str, html_body: str, text_body: str) -> bool:
        cfg = self._load_mail_config()
        from_addr = cfg.get("from_addr") or os.environ.get("SMTP_FROM") or "alertas@conaf-monitor.local"
        sender_formatted = formataddr(("CONAF Fire Monitor", from_addr))

        resend_key = (
            self._decrypt_secret(cfg["resend_api_key_enc"])
            if cfg.get("resend_api_key_enc")
            else os.environ.get("RESEND_API_KEY", "")
        )
        if resend_key:
            try:
                r = requests.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": sender_formatted, "to": [to_email], "subject": subject, "html": html_body, "text": text_body},
                    timeout=(10, 20),
                    verify=True,
                )
                return 200 <= r.status_code < 300
            except Exception as e:
                log.warning("Error enviando vía Resend: %s", e)
                return False

        smtp_host = cfg.get("smtp_host") or os.environ.get("SMTP_HOST")
        smtp_port = int(cfg.get("smtp_port") or os.environ.get("SMTP_PORT", "587"))
        smtp_user = cfg.get("smtp_user") or os.environ.get("SMTP_USER")
        smtp_pass = (
            self._decrypt_secret(cfg["smtp_pass_enc"])
            if cfg.get("smtp_pass_enc")
            else os.environ.get("SMTP_PASS", "")
        )
        if not (smtp_host and smtp_user and smtp_pass):
            return False

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender_formatted
        msg["To"] = to_email
        msg.set_content(text_body)
        msg.add_alternative(html_body, subtype="html")
        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
            return True
        except Exception as e:
            log.warning("Error enviando vía SMTP: %s", e)
            return False

    # ----------------------------------------------------------------- Suscripciones
    def subscribe(self, email: str, regions: list[str], levels: list[str], base_url: str = "") -> tuple[bool, str, bool]:
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            return False, "Correo electrónico inválido.", False

        clean_levels = [lvl for lvl in levels if lvl in SEVERITY_ORDER] or ["CRITICO", "ADVERTENCIA"]
        clean_regions = list(dict.fromkeys([str(r).strip() for r in regions if str(r).strip()])) or ["all"]

        now = time.time()
        token = secrets.token_urlsafe(24)
        mail_ready = self.is_configured()
        verified = 0 if mail_ready else 1

        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions (email, regions_json, levels_json, verified, paused, token, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    regions_json = excluded.regions_json,
                    levels_json = excluded.levels_json,
                    token = excluded.token,
                    updated_at = excluded.updated_at
                """,
                (email, json.dumps(clean_regions), json.dumps(clean_levels), verified, token, now, now),
            )
            conn.commit()

        if mail_ready and base_url:
            confirm_url = f"{base_url.rstrip('/')}/api/suscripciones/confirmar?token={token}"
            html_body = (
                "<div style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:24px;border-radius:12px;'>"
                "<h2 style='color:#f97316;margin-top:0'>CONAF Fire Monitor</h2>"
                "<p>Confirma tu suscripción a alertas de incendios forestales haciendo clic en el siguiente botón:</p>"
                f"<p><a href='{html.escape(confirm_url)}' style='display:inline-block;padding:10px 18px;"
                "background:#ea580c;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold'>Confirmar suscripción</a></p>"
                "</div>"
            )
            self._send_email(email, "Confirma tu suscripción — CONAF Fire Monitor", html_body, f"Confirma aquí: {confirm_url}")
            return True, "Suscripción registrada. Revisa tu correo para confirmarla.", True

        return True, "Suscripción activa guardada en el monitor.", False

    def get_subscription(self, email: str) -> dict[str, Any]:
        email = (email or "").strip().lower()
        if not EMAIL_RE.match(email):
            return {"exists": False}
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM subscriptions WHERE email = ?", (email,)).fetchone()
        if not row:
            return {"exists": False}
        return {
            "exists": True,
            "email": row["email"],
            "regions": json.loads(row["regions_json"]),
            "levels": json.loads(row["levels_json"]),
            "verified": bool(row["verified"]),
            "paused": bool(row["paused"]),
        }

    def set_paused(self, email: str, paused: bool) -> tuple[bool, str]:
        email = (email or "").strip().lower()
        with self._lock, self._conn() as conn:
            cur = conn.execute("UPDATE subscriptions SET paused = ?, updated_at = ? WHERE email = ?", (1 if paused else 0, time.time(), email))
            conn.commit()
        if cur.rowcount == 0:
            return False, "No existe una suscripción para ese correo."
        return True, ("Alertas pausadas." if paused else "Alertas reanudadas.")

    def deactivate(self, email: str) -> tuple[bool, str]:
        email = (email or "").strip().lower()
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE email = ?", (email,))
            conn.commit()
        if cur.rowcount == 0:
            return False, "No existe una suscripción para ese correo."
        return True, "Suscripción eliminada."

    def confirm_token(self, token: str) -> tuple[bool, str]:
        if not token:
            return False, "Token inválido."
        with self._lock, self._conn() as conn:
            cur = conn.execute("UPDATE subscriptions SET verified = 1, updated_at = ? WHERE token = ?", (time.time(), token))
            conn.commit()
        return (True, "Suscripción confirmada correctamente.") if cur.rowcount else (False, "Token no encontrado o expirado.")

    def unsubscribe_token(self, token: str) -> tuple[bool, str]:
        if not token:
            return False, "Token inválido."
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE token = ?", (token,))
            conn.commit()
        return (True, "Tu correo ha sido dado de baja.") if cur.rowcount else (False, "Token no encontrado.")

    # ----------------------------------------------------------------- Despacho de alertas
    def process_alerts(self, alerts: list[dict[str, Any]], base_url: str = "") -> None:
        if not alerts or not self.is_configured():
            return
        now = time.time()
        with self._lock, self._conn() as conn:
            subs = conn.execute("SELECT * FROM subscriptions WHERE verified = 1 AND paused = 0").fetchall()

        for sub in subs:
            email = sub["email"]
            regions = set(json.loads(sub["regions_json"]))
            levels = set(json.loads(sub["levels_json"]))
            token = sub["token"]

            matched = []
            for a in alerts:
                if a.get("nivel") not in levels:
                    continue
                reg_code = str(a.get("region_codigo") or "")
                if "all" not in regions and reg_code not in regions:
                    continue
                key = str(a.get("id") or a.get("titulo") or "")
                with self._lock, self._conn() as conn:
                    prev = conn.execute(
                        "SELECT last_sent_ts, last_level FROM notification_log WHERE email = ? AND alert_key = ?",
                        (email, key),
                    ).fetchone()
                if prev and (now - prev["last_sent_ts"]) < COOLDOWN_SECONDS and prev["last_level"] == a.get("nivel"):
                    continue
                matched.append((key, a))

            if not matched:
                continue

            rows_html = []
            for _, a in matched[:15]:
                color = "#ef4444" if a["nivel"] == "CRITICO" else ("#f59e0b" if a["nivel"] == "ADVERTENCIA" else "#06b6d4")
                rows_html.append(
                    f"<tr><td style='padding:8px;border-bottom:1px solid #1e293b;color:{color};font-weight:bold'>{html.escape(a['nivel'])}</td>"
                    f"<td style='padding:8px;border-bottom:1px solid #1e293b'>{html.escape(a['titulo'])}</td>"
                    f"<td style='padding:8px;border-bottom:1px solid #1e293b'>{html.escape(a.get('comuna') or '--')}, {html.escape(a.get('region') or '--')}</td>"
                    f"<td style='padding:8px;border-bottom:1px solid #1e293b'>{html.escape(a.get('detalle') or '')}</td></tr>"
                )
            unsub = f"{base_url.rstrip('/')}/api/suscripciones/baja?token={token}" if base_url else "#"
            html_body = (
                "<div style='font-family:sans-serif;background:#070b12;color:#f8fafc;padding:24px;border-radius:12px;'>"
                "<h2 style='color:#f97316;margin-top:0'>Alerta de Incendios Forestales — CONAF Fire Monitor</h2>"
                "<table style='width:100%;border-collapse:collapse;font-size:13px'>"
                "<thead><tr style='background:#0f172a;text-align:left'>"
                "<th style='padding:8px'>Nivel</th><th style='padding:8px'>Evento</th>"
                "<th style='padding:8px'>Ubicación</th><th style='padding:8px'>Detalle</th></tr></thead>"
                f"<tbody>{''.join(rows_html)}</tbody></table>"
                f"<p style='font-size:11px;color:#94a3b8;margin-top:18px'>Fuente: CONAF / GEPRIF / SIDCO · "
                f"<a href='{html.escape(unsub)}' style='color:#38bdf8'>Cancelar suscripción</a></p></div>"
            )
            if self._send_email(email, f"[CONAF Monitor] {len(matched)} alerta(s) activa(s)", html_body, f"{len(matched)} alertas activas en CONAF Fire Monitor."):
                with self._lock, self._conn() as conn:
                    for key, a in matched:
                        conn.execute(
                            """
                            INSERT INTO notification_log (email, alert_key, last_sent_ts, last_level)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(email, alert_key) DO UPDATE SET
                                last_sent_ts = excluded.last_sent_ts,
                                last_level = excluded.last_level
                            """,
                            (email, key, now, a.get("nivel", "CRITICO")),
                        )
                    conn.commit()
