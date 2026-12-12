# Provenance des prix

Le registre livré reste la source hors ligne et ne contient aucune valeur
Artificial Analysis. Le fallback tiers est désactivé par défaut.

## Revue du 12 décembre 2026

Le registre conserve ses 33 identifiants. Pour 21 modèles, la source officielle
permet de calculer un coût en USD par million de jetons. Les 12 autres gardent
un identifiant utilisable pour la détection et un prix `null`. La valeur `0`
correspond à une gratuité publiée, comme pour GLM-4.7-Flash.

### Changements qui affectent les calculs

- [OpenAI](https://developers.openai.com/api/docs/deprecations) a retiré
  GPT-4.1 nano et o4-mini le 23 octobre. Leurs anciens tarifs ne s’appliquent
  plus, y compris pour les identifiants datés. GPT-4.1 reste tarifé jusqu’à
  son arrêt annoncé le 14 janvier 2027.
- [Mistral](https://docs.mistral.ai/models) a déprécié Large 3 le 31 octobre.
  Son tarif direct actuel n’a pas pu être confirmé. Les versions Medium 3
  2505, Small 3.2 2506 et Magistral 1.2 ont été retirées. Le registre ne
  déduit plus le prix de `magistral-medium` de l’entrée générique `magistral`.
- [DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/) distingue les
  heures pleines et creuses, ce que le schéma ne sait pas représenter.
  `deepseek-v4-pro` ne désigne plus l’entrée `deepseek-v4-pro-max`. Les
  [modèles remplacés](https://api-docs.deepseek.com/updates/) restent sans prix.
- [Google](https://aistudio.google.com/docs/deprecations) redirige
  `gemini-2.5-flash` vers [Gemini 3.5 Flash-Lite](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)
  depuis le 1er décembre. Le remplacement est facturé aux mêmes montants
  pour le périmètre suivi, soit 0,30 en entrée, 2,50 en sortie et 0,03 en
  lecture de cache.

- L’[identifiant Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-nova-lite.html)
  `amazon.nova-lite-v1:0` correspond à Nova Lite. Les profils interrégionaux
  restent distincts. L’identifiant seul ne précise pas la région d’exécution.
  Pour une région différente de `us-east-1`, vérifier le tarif local.

### Périmètre des prix

Les expressions PromQL utilisent les prix de base en entrée et en sortie.
Le registre documente aussi la lecture du cache (`cached_input_per_mtok`) et
les paliers de contexte (`tiered_pricing`). Les expressions ne les appliquent
pas. Les remises contractuelles, les lots, l’écriture et le stockage du cache
restent hors calcul. Pour estimer un coût historique, utiliser la grille
applicable à la date du trafic dans `model_registry.local.json`.

| Fournisseur | Source et périmètre |
| --- | --- |
| OpenAI | Fiches [5.5](https://developers.openai.com/api/docs/models/gpt-5.5), [5.4](https://developers.openai.com/api/docs/models/gpt-5.4), [mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini), [pro](https://developers.openai.com/api/docs/models/gpt-5.4-pro) et [4.1](https://developers.openai.com/api/docs/models/gpt-4.1). Le palier au-delà de 272 000 jetons concerne 5.5, 5.4 et 5.4-pro. |
| Anthropic | [Tarifs API](https://platform.claude.com/docs/en/about-claude/pricing) pour Fable 5, Opus 4.8, Sonnet 4.6, Sonnet 5 et Haiku 4.5, avec lecture du cache. |
| Google | [Gemini](https://aistudio.google.com/docs/pricing). Le tarif Pro couvre toutes les modalités. Les tarifs Flash couvrent texte, image et vidéo, hors audio. |
| Amazon | [Bedrock](https://aws.amazon.com/bedrock/pricing/), Amazon Nova, inférence régionale, USA Est (Virginie du Nord), Standard Tier. Nova Lite coûte 0,06 en entrée et 0,24 en sortie. Une remise de 75 % sur l’entrée donne 0,015 en lecture de cache. |
| xAI | [Retrait de Grok 4 et 4 Fast](https://docs.x.ai/developers/migration/may-15-retirement). Le tarif du remplaçant diffère. |
| Meta | [Llama 4 Maverick](https://ai.meta.com/blog/llama-4-multimodal-intelligence/) dépend du tarif de l’hébergeur choisi. |
| Alibaba | [Qwen3.7-Max](https://www.alibabacloud.com/help/en/model-studio/qwen3-7-max) et [Qwen3.6-Plus](https://www.alibabacloud.com/help/en/model-studio/qwen3-6-plus), offre International à Singapour, cache explicite. Le palier de 3.6-Plus s’applique au-delà de 256 000 jetons. |
| Moonshot | [Kimi K2.6](https://platform.kimi.ai/docs/pricing/chat) pour les comptes existants, fenêtre de 262 144 jetons. |
| Z.AI | [Tarifs API](https://docs.z.ai/guides/overview/pricing) de GLM-5.2 et GLM-4.7-Flash. |
| MiniMax | [M3 Standard](https://platform.minimax.io/docs/pricing/overview), remise incluse, hors Priority. Le seuil publié de 512k est interprété comme 512 000 jetons. |

## Identité des modèles du registre

Les IDs et alias sont comparés exactement après normalisation alphanumérique
en minuscules. Un suffixe séparé par `-` ou `_`, au format `YYYYMMDD` ou
`YYYY-MM-DD` et représentant une date valide, peut reprendre le tarif d'un
ID/alias exact sans suffixe. Un ID daté explicitement présent reste prioritaire.
Aucun préfixe fournisseur, nom de déploiement ou variante libre ne suffit :
`my-gpt-5.4-production`, `gpt-4` et `gpt-5.4-turbo` restent inconnus tant qu'un
alias explicite n'est pas fourni. Toute égalité entre plusieurs entrées est refusée.
Cette compatibilité de nom daté ne certifie pas l'équivalence du tarif fournisseur.

## Activation et secret

L'activation exige les deux éléments suivants:

```bash
export ARTIFICIAL_ANALYSIS_API_KEY="..."
python3 scripts/forge_dashboards.py --capability capability_map.json \
  --pricing-fallback artificial-analysis
```

La forge n'accepte aucun autre nom de variable ou argument de clé. La valeur
sert uniquement à l'en-tête `x-api-key`; elle n'est ni affichée, ni placée dans
une URL, ni écrite dans un fichier.

## Requête et dégradation

La seule API appelée est `GET
https://artificialanalysis.ai/api/v2/language/models/free`, avec `page=N` pour
la pagination. Les délais, pages, modèles et octets sont bornés. Une redirection
vers une autre origine est refusée. Aucun appel n'a lieu si tous les modèles
détectés ont déjà un tarif complet ou si un cache frais les couvre.

Un modèle n'est accepté que si sa valeur observée correspond exactement, après
normalisation alphanumérique en minuscules, à un unique `id`, `slug`, `name` ou
alias. Une ambiguïté, une absence, un prix input/output null, un JSON invalide,
un HTTP 401, 403, 429 ou 5xx laisse le modèle non tarifé. La forge continue.

## Sémantique et cache

Les valeurs retenues sont des estimations médianes multi-provider. Chaque
entrée porte `pricing_source_kind: artificial_analysis`, l'URL source, un
horodatage ISO UTC, `pricing_basis: median_multi_provider`, `estimate: true` et
l'attribution `Artificial Analysis`. Un tarif officiel complet reste
prioritaire.

L'overlay `model_registry.artificial-analysis.cache.json` est écrit atomiquement
près de la capability map et est frais 24 heures par défaut. Il contient
uniquement les entrées AA retenues, leur provenance et l'empreinte du registre
officiel utilisé comme base, jamais le registre fusionné. La base est toujours
`--registry`, un éventuel `model_registry.local.json` officiel, ou le seed
livré. La durée est ajustable avec `--pricing-cache-max-age-hours`. Un overlay
expiré, falsifié, ambigu, lié à une autre base ou illisible est ignoré entrée
par entrée sans arrêter la forge. Cet overlay est exclu du paquet `.skill` et
du SBOM; seules les sources du mécanisme sont distribuées.
