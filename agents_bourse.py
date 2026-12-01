#!/usr/bin/env python3
"""
Agents IA pour la bourse - Chasseur de Pépites (Europe, EUR)

  python agents_bourse.py --diagnostic   vérifie les identifiants
  python agents_bourse.py --test-mail    envoie un mail de test
  python agents_bourse.py --une-fois     un passage
  python agents_bourse.py --forcer       ignore la garde horaire
  python agents_bourse.py                boucle locale
"""
import argparse, base64, csv, json, logging, math, os, re, smtplib, sys, time, warnings, zlib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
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


GMAIL_USER = os.getenv("GMAIL_USER")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")
DEST_EMAIL = os.getenv("DEST_EMAIL") or GMAIL_USER
MARKETAUX_API_KEY = os.getenv("MARKETAUX_API_KEY")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY")


def _headers():
    return {
        "Authorization": f"Bearer {os.getenv('GITHUB_TOKEN', '')}",
        "Accept": "application/vnd.github+json",
    }


# --- Critères principaux
PRIX_MAX = 250.0
PRIX_MIN = 1.0
SCORE_MIN = int(os.getenv("SCORE_MIN", "45"))              # 45 = accepte F-Score>=4 + Z''>0
FORMULE = (os.getenv("FORMULE_FORTUNEO") or "starter").lower()
BUDGET_PAR_TRADE = float(os.getenv("BUDGET_PAR_TRADE", "250"))
OBJECTIF_NET = float(os.getenv("OBJECTIF_NET", "0.10"))    # +10 % net de frais et impôts PEA
TAUX_PRELEVEMENTS = float(os.getenv("TAUX_PRELEVEMENTS", "0.172"))
HORIZON_MAX_SEANCES = int(os.getenv("HORIZON_SEANCES", "30"))
TAUX_REUSSITE_MIN = float(os.getenv("TAUX_REUSSITE_MIN", "0.40"))
VOLATILITE_MIN = float(os.getenv("VOLATILITE_MIN", "1.0"))
EVENEMENT_JOURS = int(os.getenv("EVENEMENT_JOURS", "3"))

# --- Simulation Monte-Carlo
NB_TRAJECTOIRES = int(os.getenv("NB_TRAJECTOIRES", "3000"))
NB_PAIRS = int(os.getenv("NB_PAIRS", "10"))
TILT_ACTUALITES_PCT = float(os.getenv("TILT_ACTUALITES_PCT", "3"))
TAUX_SIMULATION_MIN = float(os.getenv("TAUX_SIMULATION_MIN", "0.60"))  # 60 % conservé
SIM_HISTORIQUE_SEANCES = 500
SIM_BLOC = 5

# --- Recherche
MAX_DOSSIERS = int(os.getenv("MAX_DOSSIERS", "6000"))
TAILLE_LOT_TELECHARGEMENT = int(os.getenv("TAILLE_LOT_TELECHARGEMENT", "100"))
TOTAL_MAX_TITRES_CIBLE = int(os.getenv("TOTAL_MAX_TITRES_CIBLE", "100"))
VOLUME_MIN_SCREENER = int(os.getenv("VOLUME_MIN_SCREENER", "30000"))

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
SOURCE_CANDIDATS = (os.getenv("SOURCE_CANDIDATS") or "auto").lower()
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
ANALYSTES_STRICT = env_bool("ANALYSTES_STRICT", False)  # conservé par compat, ignoré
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

PLACES = [
    ("PAR", "France"), ("GER", "Allemagne"), ("AMS", "Pays-Bas"), ("BRU", "Belgique"),
    ("MIL", "Italie"), ("MCE", "Espagne"), ("LIS", "Portugal"), ("HEL", "Finlande"),
    ("VIE", "Autriche"), ("ATH", "Grèce"), ("ISE", "Irlande"),
    ("TAL", "Estonie"), ("RIS", "Lettonie"), ("LIT", "Lituanie"),
]
SUFFIXES = (
    ".PA", ".AS", ".BR", ".DE", ".MI", ".MC", ".LS", ".HE", ".VI", ".AT",
    ".IR", ".TL", ".RG", ".VS",
)

TRANCHES_PRIX = [
    (1.0, 5.0), (5.0, 15.0), (15.0, 40.0),
    (40.0, 80.0), (80.0, 150.0), (150.0, 250.0),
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


# ----------------------------------------------------------------- MAIL
def _envoyer_une_fois(m, methode):
    if methode == "ssl":
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            s.send_message(m)
    else:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
            s.ehlo(); s.starttls(); s.ehlo()
            s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            s.send_message(m)


def envoyer_mail(sujet, corps):
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            f"Identifiants manquants (User: {bool(GMAIL_USER)}, Pwd: {bool(GMAIL_APP_PASSWORD)})"
        )
    if not DEST_EMAIL:
        raise RuntimeError("Aucune adresse de destination (DEST_EMAIL ou GMAIL_USER).")
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = sujet, GMAIL_USER, DEST_EMAIL
    m.set_content(corps)

    derniere = None
    for essai, methode in enumerate(("ssl", "starttls", "ssl", "starttls")):
        try:
            _envoyer_une_fois(m, methode)
            log.info("Mail envoyé (%s, essai %d) : %s", methode, essai + 1, sujet)
            return
        except smtplib.SMTPAuthenticationError:
            raise
        except (smtplib.SMTPException, OSError) as e:
            derniere = e
            log.warning("Envoi raté (%s, essai %d/4) : %s", methode, essai + 1, type(e).__name__)
            time.sleep(5 * (essai + 1))
    raise derniere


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
    return max(1, int(BUDGET_PAR_TRADE // prix))


def prix_minimum_pour_objectif_net(prix_achat):
    """Prix de sortie minimum pour atteindre OBJECTIF_NET net (frais achat + frais vente + impôts PEA)."""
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
            if bool(signal.iloc[i]):
                if i - dernier > GAP_EPISODE:
                    debuts.append(i)
                dernier = i
        if len(debuts) >= MIN_EPISODES:
            return debuts, "épisodes"
    return list(range(n)), "global"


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
           