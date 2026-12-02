#!/usr/bin/env python3
"""
Agents IA pour la bourse - Chasseur de Pépites (Europe, EUR)
Version optimisée : utilisation de la pagination profonde et des requêtes par région.
"""
import argparse, base64, csv, json, logging, math, os, re, sys, time, warnings, zlib
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf
import suivi
from yfinance import EquityQuery

warnings.filterwarnings("ignore")

DOSSIER = Path(__file__).resolve().parent
PARIS = ZoneInfo("Europe/Paris")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("bourse")


def maintenant():
    return datetime.now(PARIS)


# ----------------------------------------------------------------- CONFIG
def charger_env():
    f = DOSSIER / ".env"
    if not f.exists():
        return
    for ligne in f.read_text(encoding="utf-8").splitlines():
        if "=" in ligne and not ligne.strip().startswith("#"):
            k, v = ligne.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


charger_env()


def env_bool(nom, defaut):
    return os.getenv(nom, "1" if defaut else "0").strip().lower() in ("1", "true", "oui", "yes")


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
MARKETAUX_API_KEY = os.getenv("MARKETAUX_API_KEY")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY")


def _headers():
    return {
        "Authorization": f"Bearer {os.getenv('GITHUB_TOKEN', '')}",
        "Accept": "application/vnd.github+json",
    }


# --- Critères principaux
PRIX_MAX = 250.0  # Plafond strict : aucune action au-dessus de 250 €
PRIX_MIN = 1.0
SCORE_MIN = int(os.getenv("SCORE_MIN", "30"))
FORMULE = (os.getenv("FORMULE_FORTUNEO") or "starter").lower()
BUDGET_PAR_TRADE = float(os.getenv("BUDGET_PAR_TRADE", "250"))
OBJECTIF_NET = float(os.getenv("OBJECTIF_NET", "0.10"))
TAUX_PRELEVEMENTS = float(os.getenv("TAUX_PRELEVEMENTS", "0.172"))
HORIZON_MAX_SEANCES = int(os.getenv("HORIZON_SEANCES", "30"))
TAUX_REUSSITE_MIN = float(os.getenv("TAUX_REUSSITE_MIN", "0.40"))
VOLATILITE_MIN = float(os.getenv("VOLATILITE_MIN", "1.0"))
EVENEMENT_JOURS = int(os.getenv("EVENEMENT_JOURS", "3"))

# --- Seuils de probabilité
TAUX_SIMULATION_MIN = float(os.getenv("TAUX_SIMULATION_MIN", "0.50"))
TAUX_BORNE_BASSE_MIN = float(os.getenv("TAUX_BORNE_BASSE_MIN", "0.40"))

# --- Simulation Monte-Carlo
NB_TRAJECTOIRES = int(os.getenv("NB_TRAJECTOIRES", "3000"))
NB_PAIRS = int(os.getenv("NB_PAIRS", "10"))
TILT_ACTUALITES_PCT = float(os.getenv("TILT_ACTUALITES_PCT", "3"))
SIM_HISTORIQUE_SEANCES = 500
SIM_BLOC = 5

# --- Recherche
MAX_DOSSIERS = int(os.getenv("MAX_DOSSIERS", "10000"))  # limite technique Yahoo
TAILLE_LOT_TELECHARGEMENT = int(os.getenv("TAILLE_LOT_TELECHARGEMENT", "100"))
VOLUME_MIN_SCREENER = int(os.getenv("VOLUME_MIN_SCREENER", "1000"))

# --- Pagination
MAX_OFFSET = 10000  # Yahoo autorise jusqu'à 10000
TAILLE_PAGE = 250    # Maximum par requête

# --- Mémoire
DELAI_MEMOIRE_JOURS = 365
DELAI_ANTI_SPAM_JOURS = 30

# --- Boucle locale
FREQUENCE_MINUTES = 120
FENETRE_DEBUT = (8, 0)
FENETRE_FIN = (17, 30)
CRENEAUX_HEURES = (8, 10, 12, 14, 16)

CACHE_CANDIDATS_MIN = 60
CACHE_ACTUS_MIN = 60
SOURCE_CANDIDATS = (os.getenv("SOURCE_CANDIDATS") or "yahoo").lower()
FICHIER_CRIBLE = Path(os.getenv("FICHIER_CRIBLE") or (DOSSIER / "crible_output.csv"))
FONDAMENTAL_LOCAL = env_bool("FONDAMENTAL_LOCAL", True)

# --- Options
ACTUS_OBLIGATOIRES = env_bool("ACTUS_OBLIGATOIRES", False)
SEUIL_SENTIMENT_NEGATIF = -0.10
VALEUR_JOUR_MIN = float(os.getenv("VALEUR_JOUR_MIN", "100000"))
SPREAD_MAX_PCT = float(os.getenv("SPREAD_MAX_PCT", "1.5"))
ECART_ACHAT_MAX_PCT = float(os.getenv("ECART_ACHAT_MAX_PCT", "1.0"))
SCANNER_EXPLOSIF = env_bool("SCANNER_EXPLOSIF", True)
ATR_EXPLOSIF_MIN = float(os.getenv("ATR_EXPLOSIF_MIN", "3.0"))
VOLUME_RATIO_MIN = float(os.getenv("VOLUME_RATIO_MIN", "2.0"))
GAP_EPISODE = 5
MIN_EPISODES = int(os.getenv("MIN_EPISODES", "5"))
FILTRE_MARCHE = env_bool("FILTRE_MARCHE", False)

MARCHE_INDICE = "^STOXX50E"
CHUTE_MARCHE_MAX_PCT = -3.0
MARKETAUX_MAX_REQUETES = 90

PAYS_ENTITES_EUROPE = {
    "fr", "de", "nl", "be", "it", "es", "pt", "fi", "at", "gr", "ie", "lu",
    "ee", "lv", "lt", "cy", "mt", "sk", "si",
}

PAYS_PEA = {
    "FR", "DE", "NL", "IT", "ES", "BE", "PT", "IE", "LU", "FI", "AT", "GR",
    "SE", "DK", "PL", "CZ", "HU", "RO", "BG", "HR", "SK", "SI", "EE", "LV", "LT",
    "MT", "CY", "NO", "IS", "LI",
}
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

# Tous les codes d'échange européens valides pour Yahoo Finance
EUROPEAN_EXCHANGES = [
    # Codes reconnus par yfinance EquityQuery.valid_values (liste officielle)
    # Allemagne
    "BER", "DUS", "EUX", "FRA", "HAM", "HAN", "GER", "MUN", "STU",
    # Autriche, Belgique, Suisse
    "VIE", "BRU", "EBS",
    # Danemark, Estonie, Finlande
    "CPH", "TAL", "HEL",
    # Espagne, France, Royaume-Uni
    "MAD", "MCE", "ENX", "PAR", "AQS", "CXE", "IOB", "LSE",
    # Grèce, Hongrie, Irlande, Islande
    "ATH", "BUD", "ISE", "ICE",
    # Italie, Lituanie, Lettonie
    "MDD", "MIL", "TLO", "LIT", "RIS",
    # Pays-Bas, Norvège, Pologne, Portugal, Roumanie, Suède
    "AMS", "DXE", "OSL", "WSE", "LIS", "BVB", "STO",
]

# Tranches de prix larges
TRANCHES_PRIX = [
    (PRIX_MIN, 5.0), (5.0, 15.0), (15.0, 30.0),
    (30.0, 60.0), (60.0, 120.0), (120.0, PRIX_MAX)
]

SECTEURS_YAHOO = [
    "Technology", "Consumer Cyclical", "Consumer Defensive", "Healthcare", "Industrials",
    "Financial Services", "Basic Materials", "Energy", "Utilities", "Real Estate", "Communication Services",
]

TICKERS_SECOURS = [
    "GTT.PA", "SPIE.PA", "SW.PA", "TE.PA", "UBI.PA", "VAC.PA", "VK.PA", "AC.PA",
    "ADP.PA", "AF.PA", "EDEN.PA", "TEP.PA", "ERF.PA", "WLN.PA", "ALO.PA", "ALT.PA",
    "ALTA.PA", "ATO.PA", "BB.PA", "BOL.PA", "BVI.PA", "FR.PA", "ICAD.PA", "IPH.PA",
    "KOF.PA", "LI.PA", "MAU.PA", "NEX.PA", "NK.PA", "RXL.PA", "SK.PA", "SO.PA",
    "ASML.AS", "AD.AS", "PHIA.AS", "HEIA.AS", "ABI.BR", "KBC.BR", "UCB.BR",
]

STATS = {}
ANOMALIES = []
_anomalies_envoyees = set()
_cache_candidats = {"heure": None, "donnees": None}


def compter(cle, n=1):
    STATS[cle] = STATS.get(cle, 0) + n


def anomalie(msg):
    log.warning("ANOMALIE : %s", msg)
    ANOMALIES.append(msg)


# ----------------------------------------------------------------- NOTIFICATION TELEGRAM
def envoyer_notification(texte, sujet=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Configuration Telegram manquante.")
        return False

    message_complet = f"🚨 *{sujet}*\n\n{texte}" if sujet else texte
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    
    max_len = 4000
    succes = True
    
    for i in range(0, len(message_complet), max_len):
        morceau = message_complet[i:i+max_len]
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": morceau,
            "parse_mode": "Markdown"
        }
        try:
            r = requests.post(url, json=payload, timeout=15)
            try:
                retour = r.json()
            except ValueError:
                retour = {}
            if r.status_code != 200 or not retour.get("ok", False):
                log.warning("Erreur Telegram (code %d) : %s", r.status_code, r.text[:500])
                succes = False
        except requests.RequestException as e:
            log.error("Erreur réseau Telegram : %s", type(e).__name__)
            succes = False
            
    if succes:
        log.info("Notification Telegram envoyée avec succès.")
    return succes


# ----------------------------------------------------------------- MÉMOIRE
FICHIER_MEMOIRE_LOCAL = DOSSIER / "memoire_alertes.json"
_MEMOIRE_SESSION = {}


def _github_actif():
    return bool(os.getenv("GITHUB_TOKEN") and os.getenv("GITHUB_REPOSITORY"))


def _url_memoire():
    repo = os.getenv("GITHUB_REPOSITORY", "")
    return f"https://api.github.com/repos/{repo}/contents/memoire_alertes.json"


def _requete_github(methode, url, **kw):
    derniere = None
    for essai in range(3):
        try:
            r = requests.request(methode, url, headers=_headers(), timeout=20, **kw)
            if r.status_code < 500:
                return r
            derniere = RuntimeError(f"code {r.status_code}")
        except requests.RequestException as e:
            derniere = e
        time.sleep(2 * (essai + 1))
    raise derniere


def _date_alerte(valeur):
    d = datetime.fromisoformat(valeur)
    return d if d.tzinfo else d.replace(tzinfo=PARIS)


def _purger(memoire):
    limite = maintenant() - timedelta(days=DELAI_MEMOIRE_JOURS)
    propre = {}
    for k, v in memoire.items():
        try:
            if _date_alerte(v) >= limite:
                propre[k] = v
        except Exception:
            continue
    return propre


def deja_envoye_recemment(ticker, memoire):
    if ticker not in memoire:
        return False
    try:
        return (maintenant() - _date_alerte(memoire[ticker])).days < DELAI_ANTI_SPAM_JOURS
    except Exception:
        return False


def _lire_memoire_et_sha():
    try:
        r = _requete_github("GET", _url_memoire())
        if r.status_code == 404:
            return {}, None
        r.raise_for_status()
        j = r.json()
        contenu = base64.b64decode(j["content"]).decode("utf-8")
        return json.loads(contenu), j.get("sha")
    except Exception as e:
        anomalie(f"Lecture de la mémoire GitHub impossible ({type(e).__name__}).")
        return None, None


def _ecrire_memoire_github(memoire, sha):
    for essai in range(3):
        contenu = base64.b64encode(json.dumps(memoire, indent=1).encode("utf-8")).decode("utf-8")
        payload = {"message": "Mémoire: mise à jour", "content": contenu}
        if sha:
            payload["sha"] = sha
        try:
            r = _requete_github("PUT", _url_memoire(), json=payload)
        except Exception as e:
            anomalie(f"Écriture mémoire GitHub impossible ({type(e).__name__}).")
            return
        if r.status_code in (200, 201):
            log.info("Mémoire GitHub mise à jour (%d titres).", len(memoire))
            return
        if r.status_code == 409:
            log.info("Conflit mémoire GitHub (409), nouvelle tentative.")
            memoire_relu, sha = _lire_memoire_et_sha()
            if memoire_relu is None:
                return
            memoire_relu.update(memoire)
            memoire, sha = _purger(memoire_relu), sha
            time.sleep(2 * (essai + 1))
            continue
        anomalie(f"Écriture mémoire GitHub refusée (code {r.status_code}).")
        return
    anomalie("Écriture mémoire GitHub abandonnée après 3 essais.")


def _lire_memoire_locale():
    try:
        if FICHIER_MEMOIRE_LOCAL.exists():
            return json.loads(FICHIER_MEMOIRE_LOCAL.read_text(encoding="utf-8"))
    except Exception as e:
        anomalie(f"Lecture mémoire locale impossible ({type(e).__name__}).")
    return {}


def _ecrire_memoire_locale(memoire):
    try:
        FICHIER_MEMOIRE_LOCAL.write_text(json.dumps(memoire, indent=1), encoding="utf-8")
    except Exception as e:
        anomalie(f"Écriture mémoire locale impossible ({type(e).__name__}).")


def lire_memoire():
    if _github_actif():
        memoire, _ = _lire_memoire_et_sha()
    else:
        memoire = _lire_memoire_locale()
    memoire = _purger(memoire or {})
    memoire.update(_purger(_MEMOIRE_SESSION))
    return memoire


def memoriser_alerte(ticker):
    _MEMOIRE_SESSION[ticker] = maintenant().isoformat()
    if _github_actif():
        memoire, sha = _lire_memoire_et_sha()
        if memoire is None:
            return
        memoire[ticker] = maintenant().isoformat()
        memoire = _purger(memoire)
        _ecrire_memoire_github(memoire, sha)
    else:
        memoire = _lire_memoire_locale()
        memoire[ticker] = maintenant().isoformat()
        _ecrire_memoire_locale(_purger(memoire))


def vider_memoire():
    if _github_actif():
        memoire, sha = _lire_memoire_et_sha()
        if memoire is None:
            return
        if not memoire:
            log.info("La mémoire GitHub est déjà vide.")
            return
        _ecrire_memoire_github({}, sha)
        log.info("Mémoire GitHub vidée avec succès.")
    else:
        if FICHIER_MEMOIRE_LOCAL.exists():
            FICHIER_MEMOIRE_LOCAL.unlink()
            log.info("Mémoire locale supprimée.")
        else:
            log.info("Aucune mémoire locale à supprimer.")


# ----------------------------------------------------------------- FRAIS
def frais(montant):
    if FORMULE == "perso":
        return max(float(os.getenv("FRAIS_MIN", "0")),
                   montant * float(os.getenv("FRAIS_POURCENT", "0")) / 100)
    if FORMULE == "starter":
        return montant * 0.0035
    if FORMULE == "trader":
        return 9.50 if montant <= 10000 else montant * 0.0010
    return 4.90 if montant <= 3000 else montant * 0.0015


def quantite_pour(prix):
    if prix is None or not math.isfinite(float(prix)) or prix <= 0:
        return 0
    quantite = int(BUDGET_PAR_TRADE // prix)
    return quantite if quantite >= 1 else 0


def prix_minimum_pour_objectif_net(prix_achat):
    n = quantite_pour(prix_achat)
    valeur_achat = n * prix_achat
    cout_total = valeur_achat + frais(valeur_achat)
    gain_brut = cout_total * OBJECTIF_NET / (1 - TAUX_PRELEVEMENTS)
    a_encaisser = cout_total + gain_brut
    p = a_encaisser / n
    for _ in range(6):
        p = (a_encaisser + frais(n * p)) / n
    return math.ceil(p * 100) / 100


def gain_net_vise(prix, prix_cible, q):
    achat, vente = prix * q, prix_cible * q
    cout = achat + frais(achat)
    brut = (vente - frais(vente)) - cout
    net = brut * (1 - TAUX_PRELEVEMENTS) if brut > 0 else brut
    return net, net / cout * 100


# ----------------------------------------------------------------- TECHNIQUE
def seance_en_cours(h):
    n = maintenant()
    return n.weekday() < 5 and (9, 0) <= (n.hour, n.minute) < (17, 30) and h.index[-1].date() == n.date()


def flags_serie(h):
    c, vol = h["Close"], h["Volume"]
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    perte = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + gain / perte)
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    hist = macd - macd.ewm(span=9, adjust=False).mean()
    var5 = c / c.shift(5) - 1
    repli = c / c.rolling(20).max() - 1
    f = {
        "tendance": (c > c.rolling(200).mean()).fillna(False),
        "repli": ((var5 <= 0.01) & (repli >= -0.15)).fillna(False),
        "rsi": rsi.between(28, 62).fillna(False),
        "macd": ((hist > hist.shift(1)) & (hist.shift(1) > hist.shift(2))).fillna(False),
        "volume": (vol.rolling(20).mean() >= 50000).fillna(False),
    }
    return f, rsi, var5, repli


def voyants(h):
    if h is None or len(h) < 210:
        return None
    f, rsi, var5, repli = flags_serie(h)
    flags = {k: bool(s.iloc[-1]) for k, s in f.items()}
    signal = pd.concat(list(f.values()), axis=1).all(axis=1)

    c = h["Close"]
    tr = pd.concat(
        [h["High"] - h["Low"], (h["High"] - c.shift(1)).abs(), (h["Low"] - c.shift(1)).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.rolling(14).mean().iloc[-1]
    volatilite_pct = float(atr / c.iloc[-1] * 100)

    return {
        "flags": flags, "voyants_ok": sum(flags.values()), "tous_verts": all(flags.values()),
        "rsi": round(float(rsi.iloc[-1]), 1), "var5_pct": round(float(var5.iloc[-1]) * 100, 2),
        "repli_pct": round(float(repli.iloc[-1]) * 100, 2), "volatilite": round(volatilite_pct, 2),
        "signal": signal, "h": h,
    }


def signal_explosif(h):
    c, hi, bas, vol = h["Close"], h["High"], h["Low"], h["Volume"]
    cassure = c > hi.shift(1).rolling(20).max()
    volume = vol >= VOLUME_RATIO_MIN * vol.shift(1).rolling(20).mean()
    tr = pd.concat([hi - bas, (hi - c.shift(1)).abs(), (bas - c.shift(1)).abs()], axis=1).max(axis=1)
    atr_pct = tr.rolling(14).mean() / c * 100
    return (cassure & volume & (atr_pct >= ATR_EXPLOSIF_MIN) & (c > c.rolling(50).mean())).fillna(False)


def indices_cas(h, signal=None):
    n = len(h) - HORIZON_MAX_SEANCES
    if n <= 0:
        return [], "aucun"
    if signal is not None:
        debuts, dernier = [], -10 ** 9
        for i in range(n):
            if bool(signal.iloc[i]) and i - dernier > HORIZON_MAX_SEANCES:
                debuts.append(i)
                dernier = i
        if len(debuts) >= MIN_EPISODES:
            return debuts, "épisodes non chevauchants"

    pas = max(1, HORIZON_MAX_SEANCES)
    return list(range(0, n, pas)), "global espacé"


def borne_basse(k, n, z=1.28):
    if n <= 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d


def historique_cible(h, hausse_pct, signal=None):
    hi, cl = h["High"].values, h["Close"].values
    idx, mode = indices_cas(h, signal)
    if not idx:
        return 0.0, 0, 0, "aucun", 0.0
    ok, durees = 0, []
    max_len = len(hi)
    for i in idx:
        cible = cl[i] * (1 + hausse_pct / 100)
        fin_fenetre = min(i + 1 + HORIZON_MAX_SEANCES, max_len)
        for j in range(i + 1, fin_fenetre):
            if hi[j] >= cible:
                ok += 1
                durees.append(j - i)
                break
    mediane = sorted(durees)[len(durees) // 2] if durees else 0
    return ok / len(idx), mediane, len(idx), mode, borne_basse(ok, len(idx))


def niveau_probable(h, signal=None):
    hi, cl = h["High"].values, h["Close"].values
    idx, mode = indices_cas(h, signal)
    if not idx:
        return None, 0, "aucun"
    max_len = len(hi)
    exc = []
    for i in idx:
        fin_fenetre = min(i + 1 + HORIZON_MAX_SEANCES, max_len)
        if i + 1 < fin_fenetre:
            exc.append((hi[i + 1:fin_fenetre].max() / cl[i] - 1) * 100)
    if not exc:
        return None, 0, "aucun"
    return float(np.percentile(exc, (1 - TAUX_REUSSITE_MIN) * 100)), len(exc), mode


def actualites_yahoo(t, n=3, jours=7):
    try:
        titres = []
        for item in (t.news or [])[:15]:
            c = item.get("content", item) or {}
            titre = c.get("title")
            if not titre:
                continue
            try:
                if c.get("pubDate") or c.get("displayTime"):
                    d = datetime.fromisoformat(str(c.get("pubDate") or c.get("displayTime")).replace("Z", "+00:00"))
                elif item.get("providerPublishTime"):
                    d = datetime.fromtimestamp(item["providerPublishTime"], PARIS)
                else:
                    d = None
                if d is not None and maintenant() - d > timedelta(days=jours):
                    continue
            except (ValueError, TypeError, OSError):
                pass
            titres.append(str(titre)[:140])
            if len(titres) >= n:
                break
        return titres
    except Exception:
        return []


def telecharger_historiques(tickers):
    resultat = {}
    for i in range(0, len(tickers), TAILLE_LOT_TELECHARGEMENT):
        lot = tickers[i:i + TAILLE_LOT_TELECHARGEMENT]
        if i > 0 and (i // TAILLE_LOT_TELECHARGEMENT) % 10 == 0:
            log.info("  ... %d/%d historiques téléchargés ...", i, len(tickers))
        df = None
        for essai in range(3):
            try:
                df = yf.download(lot, period="3y", interval="1d", auto_adjust=True,
                                 group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:
                log.warning("Téléchargement raté (essai %d) : %s", essai + 1, type(e).__name__)
                time.sleep(5 * (essai + 1))
        if df is None or df.empty:
            compter("lots_telechargement_vides")
            continue
        for t in lot:
            try:
                h = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                h = h.dropna(subset=["Close"])
                if not h.empty:
                    resultat[t] = h
            except KeyError:
                continue
    return resultat


# ----------------------------------------------------------------- MARCHÉ / CALENDRIER / ANALYSTES
def marche_ok():
    try:
        c = yf.Ticker(MARCHE_INDICE).history(period="1y", interval="1d", auto_adjust=True)["Close"].dropna()
        if len(c) < 200:
            return True, "Indice : données insuffisantes (non bloquant)."
        chute = (c.iloc[-1] / c.iloc[-2] - 1) * 100
        if chute <= CHUTE_MARCHE_MAX_PCT:
            return False, f"Disjoncteur : l'indice perd {chute:.1f} % aujourd'hui."
        if FILTRE_MARCHE and c.iloc[-1] < c.rolling(200).mean().iloc[-1]:
            return False, "Le marché est sous sa moyenne mobile 200 jours."
        return True, "Marché favorable."
    except Exception as e:
        return True, f"Indice indisponible (non bloquant) : {type(e).__name__}"


def evenement_proche(t):
    try:
        cal = t.calendar
    except Exception:
        return None
    if not isinstance(cal, dict):
        return None
    aujourdhui = maintenant().date()
    limite = aujourdhui + timedelta(days=EVENEMENT_JOURS)
    valeurs = cal.get("Earnings Date")
    if valeurs is None:
        return None
    if not isinstance(valeurs, (list, tuple)):
        valeurs = [valeurs]
    for v in valeurs:
        d = v.date() if isinstance(v, datetime) else v
        if isinstance(d, date) and aujourdhui <= d <= limite:
            return f"résultats le {d}"
    return None


def avis_analystes(t):
    try:
        rs = t.recommendations_summary
        if rs is None or rs.empty:
            return None, 0
        ligne = rs.iloc[0]
        achat = float(ligne.get("strongBuy", 0)) + float(ligne.get("buy", 0))
        total = achat + sum(float(ligne.get(k, 0)) for k in ("hold", "sell", "strongSell"))
        if total <= 0:
            return None, 0
        return achat / total, int(total)
    except Exception:
        return None, 0


# ----------------------------------------------------------------- FONDAMENTAL
def val(df, nom, i=0):
    try:
        v = df.loc[nom].iloc[i]
        return None if v != v else float(v)
    except Exception:
        return None


def ratio(a, b):
    return None if a is None or b in (None, 0) else a / b


def gt(a, b):
    return None if a is None or b is None else a > b


def le(a, b):
    return None if a is None or b is None else a <= b


def calculer_score_local(t, info):
    try:
        bil, res, tre = t.balance_sheet, t.income_stmt, t.cashflow
    except Exception:
        return None, "Données financières indisponibles."
    if any(x is None or x.empty for x in (bil, res, tre)) or len(bil.columns) < 2 or len(res.columns) < 2:
        return None, "Données financières insuffisantes."

    ni0, ni1 = val(res, "Net Income", 0), val(res, "Net Income", 1)
    ta0, ta1 = val(bil, "Total Assets", 0), val(bil, "Total Assets", 1)
    roa0, roa1 = ratio(ni0, ta0), ratio(ni1, ta1)
    ocf0 = val(tre, "Operating Cash Flow", 0)
    dette0, dette1 = val(bil, "Long Term Debt", 0), val(bil, "Long Term Debt", 1)
    cr0 = ratio(val(bil, "Current Assets", 0), val(bil, "Current Liabilities", 0))
    cr1 = ratio(val(bil, "Current Assets", 1), val(bil, "Current Liabilities", 1))
    sh0, sh1 = val(bil, "Ordinary Shares Number", 0), val(bil, "Ordinary Shares Number", 1)
    marge0 = ratio(val(res, "Gross Profit", 0), val(res, "Total Revenue", 0))
    marge1 = ratio(val(res, "Gross Profit", 1), val(res, "Total Revenue", 1))
    rot0 = ratio(val(res, "Total Revenue", 0), ta0)
    rot1 = ratio(val(res, "Total Revenue", 1), ta1)

    criteres = [
        gt(roa0, 0), gt(ocf0, 0), gt(roa0, roa1), gt(ocf0, ni0), le(dette0, dette1),
        gt(cr0, cr1), le(sh0, sh1), gt(marge0, marge1), gt(rot0, rot1),
    ]
    dispo = [c for c in criteres if c is not None]
    if len(dispo) < 4:
        return None, f"Piotroski incomplet ({len(dispo)}/9 critères calculables)."
    f = sum(dispo) * 9 / len(dispo)

    z = None
    if (info.get("sector") or "") != "Financial Services":
        ca, cl = val(bil, "Current Assets", 0), val(bil, "Current Liabilities", 0)
        fonds_roulement = None if ca is None or cl is None else ca - cl
        x1 = ratio(fonds_roulement, ta0)
        x2 = ratio(val(bil, "Retained Earnings", 0), ta0)
        x3 = ratio(val(res, "EBIT", 0), ta0)
        x4 = ratio(val(bil, "Total Equity Gross Minority Interest", 0),
                   val(bil, "Total Liabilities Net Minority Interest", 0))
        if None not in (x1, x2, x3, x4):
            z = 3.25 + 6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4
    z_txt = f"Z'' {z:.1f}" if z is not None else "Z'' non applicable"

    if f >= 7 and (z is None or z > 2.6):
        return 90, f"Très solide (F-Score {f:.0f}/9, {z_txt})."
    if f >= 5 and (z is None or z > 1.1):
        return 65, f"Rentable et saine (F-Score {f:.0f}/9, {z_txt})."
    if f >= 4 and (z is None or z > 0):
        return 50, f"Acceptable (F-Score {f:.0f}/9, {z_txt})."
    return 30, f"Risqué (F-Score {f:.0f}/9, {z_txt})."


def fiche(t):
    try:
        return t.info or {}
    except Exception:
        return {}


PAYS_PEA_NOMS = {
    "france", "germany", "netherlands", "italy", "spain", "belgium", "portugal", "ireland", "luxembourg",
    "finland", "austria", "greece", "sweden", "denmark", "poland", "czech republic", "czechia", "hungary",
    "romania", "bulgaria", "croatia", "slovakia", "slovenia", "estonia", "latvia", "lithuania", "malta",
    "cyprus", "norway", "iceland", "liechtenstein",
}


def infos_entreprise(t, info, ticker):
    nom = info.get("longName") or info.get("shortName") or ticker
    isin = None
    for essai in range(3):
        try:
            v = t.isin
            if v and ISIN_RE.match(str(v)):
                isin = str(v)
                break
        except Exception:
            pass
        time.sleep(1.5 * (essai + 1))
    if isin:
        return nom, isin, ("Oui" if isin[:2] in PAYS_PEA else "Non"), "isin"
    if str(info.get("country") or "").strip().lower() in PAYS_PEA_NOMS:
        return nom, "Inconnu", "Oui", "pays"
    return nom, "Inconnu", "Inconnu", "aucune"


# ----------------------------------------------------------------- ACTUS (Marketaux)
_marketaux_jour = {"date": None, "n": 0}
_cache_actus = {}


def _quota_marketaux_restant():
    auj = maintenant().date()
    if _marketaux_jour["date"] != auj:
        _marketaux_jour["date"], _marketaux_jour["n"] = auj, 0
    return MARKETAUX_MAX_REQUETES - _marketaux_jour["n"]


def _entite_correspond(ent, ticker):
    sym = str(ent.get("symbol", "")).upper()
    if sym == ticker.upper():
        return True
    return sym == ticker.split(".")[0].upper() and str(ent.get("country", "")).lower() in PAYS_ENTITES_EUROPE


def _interroger_marketaux(ticker):
    if not MARKETAUX_API_KEY:
        return None, "Clé Marketaux manquante.", False
    if _quota_marketaux_restant() <= 0:
        return None, "Quota Marketaux du jour atteint.", False
    _marketaux_jour["n"] += 1

    depuis = (maintenant() - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
    params = {
        "symbols": ticker, "filter_entities": "true", "language": "fr,en,de,es,it",
        "published_after": depuis, "api_token": MARKETAUX_API_KEY,
    }
    try:
        r = requests.get("https://api.marketaux.com/v1/news/all", params=params, timeout=15)
    except requests.RequestException as e:
        return None, f"Erreur réseau Marketaux ({type(e).__name__})", False
    if r.status_code == 429:
        _marketaux_jour["n"] = MARKETAUX_MAX_REQUETES
        anomalie("Quota Marketaux dépassé (429).")
        return None, "Quota Marketaux dépassé.", False
    if r.status_code != 200:
        return None, f"Erreur Marketaux (code {r.status_code})", False

    try:
        articles = r.json().get("data", [])
    except ValueError:
        return None, "Réponse Marketaux illisible.", False
    if not articles:
        return None, "Aucun article trouvé.", True

    notes = []
    for art in articles:
        for ent in art.get("entities", []):
            if _entite_correspond(ent, ticker) and ent.get("sentiment_score") is not None:
                try:
                    notes.append((float(ent["sentiment_score"]), art.get("title")))
                except (ValueError, TypeError):
                    continue
    if not notes:
        return None, "Pas de score de sentiment pour cette action.", True

    moyen = sum(s for s, _ in notes) / len(notes)
    return {"moyen": moyen, "titres": sorted(notes, key=lambda x: x[0])}, f"Sentiment moyen : {moyen:.2f}", True


def analyser_actualites_marketaux(ticker):
    maint = maintenant()
    en_cache = _cache_actus.get(ticker)
    if en_cache and maint - en_cache[0] < timedelta(minutes=CACHE_ACTUS_MIN):
        return en_cache[1], en_cache[2]
    info, msg, definitif = _interroger_marketaux(ticker)
    if definitif:
        _cache_actus[ticker] = (maint, info, msg)
    return info, msg


def tilt_actualites(info_actu):
    if not info_actu:
        return 0.0
    s, n = info_actu["moyen"], len(info_actu["titres"])
    return TILT_ACTUALITES_PCT * max(-1.0, min(1.0, s / 0.5)) * min(1.0, n / 5)


# ----------------------------------------------------------------- SIMULATION MONTE-CARLO
_HISTORIQUES = {}
_cache_groupes = {}


def _serie_naive(serie):
    idx = pd.DatetimeIndex(serie.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out = serie.copy()
    out.index = idx.normalize()
    return out[~out.index.duplicated(keep="last")]


def _groupe_marche(ticker):
    suf = "." + ticker.split(".")[-1] if "." in ticker else ""
    if suf not in _cache_groupes:
        series = {t: c for t, c in _HISTORIQUES.items() if suf and t.endswith(suf)}
        place = suf
        if len(series) < 20:
            series, place = dict(_HISTORIQUES), "toutes places"
        R = pd.DataFrame({t: np.log(c) for t, c in series.items()}).diff()
        R = R.replace([np.inf, -np.inf], np.nan).tail(SIM_HISTORIQUE_SEANCES)
        R = R.loc[:, R.notna().mean() >= 0.8]
        R = R.where(R.abs() < 0.7)
        _cache_groupes[suf] = (R, place)
        log.info("Modèle marché %s : %d titres.", place, R.shape[1])
    return _cache_groupes[suf]


def _echelle(x):
    if len(x) < 120:
        return 1.0
    sd, sr = float(np.std(x, ddof=1)), float(np.std(x[-60:], ddof=1))
    return float(np.clip(sr / sd, 0.7, 1.6)) if sd > 0 else 1.0


def preparer_modele(ticker, h):
    close = _serie_naive(h["Close"].astype(float))
    r_i = np.log(close).diff().replace([np.inf, -np.inf], np.nan).tail(SIM_HISTORIQUE_SEANCES).dropna()
    if len(r_i) < 250:
        return None
    R, place = _groupe_marche(ticker)
    R = R.drop(columns=[ticker], errors="ignore")
    if R.shape[1] < 10:
        return None
    M = R.mean(axis=1, skipna=True)
    corr = R.tail(250).corrwith(r_i.tail(250)).dropna()
    pairs = list(corr.nlargest(NB_PAIRS).index)
    colonnes = [r_i.rename("i"), M.rename("m")]
    if len(pairs) >= 3:
        colonnes.append(R[pairs].mean(axis=1, skipna=True).rename("p"))
    df = pd.concat(colonnes, axis=1).dropna()
    if len(df) < 200:
        return None
    m = df["m"].values
    if "p" in df:
        p = df["p"].values
        var_m = float(np.var(m, ddof=1))
        phi = float(np.cov(p, m)[0, 1] / var_m) if var_m > 0 else 0.0
        pres = p - phi * m
    else:
        pres = np.zeros(len(df))
    X = np.column_stack([np.ones(len(df)), m, pres])
    coef, *_ = np.linalg.lstsq(X, df["i"].values, rcond=None)
    e = df["i"].values - X @ coef
    high = _serie_naive(h["High"].astype(float))
    hc = (high / close).reindex(df.index).fillna(1.0).clip(1.0, 1.5).values
    mc, pc = m - m.mean(), pres - pres.mean()
    return {
        "mc": mc, "pc": pc, "ec": e, "bm": float(coef[1]), "bp": float(coef[2]),
        "sm": _echelle(mc), "sp": _echelle(pc), "se": _echelle(e), "hc": hc,
        "place": place, "n_marche": int(R.shape[1]),
    }


def simuler(modele, tilt_pct=0.0, evenements=None, n=None, graine=0):
    n = n or NB_TRAJECTOIRES
    H = HORIZON_MAX_SEANCES
    L = len(modele["ec"])
    rng = np.random.default_rng(graine)
    nb_blocs = -(-H // SIM_BLOC)
    debuts = rng.integers(0, L - SIM_BLOC + 1, size=(n, nb_blocs))
    idx = (debuts[:, :, None] + np.arange(SIM_BLOC)[None, None, :]).reshape(n, -1)[:, :H]
    r = (modele["bm"] * modele["sm"] * modele["mc"][idx]
         + modele["bp"] * modele["sp"] * modele["pc"][idx]
         + modele["se"] * modele["ec"][idx])
    r = r - 0.5 * float(r.var()) + math.log1p(tilt_pct / 100) / H
    if evenements:
        j, sauts = evenements.get("resultats_jour"), evenements.get("sauts")
        if j and sauts is not None and 1 <= j <= H:
            r[:, j - 1] += rng.choice([-1.0, 1.0], size=n) * rng.choice(sauts, size=n)
        jd, dv = evenements.get("dividende_jour"), evenements.get("dividende_pct", 0.0)
        if jd and dv > 0 and 1 <= jd <= H:
            r[:, jd - 1] += math.log(1 - dv / 100)
    lp = np.cumsum(r, axis=1)
    hl = lp + np.log(modele["hc"][idx])
    return {
        "lp": lp, "hl": hl,
        "max_exc": np.exp(hl.max(axis=1)) - 1,
        "fin": np.exp(lp[:, -1]) - 1,
        "n": n,
    }


def duree_simulee(sim, hausse_pct):
    atteint = sim["hl"] >= math.log1p(hausse_pct / 100)
    ok = atteint.any(axis=1)
    if not ok.any():
        return None
    return int(np.median(atteint.argmax(axis=1)[ok] + 1))


def scenarios(sim):
    fin = sim["fin"] * 100
    med = float(np.median(fin))
    return {
        "deciles": [float(np.percentile(fin, q)) for q in range(10, 100, 10)],
        "p10": float(np.percentile(fin, 10)), "p50": med, "p90": float(np.percentile(fin, 90)),
        "moyenne_prudente": float(fin[fin <= med].mean()),
    }


def evaluer_cible(titre, modele, evenements, tilt, prix_min, graine):
    sim = simuler(modele, tilt, evenements, graine=graine)
    hausse_min = (prix_min / titre["prix"] - 1) * 100
    p_cible = float((sim["max_exc"] * 100 >= hausse_min).mean())
    if p_cible < TAUX_SIMULATION_MIN:
        return None, sim, p_cible
    return {
        "prix_cible": prix_min,
        "hausse_pct": hausse_min,
        "p_cible": p_cible,
        "duree": duree_simulee(sim, hausse_min),
        "scen": scenarios(sim),
    }, sim, p_cible


def evenements_horizon(t, close, prix, info):
    ev = {"resultats_jour": None, "sauts": None, "dividende_jour": None, "dividende_pct": 0.0}
    auj = maintenant().date()

    def seance(d):
        if isinstance(d, datetime):
            d = d.date()
        if not isinstance(d, date) or d <= auj:
            return None
        k = int(np.busday_count(auj, d))
        return k if 1 <= k <= HORIZON_MAX_SEANCES else None

    try:
        cal = t.calendar
    except Exception:
        return ev
    if not isinstance(cal, dict):
        return ev

    def _listes(v):
        return [] if v is None else (list(v) if isinstance(v, (list, tuple)) else [v])

    for d in _listes(cal.get("Earnings Date")):
        k = seance(d)
        if k:
            ev["resultats_jour"] = k
            break
    if ev["resultats_jour"]:
        try:
            ed = t.get_earnings_dates(limit=16)
            cl = _serie_naive(close.astype(float))
            ret = np.log(cl).diff().abs().values
            mouvements = []
            for d in (ed.index if ed is not None else []):
                ts = pd.Timestamp(d)
                ts = (ts.tz_localize(None) if ts.tzinfo is None
                      else ts.tz_convert("UTC").tz_localize(None)).normalize()
                if ts >= pd.Timestamp(auj) - pd.Timedelta(days=2):
                    continue
                pos = int(cl.index.searchsorted(ts))
                if 1 <= pos < len(cl) - 1:
                    mouvements.append(max(ret[pos], ret[pos + 1]))
            if len(mouvements) >= 4:
                ev["sauts"] = np.array(mouvements)
        except Exception:
            pass
    for d in _listes(cal.get("Ex-Dividend Date")):
        k = seance(d)
        dv = info.get("lastDividendValue")
        if k and dv and prix > 0 and 0 < dv / prix < 0.25:
            ev["dividende_jour"], ev["dividende_pct"] = k, dv / prix * 100
            break
    return ev


# ----------------------------------------------------------------- AGENTS
def _requete_yahoo(exchange_list, prix_bas, prix_haut, secteur=None):
    """Construit une requête unique pour plusieurs échanges via l'opérateur is-in."""
    criteres = [
        EquityQuery("is-in", ["exchange"] + exchange_list),
        EquityQuery("gte", ["intradayprice", prix_bas]),
        EquityQuery("lte", ["intradayprice", prix_haut]),
    ]
    if secteur:
        criteres.append(EquityQuery("eq", ["sector", secteur]))
    
    try:
        return EquityQuery("and", criteres)
    except ValueError as e:
        log.warning("Requête invalide : %s", e)
        return None


def _collecter(requete, libelle):
    """Pagine jusqu'à épuisement des résultats (max 10000)."""
    if requete is None:
        return []
    
    quotes_total = []
    offset = 0
    
    while offset < MAX_OFFSET:
        try:
            res = yf.screen(requete, size=TAILLE_PAGE, offset=offset,
                            sortField="intradaymarketcap", sortAsc=False)
        except Exception as e:
            log.warning("Screener raté (%s, offset %d) : %s", libelle, offset, type(e).__name__)
            compter("erreurs_screener")
            break
        
        quotes = res.get("quotes", []) or []
        quotes_total.extend(quotes)
        
        # Si on a moins que la taille de page, on a atteint la fin
        if len(quotes) < TAILLE_PAGE:
            break
        
        offset += TAILLE_PAGE
        time.sleep(0.5)  # Éviter le rate limiting
    
    log.info("  -> %s : %d résultats bruts collectés.", libelle, len(quotes_total))
    return quotes_total


def _ajouter_candidat(candidats, rejets, quote):
    sym = (quote.get("symbol") or "").strip().upper()
    if not sym or sym in candidats or quote.get("quoteType") != "EQUITY":
        return

    # Les places sont filtrées par la requête Yahoo. Pas de second filtre
    # suffixe incomplet qui pourrait exclure des sociétés européennes valides.
    devise = quote.get("currency")
    if devise not in (None, "EUR"):
        if sym not in rejets:
            rejets.add(sym)
            compter("rejet_devise")
        return

    try:
        prix = float(quote.get("regularMarketPrice"))
    except (TypeError, ValueError):
        prix = None
    if prix is not None and not (PRIX_MIN <= prix <= PRIX_MAX):
        compter("rejet_prix_screener")
        return

    volume = quote.get("averageDailyVolume3Month") or 0
    candidats[sym] = {"prix": prix, "liquidite": (prix or 0) * float(volume or 0)}


def agent_screener_yahoo():
    """Utilise une seule requête is-in pour tous les échanges, puis pagine."""
    candidats, rejets = {}, set()
    
    # Groupe tous les échanges européens en une seule liste
    exchanges = EUROPEAN_EXCHANGES
    
    for bas, haut in TRANCHES_PRIX:
        lib = f"Europe {bas:g}-{haut:g} EUR"
        log.info("Agent 1 : interrogation de %s...", lib)
        
        quotes = _collecter(_requete_yahoo(exchanges, bas, haut), lib)
        avant = len(candidats)
        
        for q in quotes:
            _ajouter_candidat(candidats, rejets, q)
        
        log.info("Agent 1 : %s -> %d nouveaux (cumul %d).",
                 lib, len(candidats) - avant, len(candidats))
    
    if not candidats:
        anomalie("Le screener Yahoo n'a renvoyé aucun titre : utilisation de la liste de secours.")
        return {t: {"prix": None, "liquidite": 0} for t in TICKERS_SECOURS}, True

    # Aucun écrémage par liquidité avant l'entonnoir : tous les résultats
    # reçus du screener sont transmis à l'agent de filtrage.
    log.info("Agent 1 : %d titres uniques en EUR transmis à l'entonnoir.", len(candidats))
    return candidats, False


def source_candidats():
    if SOURCE_CANDIDATS == "auto":
        return "crible" if FICHIER_CRIBLE.exists() else "yahoo"
    return SOURCE_CANDIDATS


def lire_crible():
    if not FICHIER_CRIBLE.exists():
        return {}
    try:
        with open(FICHIER_CRIBLE, newline="", encoding="utf-8-sig") as f:
            echantillon = f.read(4096)
            f.seek(0)
            try:
                dialecte = csv.Sniffer().sniff(echantillon, delimiters=",;\\t")
            except csv.Error:
                dialecte = csv.excel
            lecteur = csv.DictReader(f, dialect=dialecte)
            colonnes = {(c or "").strip().lower(): c for c in (lecteur.fieldnames or [])}
            col = next((colonnes[n] for n in ("symbol", "ticker", "symbole", "code") if n in colonnes), None)
            if col is None:
                anomalie("Crible : aucune colonne « symbol » ou « ticker » dans le fichier CSV.")
                return {}
            symboles = [(row.get(col) or "").strip().upper() for row in lecteur]
    except Exception as e:
        anomalie(f"Lecture du fichier Crible impossible ({type(e).__name__}).")
        return {}

    suffixes_europe = (
        ".PA", ".AS", ".BR", ".DE", ".F", ".BE", ".MI", ".MC", ".LS",
        ".HE", ".VI", ".AT", ".IR", ".TL", ".RG", ".VS", ".PR", ".BD",
        ".DU", ".HM", ".MU", ".SG", ".SW", ".OL", ".CO", ".ST", ".WA", ".IS"
    )
    candidats, rejetes = {}, []
    for sym in dict.fromkeys(symboles):
        if not sym:
            continue
        if sym.endswith(suffixes_europe):
            candidats[sym] = {"prix": None, "liquidite": 0}
        else:
            rejetes.append(sym)
    compter("rejet_suffixe", len(rejetes))
    log.info("Crible : %d symboles acceptés, %d ignorés (suffixe non reconnu).",
             len(candidats), len(rejetes))
    return candidats


def agent_actualites():
    if source_candidats() == "yahoo":
        return agent_screener_yahoo()
    candidats = lire_crible()
    if candidats:
        log.info("Agent 1 : %d candidats lus dans %s.", len(candidats), FICHIER_CRIBLE.name)
        return candidats, False
    anomalie(f"{FICHIER_CRIBLE.name} introuvable, vide ou illisible : liste de secours utilisée.")
    return {t: {"prix": None, "liquidite": 0} for t in TICKERS_SECOURS}, True


def agent_filtre(candidats):
    historiques = telecharger_historiques(list(candidats))
    compter("historiques_recus", len(historiques))
    _HISTORIQUES.clear()
    _cache_groupes.clear()
    for tk, hh in historiques.items():
        try:
            _HISTORIQUES[tk] = _serie_naive(hh["Close"].astype(float))
        except Exception:
            continue
    retenus = []
    for ticker, h_full in historiques.items():
        live = len(h_full) > 211 and seance_en_cours(h_full)
        h = h_full.iloc[:-1] if live else h_full
        ana = voyants(h)
        if ana is None:
            compter("rejet_historique_court")
            continue
        ana["strategie"] = "5 voyants"
        if not ana["tous_verts"]:
            sig_exp = signal_explosif(h) if SCANNER_EXPLOSIF else None
            if sig_exp is None or not bool(sig_exp.iloc[-1]):
                compter("rejet_voyants")
                continue
            ana.update({"strategie": "explosif", "signal": sig_exp})
            compter("candidats_explosifs")
        if live:
            if ana["strategie"] == "5 voyants":
                a_live = voyants(h_full)
                confirme = a_live is not None and a_live["tous_verts"]
            else:
                c_fait, c_live = float(h["Close"].iloc[-1]), float(h_full["Close"].iloc[-1])
                confirme = c_live >= 0.98 * c_fait and c_live > float(h_full["Close"].rolling(50).mean().iloc[-1])
            if not confirme:
                compter("rejet_confirmation_live")
                continue
        ana["live"] = live
        prix = round(float(h_full["Close"].iloc[-1]), 3)
        if not (PRIX_MIN <= prix <= PRIX_MAX):
            compter("rejet_prix")
            continue
        valeur_jour = float((h["Close"] * h["Volume"]).rolling(20).mean().iloc[-1])
        if valeur_jour < VALEUR_JOUR_MIN:
            compter("rejet_liquidite")
            continue
        ana["valeur_jour"] = valeur_jour
        if ana["volatilite"] < VOLATILITE_MIN:
            compter("rejet_volatilite")
            continue
        prec = float(h_full["Close"].iloc[-2])
        ana.update({"ticker": ticker, "prix": prix, "var_pct": round((prix / prec - 1) * 100, 2)})
        retenus.append(ana)
        log.info("  -> %s validé (%s%s) ! Prix: %s €", ticker, ana["strategie"],
                 ", confirmé en séance" if live else "", prix)
    compter("passent_filtre_technique", len(retenus))
    return retenus


def plus_et_moins(titre, info, raison, pct, nb_analystes, info_actu, hausse_pct, nb_cas, mode, spread_pct):
    plus, moins = [], []
    raison = raison or ""
    m = re.search(r"F-Score (\d+)/9", raison)
    if "Très solide" in raison and m:
        plus.append(f"Bilan très solide (score de santé financière {m.group(1)}/9)")
    elif "Rentable" in raison:
        plus.append("Entreprise rentable et financièrement saine")
    elif "Acceptable" in raison:
        plus.append("Fondamentaux corrects (ni excellents ni dégradés)")
    elif "Crible" in raison:
        plus.append("Fondamentaux validés par le filtre Crible")
    elif "Données fondamentales indisponibles" in raison:
        plus.append("Analyse technique validée (données fondamentales manquantes sur Yahoo)")

    if pct is not None and nb_analystes >= 2:
        if pct >= 0.5:
            plus.append(f"{pct * 100:.0f} % des analystes recommandent l'achat ({nb_analystes} analystes)")
        else:
            moins.append(f"Seulement {pct * 100:.0f} % d'avis positifs parmi {nb_analystes} analystes")
    elif nb_analystes < 2:
        moins.append("Peu ou pas d'analystes qui suivent le titre")

    if titre.get("strategie") == "explosif":
        plus.append("Cassure récente au-dessus des plus hauts des 20 derniers jours, avec un volume très supérieur à la normale")
    else:
        txt = "Tendance de fond haussière (cours au-dessus de sa moyenne à 200 jours)"
        if titre.get("repli_pct", 0) <= -3:
            txt += f", après un repli de {abs(titre['repli_pct']):.0f} % depuis le plus haut des 20 derniers jours"
        plus.append(txt)
    if info_actu and info_actu["moyen"] > 0.1:
        meilleur = info_actu["titres"][-1]
        plus.append(f"Actualité récente plutôt positive (sentiment {info_actu['moyen']:+.2f})"
                    + (f" : « {str(meilleur[1])[:90]} »" if meilleur[1] else ""))
    if titre.get("valeur_jour", 0) >= 1_000_000:
        plus.append(f"Bonne liquidité (environ {titre['valeur_jour'] / 1e6:.1f} M€ échangés par jour)")

    vol = titre.get("volatilite")
    if vol and vol >= 3:
        moins.append(f"Action très volatile (variation moyenne d'environ {vol:.1f} % par jour) : les écarts jouent dans les deux sens")
    if hausse_pct >= 15:
        moins.append(f"Cible ambitieuse (+{hausse_pct:.0f} %)")
    cap = info.get("marketCap")
    if cap and cap < 500e6:
        moins.append(f"Petite capitalisation (environ {cap / 1e6:.0f} M€) : plus risquée et plus sensible aux annonces")
    if mode != "épisodes" or nb_cas < 10:
        unite = "épisodes" if mode == "épisodes" else "séances testées"
        moins.append(f"Peu de situations passées comparables ({nb_cas} {unite}) : estimation fragile")
    if spread_pct is not None and spread_pct >= 0.4:
        moins.append(f"Écart acheteur/vendeur élevé ({spread_pct:.2f} %)")
    if titre.get("var5_pct", 0) <= -5:
        moins.append(f"Baisse récente de {abs(titre['var5_pct']):.0f} % sur 5 séances")
    return plus[:4], moins[:4]


def formater_duree(seances):
    jours = max(1, round(seances * 7 / 5))
    if jours < 30:
        return f"{jours} jour{'s' if jours > 1 else ''}"
    return f"{max(1, round(jours / 30))} mois"


def construire_mail(r):
    txt_isin = f" ({r['isin']})" if r["isin"] != "Inconnu" else " (ISIN non trouvé)"
    txt_cout = "frais et impôts compris" if TAUX_PRELEVEMENTS > 0 else "frais compris"
    plus = [f"  + {x}" for x in r["plus"]] or ["  (rien de particulier)"]
    moins = [f"  - {x}" for x in r["moins"]] or ["  (rien de particulier)"]
    anomalies = [f"  ! {x}" for x in r["anomalies"]] or ["  Aucune anomalie constatée."]
    sim = r.get("sim")
    if sim:
        sc = sim["scen"]
        lignes_chances = [
            f"CHANCES D'ATTEINDRE LA CIBLE ({r['prix_cible']:.2f} €, +{r['hausse_pct']:.1f} %) : "
            f"environ {sim['p_cible'] * 100:.0f} %",
            f"SCÉNARIOS À {HORIZON_MAX_SEANCES} SÉANCES : prudent {sc['p10']:+.0f} % | "
            f"médian {sc['p50']:+.0f} % | optimiste {sc['p90']:+.0f} %",
            f"Backtest historique : {r['taux_hist']:.0f} % des cas passés atteignent cette cible "
            f"(estimation prudente : {r['borne_basse']:.0f} %)",
        ]
    else:
        lignes_chances = [
            f"CHANCES D'ATTEINDRE LA CIBLE ({r['prix_cible']:.2f} €) : environ {r['taux_hist']:.0f} % "
            f"(estimation prudente : {r['borne_basse']:.0f} %)",
        ]
    lignes = [
        f"{r['nom']}{txt_isin}", "",
        f"ENTRÉE : {r['prix']:.2f} € ({r['quantite']} actions ; ne pas acheter au-dessus de {r['prix_achat_max']:.2f} €)",
        f"SORTIE : {r['prix_cible']:.2f} € (+{r['hausse_pct']:.1f} %) -> gain net estimé "
        f"{r['gain_net_eur']:+.2f} € ({r['gain_net_pct']:+.1f} %), {txt_cout}",
        f"DÉLAI : environ {formater_duree(r['duree_hist'])} (maximum {formater_duree(HORIZON_MAX_SEANCES)})",
        *lignes_chances, "",
        "L'ENTREPRISE", r["description"], "",
        "Les plus :", *plus, "",
        "Les moins :", *moins, "",
        "ANOMALIES / NON TROUVÉ", *anomalies,
    ]
    return "\n".join(lignes)


def agent_analyse_fondamentale(titre, memoire, graine):
    ticker = titre["ticker"]

    # Garde-fou absolu sur le cours et sur le budget par transaction.
    if not titre.get("prix") or titre["prix"] > PRIX_MAX:
        compter("rejet_prix")
        return None
    quantite = quantite_pour(titre["prix"])
    if quantite < 1:
        compter("rejet_budget")
        return None

    if deja_envoye_recemment(ticker, memoire):
        compter("rejet_deja_alerte")
        return None

    prix_min = prix_minimum_pour_objectif_net(titre["prix"])
    hausse_min_pct = (prix_min / titre["prix"] - 1) * 100

    niveau, nb_cas, mode = niveau_probable(titre["h"], titre["signal"])
    log.info("  -> %s backtest %s (%d cas) : hausse probable +%s %% (min requis +%.1f %%)",
             ticker, mode, nb_cas, "n/a" if niveau is None else f"{niveau:.1f}", hausse_min_pct)
    if niveau is None or niveau < hausse_min_pct:
        compter("rejet_backtest")
        return None

    try:
        modele = preparer_modele(ticker, titre["h"])
    except Exception:
        modele = None

    t = yf.Ticker(ticker)
    info = fiche(t)
    evenements = None
    if modele is not None:
        try:
            evenements = evenements_horizon(t, titre["h"]["Close"], titre["prix"], info)
        except Exception:
            evenements = None

    info_actu, msg_actu = analyser_actualites_marketaux(ticker)
    if info_actu and (info_actu["moyen"] <= SEUIL_SENTIMENT_NEGATIF
                      or info_actu["titres"][0][0] <= -0.4):
        compter("rejet_actualites_negatives")
        return None
    if not info_actu and ACTUS_OBLIGATOIRES:
        compter("rejet_actualites")
        return None

    tilt = tilt_actualites(info_actu)
    sim_info = None
    p_cible = None
    if modele is not None:
        cible, sim, p_cible = evaluer_cible(titre, modele, evenements, tilt, prix_min, graine)
        if cible is None:
            compter("rejet_simulation")
            return None
        prix_cible = cible["prix_cible"]
        hausse_pct = cible["hausse_pct"]
        duree_sim = max(1, min(HORIZON_MAX_SEANCES, cible["duree"] or HORIZON_MAX_SEANCES))
        sim_info = {
            "n": sim["n"], "p_cible": cible["p_cible"], "scen": cible["scen"], "tilt": tilt,
        }
    else:
        prix_cible = prix_min
        hausse_pct = hausse_min_pct
        duree_sim = None
        p_cible = None

    evt = evenement_proche(t)
    if evt:
        log.info("  -> %s écarté : %s", ticker, evt)
        compter("rejet_calendrier")
        return None

    if FONDAMENTAL_LOCAL:
        score, raison = calculer_score_local(t, info)
        if score is None:
            log.info("  -> %s : %s (score neutre appliqué)", ticker, raison)
            score, raison = 50, f"Données fondamentales indisponibles ({raison})"
        if score < SCORE_MIN:
            compter("rejet_fondamentaux")
            return None
    else:
        score, raison = 100, "Fondamentaux validés par Crible"

    bid, ask = info.get("bid"), info.get("ask")
    spread_pct = None
    if bid and ask and bid > 0 and ask > 0:
        spread_pct = (ask - bid) / ((ask + bid) / 2) * 100
        if spread_pct > SPREAD_MAX_PCT:
            compter("rejet_spread")
            return None

    nom, isin, pea, source_pea = infos_entreprise(t, info, ticker)
    if pea != "Oui":
        compter("rejet_pea_indetermine")
        return None
    if pea != "Oui":
        compter("rejet_non_pea")
        return None

    pct, nb_analystes = avis_analystes(t)
    if pct is None or nb_analystes < 2:
        txt_analystes = "pas de couverture analyste"
    else:
        txt_analystes = f"{pct * 100:.0f} % d'avis à l'achat ({nb_analystes} analystes)"

    titres_y = actualites_yahoo(t)

    lignes_actus = []
    if info_actu:
        lignes_actus.append(f"Marketaux (7 jours) : sentiment moyen {info_actu['moyen']:+.2f} "
                            f"sur {len(info_actu['titres'])} article(s)")
        lignes_actus += [f"  - [{s:+.1f}] {tt or '(sans titre)'}" for s, tt in info_actu["titres"][:3]]
    else:
        lignes_actus.append(f"Marketaux : aucune actualité exploitable ({msg_actu}).")
    if titres_y:
        lignes_actus += ["Yahoo Finance :"] + [f"  - {tt}" for tt in titres_y]
    fait = "\n".join(lignes_actus)

    quantite = quantite_pour(titre["prix"])
    gain_eur, gain_pct = gain_net_vise(titre["prix"], prix_cible, quantite)
    prix_achat_max = round(titre["prix"] * (1 + ECART_ACHAT_MAX_PCT / 100), 2)
    gain_max_eur, _ = gain_net_vise(prix_achat_max, prix_cible, quantite)

    taux, duree_hist, _, _, borne = historique_cible(titre["h"], hausse_pct, titre["signal"])
    duree = duree_sim if duree_sim else max(1, duree_hist)

    if p_cible is None:
        p_cible = taux if taux else 0.0

    if p_cible < TAUX_SIMULATION_MIN:
        source = "simulation" if sim_info else "backtest (historique court)"
        log.info("  -> %s écarté : probabilité %.0f%% < %.0f%% (source : %s)",
                 ticker, p_cible * 100, TAUX_SIMULATION_MIN * 100, source)
        compter("rejet_probabilite_faible")
        return None

    if borne < TAUX_BORNE_BASSE_MIN:
        log.info("  -> %s écarté : estimation prudente %.0f%% < %.0f%%",
                 ticker, borne * 100, TAUX_BORNE_BASSE_MIN * 100)
        compter("rejet_estimation_prudente")
        return None

    morceaux = [x for x in (info.get("sector"), info.get("industry")) if x]
    if morceaux:
        description = " – ".join(morceaux)
        if info.get("country"):
            description += f" ({info['country']})"
        description += "."
    else:
        description = "Description non disponible."

    plus, moins = plus_et_moins(titre, info, raison, pct, nb_analystes, info_actu,
                                 hausse_pct, nb_cas, mode, spread_pct)

    anomalies = []
    if isin == "Inconnu":
        anomalies.append("ISIN non trouvé : à vérifier avant l'ordre")
    if source_pea in ("isin", "pays"):
        anomalies.append("Éligibilité PEA estimée à partir des données Yahoo (ISIN/pays) : confirmation indispensable dans la fiche valeur Fortuneo avant tout ordre.")
    if not info_actu:
        txt = f"Marketaux : aucune actualité exploitable ({msg_actu.rstrip('.')})"
        if titres_y:
            txt += " ; titres Yahoo récents : " + " | ".join(f"« {tt} »" for tt in titres_y[:2])
        else:
            txt += " ; aucun titre récent sur Yahoo Finance non plus"
        anomalies.append(txt + ". À vérifier avant d'acheter")
    if spread_pct is None:
        anomalies.append("Écart acheteur/vendeur non disponible (à vérifier dans le carnet d'ordres)")
    if mode != "épisodes":
        anomalies.append(f"Historique comparable limité (moins de {MIN_EPISODES} épisodes) : le pourcentage de chances est indicatif")
    if not titre.get("live"):
        anomalies.append("Séance du jour non ouverte ou terminée : le prix d'entrée est la dernière clôture connue")
    if modele is None:
        anomalies.append("Simulation Monte-Carlo indisponible (historique trop court) : seule l'estimation par backtest est fournie")

    return {
        "ticker": ticker, "nom": nom, "isin": isin, "pea": pea, "source_pea": source_pea,
        "prix": titre["prix"], "quantite": quantite,
        "score_fin": score, "raison_fin": raison, "taux_hist": round(taux * 100, 1),
        "duree_hist": duree, "mode_backtest": mode, "prix_cible": prix_cible,
        "hausse_pct": hausse_pct, "gain_net_eur": gain_eur, "gain_net_pct": gain_pct,
        "p_cible": p_cible,
        "strategie": titre.get("strategie", "5 voyants"), "signal_live": titre.get("live", False),
        "prix_achat_max": prix_achat_max, "gain_net_max_eur": gain_max_eur,
        "spread_pct": spread_pct, "episodes": nb_cas, "borne_basse": borne * 100,
        "fait": fait, "analystes": txt_analystes, "sim": sim_info,
        "description": description, "plus": plus, "moins": moins, "anomalies": anomalies,
    }


def score_pepite(r):
    p = r.get("p_cible")
    if p is None:
        p = (r.get("taux_hist") or 0) / 100
    p = min(1.0, max(0.0, float(p or 0)))
    gain = float(r.get("gain_net_eur", 0) or 0)
    perte = float(r.get("perte_potentielle_eur", r.get("cout_total_eur", 0)) or 0)
    esperance = p * gain - (1 - p) * perte
    duree = max(1, int(r.get("duree_hist", 1) or 1))
    return (esperance, p, gain, 1.0 / duree)


def verifier_resultat(r):
    problemes = []
    if not r.get("prix") or r["prix"] <= 0 or r["prix"] > PRIX_MAX:
        problemes.append("prix d'achat invalide")
    if r["prix_cible"] <= (r.get("prix") or 0):
        problemes.append("prix de vente <= prix d'achat")
    if r["isin"] != "Inconnu" and not ISIN_RE.match(r["isin"]):
        problemes.append("ISIN invalide")
    if r["pea"] != "Oui":
        problemes.append("éligibilité PEA non confirmée")
    if r["duree_hist"] is None or r["duree_hist"] > HORIZON_MAX_SEANCES:
        problemes.append("durée estimée invalide")
    return problemes


def envoyer_pepite(r, memoire):
    pb = verifier_resultat(r)
    if pb:
        anomalie(f"Résultat {r['ticker']} bloqué avant envoi : {', '.join(pb)}.")
        return False
    corps = construire_mail(r)
    log.info("Pépite retenue : %s | %s | %s | p_cible=%.0f%% | borne_basse=%.0f%% | gain=%+.2f€",
             r["ticker"], r["raison_fin"], r["analystes"],
             (r.get("p_cible") or 0) * 100, r.get("borne_basse", 0), r["gain_net_eur"])
    
    if not envoyer_notification(corps, sujet="ACHAT Bourse"):
        anomalie("Échec de l'envoi de la notification Telegram pour cette pépite.")
        return False
        
    memoire[r["ticker"]] = maintenant().isoformat()
    memoriser_alerte(r["ticker"])
    try:
        suivi.enregistrer_alerte(
            r["ticker"], r["nom"], r["isin"], r["prix"], r["prix_cible"], r["duree_hist"],
            quantite=r["quantite"], strategie=r["strategie"],
            prix_achat_max=r["prix_achat_max"], horizon=HORIZON_MAX_SEANCES,
        )
    except Exception as e:
        anomalie(f"Suivi : enregistrement impossible ({type(e).__name__}).")
    return True


def resume_entonnoir():
    return " | ".join(f"{k}={v}" for k, v in STATS.items())


def diagnostiquer_entonnoir():
    rejets = {k: v for k, v in STATS.items() if k.startswith("rejet_")}
    if not rejets:
        return "Aucun rejet enregistré."
    top_cle = max(rejets, key=rejets.get)
    return (f"Candidats: {STATS.get('candidats', 0)} -> Tech OK: {STATS.get('passent_filtre_technique', 0)} "
            f"| Principal filtre bloquant : {top_cle} ({rejets[top_cle]} rejets)")


def signaler_au_superviseur(sujet, lignes):
    auj = maintenant().date()
    _anomalies_envoyees.difference_update({k for k in _anomalies_envoyees if k[0] != auj})
    nouvelles = [m for m in dict.fromkeys(lignes) if (auj, m) not in _anomalies_envoyees]
    if not nouvelles:
        return
    corps = ["Anomalies détectées :", ""] + [f"- {m}" for m in nouvelles]
    if STATS:
        corps += ["", "Entonnoir : " + resume_entonnoir(), "Diagnostic : " + diagnostiquer_entonnoir()]
    
    if envoyer_notification("\n".join(corps), sujet=sujet):
        _anomalies_envoyees.update((auj, m) for m in nouvelles)


def agent_superviseur():
    if not MARKETAUX_API_KEY:
        anomalie("Clé Marketaux manquante : les actualités ne sont pas consultées.")
    cands = STATS.get("candidats", 0)
    if cands and STATS.get("historiques_recus", 0) < 0.5 * cands:
        anomalie("Historiques Yahoo incomplets (moins de la moitié reçus).")
    tech = STATS.get("passent_filtre_technique", 0)
    if tech > 5 and STATS.get("mails_envoyes", 0) == 0:
        anomalie(f"{tech} titres ont passé le technique mais 0 notification envoyée : "
                 f"filtres d'analyse peut-être trop stricts.")

    if ANOMALIES:
        signaler_au_superviseur("SUPERVISEUR Bourse — anomalies", ANOMALIES)


def candidats_du_moment():
    if source_candidats() != "yahoo":
        return agent_actualites()[0]
    heure, donnees = _cache_candidats["heure"], _cache_candidats["donnees"]
    if donnees and heure and maintenant() - heure < timedelta(minutes=CACHE_CANDIDATS_MIN):
        log.info("Agent 1 : liste de candidats en cache (%d titres).", len(donnees))
        return donnees
    donnees, secours = agent_actualites()
    if not secours:
        _cache_candidats["heure"], _cache_candidats["donnees"] = maintenant(), donnees
    return donnees


def un_passage():
    STATS.clear()
    ANOMALIES.clear()
    _cache_actus.clear()

    ok, raison = marche_ok()
    log.info("Marché : %s", raison)
    if not ok:
        log.info("Passage annulé (filtre de marché).")
        return

    memoire = lire_memoire()
    candidats = candidats_du_moment()
    compter("candidats", len(candidats))
    retenus = agent_filtre(candidats)

    candidats_valides = []
    for titre in retenus:
        try:
            graine = zlib.crc32(f"{titre['ticker']}-{maintenant().date()}".encode())
            r = agent_analyse_fondamentale(titre, memoire, graine)
            if r:
                candidats_valides.append(r)
        except Exception as e:
            anomalie(f"Erreur d'analyse sur {titre['ticker']} : {type(e).__name__}")

    nb_mails = 0
    if candidats_valides:
        meilleur = max(candidats_valides, key=score_pepite)
        log.info("Meilleur titre : %s (score %s) parmi %d candidats valides.",
                 meilleur["ticker"], score_pepite(meilleur), len(candidats_valides))
        if envoyer_pepite(meilleur, memoire):
            nb_mails = 1
            compter("mails_envoyes", 1)
    else:
        log.info("Aucun titre n'a passé les filtres d'analyse.")

    log.info("Entonnoir : %s", resume_entonnoir())
    log.info("Bilan : %s", diagnostiquer_entonnoir())
    log.info("Passage terminé — %d notification(s) envoyée(s)", nb_mails)
    try:
        suivi.mettre_a_jour()
    except Exception as e:
        anomalie(f"Suivi : mise à jour impossible ({type(e).__name__}).")
    agent_superviseur()


def passage_securise():
    try:
        un_passage()
        return True
    except Exception as e:
        log.exception("Passage en échec")
        signaler_au_superviseur("SUPERVISEUR Bourse — erreur critique",
                                [f"Erreur critique : {type(e).__name__} {str(e)[:200]}"])
        return False


def garde_horaire_ok(forcer=False):
    if forcer or os.getenv("GITHUB_EVENT_NAME", "") != "schedule":
        return True
    n = maintenant()
    if n.weekday() >= 5 or n.hour not in CRENEAUX_HEURES:
        log.info("Hors créneau (%02dh%02d à Paris) : passage ignoré.", n.hour, n.minute)
        return False
    return True


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--une-fois", action="store_true", help="un seul passage puis arrêt")
    p.add_argument("--forcer", action="store_true", help="ignore la garde horaire")
    p.add_argument("--diagnostic", action="store_true", help="vérifie les identifiants")
    p.add_argument("--test-mail", action="store_true", help="envoie une notification de test Telegram")
    p.add_argument("--vider-memoire", action="store_true", help="vide la mémoire anti-spam")
    a = p.parse_args()

    if a.diagnostic:
        log.info("DIAGNOSTIC -> Telegram Bot Token: %s", "OK" if TELEGRAM_BOT_TOKEN else "MANQUANT")
        log.info("DIAGNOSTIC -> Telegram Chat ID: %s", "OK" if TELEGRAM_CHAT_ID else "MANQUANT")
        log.info("DIAGNOSTIC -> Marketaux Key: %s", "OK" if MARKETAUX_API_KEY else "MANQUANT")
        log.info("DIAGNOSTIC -> Source des candidats: %s", source_candidats())
        log.info("DIAGNOSTIC -> Prix maximum strict : %.2f EUR", PRIX_MAX)
        log.info("DIAGNOSTIC -> Pas de coupe par liquidité avant l'entonnoir.")
        if source_candidats() != "yahoo":
            log.info("DIAGNOSTIC -> %s: %s", FICHIER_CRIBLE.name,
                     f"{len(lire_crible())} symboles utilisables" if FICHIER_CRIBLE.exists() else "INTROUVABLE")
        log.info("DIAGNOSTIC -> Mémoire des alertes: %s",
                 "GitHub" if _github_actif() else f"fichier local ({FICHIER_MEMOIRE_LOCAL.name})")
        log.info("DIAGNOSTIC -> Simulation : %d trajectoires sur %d séances.",
                 NB_TRAJECTOIRES, HORIZON_MAX_SEANCES)
        log.info("DIAGNOSTIC -> Objectif net : %.0f %% (frais + impôts compris)", OBJECTIF_NET * 100)
        log.info("DIAGNOSTIC -> Seuil de probabilité : %.0f %% | Seuil estimation prudente : %.0f %%",
                 TAUX_SIMULATION_MIN * 100, TAUX_BORNE_BASSE_MIN * 100)
        return

    if a.test_mail:
        log.info("Envoi d'une notification de test sur Telegram...")
        succes = envoyer_notification("Si tu lis ce message, la configuration Telegram fonctionne parfaitement !", sujet="TEST Bourse")
        if succes:
            log.info("Test réussi.")
        else:
            log.error("Échec du test. Vérifie tes identifiants.")
        return
        
    if a.vider_memoire:
        vider_memoire()
        return

    if a.une_fois:
        if not garde_horaire_ok(a.forcer):
            sys.exit(0)
        sys.exit(0 if passage_securise() else 1)

    try:
        while True:
            debut = time.time()
            n = maintenant()
            if n.weekday() < 5 and FENETRE_DEBUT <= (n.hour, n.minute) <= FENETRE_FIN:
                passage_securise()
            else:
                log.info("Hors horaires de bourse : en attente.")
            time.sleep(max(0, FREQUENCE_MINUTES * 60 - (time.time() - debut)))
    except KeyboardInterrupt:
        log.info("Arrêt demandé par l'utilisateur.")
        sys.exit(0)


if __name__ == "__main__":
    main()
