#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations
import argparse, base64, hashlib, json, logging, math, pickle, sqlite3, os, subprocess, sys, threading, time, re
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

_YF_TZ_CACHE_DIR = Path(__file__).resolve().parent / ".yfinance_tz_cache"
_YF_TZ_CACHE_DIR.mkdir(parents=True, exist_ok=True)
try:
    yf.set_tz_cache_location(str(_YF_TZ_CACHE_DIR))
except Exception:
    pass

PARQUET_CACHE_DIR = Path(__file__).resolve().parent / ".yfinance_parquet_cache"
PARQUET_CACHE_DIR.mkdir(parents=True, exist_ok=True)
try:
    PARQUET_CACHE_TTL_HOURS = max(1, int(os.getenv("PARQUET_CACHE_TTL_HOURS", "3")))
except ValueError:
    PARQUET_CACHE_TTL_HOURS = 3

ROOT = Path(__file__).resolve().parent
PARIS = ZoneInfo("Europe/Paris")
LOG = logging.getLogger("agents_bourse")
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s [%(levelname)s] %(message)s", handlers=[logging.StreamHandler(sys.stdout)])

MEMORY_FILE = ROOT / "memoire_alertes.json"
STATE_FILE = ROOT / f"etat_scan_progression_shard{os.getenv('SHARD', '0')}.json"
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
    YAHOO_MIN_INTERVAL_SECONDS = max(0.0, float(os.getenv("YAHOO_INTERVALLE_MIN_SECONDES", "2.0")))
except ValueError:
    YAHOO_MIN_INTERVAL_SECONDS = 2.0
_YAHOO_LAST_REQUEST_MONOTONIC = 0.0
_YAHOO_REQUEST_LOCK = threading.Lock()
SCREENER_DIAGNOSTICS: dict[str, int] = {}
SCREENER_REVIEW_SYMBOLS: list[str] = []
SCREENER_SECONDARY_SYMBOLS: list[str] = []
SCREENER_SECONDARY_REASONS: dict[str, list[str]] = {}
SCREENER_INCOMPLETE = False
SCREENER_LAST_SYMBOLS: dict[str, dict] = {}
SCREENER_REVIEW_REASONS: dict[str, str] = {}
SCREENER_BAND_REPORT: dict = {"completed": [], "incomplete": [], "quotes": {}}
UNIVERSE_TTL_DAYS = 30
SIM_SEED = 7
OFFLINE_DATA_DIR: Path | None = None
OFFLINE_METADATA: dict[str, Any] = {}

def env_float(name, default, minimum=None):
    try:
        value = float(os.getenv(name, default))
        if not math.isfinite(value) or (minimum is not None and value < minimum):
            raise ValueError
        return value
    except (TypeError, ValueError):
        LOG.warning("Variable %s invalide : valeur par défaut %s utilisée", name, default)
        return default

def env_int(name, default, minimum=1):
    try:
        value = int(os.getenv(name, default))
        if value < minimum:
            raise ValueError
        return value
    except (TypeError, ValueError):
        LOG.warning("Variable %s invalide : valeur par défaut %s utilisée", name, default)
        return default

def env_bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "oui", "on"}

def now():
    return datetime.now(PARIS)

def count(key, amount=1):
    STATS[key] = STATS.get(key, 0) + amount

def wait_for_yahoo_request(label="appel Yahoo"):
    global _YAHOO_LAST_REQUEST_MONOTONIC
    with _YAHOO_REQUEST_LOCK:
        current = time.monotonic()
        remaining = YAHOO_MIN_INTERVAL_SECONDS - (current - _YAHOO_LAST_REQUEST_MONOTONIC)
        if remaining > 0:
            LOG.debug("Temporisation Yahoo %.1f s avant %s", remaining, label)
            time.sleep(remaining)
        _YAHOO_LAST_REQUEST_MONOTONIC = time.monotonic()
        count("yahoo_requests")
        if remaining > 0:
            count("yahoo_pauses")
            STATS["yahoo_wait_seconds"] = round(STATS.get("yahoo_wait_seconds", 0) + remaining, 2)

def is_yahoo_rate_limit_error(exc):
    status = getattr(getattr(exc, "response", None), "status_code", None)
    text = str(exc).lower()
    return status in {401, 403, 429} or any(marker in text for marker in ("too many requests", "rate limit", "ratelimit", "http 429", "http 401", "http 403", "crumb", "unauthorized"))

def open_yahoo_circuit(reason="refus Yahoo"):
    global YAHOO_CIRCUIT_OPEN
    YAHOO_CIRCUIT_OPEN = True
    payload = {"opened_at": now().isoformat(), "cooldown_until": (now() + timedelta(hours=YAHOO_COOLDOWN_HOURS)).isoformat(), "reason": str(reason)[:200]}
    try:
        atomic_json(YAHOO_COOLDOWN_FILE, payload)
    except Exception as exc:
        LOG.warning("Impossible de persister le coupe-circuit Yahoo (%s)", type(exc).__name__)
    LOG.error("Coupe-circuit Yahoo ouvert pour environ %d h : %s", YAHOO_COOLDOWN_HOURS, reason)

def yahoo_circuit_is_open():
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

def cache_connection():
    conn = sqlite3.connect(CACHE_FILE, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS histories (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload BLOB NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS fundamentals (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS news (ticker TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS universe_membership (ticker TEXT PRIMARY KEY, tier TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS trash_memory (ticker TEXT PRIMARY KEY, rejected_at REAL NOT NULL, expires_at REAL NOT NULL, reason TEXT NOT NULL, isin TEXT NOT NULL DEFAULT '')")
    conn.execute("CREATE TABLE IF NOT EXISTS isin_registry (ticker TEXT PRIMARY KEY, isin TEXT NOT NULL, source TEXT NOT NULL, verified_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS discovery_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_at REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS isin_lookup_cache (ticker TEXT NOT NULL, exchange TEXT NOT NULL, isin TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(ticker, exchange))")
    return conn

HISTORY_REFRESH_HOURS = env_float("HISTORY_REFRESH_HOURS", 3.0, 0.25)
HISTORY_MAX_AGE_DAYS = env_int("HISTORY_MAX_AGE_DAYS", 14, 1)

def _parquet_cache_key(tickers, period, start):
    key_src = "|".join(sorted(tickers)) + f"|{period}|{start}"
    return hashlib.md5(key_src.encode()).hexdigest() + ".parquet"

def _purge_parquet_cache():
    try:
        cutoff = time.time() - PARQUET_CACHE_TTL_HOURS * 3600
        for path in PARQUET_CACHE_DIR.glob("*.parquet"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
    except Exception:
        pass

def _load_parquet_cache(tickers, period, start):
    key = _parquet_cache_key(tickers, period, start)
    path = PARQUET_CACHE_DIR / key
    if not path.exists():
        return None
    if time.time() - path.stat().st_mtime > PARQUET_CACHE_TTL_HOURS * 3600:
        return None
    try:
        return pd.read_parquet(path)
    except Exception:
        return None

def _save_parquet_cache(tickers, period, start, raw):
    try:
        key = _parquet_cache_key(tickers, period, start)
        path = PARQUET_CACHE_DIR / key
        raw.to_parquet(path)
    except Exception as exc:
        LOG.debug("Cache parquet non ecrit (%s)", type(exc).__name__)

def trim_history_window(frame):
    if frame is None or frame.empty:
        return frame
    cutoff = pd.Timestamp.now(tz=None) - pd.Timedelta(days=740)
    if getattr(frame.index, "tz", None) is not None:
        cutoff = cutoff.tz_localize(frame.index.tz)
    return frame.loc[frame.index >= cutoff]

def load_cached_history(conn, ticker):
    row = conn.execute("SELECT payload FROM histories WHERE ticker = ?", (ticker,)).fetchone()
    if not row:
        return None
    try:
        frame = pickle.loads(row[0])
        cleaned = trim_history_window(clean_history(frame))
        return cleaned if len(cleaned) >= 210 else None
    except Exception:
        return None

def save_cached_history(conn, ticker, frame):
    try:
        old = load_cached_history(conn, ticker)
        if old is not None:
            frame = pd.concat([old, frame]).sort_index(kind="mergesort")
            frame = frame[~frame.index.duplicated(keep="last")]
        frame = trim_history_window(frame)
        payload = sqlite3.Binary(pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL))
        conn.execute("INSERT INTO histories(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))
    except Exception:
        LOG.exception("Fusion de l'historique en cache impossible pour %s", ticker)
        raise

def replace_cached_history(conn, ticker, frame):
    try:
        conn.execute("DELETE FROM histories WHERE ticker = ?", (ticker,))
        frame = trim_history_window(frame)
        payload = sqlite3.Binary(pickle.dumps(frame, protocol=pickle.HIGHEST_PROTOCOL))
        conn.execute("INSERT INTO histories(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))
    except Exception:
        LOG.exception("Remplacement de l'historique en cache impossible pour %s", ticker)
        raise

# TTL différencié par raison de rejet
TRASH_TTL_BY_REASON = {
    "prix_hors_plage": 7 * 86400,
    "spread_trop_eleve": 7 * 86400,
    "liquidite_sous_seuil": 7 * 86400,
    "devise_inconnue": 7 * 86400,
    "devise_non_eur": 7 * 86400,
    "capitalisation_sous_seuil": 14 * 86400,
    "instrument_non_action_ou_devise_non_eur": 30 * 86400,
    "instrument_non_action": 30 * 86400,
    "regularite_volume_sous_seuil": 30 * 86400,
    "default": 30 * 86400,
}

def _trash_ttl_seconds(reason):
    reason = str(reason or "").strip().lower()
    return TRASH_TTL_BY_REASON.get(reason, TRASH_TTL_BY_REASON["default"])

def _record_trash_many(entries):
    if not entries:
        return
    conn = cache_connection()
    now_ts = time.time()
    rows = []
    for ticker, (reason, isin) in entries.items():
        ttl = _trash_ttl_seconds(reason)
        rows.append((ticker.upper(), now_ts, now_ts + ttl, reason[:160], isin))
    try:
        conn.executemany("INSERT INTO trash_memory(ticker,rejected_at,expires_at,reason,isin) VALUES(?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET rejected_at=excluded.rejected_at, expires_at=excluded.expires_at, reason=excluded.reason, isin=excluded.isin", rows)
        conn.commit()
    finally:
        conn.close()

def _record_trash(ticker, reason, isin=""):
    _record_trash_many({ticker.upper(): (reason, isin)})

def _active_trash_tickers():
    conn = cache_connection()
    try:
        now_ts = time.time()
        conn.execute("DELETE FROM trash_memory WHERE expires_at <= ?", (now_ts,))
        conn.commit()
        return {str(row[0]).upper() for row in conn.execute("SELECT ticker FROM trash_memory WHERE expires_at > ?", (now_ts,))}
    finally:
        conn.close()

def _load_isin_memory():
    conn = cache_connection()
    now_ts = time.time()
    try:
        registry = {str(ticker).upper(): (str(isin), str(source)) for ticker, isin, source in conn.execute("SELECT ticker, isin, source FROM isin_registry WHERE verified_at >= ?", (now_ts - 30 * 86400,)).fetchall()}
        lookup = {(str(ticker).upper(), str(exchange).upper()): (str(isin or ""), str(status)) for ticker, exchange, isin, status in conn.execute("SELECT ticker, exchange, isin, status FROM isin_lookup_cache WHERE expires_at > ?", (now_ts,)).fetchall()}
        conn.execute("DELETE FROM isin_lookup_cache WHERE expires_at <= ?", (now_ts,))
        conn.commit()
        return registry, lookup
    finally:
        conn.close()

def _save_isin_many(entries):
    if not entries:
        return
    conn = cache_connection()
    try:
        conn.executemany("INSERT INTO isin_registry(ticker,isin,source,verified_at) VALUES(?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET isin=excluded.isin, source=excluded.source, verified_at=excluded.verified_at", [(ticker.upper(), isin.upper(), source, time.time()) for ticker, (isin, source) in entries.items()])
        conn.commit()
    finally:
        conn.close()

def _save_isin_lookup_many(entries):
    if not entries:
        return
    conn = cache_connection()
    now_ts = time.time()
    try:
        conn.executemany("INSERT INTO isin_lookup_cache(ticker,exchange,isin,status,expires_at) VALUES(?,?,?,?,?) ON CONFLICT(ticker,exchange) DO UPDATE SET isin=excluded.isin, status=excluded.status, expires_at=excluded.expires_at", [(ticker.upper(), exchange.upper(), isin, status, now_ts + ttl) for (ticker, exchange), (isin, status, ttl) in entries.items()])
        conn.commit()
    finally:
        conn.close()

def get_cached_isin(ticker):
    conn = cache_connection()
    try:
        row = conn.execute("SELECT isin FROM isin_registry WHERE ticker=?", (ticker.upper(),)).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()

def get_cached_isin_source(ticker):
    conn = cache_connection()
    try:
        row = conn.execute("SELECT source FROM isin_registry WHERE ticker=?", (ticker.upper(),)).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()

def _save_fundamental_cache(ticker, info):
    conn = cache_connection()
    try:
        payload = json.dumps(info, ensure_ascii=False, default=str)
        conn.execute("INSERT INTO fundamentals(ticker, fetched_at, payload) VALUES(?, ?, ?) ON CONFLICT(ticker) DO UPDATE SET fetched_at=excluded.fetched_at, payload=excluded.payload", (ticker, time.time(), payload))
        conn.commit()
    except (TypeError, ValueError, sqlite3.Error) as exc:
        LOG.debug("Cache fondamentaux KO %s : %s", ticker, type(exc).__name__)
    finally:
        conn.close()

def _download_fundamental_info(ticker):
    wait_for_yahoo_request(f"fondamentaux {ticker}")
    tk = yf.Ticker(ticker)
    raw = tk.info
    info = dict(raw) if isinstance(raw, dict) else {}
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

def get_fundamental_info(ticker):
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
    min_daily_value: float = env_float("VALEUR_JOUR_MIN", 5000, 0)
    prefilter_daily_value: float = env_float("PRE_FILTRE_VALEUR_JOUR_MIN", 5000, 0)
    min_market_cap: float = env_float("CAPITALISATION_MIN_EUR", 20000000, 0)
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
    tickers_per_run: int = env_int("TICKERS_PAR_RUN", 100000, 1)
    batch_size: int = min(500, env_int("TAILLE_LOT_TELECHARGEMENT", 25, 10))
    runtime_minutes: int = env_int("DUREE_MAX_MINUTES", 170, 1)
    safety_seconds: int = env_int("MARGE_SECURITE_SECONDES", 90, 0)
    screener_workers: int = 1
    yahoo_max_workers: int = env_int("YAHOO_MAX_WORKERS", 2, 1)
    fundamental_local: bool = env_bool("FONDAMENTAL_LOCAL", True)
    anti_spam_days: int = env_int("DELAI_ANTI_SPAM_JOURS", 30, 0)
    commission_rate: float = env_float("FRAIS_POURCENT", 0.35, 0) / 100
    tax_rate: float = env_float("TAUX_PRELEVEMENTS", 0.19, 0)
    pea_filter: bool = env_bool("FILTRE_PEA", False)
    max_alerts: int = env_int("MAX_ALERTES_PAR_RUN", 20, 1)
    min_net_gain_eur: float = env_float("MIN_NET_GAIN_EUR", 40.0, 0)
    min_win_probability: float = env_float("MIN_WIN_PROBABILITY", 0.60, 0)

CFG = Config()
if CFG.price_min >= CFG.price_max:
    raise ValueError("PRIX_MIN doit être inférieur à PRIX_MAX")

# Places principales uniquement (secondaires allemandes et MTF retirées)
EXCHANGES = ["PAR", "AMS", "BRU", "LIS", "MIL", "MCE", "LSE", "HEL", "VIE", "ISE", "ATH", "FRA", "GER"]
PEA_COUNTRIES = {"france", "germany", "netherlands", "italy", "spain", "belgium", "portugal", "ireland", "luxembourg", "finland", "austria", "greece", "sweden", "denmark", "poland", "czech republic", "czechia", "hungary", "romania", "bulgaria", "croatia", "slovakia", "slovenia", "estonia", "latvia", "lithuania", "malta", "cyprus", "norway", "iceland", "liechtenstein"}

def atomic_json(path, data):
    if DRY_RUN:
        LOG.info("[DRY-RUN] écriture locale ignorée : %s", path.name)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)

def github_enabled():
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPOSITORY"))

def github_headers():
    token = os.getenv("GITHUB_TOKEN", "")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

def github_read(name):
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

def github_write(name, data, message, sha=None):
    if DRY_RUN:
        LOG.info("[DRY-RUN] écriture GitHub ignorée : %s", name)
        return True
    if not github_enabled():
        atomic_json(ROOT / name, data)
        return True
    repo = os.environ["GITHUB_REPOSITORY"]
    url = f"https://api.github.com/repos/{repo}/contents/{name}"
    for attempt in range(5):
        if not sha:
            _, sha = github_read(name)
        payload = {"message": message, "content": base64.b64encode(json.dumps(data, ensure_ascii=False, indent=2).encode()).decode()}
        if sha:
            payload["sha"] = sha
        try:
            response = requests.put(url, headers=github_headers(), json=payload, timeout=20)
        except requests.RequestException as exc:
            LOG.warning("GitHub write KO (%s) essai %d : %s", name, attempt, type(exc).__name__)
            time.sleep(1 + attempt)
            continue
        if response.status_code in (200, 201):
            atomic_json(ROOT / name, data)
            return True
        if response.status_code in (409, 422) and attempt < 4:
            time.sleep(1 + attempt)
            sha = None
            continue
        LOG.error("GitHub write %s : HTTP %s — %s", name, response.status_code, response.text[:200])
        break
    atomic_json(ROOT / name, data)
    return False

def load_memory():
    data, _ = github_read(MEMORY_FILE.name)
    return data if isinstance(data, dict) else {}

def save_memory(memory):
    cutoff = now() - timedelta(days=CFG.anti_spam_days)
    cleaned = {}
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

# Nom historique : le TTL réel est de 30 jours (REJECTION_TTL_HOURS), pas 24h.
REJECTION_FILE = ROOT / "memoire_rejets_24h.json"
REJECTION_TTL_HOURS = 30 * 24

def load_rejection_memory():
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
    valid = {}
    for ticker, item in entries.items():
        if not isinstance(item, dict):
            continue
        try:
            expiry = datetime.fromisoformat(item["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=PARIS)
            if expiry > current:
                valid[str(ticker).upper()] = {"rejected_at": str(item.get("rejected_at", "")), "expires_at": expiry.isoformat(), "reason": str(item.get("reason", "rejected"))}
        except (KeyError, TypeError, ValueError):
            continue
    return valid

def _purge_expired_rejections():
    if DRY_RUN:
        return 0
    raw, _ = github_read(REJECTION_FILE.name)
    if not isinstance(raw, dict):
        return 0
    entries = raw.get("tickers", {})
    if not isinstance(entries, dict):
        return 0
    current = now()
    cleaned = {}
    removed = 0
    for ticker, item in entries.items():
        if not isinstance(item, dict):
            removed += 1
            continue
        try:
            expiry = datetime.fromisoformat(item["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=PARIS)
            if expiry > current:
                cleaned[str(ticker).upper()] = item
            else:
                removed += 1
        except (KeyError, TypeError, ValueError):
            removed += 1
    if removed == 0:
        return 0
    payload = {"version": 1, "ttl_hours": REJECTION_TTL_HOURS, "updated_at": current.isoformat(), "tickers": cleaned}
    try:
        github_write(REJECTION_FILE.name, payload, f"Bourse : purge {removed} rejets expirés")
        LOG.info("Purge memoire_rejets : %d entrées expirées supprimées", removed)
    except Exception as exc:
        LOG.warning("Purge des rejets non publiée (%s)", type(exc).__name__)
    return removed

def save_rejection_memory(entries):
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
    payload = {"version": 1, "ttl_hours": REJECTION_TTL_HOURS, "updated_at": current.isoformat(), "tickers": cleaned}
    try:
        github_write(REJECTION_FILE.name, payload, "Bourse : mémoire des rejets")
    except Exception as exc:
        LOG.warning("Mémoire des rejets non publiée (%s)", type(exc).__name__)
        atomic_json(REJECTION_FILE, payload)

def remember_rejection(entries, ticker, reason):
    rejected_at = now()
    entries[ticker.upper()] = {"rejected_at": rejected_at.isoformat(), "expires_at": (rejected_at + timedelta(hours=REJECTION_TTL_HOURS)).isoformat(), "reason": reason}

def send_telegram(text, subject=None):
    if DRY_RUN:
        LOG.info("[DRY-RUN] Telegram non envoyé (%d caractères)", len(text))
        return True
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        LOG.warning("Telegram non configuré : alerte non envoyée")
        return False
    message = f"📈 {subject}\n\n{text}" if subject else text
    LIMIT = 3900
    parts = []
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
                response = requests.post(url, json={"chat_id": chat, "text": part, "disable_web_page_preview": True}, timeout=20)
                body = response.json()
                if response.status_code == 429 and attempt == 0:
                    wait = int(body.get("parameters", {}).get("retry_after", 5))
                    time.sleep(min(30, wait))
                    continue
                if response.status_code != 200 or not body.get("ok"):
                    LOG.error("Telegram erreur %s : %s", response.status_code, response.text[:200])
                    ok = False
                break
            except (requests.RequestException, ValueError) as exc:
                LOG.warning("Telegram indisponible (%s)", type(exc).__name__)
                ok = False
                break
    return ok

def fee(amount):
    return max(0.0, amount) * CFG.commission_rate

def quantity_for(price):
    if not math.isfinite(price) or price <= 0:
        return 0
    return max(0, int(CFG.budget // price))

def net_gain(entry, target, quantity):
    invested = entry * quantity
    sold = target * quantity
    cost = invested + fee(invested)
    gross = sold - fee(sold) - cost
    net = gross * (1 - CFG.tax_rate) if gross > 0 else gross
    return net, (net / cost * 100) if cost else 0.0

def wilson_lower(successes, trials, z=1.645):
    if trials <= 0:
        return 0.0
    p = successes / trials
    den = 1 + z * z / trials
    return (p + z * z / (2 * trials) - z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials))) / den

def derive_probability_min(target_pct, stop_pct):
    if CFG.probability_min > 0:
        return max(CFG.min_win_probability, CFG.probability_min)
    round_fees_pct = CFG.commission_rate * 2 * 100
    denom = target_pct * (1 - CFG.tax_rate) + stop_pct
    if denom <= 0:
        return CFG.min_win_probability
    p_break_even = (stop_pct + round_fees_pct) / denom
    return min(0.75, max(CFG.min_win_probability, p_break_even + 0.05))

def clean_history(frame, drop_partial_last=True):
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
    h = h[~h.index.duplicated(keep="last")].sort_index(kind="mergesort")
    if drop_partial_last and not h.empty:
        try:
            last_idx = pd.Timestamp(h.index[-1])
            if last_idx.tzinfo is not None:
                last_idx = last_idx.tz_localize(None)
            today = pd.Timestamp.now().normalize()
            if last_idx.normalize() == today and len(h) > 1:
                h = h.iloc[:-1]
        except Exception:
            pass
    return h

def _detect_split(cached_frame, delta):
    if cached_frame is None or delta is None or cached_frame.empty or delta.empty:
        return False
    try:
        common = cached_frame.index.intersection(delta.index)
        if len(common) == 0:
            return False
        ref_date = common[-1]
        old_px = float(cached_frame.loc[ref_date, "Close"])
        new_px = float(delta.loc[ref_date, "Close"])
        if old_px <= 0 or new_px <= 0:
            return False
        ratio = old_px / new_px
        return ratio > 1.7 or ratio < 0.6
    except Exception:
        return False

def _history_is_stale(frame, max_age_days=None):
    if max_age_days is None:
        max_age_days = HISTORY_MAX_AGE_DAYS
    if frame is None or frame.empty:
        return True
    try:
        last_idx = pd.Timestamp(frame.index[-1])
        if last_idx.tzinfo is not None:
            last_idx = last_idx.tz_localize(None)
        age = pd.Timestamp.now() - last_idx
        return age.days > max_age_days
    except Exception:
        return False

def indicators(h):
    h = clean_history(h, drop_partial_last=True)
    if len(h) < 210:
        return None
    close, high, low, volume = h.Close, h.High, h.Low, h.Volume.fillna(0)
    delta = close.diff()
    gains = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    losses = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    rs = gains / losses.replace(0, np.nan)
    rsi = (100 - 100 / (1 + rs)).fillna(50)
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    signal = macd.ewm(span=9, adjust=False).mean()
    hist = macd - signal
    tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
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
    return {"price": price, "rsi": float(rsi.iloc[last]), "atr": atr_value, "atr_pct": atr_value / price * 100, "volume_ratio": float(vol_ratio.iloc[last]) if pd.notna(vol_ratio.iloc[last]) else 0.0, "daily_value": float(avg_value.iloc[last]) if pd.notna(avg_value.iloc[last]) else 0.0, "pullback_pct": float((price / close.rolling(20).max().iloc[last] - 1) * 100), "return_5d_pct": float((price / close.iloc[-6] - 1) * 100), "return_20d_pct": float((price / close.iloc[-21] - 1) * 100), "trend": bool(price > float(close.rolling(200).mean().iloc[last])), "macd_rising": bool(hist.iloc[-1] > hist.iloc[-2] > hist.iloc[-3]), "breakout": bool(price > float(resistance.iloc[last])) if pd.notna(resistance.iloc[last]) else False, "last_date": str(h.index[-1].date())}

def resolve_targets(ind):
    if CFG.target_pct > 0:
        target = CFG.target_pct
    else:
        target = max(CFG.target_min_pct, ind["atr_pct"] * 3)
    stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)
    return target, stop

def technical_score(ind):
    points, reasons = 0, []
    checks = [(ind["trend"], 20, "cours au-dessus de la MM200"), (ind["macd_rising"], 15, "MACD en amélioration"), (35 <= ind["rsi"] <= 68, 15, "RSI constructif"), (ind["volume_ratio"] >= CFG.min_volume_ratio, 15, "volume > moyenne"), (ind["breakout"], 15, "cassure 20 séances"), (-12 <= ind["pullback_pct"] <= -1, 10, "repli contrôlé"), (ind["daily_value"] >= CFG.min_daily_value, 10, "liquidité OK")]
    for condition, score, label in checks:
        if condition:
            points += score
            reasons.append(label)
    return points, reasons

def fundamental_score(info):
    def number(*keys):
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
    tests = [(None if number("returnOnEquity") is None else number("returnOnEquity") > 0, 15, "ROE positif"), (None if number("profitMargins") is None else number("profitMargins") > 0, 15, "marge bénéficiaire positive"), (None if number("debtToEquity") is None else number("debtToEquity") < 150, 10, "endettement contenu"), (None if number("revenueGrowth") is None else number("revenueGrowth") > 0, 15, "croissance CA"), (None if number("freeCashflow") is None else number("freeCashflow") > 0, 10, "FCF positif"), (None if number("earningsGrowth", "earningsQuarterlyGrowth") is None else number("earningsGrowth", "earningsQuarterlyGrowth") > 0, 15, "croissance des bénéfices (proxy Yahoo)"), (None if number("netDebtToEbitda") is None else number("netDebtToEbitda") < 3, 10, "dette nette / EBITDA maîtrisée"), (None if number("operatingMargins") is None else number("operatingMargins") > 0.05, 5, "marge opérationnelle supérieure à 5 %"), (None if shares_change is None else shares_change <= 0.050001, 5, "dilution annuelle limitée")]
    available = [test for test in tests if test[0] is not None]
    if len(available) < 2:
        return None, ["données fondamentales insuffisantes"]
    earned = sum(points for passed, points, _ in available if passed)
    possible = sum(points for _, points, _ in available)
    score = round(100 * earned / possible) if possible else 0
    reasons = [label for passed, _, label in available if passed]
    return int(score), reasons

def combine_score(tech, fund):
    if fund is None:
        return min(tech, 60)
    return int(0.7 * tech + 0.3 * fund)

def pea_eligible(info):
    if not CFG.pea_filter:
        return True
    country = (info.get("country") or "").strip().lower()
    if not country:
        return True
    return country in PEA_COUNTRIES

POSITIVE_NEWS = {"upgrade", "upgraded", "raises guidance", "record revenue", "record profit", "beats estimates", "beat estimates", "contract win", "new contract", "approval", "approved", "partnership", "acquisition", "buyback", "dividend increase", "hausse", "relèvement", "relève", "contrat", "gagne", "approbation", "bénéfice record", "résultats supérieurs", "croissance", "partenariat"}
NEGATIVE_NEWS = {"downgrade", "downgraded", "cuts guidance", "misses estimates", "missed estimates", "profit warning", "warning", "investigation", "lawsuit", "fine", "recall", "bankruptcy", "default", "debt restructuring", "dilution", "layoffs", "baisse", "abaissement", "avertissement", "enquête", "amende", "rappel", "faillite", "défaut", "perte", "retrait", "licenciement"}

def _term_in_text(term, text):
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text) is not None

def news_sentiment(articles):
    now_ts = time.time()
    weighted = total = 0.0
    used = 0
    seen = set()
    for article in articles or []:
        title = str(article.get("title") or "").strip()
        if not title:
            continue
        key = re.sub(r"\W+", " ", title.lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        text = (title + " " + str(article.get("summary") or "")).lower()
        pos = sum(1 for term in POSITIVE_NEWS if _term_in_text(term, text))
        neg = sum(1 for term in NEGATIVE_NEWS if _term_in_text(term, text))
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

def bootstrap_probability(h, target_pct, stop_pct, seed=SIM_SEED, news_score=0.0):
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
    news_daily_drift = max(-0.0008, min(0.0008, float(news_score) * 0.0008))
    if news_daily_drift:
        paths = paths + news_daily_drift
    cumulative = np.cumsum(paths, axis=1)
    target_level = math.log1p(target_pct / 100)
    stop_level = math.log1p(-min(stop_pct, 99.9) / 100)
    hit_target = cumulative >= target_level
    hit_stop = cumulative <= stop_level
    first_target = np.where(hit_target.any(axis=1), hit_target.argmax(axis=1), CFG.horizon + 1)
    first_stop = np.where(hit_stop.any(axis=1), hit_stop.argmax(axis=1), CFG.horizon + 1)
    wins = int(np.count_nonzero(first_target < first_stop))
    trials = CFG.simulations
    return {"p_win": wins / trials, "p_low": wilson_lower(wins, trials), "trials": trials, "wins": wins}

def _list_band(low, high, _depth=0):
    global SCREENER_INCOMPLETE
    if yahoo_circuit_is_open():
        return []
    query = EquityQuery("and", [EquityQuery("is-in", ["exchange", *EXCHANGES]), EquityQuery("gte", ["intradayprice", low]), EquityQuery("lte", ["intradayprice", high])])
    offset = 0
    quotes_acc = []
    seen_pages = set()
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
            if _depth < 12 and high - low > 0.02:
                middle = (low + high) / 2
                LOG.warning("Page Yahoo répétée pour %s-%s € : subdivision en deux tranches", low, high)
                return _list_band(low, middle, _depth + 1) + _list_band(middle, high, _depth + 1)
            SCREENER_INCOMPLETE = True
            LOG.error("Univers Yahoo incomplet : pagination répétée dans la tranche minimale %s-%s €", low, high)
            break
        if fingerprint:
            seen_pages.add(fingerprint)
        quotes_acc.extend(quotes)
        if len(quotes) < 250:
            break
        offset += 250
    LOG.info("Screener %s-%s € : %d résultats reçus", low, high, len(quotes_acc))
    return quotes_acc

def _quote_daily_value_eur(quote):
    price = None
    for key in ("regularMarketPrice", "currentPrice", "intradayprice", "regularMarketPreviousClose"):
        try:
            candidate = float(quote.get(key))
            if math.isfinite(candidate) and candidate > 0:
                price = candidate
                break
        except (TypeError, ValueError):
            continue
    volume = None
    for key in ("averageDailyVolume3Month", "averageDailyVolume10Day", "averageVolume", "regularMarketVolume", "volume"):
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

def _quote_spread_pct(quote):
    try:
        bid, ask = float(quote.get("bid")), float(quote.get("ask"))
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
            return None
        midpoint = (bid + ask) / 2
        return ((ask - bid) / midpoint) * 100 if midpoint else None
    except (TypeError, ValueError):
        return None

def _isin_for_quote(quote, symbol, isin_registry, lookup_cache):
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

def screener_bands():
    raw = [(CFG.price_min, 5), (5, 15), (15, 30), (30, 60), (60, 120), (120, CFG.price_max)]
    return [(a, b) for a, b in raw if a < b and b > CFG.price_min and a < CFG.price_max]

def _normalize_name(name):
    return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())

def _dedupe_by_isin(symbols, diagnostics=None):
    """Déduplication par ISIN quand connu, puis par nom normalisé (len >= 4)
    si au moins l'un des deux n'a pas d'ISIN, ou si les ISIN sont identiques.
    Le titre gardé est celui qui a le meilleur rang (isPrimaryListing, valeur, cap)."""
    by_isin = {}
    by_name = {}
    kept = []
    duplicates_isin = 0
    duplicates_name = 0
    ordered = sorted(symbols.items(), key=lambda kv: tuple(kv[1].get("rank") or (0, 0.0, 0.0)), reverse=True)
    for symbol, data in ordered:
        isin = str(data.get("isin") or "")
        norm = _normalize_name(data.get("name") or "")
        is_dup = False
        if isin and isin in by_isin:
            duplicates_isin += 1
            is_dup = True
        elif norm and len(norm) >= 4 and norm in by_name:
            existing = by_name[norm]
            existing_isin = str(existing.get("isin") or "")
            if not isin or not existing_isin or isin == existing_isin:
                duplicates_name += 1
                is_dup = True
        if is_dup:
            continue
        kept.append(symbol)
        if isin:
            by_isin[isin] = data
        if norm and len(norm) >= 4:
            by_name.setdefault(norm, data)
    if diagnostics is not None:
        diagnostics["duplicate_isin"] = duplicates_isin
        diagnostics["duplicate_name"] = duplicates_name
    return kept

def retry_delay_hours(attempts):
    return min(72, 6 * 2 ** max(0, int(attempts) - 1))

def retry_is_due(info, current=None):
    if not isinstance(info, dict) or not info.get("next_retry"):
        return True
    try:
        due = datetime.fromisoformat(str(info["next_retry"]))
    except ValueError:
        return True
    if due.tzinfo is None:
        due = due.replace(tzinfo=PARIS)
    return due <= (current or now())

def retry_register(retry_map, symbol, reason, current=None):
    current = current or now()
    attempts = int((retry_map.get(symbol) or {}).get("attempts", 0)) + 1
    retry_map[symbol] = {"attempts": attempts, "last_attempt": current.isoformat(), "last_error": reason, "next_retry": (current + timedelta(hours=retry_delay_hours(attempts))).isoformat(), "status": "history_unavailable_retry"}
    return attempts

def screener(bands=None):
    """
    Screener (règle 2026-12-18 + devise obligatoire EUR) :
    - devise absente ou non-EUR : trash (devise_inconnue / devise_non_eur, TTL 7j)
    - type absent : accepté avec flag incomplete (type_inconnu)
    - type explicitement non-EQUITY : trash
    - prix, liquidité, capitalisation, spread inconnus : acceptés avec flag incomplete
    - valeurs explicitement hors seuils : trash
    """
    global SCREENER_DIAGNOSTICS, SCREENER_REVIEW_SYMBOLS, SCREENER_SECONDARY_SYMBOLS, SCREENER_SECONDARY_REASONS, SCREENER_INCOMPLETE, SCREENER_LAST_SYMBOLS, SCREENER_REVIEW_REASONS, SCREENER_BAND_REPORT
    SCREENER_INCOMPLETE = False
    symbols = {}
    review_symbols = set()
    review_reasons = {}
    band_report = {"completed": [], "incomplete": [], "quotes": {}}
    overall_incomplete = False
    trash = _active_trash_tickers()
    isin_registry, isin_lookup_cache = _load_isin_memory()
    trash_updates = {}
    isin_updates = {}
    isin_lookup_updates = {}
    diagnostics = {"received": 0, "trash_skipped": 0, "rejected_price": 0, "rejected_liquidity": 0, "unknown_liquidity": 0, "rejected_market_cap": 0, "unknown_market_cap": 0, "rejected_spread": 0, "unknown_spread": 0, "rejected_currency_unknown": 0, "rejected_currency": 0, "rejected_type": 0, "unknown_type": 0, "missing_isin": 0, "confirmed_missing_isin": 0, "unknown_isin": 0, "duplicate_isin": 0, "duplicate_name": 0, "spread_unknown_promoted": 0, "liquidity_unknown_promoted": 0, "incomplete_accepted": 0}
    selected_bands = [tuple(b) for b in bands] if bands is not None else screener_bands()
    for band_position, (low, high) in enumerate(selected_bands):
        if yahoo_circuit_is_open() or (DEADLINE and time.monotonic() >= DEADLINE):
            band_report["incomplete"].extend([list(b) for b in selected_bands[band_position:]])
            overall_incomplete = True
            break
        SCREENER_INCOMPLETE = False
        received_before = diagnostics["received"]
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
            incomplete_reasons = []
            quote_type_value = str(quote.get("quoteType") or "").upper()
            currency_value = str(quote.get("currency") or "").upper()
            # Devise obligatoire EUR
            if not currency_value:
                diagnostics["rejected_currency_unknown"] += 1
                trash_updates[symbol] = ("devise_inconnue", "")
                continue
            if currency_value != "EUR":
                diagnostics["rejected_currency"] += 1
                trash_updates[symbol] = ("devise_non_eur", "")
                continue
            # Type : non-EQUITY explicite -> trash ; inconnu -> incomplete
            if quote_type_value and quote_type_value != "EQUITY":
                diagnostics["rejected_type"] += 1
                trash_updates[symbol] = ("instrument_non_action", "")
                continue
            if not quote_type_value:
                incomplete_reasons.append("type_inconnu")
                diagnostics["unknown_type"] = diagnostics.get("unknown_type", 0) + 1
            try:
                price = float(quote.get("regularMarketPrice") or quote.get("intradayprice"))
            except (TypeError, ValueError):
                price = None
            if price is not None and math.isfinite(price):
                if not (CFG.price_min <= price <= CFG.price_max):
                    diagnostics["rejected_price"] += 1
                    trash_updates[symbol] = ("prix_hors_plage", "")
                    continue
            else:
                incomplete_reasons.append("prix_inconnu")
                diagnostics["unknown_liquidity"] += 1
                price = None
            daily_value = _quote_daily_value_eur(quote) if price is not None else None
            if daily_value is not None and math.isfinite(daily_value):
                if daily_value < CFG.prefilter_daily_value:
                    diagnostics["rejected_liquidity"] += 1
                    trash_updates[symbol] = ("liquidite_sous_seuil", "")
                    continue
            else:
                if "prix_inconnu" not in incomplete_reasons:
                    incomplete_reasons.append("liquidite_inconnue")
                diagnostics["unknown_liquidity"] += 1
                diagnostics["liquidity_unknown_promoted"] += 1
                daily_value = None
            try:
                market_cap = float(quote.get("marketCap"))
            except (TypeError, ValueError):
                market_cap = None
            if market_cap is not None and math.isfinite(market_cap):
                if market_cap < CFG.min_market_cap:
                    diagnostics["rejected_market_cap"] += 1
                    trash_updates[symbol] = ("capitalisation_sous_seuil", "")
                    continue
            else:
                incomplete_reasons.append("capitalisation_inconnue")
                diagnostics["unknown_market_cap"] += 1
                market_cap = None
            spread = _quote_spread_pct(quote)
            if spread is not None and math.isfinite(spread):
                if spread > CFG.max_spread_pct:
                    diagnostics["rejected_spread"] += 1
                    trash_updates[symbol] = ("spread_trop_eleve", "")
                    continue
            else:
                if spread is None:
                    diagnostics["unknown_spread"] += 1
                    diagnostics["spread_unknown_promoted"] += 1
                    if "prix_inconnu" not in incomplete_reasons:
                        incomplete_reasons.append("spread_inconnu")
                spread = None
            isin, isin_source = _isin_for_quote(quote, symbol, isin_registry, isin_lookup_cache)
            exchange_key = str(quote.get("exchange") or quote.get("exchangeCode") or "").strip().upper()
            if not isin:
                diagnostics["missing_isin"] += 1
                if isin_source == "referentiel_confirmed_missing":
                    diagnostics["confirmed_missing_isin"] += 1
                    isin_lookup_updates[(symbol, exchange_key)] = ("", "confirmed_missing", 30 * 86400)
                else:
                    diagnostics["unknown_isin"] += 1
                    status = isin_source.replace("referentiel_", "")
                    isin_lookup_updates[(symbol, exchange_key)] = ("", status, 6 * 3600)
            else:
                isin_updates[symbol] = (isin, isin_source)
            rank = (
                1 if quote.get("isPrimaryListing") is True else 0,
                daily_value if daily_value is not None else 0.0,
                market_cap if market_cap is not None else 0.0,
            )
            if incomplete_reasons:
                diagnostics["incomplete_accepted"] += 1
            symbol_name = str(quote.get("longName") or quote.get("shortName") or quote.get("name") or "").strip()
            symbols[symbol] = {
                "isin": isin,
                "rank": rank,
                "isin_source": isin_source,
                "incomplete": bool(incomplete_reasons),
                "incomplete_reasons": incomplete_reasons,
                "name": symbol_name,
            }
        band_ok = not SCREENER_INCOMPLETE and not yahoo_circuit_is_open() and not (DEADLINE and time.monotonic() >= DEADLINE)
        band_report["quotes"][f"{low}-{high}"] = diagnostics["received"] - received_before
        if band_ok:
            band_report["completed"].append([low, high])
        else:
            band_report["incomplete"].append([low, high])
            overall_incomplete = True
    SCREENER_INCOMPLETE = overall_incomplete
    SCREENER_LAST_SYMBOLS = {symbol: dict(data) for symbol, data in symbols.items()}
    SCREENER_REVIEW_REASONS = dict(review_reasons)
    SCREENER_BAND_REPORT = band_report
    _record_trash_many(trash_updates)
    _save_isin_many(isin_updates)
    _save_isin_lookup_many(isin_lookup_updates)
    if yahoo_circuit_is_open() or (DEADLINE and time.monotonic() >= DEADLINE):
        SCREENER_INCOMPLETE = True
    if SCREENER_INCOMPLETE:
        LOG.warning("Screener incomplet : conservation de l'univers partiel (%d titres retenus)", len(symbols))
    kept = _dedupe_by_isin(symbols, diagnostics)
    SCREENER_DIAGNOSTICS = diagnostics
    SCREENER_REVIEW_SYMBOLS = sorted(review_symbols)
    SCREENER_SECONDARY_SYMBOLS = []
    SCREENER_SECONDARY_REASONS = {}
    LOG.info("Screener : %d titres retenus (dont %d incomplets acceptés) | poubelle ignorée=%d | devise inconnue=%d, devise non EUR=%d | liquidité < %.0f €=%d | capi < %.0f €=%d | spread > %.1f%%=%d | spread inconnu (promu)=%d | liquidité inconnue (promue)=%d | doublons ISIN=%d, doublons nom=%d", len(kept), diagnostics["incomplete_accepted"], diagnostics["trash_skipped"], diagnostics["rejected_currency_unknown"], diagnostics["rejected_currency"], CFG.prefilter_daily_value, diagnostics["rejected_liquidity"], CFG.min_market_cap, diagnostics["rejected_market_cap"], CFG.max_spread_pct, diagnostics["rejected_spread"], diagnostics["spread_unknown_promoted"], diagnostics["liquidity_unknown_promoted"], diagnostics["duplicate_isin"], diagnostics["duplicate_name"])
    return sorted(set(kept))
def _load_discovery_state():
    conn = cache_connection()
    try:
        row = conn.execute("SELECT payload FROM discovery_state WHERE key='universe'").fetchone()
        return json.loads(row[0]) if row else None
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        conn.close()

def _save_discovery_state(state):
    conn = cache_connection()
    try:
        conn.execute("INSERT INTO discovery_state(key,payload,updated_at) VALUES('universe',?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at", (json.dumps(state, ensure_ascii=False, default=str), time.time()))
        conn.commit()
    finally:
        conn.close()

def _normalise_symbol_record(data):
    return {
        "isin": str((data or {}).get("isin") or ""),
        "rank": tuple((data or {}).get("rank") or (0, 0.0, 0.0)),
        "isin_source": str((data or {}).get("isin_source") or ""),
        "incomplete": bool((data or {}).get("incomplete", False)),
        "incomplete_reasons": list((data or {}).get("incomplete_reasons") or []),
        "name": str((data or {}).get("name") or ""),
    }

def discover_universe(force_reset=False):
    """Découverte commune de l'univers : une génération, complète ou incomplète, avec reprise par tranche.

    Règle 2026-12-18 : les titres avec données incomplètes sont ACCEPTÉS dans `candidates`
    et leur liste de raisons est conservée dans `incomplete_symbols`. La file `review`
    reste vide (aucun titre n'y va plus).
    """
    current = now()
    state = None if force_reset else _load_discovery_state()
    bands = [list(b) for b in screener_bands()]
    if isinstance(state, dict) and state.get("discovery_status") == "complete" and state.get("generation_id"):
        try:
            created = datetime.fromisoformat(state.get("completed_at") or state["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=PARIS)
            if timedelta(0) <= current - created < timedelta(days=UNIVERSE_TTL_DAYS):
                LOG.info("Génération d'univers %s complète et encore valide : réutilisation sans appel Yahoo", state["generation_id"])
                state["reused"] = True
                return state
        except (KeyError, TypeError, ValueError):
            pass
        state = None
    if isinstance(state, dict) and state.get("discovery_status") == "incomplete" and state.get("generation_id"):
        generation = state
        generation["resume_count"] = int(generation.get("resume_count", 0)) + 1
        LOG.warning("Reprise de la génération incomplète %s (reprise n°%d) : tranches terminées conservées", generation["generation_id"], generation["resume_count"])
    else:
        generation = {"version": 1, "generation_id": f"{current.strftime('%Y%m%dT%H%M%S')}-{os.urandom(3).hex()}", "created_at": current.isoformat(), "started_ts": time.time(), "completed_bands": [], "symbols": {}, "review": {}, "diagnostics": {}, "resume_count": 0, "incomplete_symbols": {}}
    generation["reused"] = False
    done = {tuple(b) for b in generation.get("completed_bands", [])}
    remaining = [tuple(b) for b in bands if tuple(b) not in done]
    symbols = {sym: _normalise_symbol_record(d) for sym, d in (generation.get("symbols") or {}).items()}
    review = dict(generation.get("review") or {})
    diagnostics = dict(generation.get("diagnostics") or {})
    report = {"completed": [], "incomplete": [list(b) for b in remaining], "quotes": {}}
    if remaining and not yahoo_circuit_is_open():
        screener(bands=remaining)
        report = dict(SCREENER_BAND_REPORT)
        for sym, d in SCREENER_LAST_SYMBOLS.items():
            symbols[sym] = _normalise_symbol_record(d)
        review.update(SCREENER_REVIEW_REASONS)
        for key, value in (SCREENER_DIAGNOSTICS or {}).items():
            if isinstance(value, (int, float)):
                diagnostics[key] = diagnostics.get(key, 0) + value
    elif remaining:
        LOG.error("Découverte non lancée : coupe-circuit Yahoo actif")
    for sym in list(review):
        if sym in symbols:
            del review[sym]
    completed = sorted(done | {tuple(b) for b in report.get("completed", [])})
    complete = len(completed) == len(bands)
    kept = _dedupe_by_isin(symbols, diagnostics)
    incomplete_symbols = {
        sym: list(symbols[sym].get("incomplete_reasons") or [])
        for sym in kept
        if symbols[sym].get("incomplete")
    }
    symbols_meta = {
        sym: {
            "isin": symbols[sym]["isin"],
            "rank": list(symbols[sym]["rank"]),
            "isin_source": symbols[sym]["isin_source"],
            "incomplete": bool(symbols[sym].get("incomplete", False)),
            "incomplete_reasons": list(symbols[sym].get("incomplete_reasons") or []),
            "name": symbols[sym].get("name", ""),
        }
        for sym in symbols
    }
    quotes = report.get("quotes", {})
    last_partial = [b for b in report.get("incomplete", [])][:1]
    generation.update({
        "discovery_status": "complete" if complete else "incomplete",
        "collection_complete": complete,
        "completed_at": (generation.get("completed_at") or current.isoformat()) if complete else None,
        "total_bands": len(bands),
        "completed_bands": [list(b) for b in completed],
        "incomplete_bands": [b for b in bands if tuple(b) not in set(completed)],
        "last_band": (report.get("completed") or [generation.get("last_band")])[-1],
        "partial_band": last_partial[0] if last_partial else None,
        "partial_band_quotes": {k: v for k, v in quotes.items() if k in {f"{b[0]}-{b[1]}" for b in report.get("incomplete", [])}},
        "last_offset_confirmed": (int(quotes.get(f"{last_partial[0][0]}-{last_partial[0][1]}", 0)) // 250) * 250 if last_partial else 0,
        "pages_received": int(generation.get("pages_received", 0)) + sum(-(-int(v) // 250) for v in quotes.values()),
        "resume_strategy": "tranche_entiere_dedupliquee_par_symbole",
        "updated_at": current.isoformat(),
        "diagnostics": diagnostics,
        "candidates": sorted(set(kept)),
        "review": review,
        "symbols": {} if complete else symbols_meta,
        "incomplete_symbols": incomplete_symbols,
    })
    _save_discovery_state(generation)
    LOG.info("Découverte %s : statut=%s, %d/%d tranches, %d titres retenus (dont %d incomplets), %d à vérifier", generation["generation_id"], generation["discovery_status"], len(completed), len(bands), len(generation["candidates"]), len(incomplete_symbols), len(review))
    return generation

def build_universe_payload(state):
    started_ts = float(state.get("started_ts", 0) or 0)
    conn = cache_connection()
    try:
        trash = [list(r) for r in conn.execute("SELECT ticker, reason, isin, rejected_at, expires_at FROM trash_memory WHERE rejected_at >= ?", (started_ts,)).fetchall()]
        isin = [list(r) for r in conn.execute("SELECT ticker, isin, source, verified_at FROM isin_registry WHERE verified_at >= ?", (started_ts,)).fetchall()]
        lookup = [list(r) for r in conn.execute("SELECT ticker, exchange, isin, status, expires_at FROM isin_lookup_cache WHERE expires_at > ?", (time.time(),)).fetchall()]
    finally:
        conn.close()
    review = state.get("review") or {}
    incomplete_symbols = state.get("incomplete_symbols") or {}
    return {
        "version": 1,
        "generation_id": state["generation_id"],
        "created_at": state["created_at"],
        "updated_at": state.get("updated_at"),
        "discovery_status": state.get("discovery_status", "incomplete"),
        "collection_complete": bool(state.get("collection_complete")),
        "reused": bool(state.get("reused")),
        "resume_count": int(state.get("resume_count", 0)),
        "total_bands": state.get("total_bands"),
        "completed_bands": state.get("completed_bands", []),
        "incomplete_bands": state.get("incomplete_bands", []),
        "last_band": state.get("last_band"),
        "partial_band": state.get("partial_band"),
        "last_offset_confirmed": state.get("last_offset_confirmed", 0),
        "pages_received": state.get("pages_received", 0),
        "diagnostics": state.get("diagnostics", {}),
        "candidates": list(state.get("candidates", [])),
        "review": sorted(review),
        "review_reasons": dict(review),
        "incomplete_symbols": dict(incomplete_symbols),
        "memory": {"trash": trash, "isin": isin, "isin_lookup": lookup},
    }

def read_universe_file(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Artefact d'univers illisible ({type(exc).__name__})") from exc
    if not isinstance(payload, dict) or not str(payload.get("generation_id") or "").strip():
        raise ValueError("Artefact d'univers invalide : generation_id absent")
    if payload.get("discovery_status") not in {"complete", "incomplete"}:
        raise ValueError("Artefact d'univers invalide : discovery_status inconnu")
    if not isinstance(payload.get("candidates"), list):
        raise ValueError("Artefact d'univers invalide : liste candidates absente")
    if not payload["candidates"]:
        raise ValueError("Artefact d'univers vide")
    return payload

def import_discovery_memory(memory):
    memory = memory or {}
    conn = cache_connection()
    try:
        conn.executemany("INSERT INTO trash_memory(ticker,rejected_at,expires_at,reason,isin) VALUES(?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET rejected_at=excluded.rejected_at, expires_at=excluded.expires_at, reason=excluded.reason, isin=excluded.isin WHERE excluded.rejected_at >= trash_memory.rejected_at", [(str(r[0]).upper(), float(r[3]), float(r[4]), str(r[1]), str(r[2] or "")) for r in memory.get("trash", [])])
        conn.executemany("INSERT INTO isin_registry(ticker,isin,source,verified_at) VALUES(?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET isin=excluded.isin, source=excluded.source, verified_at=excluded.verified_at WHERE excluded.verified_at >= isin_registry.verified_at", [(str(r[0]).upper(), str(r[1]), str(r[2]), float(r[3])) for r in memory.get("isin", [])])
        conn.executemany("INSERT INTO isin_lookup_cache(ticker,exchange,isin,status,expires_at) VALUES(?,?,?,?,?) ON CONFLICT(ticker,exchange) DO UPDATE SET isin=excluded.isin, status=excluded.status, expires_at=excluded.expires_at WHERE excluded.expires_at >= isin_lookup_cache.expires_at", [(str(r[0]).upper(), str(r[1]), str(r[2] or ""), str(r[3]), float(r[4])) for r in memory.get("isin_lookup", [])])
        conn.commit()
    finally:
        conn.close()

def load_shard_universe(universe, shard, total_shards):
    """
    État d'un shard à partir de la génération commune.
    Règle 2026-12-18 : la file a_verifier est vidée en permanence. Les titres marqués
    `incomplete` dans universe.json sont acceptés dans `candidats` avec leur flag.
    """
    generation = str(universe["generation_id"])
    mine_candidates = _shard_filter(list(dict.fromkeys(str(x).upper() for x in universe.get("candidates", []))), shard, total_shards)
    mine_candidates_set = set(mine_candidates)
    universe_incomplete = universe.get("incomplete_symbols") or {}
    mine_incomplete = {
        sym.upper(): list(reasons)
        for sym, reasons in universe_incomplete.items()
        if sym.upper() in mine_candidates_set
    }
    state = None
    try:
        state, _ = github_read(STATE_FILE.name)
    except Exception as exc:
        LOG.warning("État distant indisponible (%s)", type(exc).__name__)
    if not isinstance(state, dict) and STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state = None
    reuse = isinstance(state, dict) and state.get("universe_generation_id") == generation and isinstance(state.get("candidats"), list)
    if not (reuse and state.get("memoire_decouverte") == generation):
        import_discovery_memory(universe.get("memory"))
    if reuse:
        trash = _active_trash_tickers()
        known = set(state.get("candidats", [])) | set(state.get("a_verifier", [])) | set(state.get("a_reessayer", [])) | set(state.get("candidats_secondaires", []))
        new_candidates = [s for s in mine_candidates if s not in known and s not in trash]
        state["candidats"] = list(state["candidats"]) + new_candidates
        state["a_verifier"] = []
        state["a_reessayer"] = []
        state["incomplete_symbols"] = {**state.get("incomplete_symbols", {}), **mine_incomplete}
        LOG.info("Génération %s reprise : %d nouveaux titres prioritaires, %d incomplets (file a_verifier vide)", generation, len(new_candidates), len(mine_incomplete))
        cursor = max(0, int(state.get("curseur", 0)))
        if cursor >= len(state["candidats"]):
            state["curseur"] = 0
            state["curseur_secondaire"] = 0
            state["a_reessayer_secondaire"] = []
            cursor = 0
    else:
        state = {
            "version": 6,
            "cree_le": now().isoformat(),
            "curseur": 0,
            "candidats": mine_candidates,
            "a_reessayer": [],
            "a_verifier": [],
            "candidats_secondaires": [],
            "raisons_secondaires": {},
            "curseur_secondaire": 0,
            "a_reessayer_secondaire": [],
            "screener_diagnostics": universe.get("diagnostics", {}),
            "raisons_verification": {},
            "incomplete_symbols": mine_incomplete,
        }
        cursor = 0
        LOG.info("Nouvelle génération %s : %d titres prioritaires (dont %d incomplets), shard %d/%d", generation, len(mine_candidates), len(mine_incomplete), shard, total_shards)
    state["universe_generation_id"] = generation
    state["universe_discovery_status"] = universe.get("discovery_status")
    state["memoire_decouverte"] = generation
    tickers = list(dict.fromkeys(list(state["candidats"])))
    return tickers, cursor, state

def history_volume_coverage(history, lookback=60):
    cleaned = clean_history(history)
    if len(cleaned) < lookback:
        return 0.0
    volumes = pd.to_numeric(cleaned["Volume"].tail(lookback), errors="coerce").fillna(0)
    return float((volumes > 0).mean())

def load_scan_universe(force_reset=False):
    """Univers local (mode --run-now). Règle 2026-12-18 : pas de file de reprise."""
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
            if timedelta(0) <= age < timedelta(days=30) and candidates:
                if cursor >= len(candidates):
                    LOG.info("Univers prioritaire terminé : nouveau cycle")
                    cursor = 0
                    state["curseur"] = 0
                remaining = candidates[cursor:]
                LOG.info("Reprise univers : %d nouveaux ; %d/%d déjà parcourus", len(remaining), cursor, len(candidates))
                return remaining, cursor, state
        except (KeyError, TypeError, ValueError):
            pass
    if yahoo_circuit_is_open():
        LOG.error("Univers non renouvelé : coupe-circuit Yahoo encore actif")
        return [], 0, {}
    candidates = screener()
    if not candidates:
        return [], 0, {}
    incomplete_symbols = {
        sym: list(SCREENER_LAST_SYMBOLS[sym].get("incomplete_reasons") or [])
        for sym in candidates
        if SCREENER_LAST_SYMBOLS.get(sym, {}).get("incomplete")
    }
    state = {
        "version": 6,
        "cree_le": now().isoformat(),
        "curseur": 0,
        "candidats": candidates,
        "a_reessayer": [],
        "a_verifier": [],
        "candidats_secondaires": [],
        "raisons_secondaires": {},
        "curseur_secondaire": 0,
        "a_reessayer_secondaire": [],
        "screener_diagnostics": SCREENER_DIAGNOSTICS,
        "incomplete_symbols": incomplete_symbols,
    }
    LOG.info("Nouvel univers : %d titres prioritaires (dont %d incomplets)", len(candidates), len(incomplete_symbols))
    return candidates, 0, state

def save_scan_progress(state, cursor, retry_tickers=None, *, secondary_cursor=None, secondary_retry_tickers=None, review_attempts=None):
    """Règle 2026-12-18 : force a_reessayer=[] et a_verifier=[] à chaque sauvegarde."""
    if not state:
        return
    state["curseur"] = max(0, cursor)
    state["a_reessayer"] = []
    state["a_verifier"] = []
    if secondary_cursor is not None:
        state["curseur_secondaire"] = max(0, secondary_cursor)
    state["a_reessayer_secondaire"] = []
    state["mis_a_jour"] = now().isoformat()
    try:
        github_write(STATE_FILE.name, state, "Bourse : progression du scan")
    except Exception as exc:
        LOG.warning("Progression non publiée (%s)", type(exc).__name__)
        atomic_json(STATE_FILE, state)

def download_histories(tickers):
    global YAHOO_CIRCUIT_OPEN
    result = {}
    missing = []
    attempted = 0
    conn = cache_connection()
    try:
        initial = []
        incremental = []
        cached_frames = {}
        for ticker in tickers:
            row = conn.execute("SELECT fetched_at, payload FROM histories WHERE ticker = ?", (ticker,)).fetchone()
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
        max_retries = 3
        for group_tickers, mode in groups:
            batches = [group_tickers[i:i + CFG.batch_size] for i in range(0, len(group_tickers), CFG.batch_size)]
            for batch_index, batch in enumerate(batches):
                if (DEADLINE and time.monotonic() >= DEADLINE) or yahoo_circuit_is_open():
                    missing.extend(batch)
                    missing.extend(t for later in batches[batch_index + 1:] for t in later)
                    break
                raw = None
                last_error_type = "inconnu"
                for attempt in range(max_retries):
                    if attempt > 0:
                        wait_time = 5 * (2 ** (attempt - 1))
                        LOG.info("Retry historique %s lot %d/%d dans %ds (tentative %d/%d)", mode, batch_index + 1, len(batches), wait_time, attempt + 1, max_retries)
                        time.sleep(wait_time)
                    try:
                        wait_for_yahoo_request(f"historiques {mode} lot {batch_index + 1}/{len(batches)}")
                        period_or_start = "2y" if mode == "initial" else None
                        start_date = None
                        if mode == "incremental":
                            starts = []
                            for t in batch:
                                if t in cached_frames and len(cached_frames[t]):
                                    idx_last = pd.Timestamp(cached_frames[t].index[-1])
                                    if idx_last.tzinfo is not None:
                                        idx_last = idx_last.tz_localize(None)
                                    starts.append(idx_last)
                            if starts:
                                start_date = (min(starts) - pd.Timedelta(days=8)).date().isoformat()
                            else:
                                period_or_start = "1mo"
                        cached_raw = _load_parquet_cache(batch, period_or_start, start_date)
                        if cached_raw is not None:
                            raw = cached_raw
                            count("parquet_cache_hits")
                        else:
                            if mode == "initial" or period_or_start == "1mo":
                                raw = yf.download(batch, period=period_or_start, interval="1d", auto_adjust=True, group_by="ticker", threads=CFG.yahoo_max_workers, progress=False)
                            else:
                                raw = yf.download(batch, start=start_date, interval="1d", auto_adjust=True, group_by="ticker", threads=CFG.yahoo_max_workers, progress=False)
                            if raw is not None and not raw.empty:
                                _save_parquet_cache(batch, period_or_start, start_date, raw)
                        if raw is not None and not raw.empty:
                            break
                        last_error_type = "réponse vide"
                        LOG.warning("Réponse historique vide %s lot %d/%d (tentative %d/%d)", mode, batch_index + 1, len(batches), attempt + 1, max_retries)
                    except Exception as exc:
                        last_error_type = type(exc).__name__
                        if is_yahoo_rate_limit_error(exc):
                            LOG.exception("Échec Yahoo historique %s lot %d/%d (rate limit)", mode, batch_index + 1, len(batches))
                            open_yahoo_circuit(f"historiques: {last_error_type}: {exc}")
                            break
                        LOG.warning("Échec Yahoo historique %s lot %d/%d (tentative %d/%d) : %s", mode, batch_index + 1, len(batches), attempt + 1, max_retries, last_error_type)
                if raw is None or raw.empty:
                    LOG.warning("Historiques %s lot %d/%d définitivement échoués après %d tentatives (%s)", mode, batch_index + 1, len(batches), max_retries, last_error_type)
                    missing.extend(batch)
                    continue
                attempted += len(batch)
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
                            result[ticker] = cached_frames[ticker]
                            missing.append(ticker)
                            count("history_incremental_empty")
                            continue
                        if ticker in cached_frames and _detect_split(cached_frames[ticker], delta):
                            LOG.warning("%s : split détecté, re-téléchargement complet", ticker)
                            try:
                                wait_for_yahoo_request(f"historiques split {ticker}")
                                raw_full = yf.download(ticker, period="2y", interval="1d", auto_adjust=True, threads=CFG.yahoo_max_workers, progress=False, multi_level_index=False)
                                if raw_full is not None and not raw_full.empty:
                                    full = clean_history(raw_full)
                                    if len(full) >= 210:
                                        result[ticker] = full
                                        replace_cached_history(conn, ticker, full)
                                        cached_frames[ticker] = full
                                        count("history_split_redownload")
                                        continue
                            except Exception:
                                LOG.exception("%s : re-téléchargement complet après split impossible", ticker)
                            missing.append(ticker)
                            continue
                        if ticker in cached_frames:
                            merged = pd.concat([cached_frames[ticker], delta]).sort_index(kind="mergesort")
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

def get_short_description(summary):
    if not summary or not isinstance(summary, str):
        return "Description non disponible."
    sentences = re.split(r'(?<=[.!?])\s+', summary.strip())
    return " ".join(sentences[:3])

def format_alerts(alerts):
    lines = []
    for a in alerts:
        name_isin = f"Pépite : {a['name']}"
        if a['isin']:
            name_isin += f" ({a['isin']})"
        lines.append(name_isin)
        lines.append(f"Ticker : {a['ticker']} | Date du cours : {a.get('last_date', now().strftime('%Y-%m-%d'))}")
        lines.append(f"Prix d'entrée : {a['price']:.2f} € | Prix max d'entrée : {a['max_entry']:.2f} € | Sortie à : {a['exit_price']:.2f} €")
        stop_price = a['price'] * (1 - a['stop_pct'] / 100)
        stop_loss_eur = a['price'] * quantity_for(a['price']) * (a['stop_pct'] / 100)
        lines.append(f"Stop : {stop_price:.2f} € (-{a['stop_pct']:.1f}%) | Perte max ~{stop_loss_eur:.2f} €")
        lines.append(f"Gain après taxe/impôt : {a['net_gain']:.2f} € ({a['net_pct']:.1f}%)")
        lines.append(f"Score : {a['score']}/100 | Chance d'atteindre la cible : {a['p_win']*100:.1f}%")
        news_score = float(a.get("news_score", 0.0))
        news_label = "favorable" if news_score > 0.10 else ("défavorable" if news_score < -0.10 else "neutre")
        lines.append(f"Actualités : {news_label} ({a.get('news_articles', 0)} article(s), score {news_score:+.2f})")
        desc = get_short_description(a['summary'])
        lines.append(f"Description : {desc}")
        lines.append("")
    return "\n".join(lines).strip()

def write_telemetry(n_candidates, n_histories, n_scored, n_alerts, alerts, t0, errors, near_misses=None, incomplete_processed=0):
    payload = {
        "run_at": now().isoformat(),
        "heure_paris": now().isoformat(),
        "duration_s": round(time.time() - t0, 2),
        "n_candidates": n_candidates,
        "n_histories": n_histories,
        "historiques_recus": n_histories,
        "n_scored": n_scored,
        "n_alerts": n_alerts,
        "n_incomplete_processed": int(incomplete_processed),
        "stats": dict(STATS),
        "errors": errors,
        "alerts": [{"ticker": a["ticker"], "score": a["score"], "p_win": round(a["p_win"], 4), "p_low": round(a["p_low"], 4)} for a in alerts],
        "near_misses": near_misses or [],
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
            "min_net_gain_eur": CFG.min_net_gain_eur,
            "min_win_probability": CFG.min_win_probability,
        },
    }
    try:
        github_write(STATUS_FILE.name, payload, "Bourse : télémétrie exécution")
    except Exception as exc:
        LOG.warning("Télémétrie non publiée (%s)", type(exc).__name__)
        atomic_json(STATUS_FILE, payload)

def launch_gui():
    try:
        import tkinter as tk
        from tkinter import messagebox, scrolledtext
    except ImportError:
        print("tkinter indisponible : lance le scan en CLI avec --run-now.", file=sys.stderr)
        return 1
    class App:
        def __init__(self, root):
            self.root = root
            self.proc = None
            root.title("Scanner Pépites — Lancement manuel")
            root.geometry("900x560")
            root.minsize(700, 400)
            toolbar = tk.Frame(root, padx=10, pady=10)
            toolbar.pack(fill="x")
            self.btn_run = tk.Button(toolbar, text="▶  Lancer le scan", command=self.lancer, bg="#2ecc71", fg="white", font=("Arial", 12, "bold"), padx=20, pady=8)
            self.btn_run.pack(side="left")
            self.btn_dry = tk.Button(toolbar, text="🧪 Dry-run (sans envoi)", command=self.dry_run, font=("Arial", 10), padx=10, pady=8)
            self.btn_dry.pack(side="left", padx=8)
            self.btn_reset = tk.Button(toolbar, text="♻ Reset univers", command=self.reset, font=("Arial", 10), padx=10, pady=8)
            self.btn_reset.pack(side="left", padx=4)
            self.btn_stop = tk.Button(toolbar, text="⏹ Arrêter", command=self.arreter, font=("Arial", 10), padx=10, pady=8, state="disabled")
            self.btn_stop.pack(side="left", padx=4)
            self.status = tk.Label(toolbar, text="Prêt", fg="gray", font=("Arial", 10, "italic"))
            self.status.pack(side="right")
            self.console = scrolledtext.ScrolledText(root, wrap="word", font=("Consolas", 9), bg="#1e1e1e", fg="#e0e0e0")
            self.console.pack(fill="both", expand=True, padx=10, pady=(0, 10))
            self.console.insert("end", "Prêt. Clique sur ▶ pour lancer le scan.\n")
        def _lock_buttons(self, running):
            normal = "disabled" if running else "normal"
            self.btn_run.config(state=normal)
            self.btn_dry.config(state=normal)
            self.btn_reset.config(state=normal)
            self.btn_stop.config(state="normal" if running else "disabled")
        def _append(self, text):
            self.console.insert("end", text)
            self.console.see("end")
        def _run(self, extra_args, label):
            if self.proc is not None:
                return
            self.console.delete("1.0", "end")
            cmd = [sys.executable, "-u", str(Path(__file__).resolve()), *extra_args]
            self._append(f"$ {' '.join(cmd)}\n\n")
            self.status.config(text=f"{label}…", fg="#2980b9")
            self._lock_buttons(True)
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            def worker():
                rc = -1
                try:
                    self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, cwd=str(ROOT), creationflags=creationflags)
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
        def _done(self, rc):
            self._lock_buttons(False)
            if rc == 0:
                self.status.config(text="✓ Terminé", fg="#27ae60")
            else:
                self.status.config(text=f"✗ Erreur (code {rc})", fg="#c0392b")
        def lancer(self):
            self._run(["--run-now"], "Scan en cours")
        def dry_run(self):
            self._run(["--dry-run"], "Dry-run en cours")
        def reset(self):
            if not messagebox.askyesno("Reset univers", "Réinitialiser l'univers (nouveau screener Yahoo) ?\nLe curseur repartira à zéro."):
                return
            self._run(["--reset"], "Reset univers")
        def arreter(self):
            if self.proc is not None:
                self.proc.terminate()
                self.status.config(text="Arrêt demandé…", fg="#e67e22")
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0

def parse_args():
    p = argparse.ArgumentParser(description="Scanner d'actions européennes — Chasseur de Pépites.")
    p.add_argument("--gui", action="store_true", help="Force l'interface graphique (bouton Run).")
    p.add_argument("--run-now", action="store_true", help="Force un nouveau scan immédiat.")
    p.add_argument("--reset", action="store_true", help="Remet le curseur d'univers à zéro (nouveau screener).")
    p.add_argument("--dry-run", action="store_true", help="Aucun envoi Telegram, aucune écriture GitHub.")
    p.add_argument("--limit", type=int, default=None, help="Limite facultative pour les essais manuels.")
    p.add_argument("--seed", type=int, default=SIM_SEED, help="Graine du bootstrap (reproductibilité).")
    p.add_argument("--tickers-file", type=Path, default=None, help="Fichier texte pour forcer l'univers.")
    p.add_argument("--max-runtime", type=int, default=CFG.runtime_minutes, help="Durée max du run en minutes.")
    p.add_argument("--offline-data-dir", type=Path, default=None, help="Données pré-téléchargées par le run mémoire.")
    p.add_argument("--shard", type=int, default=0, help="Index du shard (0 à total-shards-1).")
    p.add_argument("--total-shards", type=int, default=1, help="Nombre total de shards.")
    return p.parse_args()

def _safe_symbol(symbol):
    return re.sub(r"[^A-Za-z0-9._=^+-]", "_", symbol)

def _shard_filter(tickers, shard, total_shards):
    if total_shards <= 1:
        return tickers
    filtered = []
    for t in tickers:
        h = int(hashlib.md5(t.encode()).hexdigest(), 16)
        if h % total_shards == shard:
            filtered.append(t)
    return filtered

def run_scan(args):
    global DEADLINE, DRY_RUN, SIM_SEED, STATS, OFFLINE_DATA_DIR, OFFLINE_METADATA
    STATS = {}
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
    else:
        _purge_expired_rejections()
    LOG.info("=== Scanner Pépites — démarrage %s | cache max %dh | shard %d/%d | seuils : gain net >= %.2f €, p_win >= %.2f ===", now().isoformat(), CACHE_TTL_HOURS, args.shard, args.total_shards, CFG.min_net_gain_eur, CFG.min_win_probability)
    errors = {}
    rejection_memory = load_rejection_memory() if not DRY_RUN else {}
    rejected_this_run = {}
    if args.tickers_file:
        try:
            forced = [t.strip().upper() for t in args.tickers_file.read_text(encoding="utf-8").splitlines() if t.strip() and not t.strip().startswith("#")]
            state = {"version": 6, "cree_le": now().isoformat(), "curseur": 0, "candidats": forced, "a_reessayer": [], "a_verifier": [], "incomplete_symbols": {}}
            cursor = 0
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
        state = {"version": 6, "cree_le": now().isoformat(), "curseur": len(tickers), "candidats": tickers, "a_reessayer": [], "a_verifier": [], "incomplete_symbols": {}}
        cursor = 0
        new_candidate_count = len(tickers)
        LOG.info("Univers offline : %d historiques fournis par le run mémoire", len(tickers))
    else:
        _, cursor, state = load_scan_universe(force_reset=args.reset)
        if not state:
            tickers = []
            new_candidate_count = 0
        else:
            candidates = [str(x).upper() for x in state.get("candidats", [])]
            if cursor >= len(candidates):
                cursor = 0
            remaining_candidates = candidates[cursor:]
            remaining_candidates = _shard_filter(remaining_candidates, args.shard, args.total_shards)
            total_available = len(remaining_candidates)
            run_limit = args.limit if args.limit is not None else total_available
            run_limit = max(1, run_limit)
            tickers = remaining_candidates[:run_limit]
            new_candidate_count = len(tickers)
            LOG.info("Analyse demandée : %d titres (aucune reprise), limite de temps %d min", len(tickers), args.max_runtime)
    next_cursor = cursor + new_candidate_count
    if not tickers:
        LOG.warning("Aucun ticker à analyser.")
        write_telemetry(0, 0, 0, 0, [], t0, errors)
        return 1
    scored = []
    analysed_tickers = set()
    total_failed = 0
    attempted_total = 0
    histories_total = 0
    incomplete_processed = 0
    near_misses_candidates = []
    batch_size = max(50, min(CFG.batch_size * CFG.screener_workers, 600))
    total_batches = (len(tickers) + batch_size - 1) // batch_size
    incomplete_map = state.get("incomplete_symbols", {}) if state else {}
    for batch_no, offset in enumerate(range(0, len(tickers), batch_size), start=1):
        if DEADLINE and time.monotonic() >= DEADLINE:
            LOG.warning("Deadline atteinte avant le lot %d/%d", batch_no, total_batches)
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
        total_failed += len(failed_tickers)
        LOG.info("Lot %d/%d : %d téléchargements tentés, %d historiques valides, %d échecs (non rejoués)", batch_no, total_batches, attempted, len(histories), len(failed_tickers))
        history_items = list(histories.items())
        for history_index, (ticker, h) in enumerate(history_items):
            if DEADLINE and time.monotonic() >= DEADLINE:
                LOG.warning("Deadline atteinte pendant l'analyse du lot %d/%d", batch_no, total_batches)
                break
            analysed_tickers.add(ticker)
            is_incomplete = False
            if OFFLINE_DATA_DIR is not None:
                meta_item = OFFLINE_METADATA.get(ticker, {}) or {}
                is_incomplete = bool(meta_item.get("incomplete", False))
            else:
                is_incomplete = bool(incomplete_map.get(ticker))
            if is_incomplete:
                incomplete_processed += 1
            if _history_is_stale(h):
                count("history_stale")
                remember_rejection(rejected_this_run, ticker, "history_stale")
                continue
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
                proximity = min(1.0, boot["p_win"] / max(0.01, p_min))
                near_misses_candidates.append({
                    "ticker": ticker,
                    "score": tech_score,
                    "p_win": round(boot["p_win"], 4),
                    "p_min": round(p_min, 4),
                    "p_low": round(boot["p_low"], 4),
                    "net_gain": None,
                    "min_net_gain": CFG.min_net_gain_eur,
                    "proximity": round(proximity, 3),
                    "reason": "probability",
                })
                continue
            fund_score = None
            fund_reasons = []
            info = {}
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
                try:
                    info = get_fundamental_info(ticker)
                except Exception:
                    pass
            combined = combine_score(tech_score, fund_score)
            price = ind["price"]
            max_entry = price * 1.01
            exit_price = price * (1 + target_pct / 100)
            qty = quantity_for(price)
            net, net_pct = net_gain(price, exit_price, qty)
            if not math.isfinite(net) or net < CFG.min_net_gain_eur:
                count("below_min_net_gain")
                remember_rejection(rejected_this_run, ticker, "below_min_net_gain")
                proximity = min(1.0, max(0.0, net / CFG.min_net_gain_eur)) if math.isfinite(net) and CFG.min_net_gain_eur > 0 else 0.0
                near_misses_candidates.append({
                    "ticker": ticker,
                    "score": combined,
                    "p_win": round(boot["p_win"], 4),
                    "p_min": round(p_min, 4),
                    "p_low": round(boot["p_low"], 4),
                    "net_gain": round(net, 2) if math.isfinite(net) else None,
                    "min_net_gain": CFG.min_net_gain_eur,
                    "proximity": round(proximity, 3),
                    "reason": "net_gain",
                })
                continue
            name = info.get("longName") or info.get("shortName") or ticker
            isin = info.get("isin") or ""
            summary = info.get("longBusinessSummary") or ""
            scored.append({
                "ticker": ticker, "name": name, "isin": isin, "summary": summary,
                "price": price, "max_entry": max_entry, "exit_price": exit_price,
                "net_gain": net, "net_pct": net_pct, "rsi": ind["rsi"],
                "target_pct": target_pct, "stop_pct": stop_pct,
                "tech_score": tech_score, "fund_score": fund_score, "score": combined,
                "p_win": boot["p_win"], "p_low": boot["p_low"], "trials": boot["trials"], "p_min": p_min,
                "news_score": news["score"], "news_articles": int(news["articles"]),
                "reasons": tech_reasons + fund_reasons,
                "last_date": ind.get("last_date", now().strftime("%Y-%m-%d")),
                "incomplete": is_incomplete,
            })
    if not histories_total and not analysed_tickers:
        LOG.warning("Aucun historique valide analysé sur ce passage.")
    scored.sort(key=lambda c: c["score"], reverse=True)
    near_misses_candidates.sort(key=lambda c: c["proximity"], reverse=True)
    near_misses = near_misses_candidates[:10]
    memory = load_memory() if not DRY_RUN else {}
    alerts = []
    for c in scored[:CFG.max_alerts]:
        if c["net_gain"] < CFG.min_net_gain_eur:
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
            sent_ok = send_telegram(text, subject=None)
            if sent_ok:
                sent_at = now().isoformat()
                for c in top_alerts:
                    memory[c["ticker"]] = sent_at
                try:
                    from suivi import enregistrer_alerte
                    for c in top_alerts:
                        enregistrer_alerte({
                            "ticker": c["ticker"], "nom": c["name"],
                            "isin": c["isin"] or "Inconnu", "date_alerte": sent_at,
                            "prix_actuel": c["price"], "prix_cible": c["exit_price"],
                            "prix_stop": c["price"] * (1 - c["stop_pct"] / 100),
                            "prix_achat_max": c["max_entry"], "horizon": CFG.horizon,
                            "strategie": "explosif", "duree_estimee_seances": 15,
                            "p_win": c["p_win"], "p_low": c["p_low"],
                        })
                except Exception as exc:
                    LOG.exception("Alerte envoyée mais suivi non enregistré : %s", type(exc).__name__)
            else:
                LOG.error("Envoi Telegram échoué : alertes non mémorisées")
        else:
            LOG.info("[DRY-RUN] %d alerte(s) formatée(s) :\n%s", len(top_alerts), text[:1000])
    else:
        LOG.info("Aucune alerte retenue sur ce run.")
    if not DRY_RUN:
        rejection_memory.update(rejected_this_run)
        save_rejection_memory(rejection_memory)
        save_memory(memory)
        if OFFLINE_DATA_DIR is None:
            save_scan_progress(state, next_cursor, [])
        try:
            from suivi import actualiser_suivi
            actualiser_suivi(offline_data_dir=OFFLINE_DATA_DIR, allow_yahoo=OFFLINE_DATA_DIR is None)
        except Exception as exc:
            LOG.exception("Actualisation suivi en échec : %s", type(exc).__name__)
    write_telemetry(attempted_total, histories_total, len(scored), len(top_alerts), top_alerts, t0, errors, near_misses=near_misses, incomplete_processed=incomplete_processed)
    LOG.info("Progression : curseur %s/%s | %d échecs non rejoués | %d incomplets traités | %d near misses", (state.get("curseur", 0) if state else 0), (len(state.get("candidats", [])) if state else 0), total_failed, incomplete_processed, len(near_misses))
    LOG.info("=== Terminé en %.1f s | %d alertes ===", time.time() - t0, len(top_alerts))
    return 0

def main():
    args = parse_args()
    if args.gui or (len(sys.argv) == 1 and not os.getenv("GITHUB_ACTIONS")):
        return launch_gui()
    return run_scan(args)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        LOG.warning("Interrompu par l'utilisateur")
        sys.exit(130)