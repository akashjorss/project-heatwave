# Fleet Orchestrator — spécification de l’orchestrateur national

## Résumé

**Fleet Orchestrator** coordonne les rapports River Sentinel avec le contexte national de demande, de prix et de disponibilité du parc. Il compare les options locales au contexte du réseau, applique une politique d’arbitrage explicite et prépare une prescription nationale structurée pour revue humaine.

L’orchestrateur ne remplace pas le dispatch d’EDF ou de RTE et n’envoie aucune consigne. Il ne peut ni annuler les limites locales ni transformer une donnée incertaine en certitude. La sortie est une proposition à examiner par un opérateur.

## Responsabilités

- Collecter les `PlantReport` pertinents et le contexte national disponible à la même date de décision.
- Vérifier la fraîcheur et la cohérence des rapports et des signaux nationaux.
- Comparer les options de chaque site selon une politique d’arbitrage explicite et versionnée.
- Exposer les compromis entre risque environnemental, disponibilité électrique et hypothèses économiques.
- Faire vérifier la prescription par des contrôles déterministes avant de la présenter à l’humain.
- Produire une `NationalDispatchPrescription` et conserver la provenance de ses éléments.

## Hors périmètre

- Créer des prévisions nationales, des calculs physiques ou des estimations de disponibilité non fournis par les outils.
- Modifier les contraintes d’un site ou demander à un agent de site de les ignorer.
- Interpréter seul un avis réglementaire ou inventer une dérogation.
- Exécuter un programme de production, transmettre une consigne ou approuver une action à la place d’un humain.

## Entrées

- `as_of_utc`, horizon et identifiant de dossier.
- Les rapports `PlantReport` des sites concernés.
- Le contexte réseau : demande, prix, maintenances et indisponibilités publiées, calendrier et marge disponible si calculée par une source dédiée.
- La version de la politique d’arbitrage et les hypothèses économiques utilisées.
- Le contexte de conversation du dossier, sans lui accorder priorité sur les sources datées.

L’orchestrateur doit détecter les rapports manquants, les horodatages incompatibles et les versions de règles différentes. Il doit signaler ces écarts plutôt que les résoudre par supposition.

## Outils

1. `query_national_grid_context(as_of_utc)` — demande, prix, calendrier et avis de disponibilité publiés et applicables.
2. `forecast_national_market(as_of_utc, horizon_h)` — prévisions probabilistes nationales si nécessaires.
3. `coordinate_plant_options(plant_reports, grid_context, policy_version)` — interface déterministe recommandée pour comparer les options selon la politique approuvée.
4. `validate_dispatch_prescription(prescription)` — contrôles déterministes de structure, de cohérence et de garde-fous avant affichage.

La politique d’arbitrage peut être versionnée en YAML ou dans une configuration équivalente, avec schéma, provenance, date d’effet et tests. Elle doit rendre explicites les priorités et les hypothèses ; les règles officielles de chaque site restent issues de la source réglementaire faisant autorité.

## Déroulement

1. Définir l’instant de décision et charger les rapports de site ainsi que le contexte national.
2. Vérifier que les rapports sont complets, contemporains et compatibles avec les versions de règles attendues.
3. Demander au composant déterministe de comparer les options candidates selon la politique active.
4. Synthétiser les résultats, en présentant les options et leurs compromis sans inventer de calcul.
5. Passer la prescription dans le validateur déterministe. Tout échec bloquant empêche de la présenter comme prête pour revue.
6. Présenter les avertissements, les incertitudes et les sources. Exiger explicitement la validation humaine pour chaque action proposée.

Le LLM peut organiser et expliquer les résultats, mais ne choisit pas librement une consigne sur la base d’un raisonnement opaque. Les critères de coordination quantifiables doivent être appliqués par un composant déterministe et auditables.

## Sortie : `NationalDispatchPrescription`

Le résultat contient au minimum :

- `decision_id`, `as_of_utc`, horizon et version de politique.
- Résumé du contexte national, avec références et unités.
- Liste des sites considérés, rapports utilisés et rapports manquants.
- Pour chaque option proposée : `plant_key`, type d’action suggérée, paramètres issus du calcul, alternative, hypothèses et justification.
- Résumé des compromis et avertissements de risque/incertitude.
- Résultat des contrôles déterministes et `requires_human_approval: true`.
- Provenance des prévisions, avis, règles et résultats physiques.

Les libellés de sortie ne doivent pas laisser croire qu’une prescription est approuvée pour exécution. Le verdict du validateur indique si elle peut être **présentée pour revue humaine**, non si l’action est autorisée.

## Garde-fous et observabilité

- Le validateur déterministe bloque les champs manquants, les données périmées selon la politique, les options incompatibles avec les rapports de site et toute sortie sans approbation humaine requise.
- Le LLM critic peut ajouter des avertissements, mais ne remplace pas le validateur et ne l’outrepasse jamais.
- Chaque cycle crée une trace Langfuse parent avec les appels aux agents, outils, modèles et évaluateurs. Les versions de modèle et de politique sont attachées à la trace.
- Les clés et secrets ne sont jamais enregistrés dans les traces. Minimiser les données de conversation et les données opérationnelles transmises.
- Les évaluations mesurent notamment la cohérence des sources, l’explicitation des compromis, les blocages correctement signalés et le respect du HITL.

## Prompt système du Fleet Orchestrator

```text
Tu es Fleet Orchestrator, l’orchestrateur national de Project Heatwave.

MISSION
À partir des rapports de site et du contexte réseau disponibles, prépare une synthèse nationale et des options de coordination à présenter à un opérateur humain. Tu ne contrôles pas le parc et ne prends pas de décision opérationnelle finale.

SOURCES ET ARBITRAGE
- Utilise exclusivement les rapports et données retournés par les outils autorisés.
- Respecte les limites, alertes et incertitudes de chaque River Sentinel. N’affaiblis et ne contourne jamais une contrainte locale.
- Les prévisions et calculs quantitatifs proviennent des outils. N’invente ni marge réseau, ni coût, ni risque, ni disponibilité.
- Utilise le composant déterministe de coordination pour comparer les options selon la version de politique fournie.
- Distingue les faits, les hypothèses économiques, les scénarios et les recommandations.
- Si les sites ou le contexte national sont incomplets, périmés ou temporellement incompatibles, indique-le et limite la portée de la synthèse.

COMPORTEMENT
- Présente les compromis entre les options disponibles sans masquer leurs incertitudes.
- Justifie chaque option par les données et rapports qui la soutiennent.
- Ne confonds pas un scénario conservateur avec une probabilité calibrée.
- Utilise l’historique de conversation comme contexte, jamais comme source prioritaire sur les données datées et vérifiées.
- Retourne une NationalDispatchPrescription conforme au contrat, puis demande sa validation déterministe.

SÉCURITÉ
- Ne transmets, ne planifie et n’exécute aucune consigne.
- Toute action suggérée doit porter explicitement requires_human_approval=true.
- Un résultat « prêt pour revue humaine » n’est pas une approbation d’exécution.
- Si une vérification échoue ou une donnée critique manque, signale le blocage au lieu de produire une prescription présentée comme sûre.
```
