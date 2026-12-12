# -*- coding: utf-8 -*-
"""Suivi des alertes affichées dans le tableau de bord Pépites."""

from __future__ import annotations

import base64
import json
import logging
import os
import pickle
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import pandas as pd

PARIS = ZoneInfo("Europe/Paris")
ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "suivi.json"
BUDGET = float(os.getenv("BUDGET_PAR_TRADE", "250"))
HORIZON = int(os.getenv("HORIZON", "30"))
LOG = logging.getLogger("suivi")


def _now() -> datetime:
    return datetime.now(PARIS)


def _read() -> tuple[dict, str | None]:
    if not DATA_FILE.exists():
        return {"alertes": [], "maj": _now().isoformat()}, None
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {"alertes": [], "maj": _now().isoformat()}

    sha = None
    token = os.getenv("GITHUB_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    if token and repo:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        url = f"https://api.github.com/repos/{repo}/contents/suivi.json"
        try:
            r = requests.get(url, headers=headers, timeout=10)
            if r.status_code == 200:
                j = r.json()
                sha = j.get("sha")
                remote_content = base64.b64decode(j["content"]).decode("utf-8")
                remote_data = json.loads(remote_content)
                if isinstance(remote_data, dict) and isinstance(remote_data.get("alertes"), list):
                    data = remote_data
        except Exception:
            pass
    return data, sha


def _write(data: dict, sha: str | None, message: str) -> bool:
    """Écrit localement puis vérifie explicitement la réponse de l'API GitHub."""
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    token = os.getenv("GITHUB_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    if not token or not repo:
        return True
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{repo}/contents/suivi.json"
    content_b64 = base64.b64encode(DATA_FILE.read_bytes()).decode("utf-8")
    payload = {"message": message, "content": content_b64, "branch": os.getenv("GITHUB_REF_NAME", "main")}
    if sha:
        payload["sha"] = sha
    try:
        response = requests.put(url, headers=headers, json=payload, timeout=20)
        if response.status_code not in (200, 201):
            LOG.error(
                "Écriture GitHub de suivi.json refusée : HTTP %s — %s",
                response.status_code, response.text[:300],
            )
            return False
        return True
    except requests.RequestException as exc:
        LOG.error("Écriture GitHub de suivi.json impossible : %s", type(exc).__name__)
        return False


def enregistrer_alerte(alerte: dict):
    data, sha = _read()
    ticker = alerte.get("ticker")
    if not ticker:
        return

    prix_actuel = alerte.get("prix_actuel", alerte.get("prix_alerte", 0))
    quantite = int(BUDGET // prix_actuel) if prix_actuel > 0 else 0

    nouvelle = {
        "ticker": ticker,
        "nom": alerte.get("nom", ticker),
        "isin": alerte.get("isin", "Inconnu"),
        "date_alerte": alerte.get("date_alerte", _now().isoformat()),
        "prix_alerte": prix_actuel,
        "prix_cible": alerte.get("prix_cible", prix_actuel * 1.2),
        "prix_stop": alerte.get("prix_stop"),
        "quantite": quantite,
        "horizon": alerte.get("horizon", HORIZON),
        "strategie": alerte.get("strategie", "explosif"),
        "prix_achat_max": alerte.get("prix_achat_max", prix_actuel * 1.01),
        "duree_estimee_seances": alerte.get("duree_estimee_seances", 15),
        "prix_actuel": prix_actuel,
        "seances": 0,
        "statut": "achat",
        "historique": [],
        "mc_p_win": alerte.get("mc_p_win"),
        "mc_p_low": alerte.get("mc_p_low"),
        "mc_p_min": alerte.get("mc_p_min"),
        "mc_trials": alerte.get("mc_trials"),
        "mc_lower_bound_min": alerte.get("mc_lower_bound_min"),
        "mc_reachable": alerte.get("mc_reachable"),
    }

    cle = (ticker, nouvelle["date_alerte"])
    existantes = [
        a for a in data.get("alertes", [])
        if (a.get("ticker"), a.get("date_alerte")) != cle
    ]
    existantes.insert(0, nouvelle)
    data["alertes"] = existantes
    data["maj"] = _now().isoformat()
    _write(data, sha, f"Suivi : ajout alerte {ticker}")



def enregistrer_collecte(timestamp: str | None = None):
    """Enregistre la dernière collecte du marché, même sans alerte suivie."""
    data, sha = _read()
    data["collecte_maj"] = timestamp or _now().isoformat()
    _write(data, sha, "Suivi : horodatage de la collecte marché")

def _history_for_ticker(ticker: str, offline_data_dir: Path | None, cache_db: Path | None):
    if offline_data_dir is not None:
        path = offline_data_dir / "histories" / f"{ticker}.csv.gz"
        if not path.is_file():
            return None
        try:
            return pd.read_csv(path, index_col=0, parse_dates=True, compression="gzip")
        except Exception:
            return None
    if cache_db is not None and cache_db.exists():
        try:
            conn = sqlite3.connect(cache_db, timeout=20)
            try:
                row = conn.execute("SELECT payload FROM histories WHERE ticker=?", (ticker,)).fetchone()
            finally:
                conn.close()
            return pickle.loads(row[0]) if row else None
        except Exception:
            return None
    return None


def _update_monte_carlo_feasibility(alert: dict, frame: pd.DataFrame, current_price: float, target: float, stop) -> None:
    """Recalcule la faisabilité via les 5 000 simulations Monte-Carlo hors ligne."""
    statut = alert.get("statut")
    if statut in {"stop_atteint", "delai_depasse"}:
        alert["mc_reachable"] = False
        alert["mc_updated_at"] = _now().isoformat()
        return
    if statut == "objectif_atteint" or current_price >= target:
        alert["mc_p_win"] = 1.0
        alert["mc_p_low"] = 1.0
        alert["mc_reachable"] = True
        alert["mc_updated_at"] = _now().isoformat()
        return
    if frame is None or frame.empty or current_price <= 0 or target <= current_price:
        return
    try:
        import agents_bourse as bp
        horizon = int(alert.get("horizon", HORIZON))
        elapsed = len(alert.get("historique") or [])
        remaining_sessions = max(1, horizon - elapsed)
        target_pct = (target / current_price - 1.0) * 100.0
        if stop is not None and float(stop) > 0 and float(stop) < current_price:
            stop_pct = (1.0 - float(stop) / current_price) * 100.0
        else:
            ind = bp.indicators(frame)
            stop_pct = max(0.8, ind["atr_pct"] * bp.CFG.stop_atr) if ind else 5.0
        boot = bp.bootstrap_probability(frame, target_pct, stop_pct, horizon=remaining_sessions)
        if not boot:
            return
        p_min = bp.derive_probability_min(target_pct, stop_pct)
        alert["mc_p_win"] = round(float(boot["p_win"]), 4)
        alert["mc_p_low"] = round(float(boot["p_low"]), 4)
        alert["mc_p_min"] = round(float(p_min), 4)
        alert["mc_trials"] = int(boot["trials"])
        alert["mc_lower_bound_min"] = float(bp.CFG.lower_bound_min)
        alert["mc_reachable"] = bool(boot["p_win"] >= p_min and boot["p_low"] >= bp.CFG.lower_bound_min)
        alert["mc_updated_at"] = _now().isoformat()
    except Exception as exc:
        LOG.debug("Recalcul Monte-Carlo ignoré pour %s (%s)", alert.get("ticker"), type(exc).__name__)


def actualiser_suivi(
    offline_data_dir: Path | None = None,
    cache_db: Path | None = None,
    allow_yahoo: bool = False,
):
    """Actualise les positions depuis la mémoire locale; aucun Yahoo en mode offline."""
    data, sha = _read()
    alertes = data.get("alertes", [])
    if not alertes:
        return
    tickers = list(dict.fromkeys(
        str(a.get("ticker", "")) for a in alertes
        if a.get("statut") in {"achat", "en_cours"} and a.get("ticker")
    ))
    changed = False

    for alert in alertes:
        if alert.get("statut") not in {"achat", "en_cours"}:
            continue
        ticker = str(alert.get("ticker", ""))
        frame = _history_for_ticker(ticker, offline_data_dir, cache_db)
        if frame is None and allow_yahoo:
            # Réservé à une exécution locale explicitement online.
            try:
                import yfinance as yf
                raw = yf.Ticker(ticker).history(period="5d", interval="1d", auto_adjust=True)
                frame = raw if raw is not None and not raw.empty else None
            except Exception:
                frame = None
        if frame is None or frame.empty or "Close" not in frame.columns:
            continue
        close_series = frame["Close"].dropna().tail(5)
        if close_series.empty:
            continue

        alert_day = str(alert.get("date_alerte", ""))[:10]
        session_rows = alert.setdefault("historique", [])
        # Élimine les anciennes lignes antérieures à l'alerte (si présentes dans
        # une version précédente) pour mesurer correctement les séances écoulées.
        if alert_day:
            session_rows[:] = [row for row in session_rows if str(row[0]) >= alert_day]
        known_dates = {row[0] for row in session_rows}
        for dt, val in close_series.items():
            date_value = pd.Timestamp(dt)
            date_str = date_value.date().isoformat()
            if alert_day and date_str < alert_day:
                continue
            if date_str not in known_dates:
                session_rows.append([date_str, round(float(val), 3)])
                known_dates.add(date_str)
        if session_rows:
            session_rows.sort(key=lambda x: x[0])
            alert["prix_actuel"] = session_rows[-1][1]
            alert["seances"] = len(session_rows)

        current_price = float(alert["prix_actuel"])
        target = float(alert.get("prix_cible", current_price * 1.2))
        close_date = session_rows[-1][0] if session_rows else _now().date().isoformat()
        stop = alert.get("prix_stop")
        if stop is not None and current_price <= float(stop):
            alert.update(statut="stop_atteint", prix_cloture=current_price, date_cloture=close_date)
        elif current_price >= target:
            alert.update(statut="objectif_atteint", prix_cloture=current_price, date_cloture=close_date)
        elif len(session_rows) >= int(alert.get("horizon", HORIZON)):
            alert.update(statut="delai_depasse", prix_cloture=current_price, date_cloture=close_date)
        _update_monte_carlo_feasibility(alert, frame, current_price, target, stop)
        changed = True

    if changed:
        data["maj"] = _now().isoformat()
        _write(data, sha, "Suivi : mise à jour des cours depuis mémoire locale")
