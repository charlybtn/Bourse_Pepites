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
    return min(0.75, max(MIN_WIN_PROBABILITY, p_break_even + 0.05))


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
        target = max(CFG.target_min_pct, ind["atr_pct"] * 3)
    stop = max(0.8, ind["atr_pct"] * CFG.stop_atr)
    return target, stop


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
    tests: list[tuple[bool | None, int, str]] = [
        (None if info.get("returnOnEquity") is None else info["returnOnEquity"] > 0,
         25, "ROE positif"),
        (None if info.get("profitMargins") is None else info["profitMargins"] > 0,
         20, "marge bénéficiaire positive"),
        (None if info.get("debtToEquity") is None else info["debtToEquity"] < 150,
         20, "endettement contenu"),
        (None if info.get("revenueGrowth") is None else info["revenueGrowth"] > 0,
         20, "croissance CA"),
        (None if info.get("freeCashflow") is None else info["freeCashflow"] > 0,
         15, "FCF positif"),
    ]
    available = [t for t in tests if t[0] is not None]
    if len(available) < 2:
        return None, ["données fondamentales insuffisantes"]
    score = sum(points for passed, points, _ in available if passed)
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


def bootstrap_probability(
    h: pd.DataFrame, target_pct: float, stop_pct: float, seed: int = SIM_SEED
) -> dict[str, float] | None:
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


def _list_band(low: float, high: float) -> list[dict[str, Any]]:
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
            break

        quotes: list[dict[str, Any]] | None = None
        for attempt in range(3):
            try:
                data = yf.screen(
                    query, size=250, offset=offset,
                    sortField="intradaymarketcap", sortAsc=False,
                )
                quotes = data.get("quotes", []) or []
                break
            except Exception:
                wait = 1.5 * (attempt + 1)
                if attempt < 2:
                    time.sleep(wait)

        if quotes is None or not quotes:
            break

        fingerprint = tuple(sorted(
            str(q.get("symbol") or "") for q in quotes if q.get("symbol")
        ))
        if fingerprint and fingerprint in seen_pages:
            break
        if fingerprint:
            seen_pages.add(fingerprint)

        quotes_acc.extend(quotes)
        if len(quotes) < 250:
            break

        offset += 250
        time.sleep(0.15)

    return quotes_acc


def screener() -> list[str]:
    symbols: set[str] = set()
    bands = [
        (CFG.price_min, 5), (5, 15), (15, 30), (30, 60),
        (60, 120), (120, CFG.price_max),
    ]
    valid_bands = [(low, high) for low, high in bands if low < high]

    results: dict[tuple[float, float], list[dict[str, Any]]] = {}
    workers = min(CFG.screener_workers, len(valid_bands))
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(_list_band, low, high): (low, high)
            for low, high in valid_bands
        }
        for future in as_completed(futures):
            low, high = futures[future]
            try:
                results[(low, high)] = future.result()
            except Exception:
                pass

    for low, high in valid_bands:
        for quote in results.get((low, high), []):
            symbol = str(quote.get("symbol") or "").upper()
            currency = quote.get("currency")
            if (
                symbol
                and quote.get("quoteType") == "EQUITY"
                and currency == "EUR"
            ):
                symbols.add(symbol)

    return sorted(symbols)


def load_scan_universe(force_reset: bool = False) -> tuple[list[str], int, dict[str, Any]]:
    state = None
    if not force_reset:
        try:
            state, _ = github_read(STATE_FILE.name)
        except Exception:
            state = None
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
            if timedelta(0) <= age < timedelta(hours=24) and candidates:
                retries = [
                    str(x).upper() for x in state.get("a_reessayer", [])
                    if str(x).strip()
                ]
                if cursor >= len(candidates) and not retries:
                    cursor = 0
                    state["curseur"] = 0
                remaining = candidates[cursor:]
                tickers = list(dict.fromkeys(retries + remaining))
                return tickers, cursor, state
        except (KeyError, TypeError, ValueError):
            pass

    candidates = screener()
    if not candidates:
        return [], 0, {}
    state = {
        "version": 3,
        "cree_le": now().isoformat(),
        "curseur": 0,
        "candidats": candidates,
        "a_reessayer": [],
    }
    return candidates, 0, state


def save_scan_progress(
    state: dict[str, Any],
    cursor: int,
    retry_tickers: list[str] | None = None,
) -> None:
    if not state:
        return
    state["curseur"] = max(0, cursor)
    state["a_reessayer"] = list(dict.fromkeys(retry_tickers or []))
    state["mis_a_jour"] = now().isoformat()
    try:
        github_write(STATE_FILE.name, state, "Bourse : progression du scan")
    except Exception:
        atomic_json(STATE_FILE, state)


def download_histories(
    tickers: list[str],
) -> tuple[dict[str, pd.DataFrame], list[str], int]:
    result: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    attempted = 0
    conn = cache_connection()
    
    try:
        stale_all: list[str] = []
        for ticker in tickers:
            cached = load_cached_history(conn, ticker)
            if cached is not None:
                result[ticker] = cached
                count("history_cache_hits")
            else:
                stale_all.append(ticker)
        attempted = len(tickers) - len(stale_all)

        if not stale_all:
            return result, missing, attempted

        batches = [stale_all[i:i + CFG.batch_size] for i in range(0, len(stale_all), CFG.batch_size)]
        
        def _fetch_batch(batch: list[str]):
            try:
                raw = yf.download(batch, period="3y", interval="1d", auto_adjust=True, 
                                  group_by="ticker", threads=False, progress=False)
                return batch, raw
            except Exception as exc:
                return batch, exc

        pool = ThreadPoolExecutor(max_workers=CFG.screener_workers)
        futures = {pool.submit(_fetch_batch, batch): batch for batch in batches}
        processed: set = set()
        try:
            for future in as_completed(futures):
                if DEADLINE and time.monotonic() >= DEADLINE:
                    break

                processed.add(future)
                batch, raw = future.result()
                attempted += len(batch)

                if isinstance(raw, Exception) or raw is None or raw.empty:
                    missing.extend(batch)
                    continue

                for ticker in batch:
                    try:
                        if isinstance(raw.columns, pd.MultiIndex):
                            if ticker not in raw.columns.get_level_values(0):
                                missing.append(ticker)
                                continue
                            part = raw[ticker]
                        else:
                            part = raw
                        cleaned = clean_history(part)
                        if len(cleaned) >= 210:
                            result[ticker] = cleaned
                            save_cached_history(conn, ticker, cleaned)
                        else:
                            missing.append(ticker)
                    except (KeyError, TypeError, ValueError):
                        missing.append(ticker)

                conn.commit()
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            for f, batch in futures.items():
                if f not in processed:
                    missing.extend(batch)

    finally:
        conn.close()

    if missing:
        count("missing_histories", len(missing))
    
    return result, list(dict.fromkeys(missing)), attempted


def get_short_description(summary: str) -> str:
    if not summary or not isinstance(summary, str):
        return "Description non disponible."
    sentences = re.split(r'(?<=[.!?])\s+', summary.strip())
    return " ".join(sentences[:3])


def format_alerts(alerts: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for a in alerts:
        name_isin = f"Pépite : {a['name']}"
        if a['isin']:
            name_isin += f" ({a['isin']})"
        lines.append(name_isin)
        lines.append(f"Prix d'entrée : {a['price']:.2f} € | Prix max d'entrée : {a['max_entry']:.2f} € | Sortie à : {a['exit_price']:.2f} €")
        lines.append(f"Gain après taxe/impôt : {a['net_gain']:.2f} € ({a['net_pct']:.1f}%)")
        lines.append(f"Score : {a['score']}/100 | Chance d'atteindre la cible : {a['p_win']*100:.1f}%")
        desc = get_short_description(a['summary'])
        lines.append(f"Description : {desc}")
        lines.append("")
    return "\n".join(lines).strip()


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
    except Exception:
        atomic_json(STATUS_FILE, payload)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Scanner d'actions européennes — Chasseur de Pépites.")
    p.add_argument("--run-now", action="store_true", help="Force un nouveau scan immédiat.")
    p.add_argument("--reset", action="store_true", help="Remet le curseur d'univers à zéro.")
    p.add_argument("--dry-run", action="store_true", help="Aucun envoi Telegram, aucune écriture GitHub.")
    p.add_argument("--limit", type=int, default=None, help="Limite facultative.")
    p.add_argument("--seed", type=int, default=SIM_SEED, help="Graine du bootstrap.")
    p.add_argument("--tickers-file", type=Path, default=None, help="Fichier texte de tickers.")
    p.add_argument("--max-runtime", type=int, default=CFG.runtime_minutes, help="Durée max du run en minutes.")
    return p.parse_args()


def run_scan(args: argparse.Namespace) -> int:
    global DEADLINE, DRY_RUN, SIM_SEED, STATS

    STATS = {}
    DRY_RUN = bool(args.dry_run)
    SIM_SEED = int(args.seed)
    DEADLINE = time.monotonic() + args.max_runtime * 60 - CFG.safety_seconds
    t0 = time.time()

    errors: dict[str, int] = {}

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
            unprocessed_retries: list[str] = []
            forced = list(dict.fromkeys(forced))
            run_limit = args.limit if args.limit is not None else len(forced)
            tickers = forced[:max(1, run_limit)]
            new_candidate_count = len(tickers)
        except OSError:
            errors["tickers_file"] = 1
            write_telemetry(0, 0, 0, 0, [], t0, errors)
            return 1
    else:
        _, cursor, state = load_scan_universe(force_reset=args.reset)
        if not state:
            tickers = []
            unprocessed_retries = []
            new_candidate_count = 0
        else:
            candidates = [str(x).upper() for x in state.get("candidats", [])]
            if cursor >= len(candidates):
                cursor = 0
            remaining_candidates = candidates[cursor:]
            total_available = len(remaining_candidates)
            run_limit = args.limit if args.limit is not None else total_available
            run_limit = max(1, run_limit)

            new_batch = remaining_candidates[:run_limit]
            tickers = list(dict.fromkeys(new_batch))
            unprocessed_retries = []
            new_candidate_count = len(new_batch)

    next_cursor = cursor + new_candidate_count
    if not tickers:
        write_telemetry(0, 0, 0, 0, [], t0, errors)
        return 1

    scored: list[dict[str, Any]] = []
    analysed_tickers: set[str] = set()
    retry_all: list[str] = list(unprocessed_retries)
    attempted_total = 0
    histories_total = 0
    batch_size = max(50, min(CFG.batch_size * CFG.screener_workers, 2000))
    total_batches = (len(tickers) + batch_size - 1) // batch_size

    for batch_no, offset in enumerate(range(0, len(tickers), batch_size), start=1):
        if DEADLINE and time.monotonic() >= DEADLINE:
            retry_all.extend(tickers[offset:])
            break

        current_batch = tickers[offset:offset + batch_size]
        histories, failed_tickers, attempted = download_histories(current_batch)
        attempted_total += attempted
        histories_total += len(histories)
        retry_all.extend(failed_tickers)

        history_items = list(histories.items())
        for history_index, (ticker, h) in enumerate(history_items):
            if DEADLINE and time.monotonic() >= DEADLINE:
                retry_all.extend(t for t, _ in history_items[history_index:])
                break

            analysed_tickers.add(ticker)
            ind = indicators(h)
            if not ind:
                count("no_indicators")
                continue
            tech_score, tech_reasons = technical_score(ind)
            if tech_score < CFG.score_min:
                continue

            target_pct, stop_pct = resolve_targets(ind)
            boot = bootstrap_probability(h, target_pct, stop_pct, seed=SIM_SEED)
            if not boot:
                count("no_bootstrap")
                continue
            p_min = derive_probability_min(target_pct, stop_pct)
            if boot["p_win"] < p_min or boot["p_low"] < CFG.lower_bound_min:
                continue

            fund_score: int | None = None
            fund_reasons: list[str] = []
            info: dict[str, Any] = {}

            if CFG.fundamental_local:
                try:
                    info = get_fundamental_info(ticker)
                    fund_score, fund_reasons = fundamental_score(info)
                    if CFG.pea_filter and not pea_eligible(info):
                        count("not_pea")
                        continue
                except Exception:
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

            if not math.isfinite(net) or net < MIN_NET_GAIN_EUR:
                count("below_min_net_gain")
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
                "reasons": tech_reasons + fund_reasons,
            })

    retry_all = list(dict.fromkeys(retry_all))
    scored.sort(key=lambda c: c["score"], reverse=True)

    memory = load_memory() if not DRY_RUN else {}
    alerts: list[dict[str, Any]] = []
    for c in scored[: CFG.max_alerts]:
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
            sent_ok = send_telegram(text, subject=None)
            if sent_ok:
                sent_at = now().isoformat()
                for c in top_alerts:
                    memory[c["ticker"]] = sent_at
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
                            "prix_achat_max": c["max_entry"],
                            "horizon": CFG.horizon,
                            "strategie": "explosif",
                            "duree_estimee_seances": 15,
                        })
                except Exception:
                    pass

    retry_all = []
    if not DRY_RUN:
        save_memory(memory)
        save_scan_progress(state, next_cursor, retry_all)
        try:
            from suivi import actualiser_suivi
            actualiser_suivi()
        except Exception:
            pass

    write_telemetry(attempted_total, histories_total, len(scored), len(top_alerts),
                    top_alerts, t0, errors)
    return 0


def main() -> int:
    args = parse_args()
    return run_scan(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
