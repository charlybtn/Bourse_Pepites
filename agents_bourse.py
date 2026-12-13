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