#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scanner d'actions européennes - Chasseur de Pépites.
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
TELEMETRY_FILE = ROOT / "derniere_execution.json"
CACHE_DB = ROOT / "cache_bourse.sqlite3"

CACHE_TTL_HOURS = int(os.getenv("CACHE_TTL_HEURES", "3"))
CACHE_TTL_SECONDS = max(1, min(CACHE_TTL_HOURS, 3)) * 3600

MIN_NET_GAIN_EUR = 40.0
MIN_WIN_PROBABILITY = 0.60
SIM_SEED = 42
DRY_RUN = False
STATS: dict[str, int] = {}
DEADLINE = 0.0

def env_float(name: str, default: float, minimum: float | None = None) -> float:
    val = os.getenv(name)
    if val is not None:
        try:
            f = float(val)
            if minimum is None or f >= minimum:
                return f
        except ValueError:
            pass
    return default

def env_int(name: str, default: int, minimum: int = 1) -> int:
    val = os.getenv(name)
    if val is not None:
        try:
            i = int(val)
            if i >= minimum:
                return i
        except ValueError:
            pass
    return default

def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is not None:
        return val.strip().lower() in {"1", "true", "yes", "oui", "on"}
    return default

def now() -> datetime:
    return datetime.now(PARIS)

def count(key: str, amount: int = 1) -> None:
    STATS[key] = STATS.get(key, 0) + amount

def cache_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(CACHE_DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS history_cache (
            ticker TEXT PRIMARY KEY,
            updated_at REAL,
            data BLOB
        )
    """)
    conn.commit()
    return conn

def load_cached_history(conn: sqlite3.Connection, ticker: str) -> pd.DataFrame | None:
    cur = conn.cursor()
    cur.execute("SELECT updated_at, data FROM history_cache WHERE ticker = ?", (ticker,))
    row = cur.fetchone()
    if not row:
        return None
    updated_at, blob = row
    if time.time() - updated_at > CACHE_TTL_SECONDS:
        return None
    try:
        df = pickle.loads(blob)
        if isinstance(df, pd.DataFrame) and not df.empty:
            return df
    except Exception:
        pass
    return None

def save_cached_history(conn: sqlite3.Connection, ticker: str, frame: pd.DataFrame) -> None:
    try:
        blob = pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL)
        conn.execute(
            "INSERT OR REPLACE INTO history_cache (ticker, updated_at, data) VALUES (?, ?, ?)",
            (ticker, time.time(), sqlite3.Binary(blob))
        )
        conn.commit()
    except Exception:
        pass

def _download_fundamental_info(ticker: str) -> dict[str, Any]:
    try:
        t = yf.Ticker(ticker)
        fast = t.fast_info
        info = {}
        for k in ["currency", "marketCap", "regularMarketPrice"]:
            if k in fast:
                info[k] = fast[k]
        full = t.info or {}
        for k, v in full.items():
            if k not in info:
                info[k] = v
        return info
    except Exception:
        return {}

def get_fundamental_info(ticker: str) -> dict[str, Any]:
    return _download_fundamental_info(ticker)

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
    batch_size: int = env_int("TAILLE_LOT_TELECHARGEMENT", 1000, 50)  # Configuré à 1000
    runtime_minutes: int = env_int("DUREE_MAX_MINUTES", 28, 1)
    safety_seconds: int = env_int("MARGE_SECURITE_SECONDES", 120, 0)
    screener_workers: int = env_int("SCREENER_WORKERS", 8, 1)        # Configuré à 8 workers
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
    "united kingdom", "uk", "great britain"
}

def atomic_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)

def github_enabled() -> bool:
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPOSITORY"))

def github_headers() -> dict[str, str]:
    token = os.getenv("GITHUB_TOKEN", "")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

def github_read(name: str) -> tuple[Any | None, str | None]:
    if not github_enabled():
        return None, None
    repo = os.getenv("GITHUB_REPOSITORY")
    url = f"https://api.github.com/repos/{repo}/contents/{name}"
    try:
        r = requests.get(url, headers=github_headers(), timeout=10)
        if r.status_code == 200:
            j = r.json()
            sha = j.get("sha")
            content = base64.b64decode(j["content"]).decode("utf-8")
            return json.loads(content), sha
    except Exception:
        pass
    return None, None

def github_write(name: str, data: Any, message: str, sha: str | None = None) -> bool:
    if not github_enabled():
        return False
    repo = os.getenv("GITHUB_REPOSITORY")
    url = f"https://api.github.com/repos/{repo}/contents/{name}"
    payload_dict = {
        "message": message,
        "content": base64.b64encode(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")).decode("utf-8"),
        "branch": "main"
    }
    if sha:
        payload_dict["sha"] = sha
    try:
        r = requests.put(url, headers=github_headers(), json=payload_dict, timeout=15)
        return r.status_code in {200, 201}
    except Exception:
        return False

def load_memory() -> dict[str, str]:
    if MEMORY_FILE.exists():
        try:
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    data, _ = github_read(MEMORY_FILE.name)
    if isinstance(data, dict):
        return data
    return {}

def save_memory(memory: dict[str, str]) -> None:
    cutoff = now() - timedelta(days=CFG.anti_spam_days)
    cleaned = {k: v for k, v in memory.items() if datetime.fromisoformat(v) > cutoff}
    MEMORY_FILE.write_text(json.dumps(cleaned, ensure_ascii=False, indent=1), encoding="utf-8")
    sha = None
    if github_enabled():
        _, sha = github_read(MEMORY_FILE.name)
    github_write(MEMORY_FILE.name, cleaned, "Bourse : mise à jour mémoire alertes", sha)

def send_telegram(text: str, subject: str | None = None) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        LOG.warning("Telegram non configuré : alerte non envoyée")
        return False
    msg = f"<b>{subject}</b>\n\n{text}" if subject else text
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": msg,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        return r.status_code == 200
    except Exception as exc:
        LOG.error("Erreur envoi Telegram : %s", exc)
        return False

def fee(amount: float) -> float:
    return amount * CFG.commission_rate

def quantity_for(price: float) -> int:
    if price <= 0:
        return 1
    return max(1, int(round(CFG.budget / price)))

def net_gain(entry: float, target: float, quantity: int) -> tuple[float, float]:
    invested = entry * quantity
    buy_fee = fee(invested)
    gross_proceeds = target * quantity
    sell_fee = fee(gross_proceeds)
    gross_gain = gross_proceeds - invested - buy_fee - sell_fee
    if gross_gain <= 0:
        net = gross_gain
    else:
        net = gross_gain * (1.0 - CFG.tax_rate)
    net_pct = (net / invested) * 100 if invested > 0 else 0.0
    return net, net_pct

def wilson_lower(successes: int, trials: int, z: float = 1.645) -> float:
    if trials <= 0:
        return 0.0
    phat = successes / trials
    denom = 1.0 + (z**2) / trials
    center = phat + (z**2) / (2 * trials)
    spread = z * math.sqrt((phat *
