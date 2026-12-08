# Notes sur l'API myGES / Kordis

Comportements observés sur l'API réelle, consignés au fil des découvertes. La référence
exhaustive reste la [spécification](../openapi/myges.yaml) ; ce fichier garde le *pourquoi* et
le *quand*.

Dans la spec, chaque opération porte `x-verified` : la date de la dernière vérification
sur l'API réelle, ou `false` pour une route jamais appelée (les écritures).

Chaque entrée est datée. Si un comportement change, ajouter une nouvelle entrée plutôt que
réécrire l'ancienne.

## 2026-10-15 — Exploration initiale

### Authentification

- OAuth 2.0 *implicit grant* détourné : identifiants en Basic Auth sur
  `https://authentication.kordis.fr/oauth/authorize?response_type=token&client_id=skolae-app`,
  réponse `302` vers `comreseaugesskolae:/oauth2redirect#access_token=…`. Le token est dans le
  **fragment** de `Location` ; ne pas suivre la redirection.
- Durée de vie ≈ 6,5 jours (`expires_in` ≈ 560 000 s), **pas de refresh token**.
- Tant qu'un token est actif, une nouvelle authentification renvoie **le même token**, avec un
  `expires_in` réduit : se ré-authentifier ne prolonge rien.
- Identifiants invalides : `401` en HTML, `WWW-Authenticate: Basic`.

### Pare-feu

- `403` (page HTML) pour le User-Agent `python-requests/*`, sur les deux domaines, et pour une
  requête sans User-Agent sur `authentication.kordis.fr`. `curl`, `python-httpx` ou un
  User-Agent explicite passent. Le client envoie `myges-api/<version>`.

### Format des réponses

- Enveloppe commune : `{"response_code": 0, "version": "1", "result": …, "links": []}`.
  `response_code` vaut `1` sur les `400`, et `0` sur les `404`.
- Dates en **millisecondes** epoch.
- `401` de l'API en **XML** (`<InvalidTokenException>`…), autres erreurs en JSON façon Spring
  Boot (`timestamp`, `status`, `error`, `message`, `path`).
- `204` sans corps au lieu d'une liste vide (absences sans absence, année inconnue…).
- HAL incohérent : `links` (tableau) dans les éléments de liste, `_links` (objet) dans les
  ressources unitaires (`application/hal+json`).
- Types instables : `coef`/`ects` sont des nombres dans `/me/{year}/courses` mais des chaînes
  (`"3.0"`, `"N.C."`) dans `/me/{year}/grades`.
- Champs pouvant valoir `null` alors qu'on les voit presque toujours remplis : `rooms`
  (cours à distance), `steps`, `project_files`, `project_group_logs`, `psp_limit_date`. Repérés
  en validant les trois années disponibles (2024 à 2026), pas une seule.
- `groups[].date_presentation` (horaire de soutenance) est l'heure de Paris envoyée comme
  de l'UTC : un passage à 14h00 arrive en `…T14:00Z`. Vérifié le 08/12/2026 contre le planning
  PDF du site et l'emploi du temps (premier groupe à 14h00, début du cours). Les autres
  instants (`psp_limit_date`, cours…) sont de vrais instants UTC. Chaque projet renvoie
  l'horaire de **tous** les groupes : c'est le planning de passage, que le site publie aussi en
  PDF sur `myges.fr/documents/student/project-presentation-view/pdf/{project_id}` (session CAS).
- CORS : l'API renvoie l'origine appelante pour les `GET`, d'où le « Try it out » fonctionnel
  dans la doc Swagger.

### Routes `/me/{x}/…` : année ou matière

Certaines routes prennent une **année** (`/me/2026/grades`), d'autres un **`rc_id`** de matière
(`/me/{rc_id}/files`, `/me/{rc_id}/syllabus`), sous la même forme de chemin. Une mauvaise
valeur ne produit pas d'erreur claire :

- `/me/2026/syllabus` → `200 []` (2026 lu comme un `rc_id`) ;
- `/me/2026/files` → `400` « Vous n'avez pas accès à cette ressource » ;
- `/me/{rc_id}/grades` → `204` (rc_id lu comme une année).

C'est ce qui avait fait conclure à tort que le syllabus était toujours vide.

### Supports de cours

Point de départ : la page web `myges.fr/student/courses-files`, dont les liens pointent vers
`ges-dl.kordis.fr/private/<jeton>`. Ces liens exigent une **session web CAS** : le Bearer de
l'API n'est pas accepté.

En sondant l'API sur le modèle `/me/{rc_id}/…` :

- `GET /me/{rc_id}/files` liste les supports. La liste est non vide exactement quand
  `has_documents` vaut `true` (vérifié sur 82 matières).
- `GET /me/{rc_id}/files/{oc_id}` renvoie le **fichier brut** avec le token de l'API,
  identique octet pour octet au téléchargement web (vérifié sur 6 formats). Le serveur annonce
  `Content-Type: application/json` quel que soit le format, sans `Content-Disposition`.
- `oc_id` inconnu → `500` ; matière d'un autre étudiant → `400`.

### Autres routes trouvées

- `GET /me/{rc_id}/syllabus` : fiche complète (plan par séance, compétences, évaluation).
- `GET /me/{year}/practicals` : TP, même structure que les projets (`project_type_id = 2`).
- `GET /me/schools`, `GET /me/campus`.
- `POST /me/events/{id}/subscribe` : existence déduite d'un `405` (`Allow: POST`) en réponse à
  un `GET`. Jamais appelée.

### Inaccessible à un compte étudiant

| Route | Réponse |
|---|---|
| `GET /me/{year}/students` | `418` « Cette ressource n'est pas utilisable par ce rôle utilisateur » |
| `GET /me/campus/{id}/rooms` | `418`, même message |
| `/planning/campus…`, `/planning/rooms` (cibles des liens de `/me/campus`) | `401` JSON : autre scope que `account` |

### Uniquement sur le site web

Documents administratifs (certificats de scolarité, admission), factures et points OPEN :
présents sur `myges.fr` (JSF + CAS), aucun équivalent trouvé dans l'API parmi ~400 chemins
testés en `GET`.

## 2026-10-16 — Inscription aux événements

Observé en réel à l'ouverture des inscriptions du « Cloud Day » (12:00) :

- `POST /me/events/{id}/subscribe` sans corps → `201`, corps vide.
- Second `POST` alors qu'on est déjà inscrit → `400`, `result.message = "ALREADY_SUBSCRIBED"`,
  sans effet : la route est idempotente côté résultat.
- Inscriptions fermées → `403`, `result.message = "EVENT_CLOSED"`. Un événement avait sa
  fermeture saisie **à la même minute** que son ouverture : il a répondu `EVENT_CLOSED` dès la
  première seconde. La date de fermeture de `/me/events` permet de le détecter à l'avance.
- `DELETE /me/events/{id}/unsubscribe` → `200`, `result: null`.
- À l'ouverture, une requête a mis ~3 s à revenir (serveur chargé) : les inscriptions
  simultanées sont envoyées en parallèle plutôt qu'à la suite.
- `/me/events` ne renvoie aucun en-tête de cache (`Cache-Control: no-store`, pas d'`ETag`) :
  toute surveillance relit les listes en entier.

## 2026-10-16 — Fichiers de projet, documents de l'école

- `GET /me/projectFiles/{pf_id}` renvoie le fichier joint à un projet (cahier des charges…),
  brut, avec le même `Content-Type: application/json` erroné que les supports de cours.
  Aucune autre forme (`/me/projects/{id}/files/…`) n'existe.
- La consigne d'un rendu (dates, modalités) est dans `steps[].psp_desc` du projet, en HTML.
  Un projet peut avoir plusieurs étapes portant le même numéro et le même type.
- `myges.fr/common/student-documents` (certificat de scolarité, calendriers, électifs,
  documents apprentis…) : aucun équivalent dans l'API parmi 43 noms testés. Ces documents
  ne sont accessibles que par le site web (session CAS). Voir 2026-12-08.

## 2026-10-17 — Chat des groupes de projet

- `POST /me/projectGroups/{id}/messages` (`{"projectGroupId": id, "message": "…"}`) :
  le message **est enregistré**, mais la réponse est un **500** (corps d'erreur Spring,
  `message` vide). Probablement une étape après l'enregistrement (notification des
  membres ?) qui échoue. Conséquence : vérifier en relisant le chat, et ne jamais renvoyer
  sur un 500, sous peine de doublon.
- `GET /me/projectGroups/{id}/messages` : `project_message_id`, `uid`, `firstname`, `name`,
  `message`, `date` (epoch ms), `is_deleted`, `deletion_date`.
- Aucune route de suppression connue : un message posté reste.

## 2026-11-10 — Dépôt de livrables (site web)

- L'API n'a **aucune route d'envoi**. Sondées en `GET` (un `405` aurait trahi un `POST`) :
  `/me/projectGroups/{id}/…`, `/me/projectSteps/{id}/…`, `/me/projects/{id}/steps/…`,
  `/me/courses/{rc_id}/projects/{id}/groups/{id}/…` (`files`, `upload`, `stepFiles`…) : `404`.
  Seule trouvée : `GET /me/projectStepFiles/{psf_id}`, qui répond `400` « pas accès » sur le
  livrable d'un autre groupe (sans doute le téléchargement d'un livrable).
- Le site le fait depuis `myges.fr/common/project-group-gestion/{project_group_id}` (JSF +
  PrimeFaces 5.1, session CAS sur `ges-cas.kordis.fr`, mot de passe obligatoire) :
  1. un onglet par étape (« Etape n°X »), chargé à la demande (`tabListStep_contentLoad`) ;
     seul le premier est dans la page ;
  2. « Ajouter un livrable » (`tabListStep:{i}:addStepFileButton`) rend le panneau d'ajout :
     intitulé (70 caractères maximum), description ;
  3. le fichier part en `POST /event/chunkupload` (jQuery File Upload 5.37) : champ `files[]`
     et `hashes` = MD5 du fichier entier. Jusqu'à 2 Mo, une seule requête ; au-delà, des
     morceaux de 2 Mo avec `Content-Range` et `Content-Disposition`. Réponse :
     `{"files": [{"hash", "path", "type", "extension"}]}` ;
  4. `saveStepFile` (`remoteCommand`) reçoit ces quatre valeurs, puis « Valider le livrable »
     (`saveDocument`) enregistre avec l'intitulé et la description.
- Vérifié en réel sur le projet 24224 (un `.tar.gz` de 15 Ko en une requête, un PDF de 2,6 Mo
  en deux morceaux) : `psf_file_hash` et `psf_file_size` de l'API sont identiques au fichier
  local, et l'historique du groupe affiche « a envoyé le livrable ». L'extension retenue est
  la dernière (`.gz` pour un `.tar.gz`).
- Plusieurs livrables par étape et par groupe sont acceptés (jusqu'à 17 observés).
  Suppression : « Supprimer le livrable » (`btDelete`, qui sélectionne la ligne) puis « Oui »
  (bouton de la confirmation de la même ligne). L'historique garde « a supprimé le livrable »,
  et le `psf_id` disparaît aussitôt de l'API. Vérifié en réel sur un fichier de test.
- Le tableau des livrables d'une étape est paginé par 5 (`rowCount` dans le script du widget,
  pages suivantes par `{table}_pagination`/`_first`/`_rows`). Les lignes ne portent pas le
  `psf_id` : on les reconnaît au nom et à l'heure de début d'envoi, affichée à la seconde en
  heure de Paris (`psf_begin_upload`).
- `GET /me/projectStepFiles/{psf_id}` est bien le **téléchargement** d'un livrable de son
  groupe : contenu brut, identique au fichier déposé (MD5 = `psf_file_hash`), même
  `Content-Type: application/json` erroné que les autres fichiers, sans `Content-Disposition`.
- Taille maximale annoncée : 300 Mo. Un nom de fichier sans extension, ou avec une extension
  de plus de 10 caractères, est refusé par le navigateur avant tout envoi.

## 2026-12-08 — Page « Documents » du site (`/common/student-documents`)

Lue par la session CAS de `web.py` (mot de passe obligatoire, comme le dépôt de livrables) :

- Simple `GET` : la page arrive avec le tableau de la période la plus récente
  (`documentForm:annualDocWidget:yearDocumentsTable`). Une ligne = catégorie, « Mis à jour
  le » (`04/09/2026 13h34`, heure de Paris), intitulé, lien.
- Les liens sont directs : `https://ges-dl.kordis.fr/private/<jeton>`. Le jeton est **stable
  d'une session à l'autre** (vérifié sur deux sessions) ; la photo de profil est servie de la
  même façon (`userinfo:photo`, hors du tableau).
- `ges-dl.kordis.fr` est un autre service du même CAS : sans session, `302` vers
  `ges-cas.kordis.fr/login?service=…ges-dl…` ; avec la session CAS déjà ouverte, le ticket
  est délivré sans formulaire et on revient au fichier. Réponse : `Content-Type` exact
  (`application/pdf`), `Content-Disposition: attachment; filename="…"` en UTF-8 brut.
- Menu « Documents de » (`documentForm:j_idtNNN:periodSelect`) : une `option` par période
  (année, classe, semestre ; 6 pour un 3ᵉ année). Changer de période = requête JSF partielle
  (`javax.faces.behavior.event=valueChange`, `render` = l'id du tableau) qui ne renvoie que
  le tableau.
- Certificat de scolarité 2024-2025 : lien `/documents/student/2024/school-certificate-view/pdf`
  (PDF). À partir de 2025-2026, le bouton ouvre un autre site (`skolae.myintranet.online`),
  non exploré.
