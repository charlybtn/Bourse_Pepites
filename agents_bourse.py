#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scanner d'actions européennes — Chasseur de Pépites.
Analyse indicative uniquement : aucune décision ni aucun ordre automatique.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import json
import logging
import math
import pickle
import sqlite3
import os
import subprocess
import sys
import threading
import time
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from yfinance import EquityQuery

ROOT = Path(__file__).resolve().parent
PARIS = ZoneInfo("Europe/Paris")
LOG = logging.getLogger("agents_bourse")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

MEMORY_FILE = ROOT / "memoire_alertes.json"
STATE_FILE = ROOT / "etat_scan_progression.json"
STATUS_FILE = ROOT / "derniere_execution.json"
CACHE_FILE = ROOT / "cache_bourse.sqlite3"
try:
    CACHE_TTL_HOURS = max(1, min(3, int(os.getenv("CACHE_TTL_HEURES", "3"))))
except ValueError:
    CACHE_TTL_HOURS = 3

STATS: dict[str, int] = {}
DEADLINE: float | None = None
DRY_RUN = False
SIM_SEED = 7

MIN_NET_GAIN_EUR = 40.0
MIN_WIN_PROBABILITY = 0.60


def env_float(name: str, default: float, minimum: float | None = None) -> float:
    try:
        value = float(os.getenv(name, default))
        if not math.isfinite(value) or (minimum is not None and value < minimum):
            raise ValueError
        return value
    except (TypeError, ValueError):
        LOG.warning("Variable %s invalide : valeur par défaut %s utilisée", name, default)
        return default


def env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.getenv(name, default))
        if value < minimum:
            raise ValueError
        return value
    except (TypeError, ValueError):
        LOG.warning("Variable %s invalide : valeur par défaut %s utilisée", name, default)
        return default


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "oui", "on"}


def now() -> datetime:
    return datetime.now(PARIS)


def count(key: str, amount: int = 1) -> None:
    STATS[key] = STATS.get(key, 0) + amount


def cache_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(CACHE_FILE, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS histories (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload BLOB NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS fundamentals (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL)")
    return conn


def load_cached_history(conn: sqlite3.Connection, ticker: str) -> pd.DataFrame | None:
    row = conn.execute("SELECT fetched_at, payload FROM histories WHERE ticker = ?", (ticker,)).fetchone()
    if not row or time.time() - float(row[0]) > CACHE_TTL_HOURS * 3600:
        return None
    try:
        frame = pickle.loads(row[1])
        cleaned = clean_history(frame)
        return cleaned if len(cleaned) >= 210 else None
    except Exception:
        return None


def save_cached_history(conn: sqlite3.Connection, ticker: str, frame: pd.DataFrame) -> None:
    payload = sqlite3.Binary(pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL))
    conn.execute("INSERT INTO histories(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))


def _download_fundamental_info(ticker: str) -> dict[str, Any]:
    tk = yf.Ticker(ticker)
    raw = tk.info
    info: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if not info.get("isin"):
        try:
            isin = str(tk.isin or "").strip().upper()
        except Exception as exc:
            LOG.debug("ISIN indisponible %s : %s", ticker, type(exc).__name__)
            isin = ""
        if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
            info["isin"] = isin
    return info


def get_fundamental_info(ticker: str) -> dict[str, Any]:
    conn = cache_connection()
    try:
        row = conn.execute("SELECT fetched_at, payload FROM fundamentals WHERE ticker = ?", (ticker,)).fetchone()
        if row and time.time() - float(row[0]) <= CACHE_TTL_HOURS * 3600:
            try:
                count("fundamental_cache_hits")
                return json.loads(row[1])
            except (TypeError, json.JSONDecodeError):
                pass
        info = _download_fundamental_info(ticker)
        if not info:
            return info
        try:
            payload = json.dumps(info, ensure_ascii=False, default=str)
            conn.execute("INSERT INTO fundamentals(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))
            conn.commit()
        except (TypeError, ValueError, sqlite3.Error) as exc:
            LOG.debug("Cache fondamentaux KO %s : %s", ticker, type(exc).__name__)
        return info
    finally:
        conn.close()


@dataclass(frozen=True)
class Config:
    price_min: float = env_float("PRIX_MIN", 1.0, 0)
    price_max: float = env_float("PRIX_MAX", 250.0, 0)
    budget: float = env_float("BUDGET_PAR_TRADE", 250.0, 1)
    horizon: int = env_int("HORIZON_SEANCES", 30, 2)
    score_min: int = env_int("SCORE_MIN", 50, 0)
    min_daily_value: float = env_float("VALEUR_JOUR_MIN", 10_000, 0)
    min_volume_ratio: float = env_float("VOLUME_RATIO_MIN", 1.5, 0)
    simulations: int = env_int("NB_TRAJECTOIRES", 5000, 500)
    block_size: int = env_int("SIM_BLOC", 5, 1)
    history_days: int = env_int("SIM_HISTORIQUE_SEANCES", 500, 100)
    probability_min: float = env_float("TAUX_SIMULATION_MIN", 0.0, 0)
    lower_bound_min: float = env_float("TAUX_BORNE_BASSE_MIN", 0.40, 0)
    stop_atr: float = env_float("STOP_ATR_MULTIPLIER", 2.0, 0.1)
    target_pct: float = env_float("CIBLE_MAX_PCT", 0.0, 0)
    target_min_pct: float = env_float("CIBLE_MIN_PCT", 5.0, 0)
    tickers_per_run: int = env_int("TICKERS_PAR_RUN", 100000, 1)
    batch_size: int = min(500, env_int("TAILLE_LOT_TELECHARGEMENT", 250, 10))
    runtime_minutes: int = env_int("DUREE_MAX_MINUTES", 55, 1)
    safety_seconds: int = env_int("MARGE_SECURITE_SECONDES", 90, 0)
    screener_workers: int = min(12, env_int("SCREENER_WORKERS", 8, 1))
    fundamental_local: bool = env_bool("FONDAMENTAL_LOCAL", True)
    anti_spam_days: int = env_int("DELAI_ANTI_SPAM_JOURS", 30, 0)
    commission_rate: float = env_float("FRAIS_POURCENT", 0.35, 0) / 100
    tax_rate: float = env_float("TAUX_PRELEVEMENTS", 0.186, 0)
    pea_filter: bool = env_bool("FILTRE_PEA", False)
    max_alerts: int = env_int("MAX_ALERTES_PAR_RUN", 20, 1)


CFG = Config()
if CFG.price_min >= CFG.price_max:
    raise ValueError("PRIX_MIN doit être inférieur à PRIX_MAX")

EXCHANGES = [
    "BER", "DUS", "EUX", "FRA", "HAM", "HAN", "GER", "MUN", "STU",
    "VIE", "BRU", "TAL", "HEL", "MAD", "MCE", "ENX", "PAR", "AQS",
    "ATH", "ISE", "MIL", "TLO", "LIT", "RIS", "AMS", "DXE", "LIS",
]

PEA_COUNTRIES = {
    "france", "germany", "netherlands", "italy", "spain", "belgium",
    "portugal", "ireland", "luxembourg", "finland", "austria", "greece",
    "sweden", "denmark", "poland", "czech republic", "czechia", "hungary",
    "romania", "bulgaria", "croatia", "slovakia", "slovenia", "estonia",
    "latvia", "lithuania", "malta", "cyprus", "norway", "iceland",
    "liechtenstein",
}


def atomic_json(path: Path, data: Any) -> None:
    if DRY_RUN:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def github_enabled() -> bool:
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPOSITORY"))


def github_headers() -> dict[str, str]:
    token = os.getenv("GITHUB_TOKEN", "")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def github_read(name: str) -> tuple[Any | None, str | None]:
    if not github_enabled():
        path = ROOT / name
        if not path.exists():
            return None, None
        try:
            return json.loads(path.read_text(encoding="utf-8")), None
        except (OSError, json.JSONDecodeError):
            return None, None
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"https://api.github.com/repos/{repo}/contents/{name}"
    try:
        response = requests.get(url, headers=github_headers(), timeout=20)
    except requests.RequestException:
        return None, None
    if response.status_code == 404:
        return None, None
    if response.status_code != 200:
        return None, None
    payload = response.json()
    content = payload.get("content")
    if not content:
        return None, payload.get("sha")
    try:
        return json.loads(base64.b64decode(content).decode("utf-8")), payload.get("sha")
    except (ValueError, json.JSONDecodeError):
        return None, payload.get("sha")


def github_write(name: str, data: Any, message: str, sha: str | None = None) -> bool:
    if DRY_RUN:
        return True
    if not github_enabled():
        atomic_json(ROOT / name, data)
        return True
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"https://api.github.com/repos/{repo}/contents/{name}"
    for attempt in range(3):
        payload = {
            "message": message,
            "content": base64.b64encode(
                json.dumps(data, ensure_ascii=False, indent=2).encode()
            ).decode(),
        }
        if sha:
            payload["sha"] = sha
        try:
            response = requests.put(url, headers=github_headers(), json=payload, timeout=20)
        except requests.RequestException:
            time.sleep(1 + attempt)
            continue
        if response.status_code in (200, 201):
            return True
        if response.status_code in (409, 422) and attempt < 2:
            _, sha = github_read(name)
            time.sleep(1 + attempt)
            continue
        break
    atomic_json(ROOT / name, data)
    return False


def load_memory() -> dict[str, str]:
    data, _ = github_read(MEMORY_FILE.name)
    return data if isinstance(data, dict) else {}


def save_memory(memory: dict[str, str]) -> None:
    cutoff = now() - timedelta(days=CFG.anti_spam_days)
    cleaned: dict[str, str] = {}
    for ticker, stamp in memory.items():
        try:
            if datetime.fromisoformat(stamp) >= cutoff:
                cleaned[ticker] = stamp
        except (TypeError, ValueError):
            continue
    try:
        github_write(MEMORY_FILE.name, cleaned, "Bourse : mise à jour mémoire alertes")
    except Exception:
        atomic_json(MEMORY_FILE, cleaned)


def send_telegram(text: str, subject: str | None = None) -> bool:
    if DRY_RUN:
        return True
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False
    message = f"📈 {subject}\n\n{text}" if subject else text

    LIMIT = 3900
    parts: list[str] = []
    current = ""
    for line in message.splitlines(keepends=True):
        while len(line) > LIMIT:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:LIMIT])
            line = line[LIMIT:]
        if len(current) + len(line) > LIMIT and current:
            parts.append(current)
            current = ""
        current += line
    if current:
        parts.append(current)

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ok = True
    for part in parts:
        for attempt in range(2):
            try:
                response = requests.post(
                    url,
                    json={"chat_id": chat, "text": part, "disable_web_page_preview": True},
                    timeout=20,
                )
                body = response.json()
                if response.status_code == 429 and attempt == 0:
                    wait = int(body.get("parameters", {}).get("retry_after", 5))
                    time.sleep(min(30, wait))
                    continue
                if response.status_code != 200 or not body.get("ok"):
                    ok = False
                break
            except (requests.RequestException, ValueError):
                ok = False
                break
    return ok


def fee(amount: float) -> float:
    return max(0.0, amount) * CFG.commission_rate


def quantity_for(price: float) -> int:
    if not math.isfinite(price) or price <= 0:
        return 0
    return max(0, int(CFG.budget // price))


def net_gain(entry: float, target: float, quantity: int) -> tuple[float, float]:
    invested = entry * quantity
    sold = target * quantity
    cost = invested + fee(invested)
    gross = sold - fee(sold) - cost
    net = gross * (1 - CFG.tax_rate) if gross > 0 else gross
    return net, (net / cost * 100) if cost else 0.0


def wilson_lower(successes: int, trials: int, z: float = 1.645) -> float:
    if trials <= 0:
        return 0.0
    p = successes / trials
    den = 1 + z * z / trials
    return (
        p + z * z / (2 * trials)
        - z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials))
    ) / den


def derive_probability_min(target_pct: float, stop_pct: float) -> float:
    if CFG.probability_min > 0:
        return max(MIN_WIN_PROBABILITY, CFG.probability_min)
    round_fees_pct = CFG.commission_rate * 2 * 100
    denom = target_pct * (1 - CFG.tax_rate) + stop_pct
    if denom <= 0:
        return MIN_WIN_PROBABILITY
    p_break_even = (stop_pct + round_fees_pct) / denom
    return min(0.75, max(MIN_WIN_PROBABILITY, p_break_even + 0
