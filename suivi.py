# -*- coding: utf-8 -*-
"""Suivi des alertes affichées dans le tableau de bord Pépites."""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

PARIS = ZoneInfo("Europe/Paris")
ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "suivi.json"
BUDGET = float(os.getenv("BUDGET_PAR_TRADE", "250"))
HORIZON = int(os.getenv("HORIZON", "30"))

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
                # La version distante est la source de vérité : cela permet
                # notamment de propager une remise à zéro volontaire de suivi.json.
                if isinstance(remote_data, dict) and isinstance(remote_data.get("alertes"), list):
                    data = remote_data
        except Exception:
            pass
    return data, sha

def _write(data: dict, sha: str | None, message: str):
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    token = os.getenv("GITHUB_TOKEN")
    repo = os.getenv("GITHUB_REPOSITORY")
    if not token or not repo:
        return
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    url = f"https://api.github.com/repos/{repo}/contents/suivi.json"
    content_b64 = base64.b64encode(DATA_FILE.read_bytes()).decode("utf-8")
    payload = {"message": message, "content": content_b64, "branch": "main"}
    if sha:
        payload["sha"] = sha
    try:
        requests.put(url, headers=headers, json=payload, timeout=15)
    except Exception:
        pass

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
        "quantite": quantite,
        "horizon": alerte.get("horizon", HORIZON),
        "strategie": alerte.get("strategie", "explosif"),
        "prix_achat_max": alerte.get("prix_achat_max", prix_actuel * 1.01),
        "duree_estimee_seances": alerte.get("duree_estimee_seances", 15),
        "prix_actuel": prix_actuel,
        "seances": 0,
        "statut": "achat",
        "historique": []
    }
    
    # Ne remplace pas l'historique d'une ancienne alerte du même titre.
    cle = (ticker, nouvelle["date_alerte"])
    existantes = [
        a for a in data.get("alertes", [])
        if (a.get("ticker"), a.get("date_alerte")) != cle
    ]
    existantes.insert(0, nouvelle)
    data["alertes"] = existantes
    data["maj"] = _now().isoformat()
    _write(data, sha, f"Suivi : ajout alerte {ticker}")

def actualiser_suivi():
    data, sha = _read()
    alertes = data.get("alertes", [])
    if not alertes:
        return

    tickers = [a["ticker"] for a in alertes if a.get("statut") in {"achat", "en_cours"}]
    if not tickers:
        return

    try:
        data_yf = yf.download(tickers, period="5d", interval="1d", progress=False, group_by="ticker")
    except Exception:
        return

    changed = False
    for alert in alertes:
        if alert.get("statut") not in {"achat", "en_cours"}:
            continue
        ticker = alert["ticker"]
        try:
            if len(tickers) == 1:
                df = data_yf
            else:
                df = data_yf[ticker]
            if df.empty or "Close" not in df.columns:
                continue
            close_series = df["Close"].dropna()
            if close_series.empty:
                continue
        except Exception:
            continue

        session_rows = alert.setdefault("historique", [])
        known_dates = {row[0] for row in session_rows}
        
        for dt, val in close_series.items():
            date_str = dt.date().isoformat()
            if date_str not in known_dates:
                session_rows.append([date_str, round(float(val), 3)])
                known_dates.add(date_str)

        if session_rows:
            session_rows.sort(key=lambda x: x[0])
            alert["prix_actuel"] = session_rows[-1][1]
            alert["seances"] = len(session_rows)

        current_price = alert["prix_actuel"]
        target = alert.get("prix_cible", current_price * 1.2)
        stop = alert.get("prix_achat_max", current_price * 0.9) # approximation stop
        
        close_date = session_rows[-1][0] if session_rows else _now().date().isoformat()
        
        if current_price >= target:
            alert.update(statut="objectif_atteint", prix_cloture=current_price, date_cloture=close_date)
            changed = True
        elif len(session_rows) >= int(alert.get("horizon", HORIZON)):
            alert.update(statut="delai_depasse", prix_cloture=current_price, date_cloture=close_date)
            changed = True
        else:
            changed = True

    if changed:
        data["maj"] = _now().isoformat()
        _write(data, sha, "Suivi : mise à jour des cours")
