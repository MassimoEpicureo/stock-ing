# Stock-Ing

Screener « qualité & prix » du marché américain (NYSE + Nasdaq, capitalisation ≥ 2 Md$), sans clé API.

## Fonctionnement

| Élément | Rôle |
|---|---|
| `criteria.json` | **Source unique** des critères (seuils, libellés Notion). Le modifier change le site et le calcul. |
| `pipeline/build.py` | Calcul quotidien : univers SEC, fondamentaux SEC (10-K / 20-F, `companyfacts.zip`), cours de clôture Nasdaq.com (secours Yahoo, datés par séance), étiquette S&P 500. |
| `pipeline/nyse.py` | Calendrier des séances NYSE (jours fériés compris) : séance attendue, retard en séances. |
| `.github/workflows/donnees.yml` | Tentative à 22h17 UTC du lundi au vendredi, puis rattrapages (01h17, 04h17, 07h17, 10h17 UTC). Chaque tentative s'arrête si la dernière séance close est déjà publiée. Publie `screen.json` sur la branche `data`. |
| `ue.json` | Réglages de l'interface UE : marchés suivis, composition du CAC 40, feuille Google de secours. |
| `pipeline/ue.py` | Calcul UE (Euronext Paris) : liste data.gouv.fr, rapports annuels ESEF complétés par Yahoo Finance. Mêmes formules et seuils que les États-Unis. |
| `.github/workflows/ue.yml` | Se lance à la fin de chaque passage de la tâche américaine. Publie sur la branche `data-ue`. |
| `index.html` | Le site (GitHub Pages) : lit `screen.json` et `criteria.json`. Aucune clé, aucun appel API. |
| `legacy/` | Ancienne version Finnhub, conservée pour référence. |

## Définitions

- **Croissance CA 5 ans** : CA exercice N / CA exercice N-5 − 1.
- **ROCE** : résultat opérationnel / (total actif − passif courant). Pour les déposants IFRS sans résultat opérationnel publié : résultat net + impôt + frais financiers.
- **Dette nette / FCF** : (dette financière − trésorerie et placements CT) / (flux d'exploitation − capex). Hors dettes locatives. Trésorerie nette = 0.
- **Rachats** : baisse annuelle moyenne du nombre d'actions diluées sur 5 ans.
- **PER, P/FCF** : sur le dernier exercice publié (pas sur 12 mois glissants), par action diluée ; divisions d'actions postérieures au 10-K corrigées.
- Donnée manquante = critère **non validé**.

## Données de secours (si Nasdaq.com ne répond pas)

- **Cours** : clôture Yahoo Finance de la séance attendue ; un cours d'une séance antérieure n'est pas utilisé.
- **Capitalisation** : cours × actions publiées à la SEC (page de garde du dernier dépôt si < 200 jours, sinon actions diluées du dernier rapport annuel). Indiquée sur la fiche. Émetteurs étrangers (ADR) et sociétés à plusieurs titres cotés : signalés « à vérifier ».
- **Secteur** : dernier secteur Nasdaq connu, repris avec sa date ; à défaut, code SIC publié par la SEC (6000-6799 = finance, utilisé par le filtre banques / assurances).
- Aucune donnée n'est inventée ni extrapolée : un champ introuvable reste vide et figure dans le journal et dans `meta.json` (`skipped`, `sector_missing`).

## Alertes

Le calcul échoue (les données en ligne ne sont pas remplacées) si, selon `criteria.json` → `data_quality` :
- moins de 90 % de l'univers a un cours de la dernière séance ;
- moins de 95 % des sociétés du fichier précédent ont des comptes SEC lisibles ;
- l'univers baisse de plus de 10 % ou passe sous 800 sociétés.

Une *issue* « alerte-donnees » est alors commentée (notification e-mail GitHub), au plus une fois par jour et par situation. Même chose si les données publiées ont plus de 3 séances NYSE de retard.

Le secret `SEC_USER_AGENT` (nom + e-mail de contact) est exigé par la SEC.

## Limites connues

- Chiffres extraits automatiquement des balises XBRL : à vérifier dans le 10-K avant toute décision.
- Sociétés étrangères en IFRS (20-F) : couverture partielle ; ratios de prix calculés seulement si les comptes sont en USD.
- Banques et assurances : les ratios industriels (current ratio, ROCE) n'ont pas de sens ; filtre d'exclusion disponible sur le site.
