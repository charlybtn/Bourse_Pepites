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
HORIZON = int(os.getenv("HORIZON_SEANCES", "30"))
MAJ_MINUTES = int(os.getenv("SUIVI_MAJ_MINUTES", "60"))


def _now() -> datetime:
    return datetime.now(PARIS)


def _github():
    token, repo = os.getenv("GITHUB_TOKEN"), os.getenv("GITHUB_REPOSITORY")
    if not token or not repo:
        return None, None
    return (
        f"https://api.github.com/repos/{repo}/contents/suivi.json",
        {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
    )


def _request(method, url, **kwargs):
    last_error = None
    for attempt in range(3):
        try:
            response = requests.request(method, url, timeout=20, **kwargs)
            if response.status_code < 500:
                return response
            last_error = RuntimeError(f"GitHub HTTP {response.status_code}")
        except requests.RequestException as exc:
            last_error = exc
        time.sleep(attempt + 1)
    raise last_error


def _read():
    url, headers = _github()
    if not url:
        if DATA_FILE.exists():
            data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("alertes"), list):
                return data, None
        return {"alertes": []}, None
    response = _request("GET", url, headers=headers)
    if response.status_code == 404:
        return {"alertes": []}, None
    response.raise_for_status()
    payload = response.json()
    raw = base64.b64decode(payload.get("content", "")).decode("utf-8")
    data = json.loads(raw) if raw else {"alertes": []}
    if not isinstance(data, dict) or not isinstance(data.get("alertes"), list):
        raise ValueError("Format de suivi.json invalide")
    return data, payload.get("sha")


def _write(data, sha, message):
    text = json.dumps(data, ensure_ascii=False, indent=2)
    url, headers = _github()
    if not url:
        temp = DATA_FILE.with_suffix(".json.tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(DATA_FILE)
        return
    for attempt in range(3):
        payload = {
            "message": message,
            "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        }
        if sha:
            payload["sha"] = sha
        response = _request("PUT", url, headers=headers, json=payload)
        if response.status_code in (200, 201):
            return
        if response.status_code in (409, 422) and attempt < 2:
            current, sha = _read()
            # Fusion par identifiant logique, en conservant les alertes déjà présentes.
            merged = {(_key(a)): a for a in current["alertes"]}
            merged.update({(_key(a)): a for a in data["alertes"]})
            data["alertes"] = list(merged.values())
            text = json.dumps(data, ensure_ascii=False, indent=2)
            time.sleep(attempt + 1)
            continue
        response.raise_for_status()
    raise RuntimeError("Écriture du suivi impossible après trois tentatives")


def _key(alert):
    return f"{alert.get('ticker')}|{alert.get('date_alerte')}"


def _history_rows(frame):
    if frame is None or frame.empty or "Close" not in frame:
        return []
    clean = frame.dropna(subset=["Close"])
    return [[stamp.date().isoformat(), round(float(price), 4)]
            for stamp, price in zip(clean.index, clean["Close"])]


def _ticker_history(ticker):
    try:
        frame = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=True)
        return frame
    except Exception:
        return None


def enregistrer_alerte(
    ticker, nom, isin, prix, prix_cible, duree_seances, quantite=None,
    strategie=None, prix_achat_max=None, horizon=None, stop_loss=None,
):
    data, sha = _read()
    if any(a.get("ticker") == ticker and a.get("statut") == "en_cours"
           for a in data["alertes"]):
        return False
    frame = _ticker_history(ticker)
    data["alertes"].append({
        "ticker": ticker, "nom": nom, "isin": isin,
        "date_alerte": _now().isoformat(),
        "prix_alerte": float(prix), "prix_cible": float(prix_cible),
        "stop_loss": float(stop_loss) if stop_loss is not None else None,
        "quantite": int(quantite or max(0, int(BUDGET // float(prix)))),
        "horizon": int(horizon or HORIZON), "strategie": strategie,
        "prix_achat_max": prix_achat_max,
        "duree_estimee_seances": int(duree_seances),
        "prix_actuel": float(prix), "seances": 0, "statut": "en_cours",
        "historique": _history_rows(frame) if frame is not None else [],
    })
    data["maj"] = _now().isoformat()
    _write(data, sha, f"Suivi : alerte {ticker}")
    return True


def mettre_a_jour(force=False):
    data, sha = _read()
    opened = [a for a in data["alertes"] if a.get("statut") == "en_cours"]
    if not opened:
        return
    last_update = data.get("maj")
    if not force and last_update:
        try:
            if _now() - datetime.fromisoformat(last_update) < timedelta(minutes=MAJ_MINUTES):
                return
        except ValueError:
            pass

    changed = False
    for alert in opened:
        frame = _ticker_history(alert["ticker"])
        if frame is None or frame.empty or not {"Close", "High", "Low"}.issubset(frame.columns):
            continue
        frame = frame.dropna(subset=["Close", "High", "Low"])
        alert["historique"] = _history_rows(frame)
        alert["prix_actuel"] = round(float(frame["Close"].iloc[-1]), 4)
        start = datetime.fromisoformat(alert["date_alerte"]).date()
        session_rows = frame[[stamp.date() > start for stamp in frame.index]]
        alert["seances"] = len(session_rows)
        target = float(alert["prix_cible"])
        stop = alert.get("stop_loss")
        outcome = None
        close_date = None
        for stamp, row in session_rows.iterrows():
            hit_stop = stop is not None and float(row["Low"]) <= float(stop)
            hit_target = float(row["High"]) >= target
            # Convention prudente : si les deux niveaux sont traversés dans la
            # même bougie journalière, on considère le stop touché en premier.
            if hit_stop:
                outcome, close_date = "stop_atteint", stamp.date().isoformat()
                break
            if hit_target:
                outcome, close_date = "cible_atteinte", stamp.date().isoformat()
                break
        if outcome:
            alert.update(statut=outcome, prix_cloture=float(stop if outcome == "stop_atteint" else target),
                         date_cloture=close_date)
            changed = True
        elif len(session_rows) >= int(alert.get("horizon", HORIZON)):
            alert.update(statut="delai_depasse", prix_cloture=alert["prix_actuel"],
                         date_cloture=frame.index[-1].date().isoformat())
            changed = True
        changed = True

    if changed:
        data["maj"] = _now().isoformat()
        _write(data, sha, "Suivi : mise à jour des cours")
