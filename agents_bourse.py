#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scanner d'actions européennes - Chasseur de Pépites.
Analyse indicative uniquement : aucune décision ni aucun ordre automatique.

Deux modes dans le MÊME fichier :

  GUI (par défaut, double-clic) :
      python scanner_pepites.py
      python scanner_pepites.py --gui

  CLI (scan direct) :
      python scanner_pepites.py --run-now
      python scanner_pepites.py --dry-run
      python scanner_pepites.py --reset
      python scanner_pepites.py --run-now --limit 200 --seed 42
      python scanner_pepites.py --run-now --tickers-file mes_tickers.txt
"""

from __future__ import annotations

import argparse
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
import re  # Ajouté pour la découpe des phrases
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
import market_data_sources as extra_sources

# Redirige le cache timezone yfinance vers un répertoire projet.
# Sans cela, le cache reste dans ~/.cache/py-yfinance et peut se corrompre
# entre deux runs GitHub Actions (fichier SQLite interne inaccessible ou
# malformé), ce qui est une cause connue d'échecs massifs de téléchargement
# d'historiques. Le répertoire est ensuite mis en cache par le workflow.
_YF_TZ_CACHE_DIR = Path(__file__).resolve().parent / ".yfinance_tz_cache"
_YF_TZ_CACHE_DIR.mkdir(parents=True, exist_ok=True)
try:
    yf.set_tz_cache_location(str(_YF_TZ_CACHE_DIR))
except Exception:
    pass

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
    CACHE_TTL_HOURS = max(1, min(48, int(os.getenv("CACHE_TTL_HEURES", "48"))))
except ValueError:
    CACHE_TTL_HOURS = 48

STATS: dict[str, int] = {}
DEADLINE: float | None = None
DRY_RUN = False
YAHOO_CIRCUIT_OPEN = False
YAHOO_COOLDOWN_FILE = ROOT / "yahoo_cooldown.json"
YAHOO_COOLDOWN_HOURS = 3
try:
    YAHOO_MIN_INTERVAL_SECONDS = max(0.0, float(os.getenv("YAHOO_INTERVALLE_MIN_SECONDES", "5.0")))
except ValueError:
    YAHOO_MIN_INTERVAL_SECONDS = 5.0
_YAHOO_LAST_REQUEST_MONOTONIC = 0.0
_YAHOO_REQUEST_LOCK = threading.Lock()
SCREENER_DIAGNOSTICS: dict[str, int] = {}
SCREENER_REVIEW_SYMBOLS: list[str] = []
SCREENER_SECONDARY_SYMBOLS: list[str] = []
SCREENER_SECONDARY_REASONS: dict[str, list[str]] = {}
SCREENER_INCOMPLETE = False
SIM_SEED = 7
OFFLINE_DATA_DIR: Path | None = None
OFFLINE_METADATA: dict[str, Any] = {}

# BARRIÈRE EN DUR : gain net minimum (après frais et prélèvements) exigé par titre.
# Volontairement NON configurable par variable d'environnement.
MIN_NET_GAIN_EUR = 40.0

# BARRIÈRE EN DUR : probabilité minimale d'atteindre la cible (jamais en dessous de 60 %).
MIN_WIN_PROBABILITY = 0.60


# ---------------------------------------------------------------- helpers env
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


def wait_for_yahoo_request(label: str = "appel Yahoo") -> None:
    """Impose un intervalle minimal entre les appels Yahoo initiés par le projet.

    Cela espace les appels de haut niveau (screen, download, info, news).
    yfinance peut effectuer plusieurs requêtes HTTP internes pendant un appel.
    """
    global _YAHOO_LAST_REQUEST_MONOTONIC
    with _YAHOO_REQUEST_LOCK:
        current = time.monotonic()
        remaining = YAHOO_MIN_INTERVAL_SECONDS - (current - _YAHOO_LAST_REQUEST_MONOTONIC)
        if remaining > 0:
            LOG.debug("Temporisation Yahoo %.1f s avant %s", remaining, label)
            time.sleep(remaining)
        _YAHOO_LAST_REQUEST_MONOTONIC = time.monotonic()


def is_yahoo_rate_limit_error(exc: BaseException) -> bool:
    """Reconnaît les refus/throttles Yahoo qui imposent l'arrêt des appels."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc).lower()
    return status in {401, 403, 429} or any(
        marker in text for marker in (
            "too many requests", "rate limit", "ratelimit", "http 429",
            "http 401", "http 403", "crumb", "unauthorized",
        )
    )


def open_yahoo_circuit(reason: str = "refus Yahoo") -> None:
    """Ouvre un coupe-circuit persistant jusqu'au prochain cycle de 3 heures."""
    global YAHOO_CIRCUIT_OPEN
    YAHOO_CIRCUIT_OPEN = True
    payload = {
        "opened_at": now().isoformat(),
        "cooldown_until": (now() + timedelta(hours=YAHOO_COOLDOWN_HOURS)).isoformat(),
        "reason": str(reason)[:200],
    }
    try:
        atomic_json(YAHOO_COOLDOWN_FILE, payload)
    except Exception as exc:
        LOG.warning("Impossible de persister le coupe-circuit Yahoo (%s)", type(exc).__name__)
    LOG.error("Coupe-circuit Yahoo ouvert pour environ %d h : %s", YAHOO_COOLDOWN_HOURS, reason)


def yahoo_circuit_is_open() -> bool:
    """Vérifie le coupe-circuit en mémoire et celui restauré depuis le cache CI."""
    global YAHOO_CIRCUIT_OPEN
    if YAHOO_CIRCUIT_OPEN:
        return True
    try:
        data = json.loads(YAHOO_COOLDOWN_FILE.read_text(encoding="utf-8"))
        until = datetime.fromisoformat(data.get("cooldown_until", ""))
        if until.tzinfo is None:
            until = until.replace(tzinfo=PARIS)
        if now() < until:
            YAHOO_CIRCUIT_OPEN = True
            LOG.warning("Yahoo en pause jusqu'au %s (%s)", until.isoformat(), data.get("reason", "refus précédent"))
            return True
        YAHOO_COOLDOWN_FILE.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return False


def cache_connection() -> sqlite3.Connection:
    """Ouvre le cache SQLite local et crée les tables si nécessaire."""
    conn = sqlite3.connect(CACHE_FILE, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS histories (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload BLOB NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS fundamentals (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS news (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS universe_membership (ticker TEXT PRIMARY KEY, tier TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS trash_memory (ticker TEXT PRIMARY KEY, rejected_at REAL NOT NULL, expires_at REAL NOT NULL, reason TEXT NOT NULL, isin TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE TABLE IF NOT EXISTS isin_registry (ticker TEXT PRIMARY KEY, isin TEXT NOT NULL, source TEXT NOT NULL, verified_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS isin_lookup_cache (ticker TEXT NOT NULL, exchange TEXT NOT NULL, isin TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(ticker, exchange))")
    return conn

HISTORY_REFRESH_HOURS = env_float("HISTORY_REFRESH_HOURS", 3.0, 0.25)


def trim_history_window(frame: pd.DataFrame) -> pd.DataFrame:
    """Conserve une fenêtre glissante d'environ deux ans."""
    if frame is None or frame.empty:
        return frame
    cutoff = pd.Timestamp.now(tz=None) - pd.Timedelta(days=740)
    if getattr(frame.index, "tz", None) is not None:
        cutoff = cutoff.tz_localize(frame.index.tz)
    return frame.loc[frame.index >= cutoff]


def load_cached_history(conn: sqlite3.Connection, ticker: str) -> pd.DataFrame | None:
    """Retourne l'historique conservé, même ancien : l'ancienneté déclenche un delta."""
    row = conn.execute("SELECT payload FROM histories WHERE ticker = ?", (ticker,)).fetchone()
    if not row:
        return None
    try:
        frame = pickle.loads(row[0])
        cleaned = trim_history_window(clean_history(frame))
        return cleaned if len(cleaned) >= 210 else None
    except Exception:
        return None


def save_cached_history(conn: sqlite3.Connection, ticker: str, frame: pd.DataFrame) -> None:
    """Fusionne sans perte le delta avec l'historique antérieur et conserve deux ans."""
    try:
        old = load_cached_history(conn, ticker)
        if old is not None:
            frame = pd.concat([old, frame]).sort_index()
            frame = frame[~frame.index.duplicated(keep="last")]
        frame = trim_history_window(frame)
        payload = sqlite3.Binary(pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL))
        conn.execute(
            "INSERT INTO histories(ticker, fetched_at, payload) VALUES(?, ?, ?) "
            "ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload",
            (ticker, time.time(), payload),
        )
    except Exception:
        LOG.exception("Fusion de l'historique en cache impossible pour %s", ticker)
        raise


def _record_trash_many(entries: dict[str, tuple[str, str]]) -> None:
    if not entries:
        return
    conn = cache_connection()
    now_ts = time.time()
    try:
        conn.executemany(
            "INSERT INTO trash_memory(ticker,rejected_at,expires_at,reason,isin) VALUES(?,?,?,?,?) "
            "ON CONFLICT(ticker) DO UPDATE SET rejected_at=excluded.rejected_at, "
            "expires_at=excluded.expires_at, reason=excluded.reason, isin=excluded.isin",
            [(ticker.upper(), now_ts, now_ts + 30 * 86400, reason[:160], isin)
             for ticker, (reason, isin) in entries.items()],
        )
        conn.commit()
    finally:
        conn.close()


def _record_trash(ticker: str, reason: str, isin: str = "") -> None:
    _record_trash_many({ticker.upper(): (reason, isin)})


def _active_trash_tickers() -> set[str]:
    conn = cache_connection()
    try:
        now_ts = time.time()
        conn.execute("DELETE FROM trash_memory WHERE expires_at <= ?", (now_ts,))
        conn.commit()
        return {str(row[0]).upper() for row in conn.execute(
            "SELECT ticker FROM trash_memory WHERE expires_at > ?", (now_ts,)
        )}
    finally:
        conn.close()


def _load_isin_memory() -> tuple[dict[str, tuple[str, str]], dict[tuple[str, str], tuple[str, str]]]:
    conn = cache_connection()
    now_ts = time.time()
    try:
        registry = {
            str(ticker).upper(): (str(isin), str(source))
            for ticker, isin, source in conn.execute(
                "SELECT ticker, isin, source FROM isin_registry WHERE verified_at >= ?",
                (now_ts - 30 * 86400,),
            ).fetchall()
        }
        lookup = {
            (str(ticker).upper(), str(exchange).upper()): (str(isin or ""), str(status))
            for ticker, exchange, isin, status in conn.execute(
                "SELECT ticker, exchange, isin, status FROM isin_lookup_cache WHERE expires_at > ?",
                (now_ts,),
            ).fetchall()
        }
        conn.execute("DELETE FROM isin_lookup_cache WHERE expires_at <= ?", (now_ts,))
        conn.commit()
        return registry, lookup
    finally:
        conn.close()


def _save_isin_many(entries: dict[str, tuple[str, str]]) -> None:
    if not entries:
        return
    conn = cache_connection()
    try:
        conn.executemany(
            "INSERT INTO isin_registry(ticker,isin,source,verified_at) VALUES(?,?,?,?) "
            "ON CONFLICT(ticker) DO UPDATE SET isin=excluded.isin, source=excluded.source, verified_at=excluded.verified_at",
            [(ticker.upper(), isin.upper(), source, time.time())
             for ticker, (isin, source) in entries.items()],
        )
        conn.commit()
    finally:
        conn.close()


def _save_isin_lookup_many(entries: dict[tuple[str, str], tuple[str, str, int]]) -> None:
    if not entries:
        return
    conn = cache_connection()
    now_ts = time.time()
    try:
        conn.executemany(
            "INSERT INTO isin_lookup_cache(ticker,exchange,isin,status,expires_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(ticker,exchange) DO UPDATE SET isin=excluded.isin, status=excluded.status, expires_at=excluded.expires_at",
            [(ticker.upper(), exchange.upper(), isin, status, now_ts + ttl)
             for (ticker, exchange), (isin, status, ttl) in entries.items()],
        )
        conn.commit()
    finally:
        conn.close()


def get_cached_isin(ticker: str) -> str:
    conn = cache_connection()
    try:
        row = conn.execute("SELECT isin FROM isin_registry WHERE ticker=?", (ticker.upper(),)).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


def get_cached_isin_source(ticker: str) -> str:
    conn = cache_connection()
    try:
        row = conn.execute("SELECT source FROM isin_registry WHERE ticker=?", (ticker.upper(),)).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


def _download_fundamental_info(ticker: str) -> dict[str, Any]:
    """Télécharge les fondamentaux chez Yahoo (appelée seulement si le cache est vide ou expiré)."""
    wait_for_yahoo_request(f"fondamentaux {ticker}")
    tk = yf.Ticker(ticker)
    raw = tk.info  # une erreur réseau remonte : elle est comptée dans run_scan
    info: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    if not info.get("isin"):
        try:
            wait_for_yahoo_request(f"ISIN {ticker}")
            isin = str(tk.isin or "").strip().upper()
        except Exception as exc:
            LOG.debug("ISIN indisponible %s : %s", ticker, type(exc).__name__)
            isin = ""
        if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
            info["isin"] = isin
    return info


def get_fundamental_info(ticker: str) -> dict[str, Any]:
    """En mode offline, lit exclusivement les fondamentaux du run de collecte."""
    if OFFLINE_DATA_DIR is not None:
        item = OFFLINE_METADATA.get(ticker, {})
        return dict(item.get("fundamentals", {}))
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
        # Mettre aussi les réponses vides en cache : Yahoo peut renvoyer {} pour
        # certains titres et il ne faut pas répéter cette requête à chaque run.
        try:
            payload = json.dumps(info, ensure_ascii=False, default=str)
            conn.execute("INSERT INTO fundamentals(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))
            conn.commit()
        except (TypeError, ValueError, sqlite3.Error) as exc:
            LOG.debug("Cache fondamentaux KO %s : %s", ticker, type(exc).__name__)
        return info
    finally:
        conn.close()


# ---------------------------------------------------------------------- config
@dataclass(frozen=True)
class Config:
    price_min: float = env_float("PRIX_MIN", 1.0, 0)
    price_max: float = env_float("PRIX_MAX", 250.0, 0)
    budget: float = env_float("BUDGET_PAR_TRADE", 250.0, 1)
    horizon: int = env_int("HORIZON_SEANCES", 30, 2)
    score_min: int = env_int("SCORE_MIN", 50, 0)
    min_daily_value: float = env_float("VALEUR_JOUR_MIN", 5_000, 0)
    # Préfiltre strict avant les historiques : valeur moyenne échangée en EUR.
    prefilter_daily_value: float = env_float("PRE_FILTRE_VALEUR_JOUR_MIN", 5_000, 0)
    min_market_cap: float = env_float("CAPITALISATION_MIN_EUR", 20_000_000, 0)
    max_spread_pct: float = env_float("SPREAD_MAX_PCT", 2.0, 0)
    min_active_volume_ratio: float = env_float("SEANCES_AVEC_VOLUME_MIN", 0.90, 0)
    min_volume_ratio: float = env_float("VOLUME_RATIO_MIN", 1.5, 0)
    simulations: int = env_int("NB_TRAJECTOIRES", 5000, 500)
    block_size: int = env_int("SIM_BLOC", 5, 1)
    history_days: int = env_int("SIM_HISTORIQUE_SEANCES", 500, 100)
    probability_min: float = env_float("TAUX_SIMULATION_MIN", 0.0, 0)
    lower_bound_min: float = env_float("TAUX_BORNE_BASSE_MIN", 0.40, 0)
    stop_atr: float = env_float("STOP_ATR_MULTIPLIER", 2.0, 0.1)
    target_pct: float = env_float("CIBLE_MAX_PCT", 0.0, 0)
    target_min_pct: float = env_float("CIBLE_MIN_PCT", 5.0, 0)
    tickers_per_run: int = env_int("TICKERS_PAR_RUN", 100000, 1)  # compatibilité ancienne configuration
    batch_size: int = min(500, env_int("TAILLE_LOT_TELECHARGEMENT", 10, 10))
    runtime_minutes: int = env_int("DUREE_MAX_MINUTES", 55, 1)
    safety_seconds: int = env_int("MARGE_SECURITE_SECONDES", 90, 0)
    screener_workers: int = 1
    fundamental_local: bool = env_bool("FONDAMENTAL_LOCAL", True)
    anti_spam_days: int = env_int("DELAI_ANTI_SPAM_JOURS", 30, 0)
    commission_rate: float = env_float("FRAIS_POURCENT", 0.35, 0) / 100
    tax_rate: float = env_float("TAUX_PRELEVEMENTS", 0.19, 0)
    pea_filter: bool = env_bool("FILTRE_PEA", False)
    max_alerts: int = env_int("MAX_ALERTES_PAR_RUN", 20, 1)


CFG = Config()
if CFG.price_min >= CFG.price_max:
    raise ValueError("PRIX_MIN doit être inférieur à PRIX_MAX")

# Valeurs autorisées par yfinance 0.2.66 dans EQUITY_SCREENER_EQ_MAP.
# Union des places européennes prises en charge (codes Yahoo Screener, pas MIC).
EXCHANGES = [
    "BER", "DUS", "FRA", "HAM", "GER", "MUN", "STU",  # Allemagne
    "VIE",  # Autriche
    "BRU",  # Belgique
    "TAL",  # Estonie
    "MCE",  # Espagne
    "HEL",  # Finlande
    "PAR",  # France
    "AQS", "IOB", "LSE",  # Royaume-Uni
    "ATH",  # Grèce
    "ISE",  # Irlande
    "MIL",  # Italie
    "LIT",  # Lituanie
    "RIS",  # Lettonie
    "AMS",  # Pays-Bas
    "LIS",  # Portugal
]

PEA_COUNTRIES = {
    "france", "germany", "netherlands", "italy", "spain", "belgium",
    "portugal", "ireland", "luxembourg", "finland", "austria", "greece",
    "sweden", "denmark", "poland", "czech republic", "czechia", "hungary",
    "romania", "bulgaria", "croatia", "slovakia", "slovenia", "estonia",
    "latvia", "lithuania", "malta", "cyprus", "norway", "iceland",
    "liechtenstein",
}


# ---------------------------------------------------------- persistance JSON
def atomic_json(path: Path, data: Any) -> None:
    if DRY_RUN:
        LOG.info("[DRY-RUN] écriture locale ignorée : %s", path.name)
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
    except requests.RequestException as exc:
        LOG.warning("GitHub read KO (%s) : %s", name, type(exc).__name__)
        return None, None
    if response.status_code == 404:
        return None, None
    if response.status_code != 200:
        LOG.warning("GitHub read %s : HTTP %s", name, response.status_code)
        return None, None
    payload = response.json()
    content = payload.get("content")
    if not content:
        return None, payload.get("sha")
    try:
        return json.loads(base64.b64decode(content).decode("utf-8")), payload.get("sha")
    except (ValueError, json.JSONDecodeError) as exc:
        LOG.warning("GitHub read décodage KO (%s) : %s", name, type(exc).__name__)
        return None, payload.get("sha")


def github_write(name: str, data: Any, message: str, sha: str | None = None) -> bool:
    if DRY_RUN:
        LOG.info("[DRY-RUN] écriture GitHub ignorée : %s", name)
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
        except requests.RequestException as exc:
            LOG.warning("GitHub write KO (%s) essai %d : %s", name, attempt, type(exc).__name__)
            time.sleep(1 + attempt)
            continue
        if response.status_code in (200, 201):
            return True
        if response.status_code in (409, 422) and attempt < 2:
            _, sha = github_read(name)
            time.sleep(1 + attempt)
            continue
        LOG.error("GitHub write %s : HTTP %s — %s", name, response.status_code,
                  response.text[:200])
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
    except Exception as exc:
        LOG.warning("save_memory fallback local (%s)", type(exc).__name__)
        atomic_json(MEMORY_FILE, cleaned)


REJECTION_FILE = ROOT / "memoire_rejets_24h.json"
REJECTION_TTL_HOURS = 24


def load_rejection_memory() -> dict[str, dict[str, str]]:
    """Charge les rejets déterministes encore valides (TTL strict de 24 h)."""
    raw, _ = github_read(REJECTION_FILE.name)
    if not isinstance(raw, dict):
        try:
            raw = json.loads(REJECTION_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
    entries = raw.get("tickers", {}) if isinstance(raw, dict) else {}
    if not isinstance(entries, dict):
        return {}
    current = now()
    valid: dict[str, dict[str, str]] = {}
    for ticker, item in entries.items():
        if not isinstance(item, dict):
            continue
        try:
            expiry = datetime.fromisoformat(item["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=PARIS)
            if expiry > current:
                valid[str(ticker).upper()] = {
                    "rejected_at": str(item.get("rejected_at", "")),
                    "expires_at": expiry.isoformat(),
                    "reason": str(item.get("reason", "rejected")),
                }
        except (KeyError, TypeError, ValueError):
            continue
    return valid


def save_rejection_memory(entries: dict[str, dict[str, str]]) -> None:
    current = now()
    cleaned = {}
    for ticker, item in entries.items():
        try:
            expiry = datetime.fromisoformat(item["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=PARIS)
            if expiry > current:
                cleaned[str(ticker).upper()] = item
        except (KeyError, TypeError, ValueError):
            continue
    payload = {
        "version": 1,
        "ttl_hours": REJECTION_TTL_HOURS,
        "updated_at": current.isoformat(),
        "tickers": cleaned,
    }
    try:
        github_write(REJECTION_FILE.name, payload, "Bourse : mémoire des rejets 24 h")
    except Exception as exc:
        LOG.warning("Mémoire des rejets non publiée (%s)", type(exc).__name__)
        atomic_json(REJECTION_FILE, payload)


def remember_rejection(
    entries: dict[str, dict[str, str]], ticker: str, reason: str
) -> None:
    rejected_at = now()
    entries[ticker.upper()] = {
        "rejected_at": rejected_at.isoformat(),
        "expires_at": (rejected_at + timedelta(hours=REJECTION_TTL_HOURS)).isoformat(),
        "reason": reason,
    }


# -------------------------------------------------------------------- Telegram
def send_telegram(text: str, subject: str | None = None) -> bool:
    if DRY_RUN:
        LOG.info("[DRY-RUN] Telegram non envoyé (%d caractères)", len(text))
        return True
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        LOG.warning("Telegram non configuré : alerte non envoyée")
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
                    LOG.error("Telegram erreur %s : %s", response.status_code,
                              response.text[:200])
                    ok = False
                break
            except (requests.RequestException, ValueError) as exc:
                LOG.warning("Telegram indisponible (%s)", type(exc).__name__)
                ok = False
                break
    return ok


# ---------------------------------------------------------------- math / perf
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
    return min(0.75, max(MIN_WIN_PROBABILITY, p_break_even + 0.05))


# ---------------------------------------------------------------- data layer
def clean_history(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    h = frame.copy()
    if isinstance(h.columns, pd.MultiIndex):
        h.columns = h.columns.get_level_values(0)
    required = {"Open", "High", "Low", "Close", "Volume"}
    if not required.issubset(h.columns):
        return pd.DataFrame()
    h = h[list(required)].apply(pd.to_numeric, errors="coerce")
    h = h.replace([np.inf, -np.inf], np.nan).dropna(subset=["Open", "High", "Low", "Close"])
    h = h[(h["Close"] > 0) & (h["High"] > 0) & (h["Low"] > 0)]
    h = h[~h.index.duplicated(keep="last")].sort_index()
    return h


def indicators(h: pd.DataFrame) -> dict[str, float] | None:
    h = clean_history(h)
    if len(h) < 210:
        return None
    close, high, low, volume = h.Close, h.High, h.Low, h.Volume.fillna(0)
    delta = close.diff()
    gains = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    losses = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gains / losses.replace(0, np.nan)
    rsi = (100 - 100 / (1 + rs)).fillna(50)
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    signal = macd.ewm(span=9, adjust=False).mean()
    hist = macd - signal
    tr = pd.concat(
        [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1
    ).max(axis=1)
    atr = tr.rolling(14).mean()
    avg_volume = volume.rolling(20).mean()
    avg_value = (close * volume).rolling(20).mean()
    resistance = high.shift(1).rolling(20).max()
    vol_ratio = volume / avg_volume.replace(0, np.nan)
    last = -1
    price = float(close.iloc[last])
    atr_value = float(atr.iloc[last])
    if not all(map(math.isfinite, [price, atr_value])) or price <= 0:
        return None
    return {
        "price": price,
        "rsi": float(rsi.iloc[last]),
        "atr": atr_value,
        "atr_pct": atr_value / price * 100,
        "volume_ratio": float(vol_ratio.iloc[last]) if pd.notna(vol_ratio.iloc[last]) else 0.0,
        "daily_value": float(avg_value.iloc[last]) if pd.notna(avg_value.iloc[last]) else 0.0,
        "pullback_pct": float((price / close.rolling(20).max().iloc[last] - 1) * 100),
        "return_5d_pct": float((price / close.iloc[-6] - 1) * 100),
        "return_20d_pct": float((price / close.iloc[-21] - 1) * 100),
        "trend": bool(price > float(close.rolling(200).mean().iloc[last])),
        "macd_rising": bool(hist.iloc[-1] > hist.iloc[-2] > hist.iloc[-3]),
        "breakout": bool(price > float(resistance.iloc[last]))
                    if pd.notna(resistance.iloc[last]) else False,
    }


def resolve_targets(ind: dict[str, Any]) -> tuple[float, float]:
    if CFG.target_pct > 0:
        target = CFG.target_pct
    else:
        target = max(CFG.target_min_pct, ind["atr_pct"] * 3)  # aucun plafond
    stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)
    return target, stop


# ------------------------------------------------------------------- scoring
def technical_score(ind: dict[str, Any]) -> tuple[int, list[str]]:
    points, reasons = 0, []
    checks = [
        (ind["trend"], 20, "cours au-dessus de la MM200"),
        (ind["macd_rising"], 15, "MACD en amélioration"),
        (35 <= ind["rsi"] <= 68, 15, "RSI constructif"),
        (ind["volume_ratio"] >= CFG.min_volume_ratio, 15, "volume > moyenne"),
        (ind["breakout"], 15, "cassure 20 séances"),
        (-12 <= ind["pullback_pct"] <= -1, 10, "repli contrôlé"),
        (ind["daily_value"] >= CFG.min_daily_value, 10, "liquidité OK"),
    ]
    for condition, score, label in checks:
        if condition:
            points += score
            reasons.append(label)
    return points, reasons


def fundamental_score(info: dict[str, Any]) -> tuple[int | None, list[str]]:
    """Score fondamental normalisé sur 100, sans pénaliser une donnée absente."""
    def number(*keys: str) -> float | None:
        for key in keys:
            value = info.get(key)
            try:
                parsed = float(value)
                if math.isfinite(parsed):
                    return parsed
            except (TypeError, ValueError):
                continue
        return None

    shares_change = number("sharesOutstandingChangePct", "sharesOutstandingYoYChange")
    if shares_change is not None and abs(shares_change) > 1:
        shares_change = shares_change / 100.0
    if shares_change is None:
        current_shares = number("sharesOutstanding")
        prior_shares = number("sharesOutstandingPreviousYear", "sharesOutstandingPriorYear")
        if current_shares is not None and prior_shares and prior_shares > 0:
            shares_change = (current_shares / prior_shares) - 1.0

    tests: list[tuple[bool | None, int, str]] = [
        (None if number("returnOnEquity") is None else number("returnOnEquity") > 0, 15, "ROE positif"),
        (None if number("profitMargins") is None else number("profitMargins") > 0, 15, "marge bénéficiaire positive"),
        (None if number("debtToEquity") is None else number("debtToEquity") < 150, 10, "endettement contenu"),
        (None if number("revenueGrowth") is None else number("revenueGrowth") > 0, 15, "croissance CA"),
        (None if number("freeCashflow") is None else number("freeCashflow") > 0, 10, "FCF positif"),
        (None if number("earningsGrowth", "earningsQuarterlyGrowth") is None else number("earningsGrowth", "earningsQuarterlyGrowth") > 0, 15, "croissance des bénéfices (proxy Yahoo)"),
        (None if number("netDebtToEbitda") is None else number("netDebtToEbitda") < 3, 10, "dette nette / EBITDA maîtrisée"),
        (None if number("operatingMargins") is None else number("operatingMargins") > 0.05, 5, "marge opérationnelle supérieure à 5 %"),
        (None if shares_change is None else shares_change <= 0.050001, 5, "dilution annuelle limitée"),
    ]
    available = [test for test in tests if test[0] is not None]
    if len(available) < 2:
        return None, ["données fondamentales insuffisantes"]
    earned = sum(points for passed, points, _ in available if passed)
    possible = sum(points for _, points, _ in available)
    score = round(100 * earned / possible) if possible else 0
    reasons = [label for passed, _, label in available if passed]
    return int(score), reasons


def combine_score(tech: int, fund: int | None) -> int:
    if fund is None:
        return min(tech, 60)
    return int(0.7 * tech + 0.3 * fund)


def pea_eligible(info: dict[str, Any]) -> bool:
    if not CFG.pea_filter:
        return True
    country = (info.get("country") or "").strip().lower()
    if not country:
        return True
    return country in PEA_COUNTRIES


# ---------------------------------------------------------- actualites / news
POSITIVE_NEWS = {
    "upgrade", "upgraded", "raises guidance", "record revenue", "record profit",
    "beats estimates", "beat estimates", "contract win", "new contract", "approval",
    "approved", "partnership", "acquisition", "buyback", "dividend increase",
    "hausse", "relèvement", "relève", "contrat", "gagne", "approbation",
    "bénéfice record", "résultats supérieurs", "croissance", "partenariat",
}
NEGATIVE_NEWS = {
    "downgrade", "downgraded", "cuts guidance", "misses estimates", "missed estimates",
    "profit warning", "warning", "investigation", "lawsuit", "fine", "recall",
    "bankruptcy", "default", "debt restructuring", "dilution", "layoffs",
    "baisse", "abaissement", "avertissement", "enquête", "amende", "rappel",
    "faillite", "défaut", "perte", "retrait", "licenciement",
}

def news_sentiment(articles: list[dict[str, Any]]) -> dict[str, float]:
    """Score lexical conservateur, pondéré par fraîcheur et importance disponible."""
    now_ts = time.time()
    weighted = total = 0.0
    used = 0
    seen: set[str] = set()
    for article in articles or []:
        title = str(article.get("title") or "").strip()
        if not title:
            continue
        key = re.sub(r"\W+", " ", title.lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        text = (title + " " + str(article.get("summary") or "")).lower()
        pos = sum(1 for term in POSITIVE_NEWS if term in text)
        neg = sum(1 for term in NEGATIVE_NEWS if term in text)
        raw = (pos - neg) / max(1, pos + neg)
        if raw == 0:
            continue
        try:
            published = float(article.get("providerPublishTime") or article.get("published_at") or now_ts)
        except (TypeError, ValueError):
            published = now_ts
        age_days = max(0.0, (now_ts - published) / 86400.0)
        freshness = math.exp(-age_days / 7.0)
        importance = max(0.5, min(2.0, float(article.get("importance", 1.0) or 1.0)))
        weight = freshness * importance
        weighted += raw * weight
        total += weight
        used += 1
    score = weighted / total if total else 0.0
    return {"score": float(max(-1.0, min(1.0, score))), "articles": float(used)}


# ---------------------------------------------------------------- bootstrap
def bootstrap_probability(
    h: pd.DataFrame, target_pct: float, stop_pct: float, seed: int = SIM_SEED, news_score: float = 0.0
) -> dict[str, float] | None:
    """Bootstrap vectorisé : même logique de blocs, moins de boucles Python."""
    h = clean_history(h).tail(CFG.history_days + 1)
    if len(h) < 150 or target_pct <= 0 or stop_pct <= 0:
        return None
    returns = np.log(h.Close / h.Close.shift(1)).dropna().to_numpy(dtype=float)
    n = len(returns)
    if n < 150:
        return None
    rng = np.random.default_rng(seed)
    bs = CFG.block_size
    n_blocks = math.ceil(CFG.horizon / bs)
    starts = rng.integers(0, max(1, n - bs + 1), size=(CFG.simulations, n_blocks))
    sampled = returns[starts[:, :, None] + np.arange(bs)[None, None, :]]
    paths = sampled.reshape(CFG.simulations, -1)[:, :CFG.horizon]
    # Le sentiment agit sur la dérive quotidienne, pas sur la volatilité.
    # Effet plafonné à +/- 8 points de base par séance pour éviter qu'un titre
    # ou un flux de titres d'actualité ne domine artificiellement l'historique.
    news_daily_drift = max(-0.0008, min(0.0008, float(news_score) * 0.0008))
    if news_daily_drift:
        paths = paths + news_daily_drift
    cumulative = np.cumsum(paths, axis=1)
    # Les rendements simulés sont logarithmiques : les seuils le sont aussi.
    target_level = math.log1p(target_pct / 100)
    stop_level = math.log1p(-min(stop_pct, 99.9) / 100)
    hit_target = cumulative >= target_level
    hit_stop = cumulative <= stop_level
    first_target = np.where(hit_target.any(axis=1), hit_target.argmax(axis=1), CFG.horizon + 1)
    first_stop = np.where(hit_stop.any(axis=1), hit_stop.argmax(axis=1), CFG.horizon + 1)
    wins = int(np.count_nonzero(first_target < first_stop))
    trials = CFG.simulations
    return {"p_win": wins / trials, "p_low": wilson_lower(wins, trials), "trials": trials, "wins": wins}


def _list_band(low: float, high: float, _depth: int = 0) -> list[dict[str, Any]]:
    """Récupère les pages Yahoo séquentiellement et s'arrête au premier refus."""
    global SCREENER_INCOMPLETE
    if yahoo_circuit_is_open():
        return []
    query = EquityQuery(
        "and",
        [
            EquityQuery("is-in", ["exchange", *EXCHANGES]),
            EquityQuery("gte", ["intradayprice", low]),
            EquityQuery("lte", ["intradayprice", high]),
        ],
    )
    offset = 0
    quotes_acc: list[dict[str, Any]] = []
    seen_pages: set[tuple[str, ...]] = set()
    while True:
        if DEADLINE and time.monotonic() > DEADLINE:
            LOG.warning("Screener %s-%s € : deadline atteinte", low, high)
            break
        try:
            wait_for_yahoo_request(f"screener {low}-{high} €, offset {offset}")
            data = yf.screen(query, size=250, offset=offset, sortField="intradaymarketcap", sortAsc=False)
            quotes = data.get("quotes", []) or []
        except Exception as exc:
            SCREENER_INCOMPLETE = True
            LOG.warning("Yahoo screener (%s-%s €, offset %d) : %s", low, high, offset, type(exc).__name__)
            if is_yahoo_rate_limit_error(exc):
                open_yahoo_circuit(f"screener: {type(exc).__name__}: {exc}")
            break
        if not quotes:
            break
        fingerprint = tuple(sorted(str(q.get("symbol") or "") for q in quotes if q.get("symbol")))
        if fingerprint and fingerprint in seen_pages:
            # Une tranche plafonnée par Yahoo doit être subdivisée, sinon une
            # partie de l'univers disparaît silencieusement.
            if _depth < 12 and high - low > 0.02:
                middle = (low + high) / 2
                LOG.warning(
                    "Page Yahoo répétée pour %s-%s € : subdivision en deux tranches",
                    low, high,
                )
                return (
                    _list_band(low, middle, _depth + 1)
                    + _list_band(middle, high, _depth + 1)
                )
            SCREENER_INCOMPLETE = True
            LOG.error(
                "Univers Yahoo incomplet : pagination répétée dans la tranche minimale %s-%s €",
                low, high,
            )
            break
        if fingerprint:
            seen_pages.add(fingerprint)
        quotes_acc.extend(quotes)
        if len(quotes) < 250:
            break
        offset += 250
    LOG.info("Screener %s-%s € : %d résultats reçus", low, high, len(quotes_acc))
    return quotes_acc


def _quote_daily_value_eur(quote: dict[str, Any]) -> float | None:
    """Estime la valeur quotidienne échangée à partir du prix et du volume moyen."""
    price = None
    # Les résultats du Screener et les fondamentaux Yahoo n'emploient pas
    # toujours le même nom de champ : .info renvoie souvent currentPrice.
    for key in ("regularMarketPrice", "currentPrice", "intradayprice", "regularMarketPreviousClose"):
        try:
            candidate = float(quote.get(key))
            if math.isfinite(candidate) and candidate > 0:
                price = candidate
                break
        except (TypeError, ValueError):
            continue
    volume = None
    for key in ("averageDailyVolume3Month", "averageDailyVolume10Day", "averageVolume"):
        try:
            candidate = float(quote.get(key))
            if math.isfinite(candidate) and candidate >= 0:
                volume = candidate
                break
        except (TypeError, ValueError):
            continue
    if price is None or volume is None:
        return None
    return price * volume


def _quote_spread_pct(quote: dict[str, Any]) -> float | None:
    try:
        bid, ask = float(quote.get("bid")), float(quote.get("ask"))
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
            return None
        midpoint = (bid + ask) / 2
        return ((ask - bid) / midpoint) * 100 if midpoint else None
    except (TypeError, ValueError):
        return None


def _isin_for_quote(
    quote: dict[str, Any],
    symbol: str,
    isin_registry: dict[str, tuple[str, str]],
    lookup_cache: dict[tuple[str, str], tuple[str, str]],
) -> tuple[str | None, str]:
    """Yahoo en premier, puis mémoire locale et API Aandelenpagina."""
    isin = str(quote.get("isin") or "").strip().upper()
    if extra_sources._valid_isin(isin):
        return isin, "yahoo_screener"
    cached = isin_registry.get(symbol.upper())
    if cached and extra_sources._valid_isin(cached[0]):
        return cached[0], cached[1]
    exchange = str(quote.get("exchange") or quote.get("exchangeCode") or "")
    cache_key = (symbol.upper(), exchange.upper())
    cached_lookup = lookup_cache.get(cache_key)
    if cached_lookup:
        cached_isin, status = cached_lookup
        return (cached_isin or None), f"referentiel_{status}"
    name = str(quote.get("longName") or quote.get("shortName") or quote.get("name") or "")
    candidate, status = extra_sources.resolve_isin(symbol, exchange, name)
    return candidate, f"referentiel_{status}"


def screener() -> list[str]:
    """Préfiltre strict. Les rejets sont mis en mémoire poubelle pendant 30 jours."""
    global SCREENER_DIAGNOSTICS, SCREENER_REVIEW_SYMBOLS
    global SCREENER_SECONDARY_SYMBOLS, SCREENER_SECONDARY_REASONS, SCREENER_INCOMPLETE
    SCREENER_INCOMPLETE = False
    symbols: dict[str, dict[str, Any]] = {}
    review_symbols: set[str] = set()
    trash = _active_trash_tickers()
    isin_registry, isin_lookup_cache = _load_isin_memory()
    trash_updates: dict[str, tuple[str, str]] = {}
    isin_updates: dict[str, tuple[str, str]] = {}
    isin_lookup_updates: dict[tuple[str, str], tuple[str, str, int]] = {}
    diagnostics = {
        "received": 0, "trash_skipped": 0, "rejected_price": 0,
        "rejected_liquidity": 0, "unknown_liquidity": 0,
        "rejected_market_cap": 0, "unknown_market_cap": 0,
        "rejected_spread": 0, "unknown_spread": 0,
        "missing_isin": 0, "confirmed_missing_isin": 0,
        "unknown_isin": 0, "duplicate_isin": 0,
    }
    for low, high in [(a, b) for a, b in [
        (CFG.price_min, 5), (5, 15), (15, 30), (30, 60), (60, 120), (120, CFG.price_max)
    ] if a < b]:
        if yahoo_circuit_is_open() or (DEADLINE and time.monotonic() >= DEADLINE):
            break
        for quote in _list_band(low, high):
            if DEADLINE and time.monotonic() >= DEADLINE:
                SCREENER_INCOMPLETE = True
                break
            diagnostics["received"] += 1
            symbol = str(quote.get("symbol") or "").upper()
            if not symbol:
                continue
            if symbol in trash:
                diagnostics["trash_skipped"] += 1
                continue
            if not (quote.get("quoteType") == "EQUITY" and quote.get("currency") == "EUR"):
                trash_updates[symbol] = ("instrument_non_action_ou_devise_non_eur", "")
                continue
            try:
                price = float(quote.get("regularMarketPrice") or quote.get("intradayprice"))
            except (TypeError, ValueError):
                review_symbols.add(symbol)
                diagnostics["unknown_liquidity"] += 1
                continue
            if not math.isfinite(price):
                review_symbols.add(symbol)
                continue
            if not (CFG.price_min <= price <= CFG.price_max):
                diagnostics["rejected_price"] += 1
                trash_updates[symbol] = ("prix_hors_plage", "")
                continue
            daily_value = _quote_daily_value_eur(quote)
            if daily_value is None:
                diagnostics["unknown_liquidity"] += 1
                review_symbols.add(symbol)
                continue
            if daily_value < CFG.prefilter_daily_value:
                diagnostics["rejected_liquidity"] += 1
                trash_updates[symbol] = ("liquidite_sous_seuil", "")
                continue
            try:
                market_cap = float(quote.get("marketCap"))
            except (TypeError, ValueError):
                market_cap = None
            if market_cap is None or not math.isfinite(market_cap):
                diagnostics["unknown_market_cap"] += 1
                review_symbols.add(symbol)
                continue
            if market_cap < CFG.min_market_cap:
                diagnostics["rejected_market_cap"] += 1
                trash_updates[symbol] = ("capitalisation_sous_seuil", "")
                continue
            spread = _quote_spread_pct(quote)
            if spread is None:
                diagnostics["unknown_spread"] += 1
                review_symbols.add(symbol)
                continue
            elif spread > CFG.max_spread_pct:
                diagnostics["rejected_spread"] += 1
                trash_updates[symbol] = ("spread_trop_eleve", "")
                continue

            isin, isin_source = _isin_for_quote(quote, symbol, isin_registry, isin_lookup_cache)
            exchange_key = str(quote.get("exchange") or quote.get("exchangeCode") or "").upper()
            if not isin:
                diagnostics["missing_isin"] += 1
                if isin_source == "referentiel_confirmed_missing":
                    diagnostics["confirmed_missing_isin"] += 1
                    trash_updates[symbol] = ("isin_absent_confirme", "")
                    isin_lookup_updates[(symbol, exchange_key)] = ("", "confirmed_missing", 30 * 86400)
                else:
                    diagnostics["unknown_isin"] += 1
                    review_symbols.add(symbol)
                    status = isin_source.replace("referentiel_", "")
                    isin_lookup_updates[(symbol, exchange_key)] = ("", status, 6 * 3600)
                continue
            isin_updates[symbol] = (isin, isin_source)
            rank = (1 if quote.get("isPrimaryListing") is True else 0, daily_value, market_cap)
            symbols[symbol] = {"isin": isin, "rank": rank, "isin_source": isin_source}

    _record_trash_many(trash_updates)
    _save_isin_many(isin_updates)
    _save_isin_lookup_many(isin_lookup_updates)
    if yahoo_circuit_is_open() or (DEADLINE and time.monotonic() >= DEADLINE):
        SCREENER_INCOMPLETE = True
    if SCREENER_INCOMPLETE:
        LOG.error("Screener incomplet : univers partiel non enregistré")
        SCREENER_DIAGNOSTICS = diagnostics
        SCREENER_REVIEW_SYMBOLS = sorted(review_symbols)
        SCREENER_SECONDARY_SYMBOLS = []
        SCREENER_SECONDARY_REASONS = {}
        return []

    by_isin: dict[str, tuple[str, tuple[float, float, float]]] = {}
    kept: list[str] = []
    for symbol, data in symbols.items():
        isin = data["isin"]
        previous = by_isin.get(isin)
        if previous is None:
            by_isin[isin] = (symbol, data["rank"])
        else:
            diagnostics["duplicate_isin"] += 1
            if data["rank"] > previous[1]:
                by_isin[isin] = (symbol, data["rank"])
    kept.extend(symbol for symbol, _ in by_isin.values())
    SCREENER_DIAGNOSTICS = diagnostics
    SCREENER_REVIEW_SYMBOLS = sorted(review_symbols)
    # Les titres rejetés ne sont plus une réserve d'historiques : ils sont
    # conservés uniquement dans trash_memory et réévalués après 30 jours.
    SCREENER_SECONDARY_SYMBOLS = []
    SCREENER_SECONDARY_REASONS = {}
    LOG.info(
        "Screener : %d titres retenus | poubelle active ignorée=%d | liquidité < %.0f €=%d | "
        "capi < %.0f €=%d | spread > %.1f%%=%d | ISIN absent confirmé=%d | ISIN à vérifier=%d",
        len(kept), diagnostics["trash_skipped"], CFG.prefilter_daily_value,
        diagnostics["rejected_liquidity"], CFG.min_market_cap,
        diagnostics["rejected_market_cap"], CFG.max_spread_pct,
        diagnostics["rejected_spread"], diagnostics["confirmed_missing_isin"],
        diagnostics["unknown_isin"],
    )
    return sorted(set(kept))


def history_volume_coverage(history: pd.DataFrame, lookback: int = 60) -> float:
    """Part des séances récentes ayant un volume strictement positif."""
    cleaned = clean_history(history)
    if len(cleaned) < lookback:
        return 0.0
    volumes = pd.to_numeric(cleaned["Volume"].tail(lookback), errors="coerce").fillna(0)
    return float((volumes > 0).mean())


def load_scan_universe(force_reset: bool = False) -> tuple[list[str], int, dict[str, Any]]:
    """Charge l'univers complet restant, en priorisant les titres à retenter."""
    state = None
    if not force_reset:
        try:
            state, _ = github_read(STATE_FILE.name)
        except Exception as exc:
            LOG.warning("État distant indisponible (%s)", type(exc).__name__)
        if not isinstance(state, dict) and STATE_FILE.exists():
            try:
                state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                state = None

    if isinstance(state, dict) and isinstance(state.get("candidats"), list):
        try:
            created = datetime.fromisoformat(state["cree_le"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=PARIS)
            age = now() - created
            cursor = max(0, int(state.get("curseur", 0)))
            candidates = [str(x).upper() for x in state["candidats"]]
            if timedelta(0) <= age < timedelta(days=30) and (
                candidates or state.get("candidats_secondaires") or state.get("a_verifier")
            ):
                retries = [
                    str(x).upper() for x in state.get("a_reessayer", [])
                    if str(x).strip()
                ]
                # La vérification des données manquantes est une file autonome.
                # Ne jamais la fusionner avec les reprises d'historiques : ces
                # dernières sont volontairement limitées aux candidats primaires.
                review_queue = list(dict.fromkeys(
                    str(x).upper() for x in state.get("a_verifier", [])
                    if str(x).strip()
                ))
                secondary = [str(x).upper() for x in state.get("candidats_secondaires", [])]
                secondary_cursor = max(0, int(state.get("curseur_secondaire", 0)))
                secondary_retries = [
                    str(x).upper() for x in state.get("a_reessayer_secondaire", [])
                    if str(x).strip()
                ]
                # La phase prioritaire reste terminée pendant que la réserve
                # est collectée. On ne relance le cycle prioritaire qu'une fois
                # les deux files terminées.
                if cursor >= len(candidates) and not retries and not review_queue:
                    if secondary and (secondary_cursor < len(secondary) or secondary_retries):
                        LOG.info("Univers prioritaire terminé : collecte de la réserve en attente")
                    else:
                        LOG.info("Univers prioritaire et réserve terminés : nouveau cycle")
                        cursor = 0
                        state["curseur"] = 0
                        state["curseur_secondaire"] = 0
                        state["a_reessayer_secondaire"] = []
                # Les reprises passent avant la suite de la file prioritaire.
                remaining = candidates[cursor:]
                tickers = list(dict.fromkeys(retries + remaining))
                if not tickers and secondary:
                    tickers = list(dict.fromkeys(secondary_retries + secondary[secondary_cursor:]))
                if not tickers and review_queue:
                    tickers = review_queue[:]
                LOG.info(
                    "Reprise univers : %d reprises historiques + %d nouveaux ; "
                    "%d titres à vérifier ; %d/%d déjà parcourus",
                    len(retries), len(remaining), len(review_queue), cursor, len(candidates),
                )
                return tickers, cursor, state
        except (KeyError, TypeError, ValueError):
            pass

    if yahoo_circuit_is_open():
        LOG.error("Univers non renouvelé : coupe-circuit Yahoo encore actif")
        return [], 0, {}
    candidates = screener()
    if not candidates and not SCREENER_SECONDARY_SYMBOLS and not SCREENER_REVIEW_SYMBOLS:
        return [], 0, {}
    state = {
        "version": 3,
        "cree_le": now().isoformat(),
        "curseur": 0,
        "candidats": candidates,
        "a_reessayer": [],
        "a_verifier": SCREENER_REVIEW_SYMBOLS,
        "candidats_secondaires": SCREENER_SECONDARY_SYMBOLS,
        "raisons_secondaires": SCREENER_SECONDARY_REASONS,
        "curseur_secondaire": 0,
        "a_reessayer_secondaire": [],
        "screener_diagnostics": SCREENER_DIAGNOSTICS,
    }
    LOG.info(
        "Nouvel univers : %d titres prioritaires ; %d titres de réserve ; %d en vérification",
        len(candidates), len(SCREENER_SECONDARY_SYMBOLS), len(SCREENER_REVIEW_SYMBOLS),
    )
    return candidates or list(SCREENER_SECONDARY_SYMBOLS) or list(SCREENER_REVIEW_SYMBOLS), 0, state


def save_scan_progress(
    state: dict[str, Any],
    cursor: int,
    retry_tickers: list[str] | None = None,
    *,
    secondary_cursor: int | None = None,
    secondary_retry_tickers: list[str] | None = None,
) -> None:
    if not state:
        return
    state["curseur"] = max(0, cursor)
    if retry_tickers is not None:
        state["a_reessayer"] = list(dict.fromkeys(retry_tickers))
    if secondary_cursor is not None:
        state["curseur_secondaire"] = max(0, secondary_cursor)
    if secondary_retry_tickers is not None:
        state["a_reessayer_secondaire"] = list(dict.fromkeys(secondary_retry_tickers))
    state["mis_a_jour"] = now().isoformat()
    try:
        github_write(STATE_FILE.name, state, "Bourse : progression du scan")
    except Exception as exc:
        LOG.warning("Progression non publiée (%s)", type(exc).__name__)
        atomic_json(STATE_FILE, state)


# ------------------------------------------------------------- download data
def download_histories(
    tickers: list[str],
) -> tuple[dict[str, pd.DataFrame], list[str], int]:
    """Historique initial 2 ans, puis delta incrémental avec recouvrement de 5 séances."""
    global YAHOO_CIRCUIT_OPEN
    result: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    attempted = 0
    conn = cache_connection()
    try:
        initial: list[str] = []
        incremental: list[str] = []
        cached_frames: dict[str, pd.DataFrame] = {}
        for ticker in tickers:
            row = conn.execute(
                "SELECT fetched_at, payload FROM histories WHERE ticker = ?", (ticker,)
            ).fetchone()
            if row:
                try:
                    frame = clean_history(pickle.loads(row[1]))
                    if len(frame) >= 210:
                        cached_frames[ticker] = frame
                        if time.time() - float(row[0]) < HISTORY_REFRESH_HOURS * 3600:
                            result[ticker] = frame
                            count("history_cache_hits")
                        else:
                            incremental.append(ticker)
                        continue
                except Exception:
                    LOG.warning("Cache historique corrompu pour %s; téléchargement initial", ticker)
            initial.append(ticker)

        attempted = len(result)
        if not initial and not incremental:
            return result, missing, attempted
        if yahoo_circuit_is_open():
            missing.extend(initial + incremental)
            return result, missing, attempted

        groups = [(initial, "initial"), (incremental, "incremental")]
        for group_tickers, mode in groups:
            batches = [
                group_tickers[i:i + CFG.batch_size]
                for i in range(0, len(group_tickers), CFG.batch_size)
            ]
            for batch_index, batch in enumerate(batches):
                if (DEADLINE and time.monotonic() >= DEADLINE) or yahoo_circuit_is_open():
                    missing.extend(batch)
                    missing.extend(t for later in batches[batch_index + 1:] for t in later)
                    break
                try:
                    wait_for_yahoo_request(f"historiques {mode} lot {batch_index + 1}/{len(batches)}")
                    if mode == "initial":
                        raw = yf.download(
                            batch, period="2y", interval="1d", auto_adjust=True,
                            group_by="ticker", threads=False, progress=False,
                        )
                    else:
                        starts = [
                            pd.Timestamp(cached_frames[t].index[-1]).tz_localize(None)
                            for t in batch if t in cached_frames and len(cached_frames[t])
                        ]
                        start_date = (min(starts) - pd.Timedelta(days=8)).date().isoformat()
                        raw = yf.download(
                            batch, start=start_date, interval="1d", auto_adjust=True,
                            group_by="ticker", threads=False, progress=False,
                        )
                except Exception as exc:
                    LOG.exception("Échec Yahoo historique %s lot %d/%d", mode, batch_index + 1, len(batches))
                    if is_yahoo_rate_limit_error(exc):
                        open_yahoo_circuit(f"historiques: {type(exc).__name__}: {exc}")
                    else:
                        YAHOO_CIRCUIT_OPEN = True
                    missing.extend(batch)
                    missing.extend(t for later in batches[batch_index + 1:] for t in later)
                    break
                attempted += len(batch)
                if raw is None or raw.empty:
                    LOG.warning("Réponse historique vide Yahoo (%s); arrêt local", mode)
                    YAHOO_CIRCUIT_OPEN = True
                    missing.extend(batch)
                    missing.extend(t for later in batches[batch_index + 1:] for t in later)
                    break
                for ticker in batch:
                    try:
                        if isinstance(raw.columns, pd.MultiIndex):
                            if ticker not in raw.columns.get_level_values(0):
                                part = pd.DataFrame()
                            else:
                                part = raw[ticker]
                        else:
                            part = raw
                        delta = clean_history(part)
                        if delta.empty and ticker in cached_frames:
                            # Conserver l'ancien historique, mais ne pas rafraîchir
                            # son horodatage : le ticker sera retenté au prochain run.
                            result[ticker] = cached_frames[ticker]
                            missing.append(ticker)
                            count("history_incremental_empty")
                            continue
                        if ticker in cached_frames:
                            merged = pd.concat([cached_frames[ticker], delta]).sort_index()
                            merged = merged[~merged.index.duplicated(keep="last")]
                        else:
                            merged = delta
                        merged = clean_history(merged)
                        if len(merged) >= 210:
                            result[ticker] = merged
                            save_cached_history(conn, ticker, merged)
                            cached_frames[ticker] = merged
                            count("history_incremental_updates" if mode == "incremental" else "history_initial_downloads")
                        else:
                            LOG.warning("%s : historique insuffisant (%d séances)", ticker, len(merged))
                            missing.append(ticker)
                    except Exception:
                        LOG.exception("%s : erreur de lecture/fusion historique", ticker)
                        missing.append(ticker)
                conn.commit()
                LOG.info("Lot %s %d/%d : %d historiques valides", mode, batch_index + 1, len(batches), len(result))
    finally:
        conn.close()
    if missing:
        count("missing_histories", len(missing))
    return result, list(dict.fromkeys(missing)), attempted


def get_short_description(summary: str) -> str:
    """Extrait les 3 premières phrases de la description."""
    if not summary or not isinstance(summary, str):
        return "Description non disponible."
    # Découpe en gardant les points d'exclamation et d'interrogation
    sentences = re.split(r'(?<=[.!?])\s+', summary.strip())
    return " ".join(sentences[:3])


def format_alerts(alerts: list[dict[str, Any]]) -> str:
    """Génère le message strictement demandé pour Telegram."""
    lines: list[str] = []
    for a in alerts:
        # Ligne 1 : Pépite (nom + ISIN si existant)
        name_isin = f"Pépite : {a['name']}"
        if a['isin']:
            name_isin += f" ({a['isin']})"
        lines.append(name_isin)
        
        # Ligne 2 : Prix d'entrée, Prix max, Sortie
        lines.append(f"Prix d'entrée : {a['price']:.2f} € | Prix max d'entrée : {a['max_entry']:.2f} € | Sortie à : {a['exit_price']:.2f} €")
        
        # Ligne 3 : Gain net
        lines.append(f"Gain après taxe/impôt : {a['net_gain']:.2f} € ({a['net_pct']:.1f}%)")
        
        # Ligne 4 : Score et chance d'atteindre la cible
        lines.append(f"Score : {a['score']}/100 | Chance d'atteindre la cible : {a['p_win']*100:.1f}%")
        news_score = float(a.get("news_score", 0.0))
        news_label = "favorable" if news_score > 0.10 else ("défavorable" if news_score < -0.10 else "neutre")
        lines.append(f"Actualités : {news_label} ({a.get('news_articles', 0)} article(s), score {news_score:+.2f})")

        # Ligne 6 : Description factuelle (max 3 phrases)
        desc = get_short_description(a['summary'])
        lines.append(f"Description : {desc}")
        lines.append("")  # Ligne vide pour séparer les pépites
        
    return "\n".join(lines).strip()


# -------------------------------------------------------------------- telemetry
def write_telemetry(
    n_candidates: int, n_histories: int, n_scored: int, n_alerts: int,
    alerts: list[dict[str, Any]], t0: float, errors: dict[str, int],
) -> None:
    payload = {
        "run_at": now().isoformat(),
        "heure_paris": now().isoformat(),
        "duration_s": round(time.time() - t0, 2),
        "n_candidates": n_candidates,
        "n_histories": n_histories,
        "historiques_recus": n_histories,
        "n_scored": n_scored,
        "n_alerts": n_alerts,
        "stats": dict(STATS),
        "errors": errors,
        "alerts": [
            {"ticker": a["ticker"], "score": a["score"],
             "p_win": round(a["p_win"], 4), "p_low": round(a["p_low"], 4)}
            for a in alerts
        ],
        "config": {
            "tax_rate": CFG.tax_rate,
            "commission_rate": CFG.commission_rate,
            "horizon": CFG.horizon,
            "simulations": CFG.simulations,
            "block_size": CFG.block_size,
            "target_pct": CFG.target_pct,
            "stop_atr": CFG.stop_atr,
            "probability_min": CFG.probability_min,
            "lower_bound_min": CFG.lower_bound_min,
        },
    }
    try:
        github_write(STATUS_FILE.name, payload, "Bourse : télémétrie exécution")
    except Exception as exc:
        LOG.warning("Télémétrie non publiée (%s)", type(exc).__name__)
        atomic_json(STATUS_FILE, payload)


# ============================================================ GUI (optionnel)
def launch_gui() -> int:
    try:
        import tkinter as tk
        from tkinter import messagebox, scrolledtext
    except ImportError:
        print("tkinter indisponible : lance le scan en CLI avec --run-now.",
              file=sys.stderr)
        return 1

    class App:
        def __init__(self, root: "tk.Tk") -> None:
            self.root = root
            self.proc: "subprocess.Popen | None" = None
            root.title("Scanner Pépites — Lancement manuel")
            root.geometry("900x560")
            root.minsize(700, 400)

            toolbar = tk.Frame(root, padx=10, pady=10)
            toolbar.pack(fill="x")

            self.btn_run = tk.Button(
                toolbar, text="▶  Lancer le scan", command=self.lancer,
                bg="#2ecc71", fg="white", font=("Arial", 12, "bold"),
                padx=20, pady=8,
            )
            self.btn_run.pack(side="left")

            self.btn_dry = tk.Button(
                toolbar, text="🧪 Dry-run (sans envoi)",
                command=self.dry_run, font=("Arial", 10), padx=10, pady=8,
            )
            self.btn_dry.pack(side="left", padx=8)

            self.btn_reset = tk.Button(
                toolbar, text="♻ Reset univers", command=self.reset,
                font=("Arial", 10), padx=10, pady=8,
            )
            self.btn_reset.pack(side="left", padx=4)

            self.btn_stop = tk.Button(
                toolbar, text="⏹ Arrêter", command=self.arreter,
                font=("Arial", 10), padx=10, pady=8, state="disabled",
            )
            self.btn_stop.pack(side="left", padx=4)

            self.status = tk.Label(toolbar, text="Prêt", fg="gray",
                                   font=("Arial", 10, "italic"))
            self.status.pack(side="right")

            self.console = scrolledtext.ScrolledText(
                root, wrap="word", font=("Consolas", 9),
                bg="#1e1e1e", fg="#e0e0e0",
            )
            self.console.pack(fill="both", expand=True, padx=10, pady=(0, 10))
            self.console.insert("end", "Prêt. Clique sur ▶ pour lancer le scan.\n")

        def _lock_buttons(self, running: bool) -> None:
            normal = "disabled" if running else "normal"
            self.btn_run.config(state=normal)
            self.btn_dry.config(state=normal)
            self.btn_reset.config(state=normal)
            self.btn_stop.config(state="normal" if running else "disabled")

        def _append(self, text: str) -> None:
            self.console.insert("end", text)
            self.console.see("end")

        def _run(self, extra_args: list[str], label: str) -> None:
            if self.proc is not None:
                return
            self.console.delete("1.0", "end")
            cmd = [sys.executable, "-u", str(Path(__file__).resolve()), *extra_args]
            self._append(f"$ {' '.join(cmd)}\n\n")
            self.status.config(text=f"{label}…", fg="#2980b9")
            self._lock_buttons(True)

            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

            def worker() -> None:
                rc = -1
                try:
                    self.proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, bufsize=1, cwd=str(ROOT),
                        creationflags=creationflags,
                    )
                    assert self.proc.stdout is not None
                    for line in self.proc.stdout:
                        self.root.after(0, self._append, line)
                    rc = self.proc.wait()
                except Exception as exc:
                    self.root.after(0, self._append, f"\n[ERREUR] {exc}\n")
                finally:
                    self.proc = None
                    self.root.after(0, self._done, rc)

            threading.Thread(target=worker, daemon=True).start()

        def _done(self, rc: int) -> None:
            self._lock_buttons(False)
            if rc == 0:
                self.status.config(text="✓ Terminé", fg="#27ae60")
            else:
                self.status.config(text=f"✗ Erreur (code {rc})", fg="#c0392b")

        def lancer(self) -> None:
            self._run(["--run-now"], "Scan en cours")

        def dry_run(self) -> None:
            self._run(["--dry-run"], "Dry-run en cours")

        def reset(self) -> None:
            if not messagebox.askyesno(
                "Reset univers",
                "Réinitialiser l'univers (nouveau screener Yahoo) ?\n"
                "Le curseur repartira à zéro.",
            ):
                return
            self._run(["--reset"], "Reset univers")

        def arreter(self) -> None:
            if self.proc is not None:
                self.proc.terminate()
                self.status.config(text="Arrêt demandé…", fg="#e67e22")

    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


# =================================================================== dispatch
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Scanner d'actions européennes — Chasseur de Pépites.",
    )
    p.add_argument("--gui", action="store_true",
                   help="Force l'interface graphique (bouton Run).")
    p.add_argument("--run-now", action="store_true",
                   help="Force un nouveau scan immédiat.")
    p.add_argument("--reset", action="store_true",
                   help="Remet le curseur d'univers à zéro (nouveau screener).")
    p.add_argument("--dry-run", action="store_true",
                   help="Aucun envoi Telegram, aucune écriture GitHub.")
    p.add_argument("--limit", type=int, default=None,
                   help="Limite facultative pour les essais manuels ; par défaut tout l'univers est traité.")
    p.add_argument("--seed", type=int, default=SIM_SEED,
                   help="Graine du bootstrap (reproductibilité).")
    p.add_argument("--tickers-file", type=Path, default=None,
                   help="Fichier texte (un ticker par ligne) pour forcer l'univers.")
    p.add_argument("--max-runtime", type=int, default=CFG.runtime_minutes,
                   help="Durée max du run en minutes.")
    p.add_argument("--offline-data-dir", type=Path, default=None,
                   help="Données pré-téléchargées par le run mémoire ; interdit tout accès Yahoo.")
    return p.parse_args()


def _safe_symbol(symbol: str) -> str:
    """Doit rester identique à collect_market_data.safe_symbol et suivi._safe_symbol."""
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", symbol)


def run_scan(args: argparse.Namespace) -> int:
    global DEADLINE, DRY_RUN, SIM_SEED, STATS, OFFLINE_DATA_DIR, OFFLINE_METADATA

    STATS = {}  # reset à chaque run (utile si GUI relance en subprocess)
    DRY_RUN = bool(args.dry_run)
    SIM_SEED = int(args.seed)
    OFFLINE_DATA_DIR = args.offline_data_dir.resolve() if args.offline_data_dir else None
    OFFLINE_METADATA = {}
    if OFFLINE_DATA_DIR is not None:
        meta_path = OFFLINE_DATA_DIR / "metadata.json"
        if not meta_path.is_file():
            LOG.error("Artefact offline incomplet : metadata.json absent")
            return 2
        OFFLINE_METADATA = json.loads(meta_path.read_text(encoding="utf-8"))
        LOG.info("Mode strictement offline : %d fiches, aucun appel Yahoo autorisé", len(OFFLINE_METADATA))
    DEADLINE = time.monotonic() + args.max_runtime * 60 - CFG.safety_seconds
    t0 = time.time()

    if DRY_RUN:
        LOG.info("DRY-RUN actif : aucun envoi Telegram ni écriture GitHub")
    LOG.info("=== Scanner Pépites — démarrage %s | cache max %dh ===", now().isoformat(), CACHE_TTL_HOURS)

    errors: dict[str, int] = {}
    rejection_memory = load_rejection_memory() if not DRY_RUN else {}
    rejected_this_run: dict[str, dict[str, str]] = {}

    # On réserve une partie du passage aux titres en échec, sans les laisser
    # monopoliser indéfiniment le scan des nouveaux candidats.
    if args.tickers_file:
        try:
            forced = [
                t.strip().upper()
                for t in args.tickers_file.read_text(encoding="utf-8").splitlines()
                if t.strip() and not t.strip().startswith("#")
            ]
            state = {
                "version": 3,
                "cree_le": now().isoformat(),
                "curseur": 0,
                "candidats": forced,
                "a_reessayer": [],
            }
            cursor = 0
            retry_queue: list[str] = []
            unprocessed_retries: list[str] = []
            forced = list(dict.fromkeys(forced))
            run_limit = args.limit if args.limit is not None else len(forced)
            tickers = forced[:max(1, run_limit)]
            new_candidate_count = len(tickers)
            LOG.info("Univers forcé : %d/%d tickers (%s)", len(tickers), len(forced), args.tickers_file)
        except OSError as exc:
            LOG.error("Lecture --tickers-file impossible : %s", exc)
            errors["tickers_file"] = 1
            write_telemetry(0, 0, 0, 0, [], t0, errors)
            return 1
    elif OFFLINE_DATA_DIR is not None:
        history_dir = OFFLINE_DATA_DIR / "histories"
        tickers = sorted(p.name[:-7] for p in history_dir.glob("*.csv.gz"))
        state = {"version": 4, "cree_le": now().isoformat(), "curseur": len(tickers), "candidats": tickers, "a_reessayer": []}
        cursor = 0
        retry_queue = []
        unprocessed_retries = []
        new_candidate_count = len(tickers)
        LOG.info("Univers offline : %d historiques fournis par le run mémoire", len(tickers))
    else:
        _, cursor, state = load_scan_universe(force_reset=args.reset)
        if not state:
            tickers = []
            retry_queue = []
            unprocessed_retries = []
            new_candidate_count = 0
        else:
            # On repart de zéro sur l'univers complet si le curseur a atteint la fin ou s'il y avait des reprises bloquées
            candidates = [str(x).upper() for x in state.get("candidats", [])]
            if cursor >= len(candidates):
                cursor = 0
            remaining_candidates = candidates[cursor:]
            total_available = len(remaining_candidates)
            run_limit = args.limit if args.limit is not None else total_available
            run_limit = max(1, run_limit)

            # Les reprises passent AVANT les nouveaux pour ne pas les perdre
            # quand la limite de temps est atteinte.
            candidate_set = set(candidates)
            retry_batch = [
                str(x).upper() for x in state.get("a_reessayer", [])
                if str(x).upper() in candidate_set
            ]
            retry_set = set(retry_batch)
            new_batch = [
                s for s in remaining_candidates[:run_limit]
                if s not in retry_set
            ]

            tickers = list(dict.fromkeys(retry_batch + new_batch))
            unprocessed_retries = []
            new_candidate_count = len(new_batch)
            LOG.info(
                "Analyse complète demandée : %d titres (%d reprises + %d nouveaux), "
                "limite de temps %d min",
                len(tickers), len(retry_batch), len(new_batch), args.max_runtime,
            )

    next_cursor = cursor + new_candidate_count
    if not tickers:
        LOG.warning("Aucun ticker à analyser.")
        write_telemetry(0, 0, 0, 0, [], t0, errors)
        return 1

    scored: list[dict[str, Any]] = []
    analysed_tickers: set[str] = set()
    retry_all: list[str] = list(unprocessed_retries)
    attempted_total = 0
    histories_total = 0
    # Trois sous-lots Yahoo peuvent travailler en parallèle ; on analyse ensuite
    # immédiatement les résultats avant de demander le groupe suivant.
    batch_size = max(50, min(CFG.batch_size * CFG.screener_workers, 600))
    total_batches = (len(tickers) + batch_size - 1) // batch_size

    # Téléchargement puis analyse immédiate : on ne stocke jamais l'univers
    # complet en mémoire avant de commencer les calculs.
    for batch_no, offset in enumerate(range(0, len(tickers), batch_size), start=1):
        if DEADLINE and time.monotonic() >= DEADLINE:
            LOG.warning("Deadline atteinte avant le lot %d/%d ; reprise des titres restants",
                        batch_no, total_batches)
            retry_all.extend(tickers[offset:])
            break

        current_batch = tickers[offset:offset + batch_size]
        if OFFLINE_DATA_DIR is not None:
            histories = {}
            failed_tickers = []
            attempted = 0
            for symbol in current_batch:
                file_path = OFFLINE_DATA_DIR / "histories" / f"{_safe_symbol(symbol)}.csv.gz"
                try:
                    frame = pd.read_csv(file_path, index_col=0, parse_dates=True, compression="gzip")
                    cleaned = clean_history(frame)
                    if len(cleaned) >= 210:
                        histories[symbol] = cleaned
                        attempted += 1
                    else:
                        failed_tickers.append(symbol)
                except (OSError, ValueError, pd.errors.ParserError):
                    failed_tickers.append(symbol)
        else:
            histories, failed_tickers, attempted = download_histories(current_batch)
        attempted_total += attempted
        histories_total += len(histories)
        retry_all.extend(failed_tickers)

        LOG.info("Lot %d/%d : %d téléchargements tentés, %d historiques valides",
                 batch_no, total_batches, attempted, len(histories))

        history_items = list(histories.items())
        for history_index, (ticker, h) in enumerate(history_items):
            if DEADLINE and time.monotonic() >= DEADLINE:
                LOG.warning("Deadline atteinte pendant l'analyse du lot %d/%d",
                            batch_no, total_batches)
                retry_all.extend(t for t, _ in history_items[history_index:])
                break

            analysed_tickers.add(ticker)
            ind = indicators(h)
            if not ind:
                count("no_indicators")
                remember_rejection(rejected_this_run, ticker, "no_indicators")
                continue
            tech_score, tech_reasons = technical_score(ind)
            if tech_score < CFG.score_min:
                count("below_technical_score")
                remember_rejection(rejected_this_run, ticker, "below_technical_score")
                continue

            target_pct, stop_pct = resolve_targets(ind)
            news_items = OFFLINE_METADATA.get(ticker, {}).get("news", []) if OFFLINE_DATA_DIR is not None else []
            news = news_sentiment(news_items)
            boot = bootstrap_probability(h, target_pct, stop_pct, seed=SIM_SEED, news_score=news["score"])
            if not boot:
                count("no_bootstrap")
                remember_rejection(rejected_this_run, ticker, "no_bootstrap")
                continue
            p_min = derive_probability_min(target_pct, stop_pct)
            if boot["p_win"] < p_min or boot["p_low"] < CFG.lower_bound_min:
                count("below_probability_or_lower_bound")
                remember_rejection(rejected_this_run, ticker, "below_probability_or_lower_bound")
                continue

            fund_score: int | None = None
            fund_reasons: list[str] = []
            info: dict[str, Any] = {}

            # On récupère les infos fondamentales dans tous les cas pour avoir le nom, ISIN et description
            if CFG.fundamental_local:
                try:
                    info = get_fundamental_info(ticker)
                    fund_score, fund_reasons = fundamental_score(info)
                    if CFG.pea_filter and not pea_eligible(info):
                        count("not_pea")
                        remember_rejection(rejected_this_run, ticker, "not_pea")
                        continue
                except Exception as exc:
                    LOG.debug("Info KO %s : %s", ticker, type(exc).__name__)
                    errors["info_error"] = errors.get("info_error", 0) + 1
            else:
                # Si FONDAMENTAL_LOCAL est désactivé, on tente quand même de récupérer le nom pour le message
                try:
                    info = get_fundamental_info(ticker)
                except Exception:
                    pass

            combined = combine_score(tech_score, fund_score)

            # Calculs pour le message final
            price = ind["price"]
            max_entry = price * 1.01  # Marge de 1% pour le prix max d'entrée
            exit_price = price * (1 + target_pct / 100)
            qty = quantity_for(price)
            net, net_pct = net_gain(price, exit_price, qty)

            # BARRIÈRE EN DUR : aucun titre ne passe s'il rapporte moins de 40 € nets.
            if not math.isfinite(net) or net < MIN_NET_GAIN_EUR:
                count("below_min_net_gain")
                remember_rejection(rejected_this_run, ticker, "below_min_net_gain")
                continue

            name = info.get("longName") or info.get("shortName") or ticker
            isin = info.get("isin") or ""
            summary = info.get("longBusinessSummary") or ""

            scored.append({
                "ticker": ticker,
                "name": name,
                "isin": isin,
                "summary": summary,
                "price": price,
                "max_entry": max_entry,
                "exit_price": exit_price,
                "net_gain": net,
                "net_pct": net_pct,
                "rsi": ind["rsi"],
                "target_pct": target_pct,
                "stop_pct": stop_pct,
                "tech_score": tech_score,
                "fund_score": fund_score,
                "score": combined,
                "p_win": boot["p_win"],
                "p_low": boot["p_low"],
                "trials": boot["trials"],
                "p_min": p_min,
                "news_score": news["score"],
                "news_articles": int(news["articles"]),
                "reasons": tech_reasons + fund_reasons,
            })

    # Si le temps est écoulé, les lots non encore démarrés sont conservés.
    # Les doublons sont éliminés avant l'écriture de l'état.
    retry_all = list(dict.fromkeys(retry_all))
    if not histories_total and not analysed_tickers:
        LOG.warning("Aucun historique valide analysé sur ce passage.")
    scored.sort(key=lambda c: c["score"], reverse=True)

    memory = load_memory() if not DRY_RUN else {}
    alerts: list[dict[str, Any]] = []
    for c in scored[: CFG.max_alerts]:
        # Double garde : jamais d'alerte sous la barrière.
        if c["net_gain"] < MIN_NET_GAIN_EUR:
            continue
        last = memory.get(c["ticker"])
        if last:
            try:
                if (now() - datetime.fromisoformat(last)).days < CFG.anti_spam_days:
                    count("spam_filtered")
                    continue
            except ValueError:
                pass
        alerts.append(c)

    top_alerts = alerts[:2]
    if top_alerts:
        text = format_alerts(top_alerts)
        if not DRY_RUN:
            # subject=None pour respecter "Je ne veux rien d'autre dans le message"
            sent_ok = send_telegram(text, subject=None)
            if sent_ok:
                # Seuls les titres réellement envoyés sont mémorisés (anti-spam).
                sent_at = now().isoformat()
                for c in top_alerts:
                    memory[c["ticker"]] = sent_at
                # Le tableau de bord reçoit exactement les alertes envoyées.
                try:
                    from suivi import enregistrer_alerte
                    for c in top_alerts:
                        enregistrer_alerte({
                            "ticker": c["ticker"],
                            "nom": c["name"],
                            "isin": c["isin"] or "Inconnu",
                            "date_alerte": sent_at,
                            "prix_actuel": c["price"],
                            "prix_cible": c["exit_price"],
                            "prix_stop": c["price"] * (1 - c["stop_pct"] / 100),
                            "prix_achat_max": c["max_entry"],
                            "horizon": CFG.horizon,
                            "strategie": "explosif",
                            "duree_estimee_seances": 15,
                        })
                except Exception as exc:
                    LOG.exception("Alerte envoyée mais suivi non enregistré : %s",
                                  type(exc).__name__)
            else:
                LOG.error("Envoi Telegram échoué : alertes non mémorisées, nouvel essai au prochain passage")
        else:
            LOG.info("[DRY-RUN] %d alerte(s) formatée(s) :\n%s",
                     len(top_alerts), text[:1000])
    else:
        LOG.info("Aucune alerte retenue sur ce run.")

    # Les rejets déterministes sont mémorisés 24 h ; les erreurs Yahoo/deadline
    # ne sont jamais ajoutées à cette mémoire.
    if not DRY_RUN:
        rejection_memory.update(rejected_this_run)
        save_rejection_memory(rejection_memory)
        save_memory(memory)
        if OFFLINE_DATA_DIR is None:
            save_scan_progress(state, next_cursor, retry_all)
        try:
            from suivi import actualiser_suivi
            actualiser_suivi(offline_data_dir=OFFLINE_DATA_DIR, allow_yahoo=OFFLINE_DATA_DIR is None)
        except Exception as exc:
            LOG.exception("Actualisation suivi en échec : %s", type(exc).__name__)

    write_telemetry(attempted_total, histories_total, len(scored), len(top_alerts),
                    top_alerts, t0, errors)
    LOG.info(
        "Progression : curseur %s/%s | %d titres en attente de reprise",
        (state.get("curseur", 0) if state else 0),
        (len(state.get("candidats", [])) if state else 0),
        len(retry_all),
    )
    LOG.info("=== Terminé en %.1f s | %d alertes ===", time.time() - t0, len(top_alerts))
    return 0


def main() -> int:
    args = parse_args()
    # Aucun argument → GUI (double-clic friendly)
    if args.gui or (len(sys.argv) == 1 and not os.getenv("GITHUB_ACTIONS")):
        return launch_gui()
    return run_scan(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        LOG.warning("Interrompu par l'utilisateur")
        sys.exit(130)