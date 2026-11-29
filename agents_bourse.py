#!/usr/bin/env python3
"""
Agents IA pour la bourse - Chasseur de Pépites (Europe, EUR) - VERSION COMPLÈTE CALIBRÉE (révisée).

  python agents_bourse.py --diagnostic   vérifie les identifiants
  python agents_bourse.py --test-mail    envoie un mail de test
  python agents_bourse.py --une-fois     un passage (sur GitHub Actions « schedule » : seulement aux créneaux CRENEAUX_HEURES)
  python agents_bourse.py --forcer       ignore la garde horaire
  python agents_bourse.py                boucle locale (toutes les FREQUENCE_MINUTES, heures de bourse)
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
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# Modèles essayés dans l'ordre (le premier qui répond est gardé). Modifiable : GEMINI_MODEL="modele1,modele2"
GEMINI_MODELES = [m.strip() for m in (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite,gemini-3.6-flash,gemini-3.8-flash,gemini-2.5-flash").split(",") if m.strip()]

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.getenv("GITHUB_REPOSITORY")
GITHUB_HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
}

# --- Critères de l'utilisateur
PRIX_MAX = float(os.getenv("PRIX_MAX", "250"))                           # prix maximal d'une action (budget : 250 € par achat ; au-dessus de 125 €, une seule action)
PRIX_MIN = 1.0
SCORE_MIN = 65
FORMULE = (os.getenv("FORMULE_FORTUNEO") or "starter").lower()
BUDGET_PAR_TRADE = float(os.getenv("BUDGET_PAR_TRADE", "250"))
OBJECTIF_NET = float(os.getenv("OBJECTIF_NET", "0.06"))           # +6 % net de frais et de prélèvements
TAUX_PRELEVEMENTS = float(os.getenv("TAUX_PRELEVEMENTS", "0.172"))
HORIZON_MAX_SEANCES = int(os.getenv("HORIZON_SEANCES", "40"))        # durée maximale visée, en séances de bourse (40 séances = environ 56 jours)
TAUX_REUSSITE_MIN = float(os.getenv("TAUX_REUSSITE_MIN", "0.45"))        # méthode historique : uniquement en repli si la simulation est impossible
# --- Simulation de trajectoires (critère principal de sélection)
TAUX_SIMULATION_MIN = float(os.getenv("TAUX_SIMULATION_MIN", "0.50"))    # chance minimale d'atteindre le prix de vente minimal (50 % = 1 chance sur 2)
NB_TRAJECTOIRES = int(os.getenv("NB_TRAJECTOIRES", "3000"))              # trajectoires simulées par titre
NB_PAIRS = int(os.getenv("NB_PAIRS", "10"))                              # entreprises de la même place les plus corrélées au titre
TILT_ACTUALITES_PCT = float(os.getenv("TILT_ACTUALITES_PCT", "3"))      # effet maximal des actualités sur l'horizon (en %) : hypothèse bornée, non calibrée
SIM_MARGE_PREFILTRE = float(os.getenv("SIM_MARGE_PREFILTRE", "0.10"))    # pré-filtre hors ligne : seuil abaissé de cette marge avant tout appel à Yahoo
SIM_HISTORIQUE_SEANCES = 500                                             # séances d'historique utilisées (environ 2 ans)
SIM_BLOC = 5                                                             # taille des blocs de jours tirés ensemble (conserve la volatilité qui dure)
VOLATILITE_MIN = 1.5
GAIN_NET_MIN_EUR = float(os.getenv("GAIN_NET_MIN_EUR", "60"))            # gain net minimal (après frais et prélèvements), même en achetant au prix maximum
SEUIL_ANALYSTES = 0.60
MIN_ANALYSTES = 3
EVENEMENT_JOURS = 7

# --- Recherche
# Le passage ne dure qu'environ 2 minutes pour ~750 titres : on élargit la recherche.
# Tout est modifiable depuis le workflow (variables d'environnement) sans toucher au code.
MAX_DOSSIERS = int(os.getenv("MAX_DOSSIERS", "10000"))            # nombre maximal de titres analysés (les plus liquides d'abord)
PAGES_PAR_PLACE = int(os.getenv("PAGES_PAR_PLACE", "15"))         # 15 pages de 100 titres par place boursière
# Seuils de volume moyen 3 mois, du plus strict au plus large : chaque passe ajoute les titres de la tranche suivante.
SEUILS_VOLUME = sorted({int(x) for x in (os.getenv("SEUILS_VOLUME") or "10000,3000,1000,300").split(",") if x.strip()}, reverse=True)
OBJECTIF_TITRES = int(os.getenv("OBJECTIF_TITRES", "6000"))       # objectif affiché dans les logs (la recherche va au-delà si Yahoo le permet)
SEUIL_DECOUPAGE = int(os.getenv("SEUIL_DECOUPAGE", "400"))         # au-delà de ce nombre de résultats, la requête est découpée par secteur
TAILLE_LOT_TELECHARGEMENT = 50
DUREE_MAX_MINUTES = float(os.getenv("DUREE_MAX_MINUTES", "25"))   # garde-fou : arrêt des téléchargements au-delà
DELAI_MEMOIRE_JOURS = 90
FREQUENCE_MINUTES = 120                                           # boucle locale uniquement
FENETRE_DEBUT = (8, 0)
FENETRE_FIN = (17, 30)
CRENEAUX_HEURES = (8, 10, 12, 14, 16)                             # GitHub Actions : heures de Paris des passages
CACHE_CANDIDATS_MIN = 60
CACHE_ACTUS_MIN = 60
SOURCE_CANDIDATS = (os.getenv("SOURCE_CANDIDATS") or "auto").lower()
FICHIER_CRIBLE = Path(os.getenv("FICHIER_CRIBLE") or (DOSSIER / "crible_output.csv"))
FONDAMENTAL_LOCAL = env_bool("FONDAMENTAL_LOCAL", True)
FICHIER_STATUT = DOSSIER / "derniere_execution.json"

# --- Options
ACTUS_OBLIGATOIRES = env_bool("ACTUS_OBLIGATOIRES", False)
SEUIL_SENTIMENT_NEGATIF = -0.10
CIBLE_MAX_PCT = float(os.getenv("CIBLE_MAX_PCT", "0"))                   # plafond de la hausse visée, en % (0 = aucun plafond : la cible suit le backtest)
VALEUR_JOUR_MIN = float(os.getenv("VALEUR_JOUR_MIN", "200000"))
SPREAD_MAX_PCT = float(os.getenv("SPREAD_MAX_PCT", "0.8"))
ECART_ACHAT_MAX_PCT = float(os.getenv("ECART_ACHAT_MAX_PCT", "1.0"))
SCANNER_EXPLOSIF = env_bool("SCANNER_EXPLOSIF", True)
ATR_EXPLOSIF_MIN = float(os.getenv("ATR_EXPLOSIF_MIN", "3.0"))
VOLUME_RATIO_MIN = float(os.getenv("VOLUME_RATIO_MIN", "2.0"))
GAP_EPISODE = 5
MIN_EPISODES = int(os.getenv("MIN_EPISODES", "7"))
FILTRE_ANALYSTES = env_bool("FILTRE_ANALYSTES", False)             # avis des analystes : information seulement (1 = redevient bloquant)
FILTRE_MARCHE = env_bool("FILTRE_MARCHE", False)

MARCHE_INDICE = "^STOXX50E"
CHUTE_MARCHE_MAX_PCT = -3.0
MARKETAUX_MAX_REQUETES = 90
PAYS_ENTITES_EUROPE = {"fr", "de", "nl", "be", "it", "es", "pt", "fi", "at", "gr", "ie", "lu", "se", "dk", "no", "pl", "cz", "hu", "ro", "is"}

PAYS_PEA = {
    "FR", "DE", "NL", "IT", "ES", "BE", "PT", "IE", "LU", "FI", "AT", "GR",
    "SE", "DK", "PL", "CZ", "HU", "RO", "BG", "HR", "SK", "SI", "EE", "LV", "LT",
    "MT", "CY", "NO", "IS", "LI",
}
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
SUFFIXES = (".PA", ".AS", ".BR", ".DE", ".MI", ".MC", ".LS", ".HE", ".VI", ".AT", ".IR", ".TL", ".RG", ".VS",
            ".ST", ".CO", ".OL", ".WA", ".PR", ".BD", ".RO", ".IC")

PLACES = [
    ("PAR", "France"), ("GER", "Allemagne"), ("AMS", "Pays-Bas"), ("BRU", "Belgique"),
    ("MIL", "Italie"), ("MCE", "Espagne"), ("LIS", "Portugal"), ("HEL", "Finlande"),
    ("VIE", "Autriche"), ("ATH", "Grèce"), ("ISE", "Irlande"), ("TAL", "Estonie"),
    ("RIS", "Lettonie"), ("LIT", "Lituanie"),
]
# Places supplémentaires (Nordiques, Europe centrale) : seules les actions cotées EN EUROS y sont retenues.
# Toute action cotée en couronnes, zlotys, forints, etc. est écartée (compteur « rejet_devise »).
PLACES_EUR_SEULEMENT = [
    ("STO", "Suède"), ("CPH", "Danemark"), ("OSL", "Norvège"), ("WSE", "Pologne"),
    ("PRA", "Tchéquie"), ("BUD", "Hongrie"), ("BVB", "Roumanie"), ("ICE", "Islande"),
]
# Secteurs Yahoo servant à découper les requêtes trop grosses (technologie, luxe = « Consumer Cyclical », etc.)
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

# ----------------------------------------------------------------- SUIVI
STATS = {}
ANOMALIES = []
_anomalies_envoyees = set()
_cache_candidats = {"heure": None, "donnees": None}
_debut_passage = {"t": time.time()}


def compter(cle, n=1):
    STATS[cle] = STATS.get(cle, 0) + n


def anomalie(msg):
    log.warning("ANOMALIE : %s", msg)
    ANOMALIES.append(msg)


def duree_depassee():
    return (time.time() - _debut_passage["t"]) > DUREE_MAX_MINUTES * 60


# ----------------------------------------------------------------- MAIL
def _envoyer_une_fois(m, methode):
    """methode : 'ssl' (port 465) ou 'starttls' (port 587)."""
    if methode == "ssl":
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            s.send_message(m)
    else:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            s.send_message(m)


def envoyer_mail(sujet, corps):
    """Envoi avec 4 essais : 465 (SSL) puis 587 (STARTTLS) en alternance, pause croissante entre les essais.
    Corrige les coupures « SMTPServerDisconnected » ponctuelles côté serveur."""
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
            raise                                       # mauvais mot de passe : inutile de réessayer
        except (smtplib.SMTPException, OSError) as e:
            derniere = e
            log.warning("Envoi du mail raté (%s, essai %d/4) : %s", methode, essai + 1, type(e).__name__)
            time.sleep(5 * (essai + 1))
    raise derniere


# ----------------------------------------------------------------- MÉMOIRE DES ALERTES
FICHIER_MEMOIRE_LOCAL = DOSSIER / "memoire_alertes.json"
_MEMOIRE_SESSION = {}


def _github_actif():
    return bool(GITHUB_TOKEN and GITHUB_REPOSITORY)


def _url_memoire():
    return f"https://api.github.com/repos/{GITHUB_REPOSITORY}/contents/memoire_alertes.json"


def _requete_github(methode, url, **kw):
    """Appel GitHub avec 3 essais (erreurs réseau ou serveur)."""
    derniere = None
    for essai in range(3):
        try:
            r = requests.request(methode, url, headers=GITHUB_HEADERS, timeout=20, **kw)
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


def mettre_a_jour_memoire_github(tickers):
    memoire, sha = _lire_memoire_et_sha()
    if memoire is None:
        return
    for t in tickers:
        memoire[t] = maintenant().isoformat()
    memoire = _purger(memoire)
    contenu = base64.b64encode(json.dumps(memoire, indent=1).encode("utf-8")).decode("utf-8")
    payload = {"message": f"Mémoire: {', '.join(tickers)}", "content": contenu}
    if sha:
        payload["sha"] = sha
    try:
        r = _requete_github("PUT", _url_memoire(), json=payload)
        if r.status_code in (200, 201):
            log.info("Mémoire GitHub mise à jour (%s).", ", ".join(tickers))
        else:
            anomalie(f"Écriture de la mémoire GitHub refusée (code {r.status_code}).")
    except Exception as e:
        anomalie(f"Écriture de la mémoire GitHub impossible ({type(e).__name__}).")


def _lire_memoire_locale():
    try:
        if FICHIER_MEMOIRE_LOCAL.exists():
            return json.loads(FICHIER_MEMOIRE_LOCAL.read_text(encoding="utf-8"))
    except Exception as e:
        anomalie(f"Lecture de la mémoire locale impossible ({type(e).__name__}).")
    return {}


def _ecrire_memoire_locale(memoire):
    try:
        FICHIER_MEMOIRE_LOCAL.write_text(json.dumps(memoire, indent=1), encoding="utf-8")
    except Exception as e:
        anomalie(f"Écriture de la mémoire locale impossible ({type(e).__name__}).")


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
        mettre_a_jour_memoire_github([ticker])
    else:
        memoire = _lire_memoire_locale()
        memoire[ticker] = maintenant().isoformat()
        _ecrire_memoire_locale(_purger(memoire))


# ----------------------------------------------------------------- FRAIS & PRIX CIBLE
def frais(montant):
    if FORMULE == "perso":
        return max(float(os.getenv("FRAIS_MIN", "0")), montant * float(os.getenv("FRAIS_POURCENT", "0")) / 100)
    if FORMULE == "starter":
        return montant * 0.0035
    if FORMULE == "trader":
        return 9.50 if montant <= 10000 else montant * 0.0010
    return 4.90 if montant <= 3000 else montant * 0.0015


def quantite_pour(prix):
    return max(1, int(BUDGET_PAR_TRADE // prix))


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


def prix_minimum_pour_gain_net(prix_achat, quantite, gain_net_eur):
    """Prix de vente minimal pour encaisser au moins `gain_net_eur` net des frais (achat et vente) et des prélèvements."""
    valeur_achat = quantite * prix_achat
    cout_total = valeur_achat + frais(valeur_achat)
    a_encaisser = cout_total + gain_net_eur / (1 - TAUX_PRELEVEMENTS)
    p = a_encaisser / quantite
    for _ in range(6):
        p = (a_encaisser + frais(quantite * p)) / quantite
    return math.ceil(p * 100) / 100


# ----------------------------------------------------------------- TECHNIQUE
def seance_en_cours(h):
    """Vrai si la dernière ligne de l'historique est la séance du jour, encore ouverte (donc incomplète)."""
    n = maintenant()
    return n.weekday() < 5 and (9, 0) <= (n.hour, n.minute) < (17, 35) and h.index[-1].date() == n.date()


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
    """Cassure du plus haut des 20 séances précédentes + volume + volatilité + au-dessus de la MM50."""
    c, hi, bas, vol = h["Close"], h["High"], h["Low"], h["Volume"]
    cassure = c > hi.shift(1).rolling(20).max()
    volume = vol >= VOLUME_RATIO_MIN * vol.shift(1).rolling(20).mean()
    tr = pd.concat([hi - bas, (hi - c.shift(1)).abs(), (bas - c.shift(1)).abs()], axis=1).max(axis=1)
    atr_pct = tr.rolling(14).mean() / c * 100
    return (cassure & volume & (atr_pct >= ATR_EXPLOSIF_MIN) & (c > c.rolling(50).mean())).fillna(False)


def indices_cas(h, signal=None):
    """Un seul cas par épisode de signal ; repli sur tous les jours s'il y a moins de MIN_EPISODES épisodes."""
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


def gain_net_vise(prix, prix_cible, q):
    achat, vente = prix * q, prix_cible * q
    cout = achat + frais(achat)
    brut = (vente - frais(vente)) - cout
    net = brut * (1 - TAUX_PRELEVEMENTS) if brut > 0 else brut
    return net, net / cout * 100


def actualites_yahoo(t, n=3, jours=7):
    """Derniers titres Yahoo Finance (moins de `jours` jours) sur l'entreprise."""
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
        if duree_depassee():
            anomalie(f"Durée maximale atteinte ({DUREE_MAX_MINUTES:.0f} min) : {len(resultat)}/{len(tickers)} historiques analysés.")
            break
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
        time.sleep(1)
    return resultat


# ----------------------------------------------------------------- MARCHÉ, CALENDRIER, ANALYSTES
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


_cache_cal = {}


def calendrier_yahoo(t):
    """Calendrier des résultats et dividendes : lu une seule fois par titre, 3 essais en cas d'erreur Yahoo (401, etc.)."""
    cle = getattr(t, "ticker", None) or id(t)
    if cle not in _cache_cal:
        cal = None
        for essai in range(3):
            try:
                cal = t.calendar
            except Exception:
                cal = None
            if isinstance(cal, dict):
                break
            time.sleep(2 * (essai + 1))
        _cache_cal[cle] = cal if isinstance(cal, dict) else None
    return _cache_cal[cle]


def fiche_fiable(t):
    """Fiche entreprise Yahoo avec 3 essais : une fiche vide signale une erreur Yahoo (par exemple 401 « Invalid Crumb »)."""
    for essai in range(3):
        info = fiche(t)
        if info:
            return info
        time.sleep(3 * (essai + 1))
    compter("yahoo_fiche_indisponible")
    return {}


def evenement_proche(t):
    cal = calendrier_yahoo(t)
    if not isinstance(cal, dict):
        return None
    aujourdhui = maintenant().date()
    limite = aujourdhui + timedelta(days=EVENEMENT_JOURS)
    for cle, libelle in (("Earnings Date", "résultats"), ("Ex-Dividend Date", "détachement de dividende")):
        valeurs = cal.get(cle)
        if valeurs is None:
            continue
        if not isinstance(valeurs, (list, tuple)):
            valeurs = [valeurs]
        for v in valeurs:
            d = v.date() if isinstance(v, datetime) else v
            if isinstance(d, date) and aujourdhui <= d <= limite:
                return f"{libelle} le {d}"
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
    if len(dispo) < 6:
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
    """(nom, ISIN ou 'Inconnu', éligibilité PEA, source de l'éligibilité).
    L'ISIN de yfinance est capricieux : 3 essais. S'il reste introuvable, l'éligibilité PEA est déduite du pays de
    l'entreprise (source « pays », à confirmer) au lieu d'écarter le titre."""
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


# ----------------------------------------------------------------- ACTUALITÉS (Marketaux)
_marketaux_jour = {"date": None, "n": 0}
_cache_actus = {}


def _quota_marketaux_restant():
    auj = maintenant().date()
    if _marketaux_jour["date"] != auj:
        _marketaux_jour["date"], _marketaux_jour["n"] = auj, 0
    return MARKETAUX_MAX_REQUETES - _marketaux_jour["n"]


def _entite_correspond(ent, ticker):
    """Symbole exact, ou racine du symbole seulement si l'entité est européenne
    (évite de confondre SW.PA avec « SW » ou AAT.MI avec « AAT », des titres américains)."""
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


# ----------------------------------------------------------------- AGENTS
def _tranches_prix():
    """Tranches de prix : 1-5, 5-15, 15-40, 40-80, 80-125 et 125-250 € ; borne basse incluse, borne haute exclue."""
    bornes = sorted({b for b in (PRIX_MIN, 5.0, 15.0, 40.0, 80.0, 125.0, PRIX_MAX) if PRIX_MIN <= b <= PRIX_MAX})
    return list(zip(bornes[:-1], bornes[1:]))


def _requete_yahoo(exchange, prix_bas, prix_haut, vol_min, vol_max=None, secteur=None):
    criteres = [
        EquityQuery("eq", ["exchange", exchange]),
        EquityQuery("gte", ["intradayprice", prix_bas]),
        EquityQuery("lt", ["intradayprice", prix_haut]),
        EquityQuery("gt", ["avgdailyvol3m", vol_min]),
    ]
    if vol_max is not None:
        criteres.append(EquityQuery("lte", ["avgdailyvol3m", vol_max]))
    if secteur:
        criteres.append(EquityQuery("eq", ["sector", secteur]))
    return EquityQuery("and", criteres)


def _collecter(requete, libelle):
    """Lit toutes les pages d'une requête Yahoo (100 titres par page, 2 essais par page)."""
    quotes_total = []
    for page in range(PAGES_PAR_PLACE):
        res = None
        for essai in range(2):
            try:
                res = yf.screen(requete, size=100, offset=page * 100,
                                sortField="intradaymarketcap", sortAsc=False)
                break
            except Exception as e:
                log.warning("Screener raté (%s, page %d, essai %d) : %s", libelle, page + 1, essai + 1, type(e).__name__)
                time.sleep(3)
        if res is None:
            compter("erreurs_screener")
            break
        quotes = res.get("quotes", []) or []
        quotes_total.extend(quotes)
        if len(quotes) < 100:
            break
        time.sleep(1)
    time.sleep(0.2)
    return quotes_total


def _ajouter(candidats, quotes, rejets, strict=False):
    """Ajoute les titres sans doublon (clé = symbole Yahoo). Seules les places principales en EUR sont acceptées.
    strict=True (places hors zone euro) : la devise de cotation doit être exactement « EUR »."""
    for quote in quotes:
        sym = quote.get("symbol", "")
        if sym in candidats:
            continue
        if quote.get("quoteType") != "EQUITY" or not sym.endswith(SUFFIXES):
            if sym not in rejets:
                rejets.add(sym)
                compter("rejet_suffixe")
            continue
        if quote.get("currency") not in (("EUR",) if strict else (None, "EUR")):
            if sym not in rejets:
                rejets.add(sym)
                compter("rejet_devise")
            continue
        prix = quote.get("regularMarketPrice")
        volume = quote.get("averageDailyVolume3Month") or 0
        candidats[sym] = {"prix": prix, "liquidite": (prix or 0) * volume}


def _balayage_volume(vol_min, vol_max, candidats, rejets):
    """Une passe : chaque place x chaque tranche de prix ; si une requête renvoie trop de résultats,
    elle est découpée par secteur (doublons écartés par _ajouter). Les places hors zone euro ne sont pas
    découpées : seules les rares actions cotées en euros y sont retenues."""
    places = [(c, p, False) for c, p in PLACES] + [(c, p, True) for c, p in PLACES_EUR_SEULEMENT]
    for exchange, pays, strict in places:
        avant = len(candidats)
        for bas, haut in _tranches_prix():
            lib = f"{pays} {bas:g}-{haut:g} EUR"
            quotes = _collecter(_requete_yahoo(exchange, bas, haut, vol_min, vol_max), lib)
            _ajouter(candidats, quotes, rejets, strict)
            if len(quotes) >= SEUIL_DECOUPAGE and not strict:
                log.info("Agent 1 : %s : %d résultats, découpage par secteur.", lib, len(quotes))
                for secteur in SECTEURS_YAHOO:
                    qs = _collecter(_requete_yahoo(exchange, bas, haut, vol_min, vol_max, secteur), f"{lib} {secteur}")
                    _ajouter(candidats, qs, rejets, strict)
                    if len(qs) >= PAGES_PAR_PLACE * 100:
                        compter("segments_satures")
        log.info("Agent 1 : %s%s -> %d nouveaux titres (cumul %d, volume moyen > %d).",
                 pays, " (EUR uniquement)" if strict else "", len(candidats) - avant, len(candidats), vol_min)


def agent_screener_yahoo():
    candidats, rejets = {}, set()
    vol_max = None
    for vol_min in SEUILS_VOLUME:
        _balayage_volume(vol_min, vol_max, candidats, rejets)
        log.info("Agent 1 : après le seuil de volume %d : %d titres uniques.", vol_min, len(candidats))
        vol_max = vol_min
        if len(candidats) >= MAX_DOSSIERS:
            break
    if len(candidats) >= OBJECTIF_TITRES:
        log.info("Agent 1 : objectif de %d titres atteint (%d).", OBJECTIF_TITRES, len(candidats))
    else:
        log.warning("Agent 1 : objectif de %d titres non atteint (%d) : limite des données Yahoo pour ces critères.",
                    OBJECTIF_TITRES, len(candidats))
        compter("objectif_titres_non_atteint")

    if not candidats:
        anomalie("Le screener Yahoo n'a rien renvoyé : utilisation de la liste de secours.")
        return {t: {"prix": None, "liquidite": 0} for t in TICKERS_SECOURS}, True

    tries = sorted(candidats, key=lambda s: candidats[s]["liquidite"], reverse=True)
    garde = {s: candidats[s] for s in tries[:MAX_DOSSIERS]}
    log.info("Agent 1 : %d titres en EUR trouvés, %d conservés.", len(candidats), len(garde))
    return garde, False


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
                dialecte = csv.Sniffer().sniff(echantillon, delimiters=",;\t")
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

    candidats, rejetes = {}, []
    for sym in symboles:
        if not sym:
            continue
        if sym.endswith(SUFFIXES):
            candidats[sym] = {"prix": None, "liquidite": 0}
        else:
            rejetes.append(sym)
    compter("rejet_suffixe", len(rejetes))
    if rejetes:
        log.warning("Crible : %d symboles sans suffixe Yahoo d'une place en EUR (ex. %s).",
                    len(rejetes), ", ".join(rejetes[:3]))
    if len(rejetes) > len(candidats):
        anomalie("Crible : plus de la moitié des symboles n'ont pas de suffixe Yahoo reconnu (ex. GTT au lieu de GTT.PA).")
    return dict(list(candidats.items())[:MAX_DOSSIERS])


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
    """Signaux calculés sur les SÉANCES TERMINÉES. Si la séance du jour est en cours, ils sont aussi confirmés
    sur elle : 5 voyants encore tous verts, ou, pour une cassure, cours qui tient (pas de recul de plus de 2 %
    sur la veille, toujours au-dessus de la MM50). Le prix d'entrée est le cours du moment."""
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


_gemini_modele_ok = {"nom": None}


def decrire_entreprise(nom, info):
    """Description simple (2 phrases en français) à partir du résumé Yahoo, via Gemini.
    Renvoie (texte, None) ou (None, raison de l'échec). La clé passe dans l'en-tête, jamais dans l'adresse."""
    resume = (info.get("longBusinessSummary") or "").strip()
    if not GEMINI_API_KEY:
        return None, "clé Gemini absente"
    if not resume:
        return None, "pas de résumé de l'entreprise chez Yahoo"
    prompt = (
        f"Voici le résumé (en anglais) de l'activité de l'entreprise {nom} :\n{resume[:1500]}\n\n"
        "Écris en français, en 2 phrases simples (45 mots maximum), ce que fait cette entreprise et sur quels marchés. "
        "N'invente rien : utilise uniquement ce résumé. Pas de titre, pas de liste."
    )
    corps = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.2, "maxOutputTokens": 600}}
    modeles = [_gemini_modele_ok["nom"]] if _gemini_modele_ok["nom"] else GEMINI_MODELES
    for modele in modeles:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{modele}:generateContent",
                              headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                              json=corps, timeout=30)
        except requests.RequestException as e:
            return None, f"erreur réseau Gemini ({type(e).__name__})"
        if r.status_code in (400, 404):
            continue                                   # modèle indisponible pour ce projet : on essaie le suivant
        if r.status_code != 200:
            return None, f"Gemini a répondu code {r.status_code}"
        try:
            texte = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if texte:
            _gemini_modele_ok["nom"] = modele
            return texte[:450], None
    return None, "aucun modèle Gemini disponible"


# ----------------------------------------------------------------- SIMULATION DE TRAJECTOIRES
_HISTORIQUES = {}          # cours de clôture de tous les titres téléchargés pendant ce passage (marché et pairs)
_cache_groupes = {}


def _serie_naive(serie):
    """Série indexée par dates sans fuseau horaire (les places européennes sont alignées sur le jour)."""
    idx = pd.DatetimeIndex(serie.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out = serie.copy()
    out.index = idx.normalize()
    return out[~out.index.duplicated(keep="last")]


def _groupe_marche(ticker):
    """Rendements logarithmiques quotidiens (dates x titres) des titres de la même place, sur environ 2 ans."""
    suf = "." + ticker.split(".")[-1] if "." in ticker else ""
    if suf not in _cache_groupes:
        series = {t: c for t, c in _HISTORIQUES.items() if suf and t.endswith(suf)}
        place = suf
        if len(series) < 20:
            series, place = dict(_HISTORIQUES), "toutes places"
        R = pd.DataFrame({t: np.log(c) for t, c in series.items()}).diff()
        R = R.replace([np.inf, -np.inf], np.nan).tail(SIM_HISTORIQUE_SEANCES)
        R = R.loc[:, R.notna().mean() >= 0.8]
        R = R.where(R.abs() < 0.7)          # écarte les erreurs de données des pairs (> +100 % ou < -50 % en une séance)
        _cache_groupes[suf] = (R, place)
    return _cache_groupes[suf]


def _echelle(x):
    """Régime de volatilité actuel : volatilité des 60 dernières séances / volatilité de la période (bornée à 0,7 - 1,6)."""
    if len(x) < 120:
        return 1.0
    sd, sr = float(np.std(x, ddof=1)), float(np.std(x[-60:], ddof=1))
    return float(np.clip(sr / sd, 0.7, 1.6)) if sd > 0 else 1.0


def preparer_modele(ticker, h):
    """Décompose les rendements du titre en : marché de sa place + pairs les plus corrélés + part propre.
    Renvoie None si les données sont insuffisantes."""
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
        pres = p - phi * m                  # part des pairs non expliquée par le marché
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
        "pairs": pairs, "place": place, "n_marche": int(R.shape[1]),
        "extremes": int((np.abs(r_i) > 0.4).sum()),
    }


def _liste(v):
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def evenements_horizon(t, close, prix, info):
    """Événements datés et vérifiables dans l'horizon : résultats (saut tiré des réactions passées) et dividende."""
    ev = {"resultats_jour": None, "sauts": None, "dividende_jour": None, "dividende_pct": 0.0, "notes": []}
    auj = maintenant().date()

    def seance(d):
        if isinstance(d, datetime):
            d = d.date()
        if not isinstance(d, date) or d <= auj:
            return None
        k = int(np.busday_count(auj, d))
        return k if 1 <= k <= HORIZON_MAX_SEANCES else None

    cal = calendrier_yahoo(t)
    if not isinstance(cal, dict):
        return ev
    for d in _liste(cal.get("Earnings Date")):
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
                ts = (ts.tz_localize(None) if ts.tzinfo is None else ts.tz_convert("UTC").tz_localize(None)).normalize()
                if ts >= pd.Timestamp(auj) - pd.Timedelta(days=2):
                    continue
                pos = int(cl.index.searchsorted(ts))
                if 1 <= pos < len(cl) - 1:
                    mouvements.append(max(ret[pos], ret[pos + 1]))
            if len(mouvements) >= 4:
                ev["sauts"] = np.array(mouvements)
                ev["notes"].append(f"résultats attendus dans {ev['resultats_jour']} séances (saut habituel d'environ ±{np.mean(mouvements) * 100:.1f} %)")
        except Exception:
            pass
        if ev["sauts"] is None:
            ev["notes"].append(f"résultats attendus dans {ev['resultats_jour']} séances (réactions passées indisponibles : saut non simulé)")
    for d in _liste(cal.get("Ex-Dividend Date")):
        k = seance(d)
        dv = info.get("lastDividendValue")
        if k and dv and prix > 0 and 0 < dv / prix < 0.25:
            ev["dividende_jour"], ev["dividende_pct"] = k, dv / prix * 100
            ev["notes"].append(f"détachement de dividende dans {k} séances (cours -{dv / prix * 100:.1f} %)")
            break
    return ev


def tilt_actualites(info_actu):
    """Effet borné des actualités sur l'horizon (en %) : hypothèse explicite, non calibrée sur des données historiques."""
    if not info_actu:
        return 0.0
    s, n = info_actu["moyen"], len(info_actu["titres"])
    return TILT_ACTUALITES_PCT * max(-1.0, min(1.0, s / 0.5)) * min(1.0, n / 5)


def simuler(modele, tilt_pct=0.0, evenements=None, n=None, graine=0):
    """Trajectoires futures sur l'horizon, tirées par blocs de jours réels : marché, pairs et part propre restent liés
    comme dans l'historique, avec le régime de volatilité actuel. Aucune tendance n'est supposée (cours neutre),
    sauf l'effet borné des actualités et les événements datés."""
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
    hl = lp + np.log(modele["hc"][idx])             # plus haut de séance = clôture x rapport historique plus haut / clôture
    return {"lp": lp, "hl": hl, "max_exc": np.exp(hl.max(axis=1)) - 1, "fin": np.exp(lp[:, -1]) - 1, "n": n}


def niveau_simule(sim, taux):
    """Hausse (en %) atteinte dans au moins `taux` des trajectoires."""
    return float(np.percentile(sim["max_exc"] * 100, (1 - taux) * 100))


def duree_simulee(sim, hausse_pct):
    """Nombre médian de séances pour atteindre la hausse visée, parmi les trajectoires qui l'atteignent."""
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
        "moyenne_prudente": float(fin[fin <= med].mean()),       # moyenne des 5 déciles les plus bas
    }


def evaluer_cible(titre, modele, evenements, tilt, prix_min, graine, taux=None):
    """Simulation -> cible. Renvoie (None, sim) si la chance d'atteindre le prix minimal est inférieure au seuil."""
    taux = TAUX_SIMULATION_MIN if taux is None else taux
    sim = simuler(modele, tilt, evenements, graine=graine)
    hausse_min = (prix_min / titre["prix"] - 1) * 100
    niveau = niveau_simule(sim, taux)
    if niveau < hausse_min:
        return None, sim
    niveau_cible = math.floor(niveau * 2) / 2
    if CIBLE_MAX_PCT > 0:
        niveau_cible = min(niveau_cible, CIBLE_MAX_PCT)
    prix_cible = max(prix_min, round(titre["prix"] * (1 + niveau_cible / 100), 2))
    hausse = (prix_cible / titre["prix"] - 1) * 100
    return {
        "prix_cible": prix_cible, "hausse_pct": hausse,
        "p_cible": float((sim["max_exc"] * 100 >= hausse).mean()),
        "p_min": float((sim["max_exc"] * 100 >= hausse_min).mean()),
        "duree": duree_simulee(sim, hausse), "scen": scenarios(sim),
    }, sim


def plus_et_moins(titre, info, raison, pct, nb_analystes, info_actu, hausse_pct, nb_cas, mode, spread_pct):
    """Points forts et points faibles de l'action, tirés uniquement des données calculées (rien d'inventé)."""
    plus, moins = [], []
    raison = raison or ""
    m = re.search(r"F-Score (\d+)/9", raison)
    if "Très solide" in raison and m:
        plus.append(f"Bilan très solide (score de santé financière {m.group(1)}/9)")
    elif "Rentable" in raison:
        plus.append("Entreprise rentable et financièrement saine")
    elif "Crible" in raison:
        plus.append("Fondamentaux validés par le filtre Crible")
    if pct is not None and nb_analystes >= MIN_ANALYSTES and pct >= SEUIL_ANALYSTES:
        plus.append(f"{pct * 100:.0f} % des analystes recommandent l'achat ({nb_analystes} analystes)")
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
    if nb_analystes < MIN_ANALYSTES:
        moins.append("Peu ou pas d'analystes qui suivent le titre")
    elif pct is not None and pct < SEUIL_ANALYSTES:
        moins.append(f"Seulement {pct * 100:.0f} % d'avis à l'achat chez les analystes ({nb_analystes} analystes)")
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


def jours_calendaires(seances):
    return max(1, round(seances * 7 / 5))


def construire_mail(r):
    """Mail simple : entreprise, prix et délai, chance, description + plus/moins, anomalies. Rien d'autre."""
    txt_isin = f" ({r['isin']})" if r["isin"] != "Inconnu" else " (ISIN non trouvé)"
    txt_cout = "frais et impôts compris" if TAUX_PRELEVEMENTS > 0 else "frais compris"
    jours, jours_max = jours_calendaires(r["duree_hist"]), jours_calendaires(HORIZON_MAX_SEANCES)
    plus = [f"  + {x}" for x in r["plus"]] or ["  (rien de particulier)"]
    moins = [f"  - {x}" for x in r["moins"]] or ["  (rien de particulier)"]
    anomalies = [f"  ! {x}" for x in r["anomalies"]] or ["  Aucune anomalie constatée."]
    ligne_hist = (f"Pour mémoire, historique de l'action : {r['taux_hist']:.0f} % des cas passés atteignent cette cible "
                  f"(estimation prudente : {r['borne_basse']:.0f} %)")
    sim = r.get("sim")
    if sim:
        sc = sim["scen"]
        lignes_chances = [
            f"CHANCES D'ATTEINDRE {r['prix_cible']:.2f} € : environ {sim['p_cible'] * 100:.0f} % "
            f"(simulation de {sim['n']} trajectoires sur {HORIZON_MAX_SEANCES} séances ; "
            f"{sim['p_min'] * 100:.0f} % d'atteindre le minimum de {GAIN_NET_MIN_EUR:.0f} € nets)",
            f"SCÉNARIOS À {HORIZON_MAX_SEANCES} SÉANCES : prudent (1 cas sur 10) {sc['p10']:+.0f} % | moyenne prudente {sc['moyenne_prudente']:+.0f} % "
            f"| médian {sc['p50']:+.0f} % | optimiste (1 cas sur 10) {sc['p90']:+.0f} %",
            "Déciles du cours (10 à 90 %) : " + " / ".join(f"{x:+.0f}" for x in sc["deciles"]) + " %",
            "Informations prises en compte : " + " ; ".join(sim["infos"]),
            ligne_hist,
        ]
    else:
        lignes_chances = [f"CHANCES D'ATTEINDRE {r['prix_cible']:.2f} € : environ {r['taux_hist']:.0f} % d'après l'historique de l'action "
                          f"(estimation prudente : {r['borne_basse']:.0f} %)"]
    lignes = [
        f"{r['nom']}{txt_isin}", "",
        f"ENTRÉE : {r['prix']:.2f} € ({r['quantite']} actions ; ne pas acheter au-dessus de {r['prix_achat_max']:.2f} €)",
        f"SORTIE : {r['prix_cible']:.2f} € (+{r['hausse_pct']:.1f} %) -> gain net estimé "
        f"{r['gain_net_eur']:+.2f} € ({r['gain_net_pct']:+.1f} %), {txt_cout}",
        f"DÉLAI : environ {jours} jours (maximum {jours_max} jours)",
        *lignes_chances, "",
        "L'ENTREPRISE", r["description"], "",
        "Les plus :", *plus, "",
        "Les moins :", *moins, "",
        "ANOMALIES / NON TROUVÉ", *anomalies,
    ]
    return "\n".join(lignes)


def agent_analyse_fondamentale(titre, memoire):
    ticker = titre["ticker"]

    if ticker in memoire:
        compter("rejet_deja_alerte")
        return None

    quantite = quantite_pour(titre["prix"])
    prix_achat_max = round(titre["prix"] * (1 + ECART_ACHAT_MAX_PCT / 100), 2)
    prix_min = max(prix_minimum_pour_objectif_net(titre["prix"]),
                   prix_minimum_pour_gain_net(prix_achat_max, quantite, GAIN_NET_MIN_EUR))
    hausse_min_pct = (prix_min / titre["prix"] - 1) * 100
    if CIBLE_MAX_PCT > 0 and hausse_min_pct > CIBLE_MAX_PCT:
        compter("rejet_gain_net_inatteignable")
        return None
    graine = zlib.crc32(f"{ticker}-{maintenant().date()}".encode())
    try:
        modele = preparer_modele(ticker, titre["h"])
    except Exception as e:
        log.warning("  -> %s : modèle de simulation impossible (%s)", ticker, type(e).__name__)
        modele = None

    # Pré-filtre HORS LIGNE (aucun appel à Yahoo) : effet maximal favorable des actualités, seuil abaissé de la marge
    # SIM_MARGE_PREFILTRE (les événements datés peuvent encore améliorer la chance). La grande majorité des titres s'arrête ici.
    if modele is not None:
        taux_pre = max(0.05, TAUX_SIMULATION_MIN - SIM_MARGE_PREFILTRE)
        cible_pre, sim_pre = evaluer_cible(titre, modele, None, TILT_ACTUALITES_PCT, prix_min, graine, taux_pre)
        p_pre = float((sim_pre["max_exc"] * 100 >= hausse_min_pct).mean())
        log.info("  -> %s simulation (%d trajectoires, %d séances, %s, %d pairs) : chance d'atteindre +%.1f %% = %.0f %% (seuil %.0f %%, pré-filtre %.0f %%)",
                 ticker, sim_pre["n"], HORIZON_MAX_SEANCES, modele["place"], len(modele["pairs"]), hausse_min_pct,
                 p_pre * 100, TAUX_SIMULATION_MIN * 100, taux_pre * 100)
        if cible_pre is None:
            compter("rejet_simulation")
            return None
    else:
        compter("simulation_indisponible")
        niveau, nb_cas, mode = niveau_probable(titre["h"], titre["signal"])
        log.info("  -> %s simulation impossible : repli sur le backtest %s (%d cas) : hausse probable +%s %% (minimum requis +%.1f %%)",
                 ticker, mode, nb_cas, "n/a" if niveau is None else f"{niveau:.1f}", hausse_min_pct)
        if niveau is None or niveau < hausse_min_pct:
            compter("rejet_backtest")
            return None

    # Titre prometteur : seulement maintenant, lecture des données Yahoo (calendrier, fiche entreprise)
    t = yf.Ticker(ticker)
    evt = evenement_proche(t)
    if evt:
        log.info("  -> %s écarté : %s", ticker, evt)
        compter("rejet_calendrier")
        return None
    info = fiche_fiable(t)
    evenements = None
    if modele is not None:
        try:
            evenements = evenements_horizon(t, titre["h"]["Close"], titre["prix"], info)
        except Exception:
            evenements = None
        cible0, sim0 = evaluer_cible(titre, modele, evenements, TILT_ACTUALITES_PCT, prix_min, graine)
        p0 = float((sim0["max_exc"] * 100 >= hausse_min_pct).mean())
        log.info("  -> %s simulation avec événements datés : chance %.0f %% (seuil %.0f %%)", ticker, p0 * 100, TAUX_SIMULATION_MIN * 100)
        if cible0 is None:
            compter("rejet_simulation")
            return None

    if FONDAMENTAL_LOCAL:
        score, raison = calculer_score_local(t, info)
        if score is None:
            log.info("  -> %s écarté : %s", ticker, raison)
            compter("rejet_fondamentaux_indisponibles")
            return None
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
    if pea == "Inconnu":
        compter("rejet_pea_indetermine")
        return None
    if pea != "Oui":
        compter("rejet_non_pea")
        return None

    # Avis des analystes : information seulement, plus aucun critère bloquant (sauf FILTRE_ANALYSTES=1).
    pct, nb_analystes = avis_analystes(t)
    if pct is None or nb_analystes < MIN_ANALYSTES:
        if FILTRE_ANALYSTES:
            compter("rejet_sans_analystes")
            return None
        txt_analystes = "pas de couverture analyste"
    else:
        if FILTRE_ANALYSTES and pct < SEUIL_ANALYSTES:
            compter("rejet_analystes")
            return None
        txt_analystes = f"{pct * 100:.0f} % d'avis à l'achat ({nb_analystes} analystes)"

    info_actu, msg_actu = analyser_actualites_marketaux(ticker)
    titres_y = actualites_yahoo(t)
    log.info("  -> %s actualités : %s | %d titre(s) Yahoo", ticker, msg_actu, len(titres_y))
    if info_actu and (info_actu["moyen"] <= SEUIL_SENTIMENT_NEGATIF or info_actu["titres"][0][0] <= -0.4):
        compter("rejet_actualites_negatives")
        return None
    if not info_actu and ACTUS_OBLIGATOIRES:
        compter("rejet_actualites")
        return None
    lignes_actus = []
    if info_actu:
        lignes_actus.append(f"Marketaux (7 jours) : sentiment moyen {info_actu['moyen']:+.2f} sur {len(info_actu['titres'])} article(s)")
        lignes_actus += [f"  - [{s:+.1f}] {tt or '(sans titre)'}" for s, tt in info_actu["titres"][:3]]
    else:
        lignes_actus.append(f"Marketaux : aucune actualité exploitable ({msg_actu}). Vérifie les actualités avant d'acheter.")
    if titres_y:
        lignes_actus += ["Yahoo Finance :"] + [f"  - {tt}" for tt in titres_y]
    fait = "\n".join(lignes_actus)

    # Simulation finale : effet réel (borné) des actualités
    sim_info = None
    if modele is not None:
        tilt = tilt_actualites(info_actu)
        cible, sim = evaluer_cible(titre, modele, evenements, tilt, prix_min, graine)
        log.info("  -> %s simulation finale (actualités %+.1f %%) : %s", ticker, tilt,
                 "écarté, chance insuffisante" if cible is None else f"cible +{cible['hausse_pct']:.1f} %, chance {cible['p_cible'] * 100:.0f} %")
        if cible is None:
            compter("rejet_simulation_actualites")
            return None
        prix_cible, hausse_pct = cible["prix_cible"], cible["hausse_pct"]
        duree_sim = max(1, min(HORIZON_MAX_SEANCES, cible["duree"] or HORIZON_MAX_SEANCES))
        infos = [f"marché : {modele['n_marche']} titres ({modele['place']}), bêta {modele['bm']:.2f}, régime de volatilité x{modele['sm']:.2f}",
                 "pairs les plus corrélés : " + ", ".join(modele["pairs"][:5]) if modele["pairs"] else "pairs : non disponibles"]
        if info_actu:
            infos.append(f"actualités : sentiment {info_actu['moyen']:+.2f} sur {len(info_actu['titres'])} article(s), effet {tilt:+.1f} % (hypothèse bornée)")
        else:
            infos.append("actualités : aucune exploitable, effet nul")
        infos += (evenements or {}).get("notes", [])
        sim_info = {"n": sim["n"], "p_cible": cible["p_cible"], "p_min": cible["p_min"], "scen": cible["scen"], "infos": infos,
                    "tilt": tilt, "pairs": modele["pairs"][:5]}
    else:
        niveau = math.floor((min(niveau, CIBLE_MAX_PCT) if CIBLE_MAX_PCT > 0 else niveau) * 2) / 2
        prix_cible = max(prix_min, round(titre["prix"] * (1 + niveau / 100), 2))
        hausse_pct = (prix_cible / titre["prix"] - 1) * 100
        duree_sim = None
    taux, duree_h, nb_cas, mode, borne = historique_cible(titre["h"], hausse_pct, titre["signal"])
    duree = duree_sim if duree_sim else max(1, duree_h)
    gain_eur, gain_pct = gain_net_vise(titre["prix"], prix_cible, quantite)
    prix_achat_max = round(titre["prix"] * (1 + ECART_ACHAT_MAX_PCT / 100), 2)
    gain_max_eur, _ = gain_net_vise(prix_achat_max, prix_cible, quantite)

    description, erreur_desc = decrire_entreprise(nom, info)
    if not description:
        morceaux = [x for x in (info.get("sector"), info.get("industry")) if x]
        description = (" – ".join(morceaux) + (f" ({info['country']})" if info.get("country") else "") + ".") if morceaux else "Description non disponible."
    plus, moins = plus_et_moins(titre, info, raison, pct, nb_analystes, info_actu, hausse_pct, nb_cas, mode, spread_pct)

    anomalies = []
    if isin == "Inconnu":
        anomalies.append("ISIN non trouvé : à vérifier avant l'ordre"
                         + ("; éligibilité PEA déduite du pays de l'entreprise, à confirmer chez Fortuneo" if source_pea == "pays" else ""))
    if not info_actu:
        txt = f"Marketaux : aucune actualité exploitable ({msg_actu.rstrip('.')})"
        txt += (" ; titres Yahoo récents : " + " | ".join(f"« {tt} »" for tt in titres_y[:2])) if titres_y else " ; aucun titre récent sur Yahoo Finance non plus"
        anomalies.append(txt + ". À vérifier avant d'acheter")
    if spread_pct is None:
        anomalies.append("Écart acheteur/vendeur non disponible (à vérifier dans le carnet d'ordres)")
    if not info:
        anomalies.append("Données Yahoo (fiche entreprise, calendrier) indisponibles lors de l'analyse : date des résultats, écart acheteur/vendeur et description non vérifiés, à contrôler avant d'acheter")
    if modele is None:
        anomalies.append("Simulation de trajectoires impossible (données insuffisantes) : sélection par la méthode historique")
    elif sim_info is not None:
        anomalies.append(f"Effet des actualités sur la simulation : hypothèse bornée à ±{TILT_ACTUALITES_PCT:.0f} %, non calibrée sur des données historiques")
        if modele["extremes"]:
            anomalies.append(f"{modele['extremes']} mouvement(s) de plus de 40 % en une séance dans l'historique : erreur de données possible, à vérifier")
    if mode != "épisodes":
        anomalies.append(f"Cas passés comparables limités (moins de {MIN_EPISODES} épisodes) : la ligne « historique » est indicative")
    if not titre.get("live"):
        anomalies.append("Séance du jour non ouverte ou terminée : le prix d'entrée est la dernière clôture connue")
    if erreur_desc:
        anomalies.append(f"Description de l'entreprise simplifiée : {erreur_desc}")

    return {
        "ticker": ticker, "nom": nom, "isin": isin, "pea": pea, "source_pea": source_pea, "prix": titre["prix"],
        "quantite": quantite,
        "score_fin": score, "raison_fin": raison, "taux_hist": round(taux * 100, 1),
        "duree_hist": duree, "mode_backtest": mode, "prix_cible": prix_cible,
        "hausse_pct": hausse_pct, "gain_net_eur": gain_eur, "gain_net_pct": gain_pct,
        "strategie": titre.get("strategie", "5 voyants"), "signal_live": titre.get("live", False),
        "prix_achat_max": prix_achat_max, "gain_net_max_eur": gain_max_eur,
        "spread_pct": spread_pct, "episodes": nb_cas, "borne_basse": borne * 100,
        "fait": fait, "analystes": txt_analystes, "sim": sim_info,
        "description": description, "plus": plus, "moins": moins, "anomalies": anomalies,
    }


def verifier_resultat(r):
    problemes = []
    if not r.get("prix") or r["prix"] <= 0 or r["prix"] > PRIX_MAX:
        problemes.append("prix d'achat invalide")
    if r["prix_cible"] <= (r.get("prix") or 0):
        problemes.append("prix de vente <= prix d'achat")
    if r["isin"] != "Inconnu" and not ISIN_RE.match(r["isin"]):
        problemes.append("ISIN invalide")
    if r["pea"] != "Oui":
        problemes.append("non éligible PEA")
    if not r["duree_hist"] or r["duree_hist"] > HORIZON_MAX_SEANCES:
        problemes.append("durée estimée invalide")
    if r["gain_net_eur"] < GAIN_NET_MIN_EUR - 0.01:
        problemes.append(f"gain net estimé inférieur à {GAIN_NET_MIN_EUR:.0f} €")
    return problemes


def formater_duree(seances):
    jours = max(1, round(seances * 7 / 5))
    if jours < 30:
        return f"{jours} jour{'s' if jours > 1 else ''}"
    return f"{max(1, round(jours / 30))} mois"


def envoyer_pepite(r, memoire):
    pb = verifier_resultat(r)
    if pb:
        anomalie(f"Résultat {r['ticker']} bloqué avant envoi : {', '.join(pb)}.")
        return False
    corps = construire_mail(r)
    log.info("Pépite retenue : %s | %s | %s", r["ticker"], r["raison_fin"], r["analystes"])
    try:
        envoyer_mail("ACHAT Bourse", corps)
    except Exception as e:
        anomalie(f"Envoi du mail impossible : {type(e).__name__}.")
        return False
    memoire[r["ticker"]] = maintenant().isoformat()
    memoriser_alerte(r["ticker"])
    try:
        suivi.enregistrer_alerte(r["ticker"], r["nom"], r["isin"], r["prix"], r["prix_cible"], r["duree_hist"],
                                  quantite=r["quantite"], strategie=r["strategie"],
                                  prix_achat_max=r["prix_achat_max"], horizon=HORIZON_MAX_SEANCES)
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
    top_val = rejets[top_cle]
    total_cands = STATS.get("candidats", 0)
    tech_ok = STATS.get("passent_filtre_technique", 0)
    return f"Candidats: {total_cands} -> Tech OK: {tech_ok} | Principal filtre bloquant : {top_cle} ({top_val} rejets)"


def signaler_au_superviseur(sujet, lignes):
    auj = maintenant().date()
    _anomalies_envoyees.difference_update({k for k in _anomalies_envoyees if k[0] != auj})
    nouvelles = [m for m in dict.fromkeys(lignes) if (auj, m) not in _anomalies_envoyees]
    if not nouvelles:
        return
    corps = ["Anomalies détectées :", ""] + [f"- {m}" for m in nouvelles]
    if STATS:
        corps += ["", "Entonnoir : " + resume_entonnoir(), "Diagnostic : " + diagnostiquer_entonnoir()]
    try:
        envoyer_mail(sujet, "\n".join(corps))
        _anomalies_envoyees.update((auj, m) for m in nouvelles)
    except Exception as e:
        log.error("Mail du superviseur impossible : %s", type(e).__name__)


def agent_superviseur():
    if not MARKETAUX_API_KEY:
        anomalie("Clé Marketaux manquante : les actualités ne sont pas consultées.")
    cands = STATS.get("candidats", 0)
    if cands and STATS.get("historiques_recus", 0) < 0.5 * cands:
        anomalie("Historiques Yahoo incomplets (moins de la moitié reçus).")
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


def ecrire_statut(nb_retenus, nb_mails, statut):
    """Écrit derniere_execution.json : preuve de chaque passage (heure, volumes, anomalies).
    Le workflow le publie avec le reste du site, donc le site est actualisé à chaque lancement."""
    try:
        FICHIER_STATUT.write_text(json.dumps({
            "heure_paris": maintenant().isoformat(timespec="seconds"),
            "statut": statut,
            "candidats": STATS.get("candidats", 0),
            "historiques_recus": STATS.get("historiques_recus", 0),
            "passent_filtre_technique": nb_retenus,
            "mails_envoyes": nb_mails,
            "anomalies": list(dict.fromkeys(ANOMALIES))[:20],
            "duree_secondes": round(time.time() - _debut_passage["t"]),
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.warning("Écriture du statut impossible : %s", type(e).__name__)


def finaliser_passage(nb_retenus, nb_mails, statut):
    """Mise à jour du suivi et du statut, à CHAQUE passage (même sans mail, même passage annulé)."""
    ecrire_statut(nb_retenus, nb_mails, statut)
    try:
        suivi.mettre_a_jour()
    except Exception as e:
        anomalie(f"Suivi : mise à jour impossible ({type(e).__name__}).")


def un_passage():
    STATS.clear()
    ANOMALIES.clear()
    _debut_passage["t"] = time.time()

    ok, raison = marche_ok()
    log.info("Marché : %s", raison)
    if not ok:
        log.info("Passage annulé (filtre de marché).")
        finaliser_passage(0, 0, "annulé : " + raison)
        return

    candidats = candidats_du_moment()
    compter("candidats", len(candidats))
    retenus = agent_filtre(candidats)
    memoire = lire_memoire()

    nb_mails = 0
    for titre in retenus:
        try:
            r = agent_analyse_fondamentale(titre, memoire)
            if r and envoyer_pepite(r, memoire):
                nb_mails += 1
        except Exception as e:
            anomalie(f"Erreur d'analyse sur {titre['ticker']} : {type(e).__name__}")

    log.info("Entonnoir : %s", resume_entonnoir())
    log.info("Bilan Entonnoir : %s", diagnostiquer_entonnoir())
    log.info("Passage terminé — %d mail(s) envoyé(s)", nb_mails)
    finaliser_passage(len(retenus), nb_mails, "terminé")
    agent_superviseur()


def passage_securise():
    try:
        un_passage()
        return True
    except Exception as e:
        log.exception("Passage en échec")
        ecrire_statut(0, 0, f"erreur : {type(e).__name__}")
        signaler_au_superviseur("SUPERVISEUR Bourse — erreur critique",
                                [f"Erreur critique : {type(e).__name__} {str(e)[:200]}"])
        return False


def garde_horaire_ok(forcer=False):
    """Sur GitHub Actions, seul un déclenchement automatique (« schedule ») est limité aux créneaux
    CRENEAUX_HEURES (heure de Paris, jours ouvrés). Un lancement manuel ou local n'est jamais bloqué."""
    if forcer or os.getenv("GITHUB_EVENT_NAME", "") != "schedule":
        return True
    n = maintenant()
    if n.weekday() >= 5 or n.hour not in CRENEAUX_HEURES:
        log.info("Hors créneau (%02dh%02d à Paris) : passage ignoré.", n.hour, n.minute)
        return False
    return True


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--test", action="store_true", help="un passage (peut envoyer un vrai mail)")
    p.add_argument("--une-fois", action="store_true", help="un seul passage puis arrêt")
    p.add_argument("--forcer", action="store_true", help="ignore la garde horaire")
    p.add_argument("--diagnostic", action="store_true", help="vérifie les identifiants")
    p.add_argument("--test-mail", action="store_true", help="envoie un mail de test")
    a = p.parse_args()

    if a.diagnostic:
        log.info("DIAGNOSTIC -> Gmail User: %s", "OK" if GMAIL_USER else "MANQUANT")
        log.info("DIAGNOSTIC -> Gmail Pwd: %s", "OK" if GMAIL_APP_PASSWORD else "MANQUANT")
        log.info("DIAGNOSTIC -> Destinataire: %s", "OK" if DEST_EMAIL else "MANQUANT")
        log.info("DIAGNOSTIC -> Marketaux Key: %s", "OK" if MARKETAUX_API_KEY else "MANQUANT")
        log.info("DIAGNOSTIC -> Source des candidats: %s", source_candidats())
        if source_candidats() != "yahoo":
            log.info("DIAGNOSTIC -> %s: %s", FICHIER_CRIBLE.name,
                     f"{len(lire_crible())} symboles utilisables" if FICHIER_CRIBLE.exists() else "INTROUVABLE")
        log.info("DIAGNOSTIC -> Mémoire des alertes: %s",
                 "GitHub" if _github_actif() else f"fichier local ({FICHIER_MEMOIRE_LOCAL.name})")
        return

    if a.test_mail:
        envoyer_mail("TEST Bourse", "Si tu lis ce message, l'envoi de mail fonctionne.")
        return

    if a.test or a.une_fois:
        if not garde_horaire_ok(a.forcer):
            sys.exit(0)
        sys.exit(0 if passage_securise() else 1)

    while True:
        debut = time.time()
        n = maintenant()
        if n.weekday() < 5 and FENETRE_DEBUT <= (n.hour, n.minute) <= FENETRE_FIN:
            passage_securise()
        else:
            log.info("Hors horaires de bourse : en attente.")
        time.sleep(max(0, FREQUENCE_MINUTES * 60 - (time.time() - debut)))


if __name__ == "__main__":
    main()
