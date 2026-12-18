> Document historique (13 décembre 2026). Les consignes ci-dessous décrivent l'état de l'époque et peuvent contredire les règles actuelles (ISIN facultatif, découverte unique, retries progressifs) ; les règles en vigueur sont dans AGENTS.md, section 2 bis.

> ⚠️ **[OBSOLÈTE]** La section « Paramètres conservés » ci-dessous contient des
> valeurs qui ne sont PLUS en vigueur : 500 vérifications/run (aujourd'hui
> 2 000/shard), pause Yahoo 5 s (aujourd'hui 2 s), lots de 10 historiques
> (aujourd'hui 25), ISIN obligatoire (aujourd'hui facultatif). Se référer à
> `AGENTS.md` §2 bis et à `GUIDE_COMPLET_DEPOT.md` §3 pour l'état actuel.

Analyse et corrections — runs du 13 décembre 2026
Runs examinés
Run mémoire #38 : https://github.com/charlybtn/Bourse_Pepites/actions/runs/49113492196
Run scanner #78 : https://github.com/charlybtn/Bourse_Pepites/actions/runs/49113556545
Dernier run mémoire ayant publié un artefact, #37 : https://github.com/charlybtn/Bourse_Pepites/actions/runs/49083334038
Causes confirmées
1. Le run mémoire #38 s'arrêtait avant la collecte
L'étape pytest -q .github/workflows/tests échouait : 52 tests réussissaient et un échouait. Le test test_review_verification_promotes_only_when_all_required_data_are_known attendait qu'un titre soit promu à partir d'un objet contenant currentPrice. Or _quote_daily_value_eur() ne reconnaissait pas ce champ et renvoyait None.
Ce défaut ne concernait pas seulement le test : les fondamentaux Yahoo peuvent exposer currentPrice. Les titres concernés restaient donc dans la file de vérification au lieu d'être évalués correctement.
Comme le test est une étape bloquante, aucune collecte Yahoo n'a été exécutée dans le run #38. Aucun manifeste ni artefact n'a été produit.
2. Le run scanner #78 échouait en cherchant un artefact inexistant
Le workflow workflow_run se déclenchait après toute fin du run mémoire, y compris après un échec. Il utilisait directement l'identifiant du run mémoire sans vérifier qu'un artefact avait été publié. Le téléchargement a donc échoué avec Artifact not found.
Le déclenchement automatique reste conservé, mais le run 2 vérifie maintenant la présence de l'artefact du run mémoire exact. Si aucun artefact n'existe, les étapes de téléchargement et de scan sont ignorées proprement. Il ne substitue jamais un ancien artefact à celui du cycle qui vient de se terminer.
3. La file de 19 431 titres avait été perdue dans l'état courant
Le run #37 affichait 19 436 à retenter, mais ces 19 436 éléments mélangeaient les 19 431 titres à vérifier et les 5 reprises d'historiques. Le collecteur ne traitait ensuite que les reprises appartenant déjà à la liste des candidats primaires. Les titres de vérification n'étaient donc pas examinés.
L'état publié après ce run contenait a_verifier: []. La liste exacte de 19 431 symboles existe encore dans l'historique Git du dépôt, notamment dans l'état antérieur au run #37. Le fichier etat_scan_progression.json livré avec cette correction restaure cette liste.
Le code sépare maintenant a_verifier de a_reessayer, charge explicitement les deux files et conserve la file de vérification entre les exécutions. Une file de vérification peut aussi être traitée même si aucun candidat primaire n'est présent.
4. Défaut de chargement dans load_scan_universe()
La version présente sur main utilisait review_queue sans l'initialiser dans cette fonction. Ce défaut pouvait provoquer un NameError lorsque les candidats primaires étaient terminés et qu'il ne restait plus de reprise d'historique.
La variable est maintenant reconstruite depuis state["a_verifier"] avant les conditions qui l'utilisent.
Corrections appliquées
agents_bourse.py : prise en charge de currentPrice et de averageVolume dans l'estimation de la valeur quotidienne ; chargement autonome de a_verifier ; prise en charge d'un univers ne contenant que des titres à vérifier ; journalisation du nombre de titres en attente.
collect_market_data.py : journalisation des titres contrôlés, promus, rejetés et restant à vérifier ; ajout de ces statistiques au manifeste.
.github/workflows/bourse-pepites.yml : vérification de l'artefact du run mémoire déclencheur avant tout téléchargement ; aucun recours silencieux à un ancien artefact ; étapes du scanner conditionnées à la présence de l'artefact.
.github/workflows/tests/test_scanner_static.py : tests de non-régression pour la file autonome, le champ currentPrice et l'absence d'artefact.
etat_scan_progression.json : restauration de la file de 19 431 titres à vérifier. Le fichier garde les candidats et reprises précédemment mémorisés ; le collecteur élimine les candidats actuellement en mémoire poubelle au chargement.
Paramètres conservés
[OBSOLÈTE - voir AGENTS.md §2 bis]
Prix : 1 à 250 €.
Valeur quotidienne minimale : 5 000 €.
Capitalisation minimale : 20 M€.
Spread maximal : 2 %.
Régularité minimale du volume : 90 % sur les 60 séances récentes.
ISIN obligatoire pour la promotion ; ISIN inconnu conservé en vérification. [OBSOLÈTE : ISIN facultatif aujourd'hui]
Un worker, lots de 10 historiques, intervalle Yahoo de 5 secondes. [OBSOLÈTE : 25 tickers et 2s aujourd'hui]
500 vérifications maximum par run mémoire. [OBSOLÈTE : 2000/shard aujourd'hui]
Run mémoire : 170 minutes de collecte, job de 180 minutes. [OBSOLÈTE : 185 min aujourd'hui]
TTL des fondamentaux : 48 heures ; mise à jour incrémentale des historiques après 3 heures.
Run 2 : analyse hors ligne, limite de 300 minutes.
Aucun filtre ATR ni critère du funnel final n'a été assoupli.
Contrôles effectués après correction
Compilation Python des scripts : réussie.
Chargement YAML des deux workflows : réussi.
Suite de tests : 56 réussis avec un module yfinance de test pour activer les tests conditionnels. Les appels réels à Yahoo ne sont pas exécutés par ces tests.
Le run GitHub avec yfinance==0.2.66 reste le contrôle final de l'intégration sur le runner GitHub.
Mise en place
Remplacer les fichiers listés dans NOTES_CORRECTIONS.md.
Remplacer etat_scan_progression.json par le fichier livré : il restaure la file de 19 431 titres.
Lancer Bourse Pepites Memoire avec reset_universe=false.
Vérifier dans le journal la ligne Vérification des titres inconnus et les compteurs du manifeste.
Ne pas lancer de reset lors de cette première reprise : la liste historique est déjà restaurée et les historiques SQLite doivent rester conservés.