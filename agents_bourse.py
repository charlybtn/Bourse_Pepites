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
SIM_SEED = 7
OFFLINE_DATA_DIR: Path | None = None
OFFLINE_METADATA: dict[str, Any] = {}
MIN_NET_GAIN_EUR = 40.0
MIN_WIN_PROBABILITY = 0.60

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

def _record_trash_many(entries):
    if not entries:
        return
    conn = cache_connection()
    now_ts = time.time()
    try:
        conn.executemany("INSERT INTO trash_memory(ticker,rejected_at,expires_at,reason,isin) VALUES(?,?,?,?,?) ON CONFLICT(ticker) DO UPDATE SET rejected_at=excluded.rejected_at, expires_at=excluded.expires_at, reason=excluded.reason, isin=excluded.isin", [(ticker.upper(), now_ts, now_ts + 30 * 86400, reason[:160], isin) for ticker, (reason, isin) in entries.items()])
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
    yahoo_max_workers: int = env_int("YAHOO_MAX_WORKERS", 10, 1)
    fundamental_local: bool = env_bool("FONDAMENTAL_LOCAL", True)
    anti_spam_days: int = env_int("DELAI_ANTI_SPAM_JOURS", 30, 0)
    commission_rate: float = env_float("FRAIS_POURCENT", 0.35, 0) / 100
    tax_rate: float = env_float("TAUX_PRELEVEMENTS", 0.19, 0)
    pea_filter: bool = env_bool("FILTRE_PEA", False)
    max_alerts: int = env_int("MAX_ALERTES_PAR_RUN", 20, 1)

CFG = Config()
if CFG.price_min >= CFG.price_max:
    raise ValueError("PRIX_MIN doit être inférieur à PRIX_MAX")

EXCHANGES = ["BER", "DUS", "FRA", "HAM", "GER", "MUN", "STU", "VIE", "BRU", "TAL", "MCE", "HEL", "PAR", "AQS", "IOB", "LSE", "ATH", "ISE", "MIL", "LIT", "RIS", "AMS", "LIS"]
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

REJECTION_FILE = ROOT / "memoire_rejets_24h.json"
REJECTION_TTL_HOURS = 24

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
    net = gross * (1 - CFG.tax_rate) if gross > 0 else