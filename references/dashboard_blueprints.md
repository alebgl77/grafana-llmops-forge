# Blueprints : spécification panel par panel

Ce document décrit l'intention de chaque dashboard généré par la forge et les
**panels optionnels** à ajouter à la main (via le code de la forge, jamais en
édition directe, le prochain run écraserait). Public : Claude au moment
d'étendre, ou un humain qui audite.

Rappel layout : grille 24 colonnes ; stats 6×5 en tête, timeseries 12×8,
tableaux/texte 12–24 de large. Chaque dashboard porte le tag `llmops-forge`.

---

## 1. `finops` : AI · Executive FinOps & Coûts

**Question à laquelle il répond** : « Combien l'IA nous coûte, où, et est-ce
que ça dérive ? » Public : DSI / FinOps / CFO.

Générés : dépense période, rythme/jour, coût moyen/requête, tokens/s,
dépense par origine du fournisseur (🇪🇺/🇺🇸/🌏, stacked), dépense par équipe (litellm) ou
tokens input par modèle (otel), tokens output par modèle, top modèles,
liste des modèles hors registre.

Extensions utiles :
- **Cache savings** : `(rate(tokens_cached) × (prix_input − prix_cache))` :
  chiffrer ce que le prompt caching économise réellement.
- **Coût par feature produit** : si un label `app`/`feature` existe, dupliquer
  le panel « par équipe » avec ce label ; c'est le panel qui déclenche les
  arbitrages produit.
- **Budget burn-down** : stat `budget_mensuel − sum(increase(spend[30d]))`
  (budget en constante dans l'expression).
- **Prix par paliers** : pour les modèles `tiered_pricing` (ex. Gemini 3.1 Pro
  au-delà de 200K tokens de contexte), le coût composé est une estimation
  basse ; le noter dans la description du panel.

## 2. `gateway` : AI · Gateway Operations

**Question** : « Le service LLM tient-il ses SLO maintenant ? » Public : SRE/on-call.

Générés : disponibilité, req/s, latence p95, TTFT p95, req/s par modèle,
p50/p95/p99, erreurs par type, quota restant par provider (litellm) ou req/s
par provider. Variable `$model` (multi-select) sur les panels compatibles.

Extensions : burn-rate multi-fenêtres (5m/1h) pour l'erreur ; heatmap de
latence (`panel heatmap` sur les buckets) ; comparaison provider A/B après
bascule de routage ; annotations de déploiement.

## 3. `agents` : AI · Agents & RAG

**Question** : « Que font nos agents, où échouent-ils, que coûtent-ils ? »

Générés : invocations/s, appels d'outils/s, durée agent p95, erreurs outils/s,
mix d'opérations (chat/embeddings/invoke_agent/execute_tool), appels par outil,
tokens par agent, latence embeddings p95, panel traces TraceQL (si Tempo).

Extensions : profondeur moyenne de workflow (spans/trace via métriques Tempo si
`metrics-generator` activé) ; taux de tool-calls en échec par outil ; coût par
agent (composer le coût registre filtré `gen_ai_agent_name`) ; MCP :
`mcp_method_name` si vos serveurs MCP sont instrumentés.

## 4. `adoption` : AI · Adoption interne

**Question** : « Qui a réellement adopté quoi ? » Public : DSI / transformation.

Les compteurs d’entités et de modèles actifs exigent du trafic dans la dernière
heure et un libellé renseigné. Le graphique par modèle affiche des requêtes
par seconde. Le tableau classe les principaux consommateurs de tokens.

Les nouveaux adoptants sont les entités actives sur sept jours sans activité
observée les sept jours précédents, retours inclus. Si A et B utilisaient le
service et que B et C l’utilisent désormais, C compte pour une arrivée. Le
départ de A ne la compense pas. Sans compteur exploitable sur l’une des deux
périodes, le résultat reste absent. Une collecte partielle peut surestimer
les arrivées.

Extensions : rétention d'usage (entités actives semaine N ET N-1) ; part des
modèles dont le fournisseur est marqué EU dans le registre (origine, pas lieu de traitement) ; heures de pointe
(heatmap jour×heure via `hour()`/`day_of_week()`).

## 5. `inference` : AI · Inference self-hosted

**Question** : « Nos GPU tiennent-ils la charge, et à quel coût vs API ? »

Générés : TTFT/TPOT p95, waiting, KV cache max, latence E2E p50/95/99,
tokens/s prompt vs génération, running/waiting, préemptions/s, GPU util,
VRAM, tableau benchmark coûts API (registre).

Extensions : coût interne $/1M tokens (formule dans query_library §3) à mettre
en regard du tableau API ; c'est l'argument build-vs-buy chiffré ; débit par
réplique (`by(instance)`) ; corrélation TTFT ↔ GPU_UTIL (panel 2 axes).

## 6. `quality` : AI · Quality & Evaluations

**Question** : « La qualité mesurée reste-t-elle acceptable quand le modèle ou les usages changent ? »

Généré si le dialecte `evals` est détecté. Les histogrammes produisent une médiane
et un décile bas (p10) ; les scores simples produisent une moyenne non pondérée
des séries et un minimum, jamais de faux quantiles. Selon les signaux : blocs
de garde-fous, p50 par modèle, volume d'évaluations et limites d'interprétation.
La baisse du volume peut rendre les scores obsolètes. Une bonne note ne prouve
ni la couverture de l'évaluateur ni la conformité du système.

## 7. `governance` : AI · Governance & Compliance Evidence

**Question** : « Que montre-t-on à un auditeur / au comité risques ? »

Générés : repères réglementaires datés (vérifier les sources officielles avant usage),
trafic par origine du fournisseur, preuve de journalisation (Loki),
inventaire des modèles observés (origine fournisseur/licence/GPAI), inventaire séparé des lieux de déploiement déclarés, liste d'alertes actives
(veille incidents Art. 73).

Extensions : compteur de décisions sous supervision humaine (si loggé, Art. 14) ;
taux de disclosure chatbot (Art. 50§1, si vos apps émettent un compteur) ;
annotation Grafana à chaque échéance réglementaire ; export PDF programmé
(Enterprise/Cloud : reporting) vers le comité conformité.

Toujours rappeler : support d'aide, **pas un avis juridique**.

La région du registre décrit l'origine du fournisseur, jamais le lieu effectif de traitement ou de stockage. Le panneau de déploiement reste distinct de l'inventaire modèles : sans `--deployment-inventory FILE`, lieux inconnus ; avec l'inventaire JSON local version 1, lieux déclarés et références de pièces en texte seulement. Un modèle présent dans la capability map ne vérifie ni endpoint ni localisation. Même datasource/modèle peut avoir plusieurs déploiements. Validation avant tout effet externe, puis affichage limité à la datasource sélectionnée. Maximum 1 Mio / 500 déclarations ; aucune donnée réelle d'inventaire dans le paquet.

---

## Conventions transverses

- UID déterministes (`det_uid`) : relancer la forge met à jour sans dupliquer.
- Aucune requête inventée : tout nom de métrique vient de la capability map.
- Panels sans signal → omis (pas de panel vide « décoratif »).
- Descriptions de panels : une phrase d'interprétation (« ≥ 0.90 = préemptions
  imminentes »), pas une paraphrase du titre.
- `time.from = now-24h`, `refresh = 1m` par défaut ; governance supporte
  `now-30d` sans surcoût (peu de séries).
