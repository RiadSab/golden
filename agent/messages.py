"""French comments posted on tickets. Every one is signed (except the URL
block, whose format is imposed) and carries a reference to the ticket content
it answers, so the agent never answers the same content twice."""

from __future__ import annotations

from datetime import datetime
from html import escape

from .ticket import AGENT_MARK
from .validate import DeploymentRequest, Extraction, Problem, clean_display, region_label

# A human adds this tag to a ticket to take it over: the agent then leaves it alone.
PAUSE_TAG = "pause-agent"


def _footer(ref: str | None) -> str:
    ref_part = f" · réf. {ref}" if ref else ""
    return (
        f"<br><br><i>{AGENT_MARK} Message automatique de l'agent IA de l'équipe golden{ref_part}. "
        f"Un humain peut reprendre la main à tout moment : il suffit d'ajouter l'étiquette "
        f"« {PAUSE_TAG} » à ce ticket.</i>"
    )


PAUSED_NOTICE = "Un humain a pris la main sur ce ticket"


def paused() -> str:
    return (
        f"{PAUSED_NOTICE} (étiquette « {PAUSE_TAG} ») : je n'y fais plus rien, ni commentaire, ni déploiement, "
        "ni suppression. Un déploiement déjà lancé n'est pas interrompu : il peut être annulé dans Azure Pipelines. "
        f"Retirez l'étiquette pour me rendre la main." + _footer(None)
    )


def resumed() -> str:
    return (
        f"L'étiquette « {PAUSE_TAG} » a été retirée : je reprends le suivi de ce ticket là où il en était."
        + _footer(None)
    )


def _link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>' if url else escape(label)


def _understood(ex: Extraction) -> str:
    def show(value: str | None) -> str:
        return clean_display(value) if value else "<i>non trouvé</i>"

    return (
        "<ul>"
        f"<li>Application : {show(ex.app_name)}</li>"
        f"<li>Région : {show(ex.region)}</li>"
        f"<li>Équipe : {show(ex.team)}</li>"
        "</ul>"
    )


def _sources(sources: dict[str, str] | None, title: str) -> str:
    """Where each value was read in the ticket (evidence for the requester)."""
    if not sources:
        return ""
    items = "".join(f"<li>{label} : {escape(where, quote=False)}</li>" for label, where in sources.items())
    return f"<b>{title}</b><ul>{items}</ul>"


def missing_info(ex: Extraction, problems: list[Problem], ref: str, sources: dict[str, str] | None = None) -> str:
    items = "".join(f"<li>{p.message}</li>" for p in problems)
    blocked = (
        "Le service d'analyse a refusé le texte libre de ce ticket : je n'ai lu que les lignes de la forme "
        "« Application : … », « Région : … », « Équipe : … ». Merci d'indiquer ce qui manque sous cette forme.<br>"
        if ex.llm_blocked
        else ""
    )
    return (
        "Bonjour, j'ai bien reçu votre demande de déploiement, mais je ne peux pas encore la traiter."
        f"<br><br><b>Ce que j'ai compris :</b>{_understood(ex)}"
        f"<b>Ce qu'il manque ou ce qui pose problème :</b><ul>{items}</ul>"
        f"{_sources(sources, 'Où je l’ai lu dans votre ticket :')}"
        f"{blocked}"
        "Merci de compléter le ticket (description ou nouveau commentaire). "
        "Je reprendrai automatiquement dès votre réponse. <b>Rien n'a été déployé.</b>" + _footer(ref)
    )


def deploy_started(
    req: DeploymentRequest,
    run_url: str,
    run_id: int,
    ref: str,
    attempt: int = 1,
    previous_url: str = "",
    previous_id: int | None = None,
    progress: str = "",
    sources: dict[str, str] | None = None,
) -> str:
    """The deployment comment. progress: the live checklist, edited in place
    by the agent while the pipeline runs (see progress())."""
    intro = "Demande complète : déploiement lancé."
    if previous_id is not None:
        intro = (
            f"La tentative précédente a échoué ({_link(previous_url, f'run #{previous_id}')}). "
            f"Nouvelle tentative automatique ({attempt}) lancée."
        )
    return (
        intro + "<ul>"
        f"<li>Application : <b>{clean_display(req.app_name)}</b> "
        f"(nom technique <code>{escape(req.app_slug)}</code>)</li>"
        f"<li>Région : {region_label(req.location)}</li>"
        f"<li>Équipe : {escape(req.team)}</li>"
        "<li>Ressources : 1 VM Standard_D2als_v6 et son réseau (Terraform), configurée par Ansible</li>"
        "</ul>"
        f"{_sources(sources, 'Lu dans votre ticket :')}"
        f"Suivi : {_link(run_url, f'pipeline run #{run_id}')}. "
        "Je publierai ici les adresses de l'application dès qu'elle aura passé ses vérifications."
        + progress
        + _footer(ref)
    )


# Stages of pipelines/deploy.yml, in order, as the requester reads them.
STEPS = (
    ("Validate", "Contrôles avant déploiement (tests, validation Terraform)"),
    ("Infra", "Création de l'infrastructure Azure (Terraform)"),
    ("Configure", "Installation de l'application sur la VM (Ansible)"),
    ("Verify", "Tests de l'application (page d'accueil, /health, création et suppression d'un article)"),
    ("Publish", "Publication des adresses par le pipeline"),
)
_CLEANUP = "Suppression de ce qui a été créé (après échec)"


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def minutes_between(start: str | None, end: str | datetime | None) -> float | None:
    a = _parse(start)
    b = end if isinstance(end, datetime) else _parse(end)
    return None if a is None or b is None else max(0.0, (b - a).total_seconds() / 60)


def fmt_minutes(value: float) -> str:
    if value < 1:
        return f"{max(1, round(value * 60))} s"
    return f"{value:.1f}".replace(".", ",") + " min"


def progress(stages: list, now: datetime, *, remaining_min: float | None, result: str | None = None) -> str:
    """Live checklist of a deployment. stages: Stage objects of the run (may be
    empty before it starts); result: the run's result once it is completed."""
    by_name = {s.name: s for s in stages}
    lines = ["✅ Demande comprise et validée"]
    for name, label in STEPS:
        stage = by_name.get(name)
        if stage is None or not stage.start:
            lines.append(f"⬜ {label}")
        elif stage.state != "completed":
            since = minutes_between(stage.start, now)
            lines.append(f"⏳ {label} : en cours" + (f" depuis {fmt_minutes(since)}" if since is not None else ""))
        elif stage.result in ("succeeded", "succeededWithIssues"):
            took = minutes_between(stage.start, stage.finish)
            lines.append(f"✅ {label}" + (f" : {fmt_minutes(took)}" if took is not None else ""))
        elif stage.result == "skipped":
            lines.append(f"⏭️ {label} : non exécutée")
        else:
            lines.append(f"❌ {label} : échec")
    cleanup = by_name.get("Cleanup")
    if cleanup is not None and cleanup.start:
        if cleanup.state != "completed":
            icon = "⏳ "
        elif cleanup.result in ("succeeded", "succeededWithIssues"):
            icon = "✅ "
        else:
            icon = "❌ "
        lines.append(icon + _CLEANUP)

    if result is None:
        if remaining_min is None:
            status = "Un déploiement prend en général 10 à 15 minutes."
        elif remaining_min < 1:
            status = "Ce déploiement prend un peu plus longtemps que d'habitude."
        else:
            status = f"Temps restant estimé : environ {round(remaining_min)} min (d'après les derniers déploiements)."
    elif result == "succeeded":
        status = "Pipeline terminé : je vérifie moi-même l'application, puis je publie ses adresses ci-dessous."
    else:
        status = "Le pipeline n'a pas abouti : je vous explique la suite ci-dessous."
    items = "".join(f"<li>{escape(line, quote=False)}</li>" for line in lines)
    return f"<br><br><b>Avancement</b> (mis à jour automatiquement) :<ul>{items}</ul>{status}"


def receipt(
    run_url: str,
    run_id: int,
    ref: str | None,
    *,
    slug: str,
    location: str,
    stages: list,
    ticket_created: str | None,
    now: datetime,
) -> str:
    """Final message once the agent has seen the application answer: what was
    deployed, how long it took against the 45 minute target, what was checked."""
    rows = [
        f"Application <code>{escape(slug)}</code> : 1 VM Standard_D2als_v6 et son réseau, "
        f"région {region_label(location)}"
    ]
    total = minutes_between(ticket_created, now)
    if total is not None:
        verdict = "objectif tenu" if total <= 45 else "objectif dépassé"
        rows.append(
            f"Délai : adresses publiées {fmt_minutes(total)} après la création du ticket (objectif 45 min : {verdict})"
        )
    timed = []
    for name, label in STEPS:
        stage = next((s for s in stages if s.name == name), None)
        took = minutes_between(stage.start, stage.finish) if stage else None
        if took is not None:
            timed.append(f"{label.split(' (')[0]} {fmt_minutes(took)}")
    if timed:
        rows.append("Durée des étapes : " + " · ".join(escape(t, quote=False) for t in timed))
    passed = {s.name for s in stages if s.result in ("succeeded", "succeededWithIssues")}
    checks = []
    if "Validate" in passed:
        checks.append("tests unitaires du backend et validation Terraform")
    if "Verify" in passed:
        checks.append("page d'accueil, <code>/health</code> et création/lecture/suppression d'un article (pipeline)")
    checks.append("page d'accueil et <code>/health</code> revérifiés par l'agent juste avant cette publication")
    rows.append("Contrôles réussis : " + " ; ".join(checks))
    items = "".join(f"<li>{row}</li>" for row in rows)
    return (
        "Déploiement terminé. J'ai vérifié moi-même que l'application répond (page d'accueil, et "
        "<code>/health</code> : status ok, database ok). "
        f"Détails : {_link(run_url, f'pipeline run #{run_id}')}."
        f"<br><br><b>Reçu de déploiement</b><ul>{items}</ul>"
        "Pour supprimer l'application et libérer ses ressources, il suffit de fermer ce ticket." + _footer(ref)
    )


def urls(front_url: str, api_url: str) -> str:
    """Exactly the two lines required, one per line, nothing else."""
    return f"<pre>\nFRONT_URL={escape(front_url)}\nAPI_URL={escape(api_url)}\n</pre>"


def duplicate(app_name: str, other_id: int, other_url: str, ref: str) -> str:
    return (
        f"L'application « {clean_display(app_name)} » est déjà déployée pour le ticket "
        f"{_link(other_url, f'#{other_id}')}. Je ne crée pas de doublon (quota de 2 VM) : "
        "voici ses adresses dans le message suivant." + _footer(ref)
    )


def duplicate_in_progress(app_name: str, other_id: int, other_url: str, ref: str) -> str:
    return (
        f"Une demande pour la même application « {clean_display(app_name)} » est déjà en cours de déploiement "
        f"(ticket {_link(other_url, f'#{other_id}')}). Je vous transmettrai les mêmes adresses dès qu'elle sera prête."
        + _footer(ref)
    )


def decommission_in_progress(app_name: str, other_id: int, other_url: str, ref: str) -> str:
    return (
        f"L'instance précédente de « {clean_display(app_name)} » (ticket {_link(other_url, f'#{other_id}')}) "
        "est en cours de suppression. Votre déploiement est <b>en file d'attente</b> et démarrera automatiquement "
        "dès la libération des ressources." + _footer(ref)
    )


def llm_unavailable(ref: str) -> str:
    return (
        "Bonjour, j'ai bien reçu votre demande de déploiement. Le service d'analyse IA est temporairement "
        "indisponible ; je réessaie automatiquement dès son rétablissement. "
        "Pour un traitement immédiat sans attendre le modèle, vous pouvez aussi répondre avec les champs explicites : "
        "<code>Application : …</code>, <code>Région : …</code>, <code>Équipe : …</code>. "
        "<b>Rien n'a été déployé pour l'instant.</b>" + _footer(ref)
    )


def queued(active: int, limit: int, ref: str) -> str:
    return (
        f"Demande complète, mais la capacité maximale est atteinte ({active} applications actives sur {limit}, "
        "quota de 4 vCPU). Votre demande est <b>en file d'attente</b> : le déploiement démarrera automatiquement "
        "dès qu'une place se libère (fermeture d'un ticket déployé)." + _footer(ref)
    )


def failed(
    run_url: str,
    run_id: int,
    ref: str | None,
    *,
    attempts: int = 2,
    why: str = "",
    cleaning: bool = True,
) -> str:
    """Final failure of a deployment. cleaning: the agent destroys what it left."""
    times = " deux fois" if attempts >= 2 else ""
    because = f" : {escape(why)}" if why else ""
    cleanup = (
        "Je supprime tout ce qui a pu être créé et je le confirmerai ici."
        if cleaning
        else "Le pipeline a tenté de supprimer les ressources partielles."
    )
    return (
        f"Le déploiement a échoué{times} ({_link(run_url, f'run #{run_id}')}){because}. {cleanup} "
        "L'équipe golden va analyser le problème ; vous pouvez aussi modifier le ticket pour relancer "
        "une tentative. <b>Aucune adresse n'est publiée.</b>" + _footer(ref)
    )


def cleanup_done(slug: str) -> str:
    return (
        f"Les ressources créées pour <code>{escape(slug)}</code> ont été supprimées. "
        "Vous pouvez modifier le ticket pour relancer une tentative." + _footer(None)
    )


def superseded(slug: str, run_url: str, run_id: int) -> str:
    return (
        "Le ticket a été modifié pendant le déploiement et ne demande plus l'application "
        f"<code>{escape(slug)}</code> ({_link(run_url, f'run #{run_id}')}). Je ne publie pas ses adresses : "
        "je la supprime, puis je traite la demande modifiée." + _footer(None)
    )


def cleanup_retry(slug: str, run_url: str, run_id: int) -> str:
    return (
        f"Nouvelle tentative de suppression de <code>{escape(slug)}</code> "
        f"({_link(run_url, f'run #{run_id}')})." + _footer(None)
    )


def decommission_started(slug: str, run_url: str, run_id: int) -> str:
    return (
        f"Ticket fermé : je supprime l'application <code>{escape(slug)}</code> et toutes ses ressources Azure "
        f"({_link(run_url, f'run #{run_id}')})." + _footer(None)
    )


def decommissioned(slug: str) -> str:
    return f"L'application <code>{escape(slug)}</code> a été supprimée ; ses ressources sont libérées." + _footer(None)


def decommission_failed(slug: str, run_url: str, run_id: int, ref: str) -> str:
    """ref: the ticket content at this point, so that only a new comment or edit retries."""
    return (
        f"La suppression de <code>{escape(slug)}</code> a échoué trois fois ({_link(run_url, f'run #{run_id}')}). "
        "Ses ressources Azure existent peut-être encore : elles restent comptées dans le quota de 2 VM. "
        "L'équipe golden doit intervenir ; un commentaire sur ce ticket relancera la suppression." + _footer(ref)
    )


ANSWERED_QUESTIONS = "réponse aux questions n°"


def why(lines: list[str], question_ids: list[int]) -> str:
    """Answer to "pourquoi ?": the current situation and how the agent decides.
    Built from the ticket's state and the decision log, never by the LLM."""
    items = "".join(f"<li>{escape(line, quote=False)}</li>" for line in lines)
    ids = ", ".join(str(i) for i in question_ids)
    return (
        f"Voici pourquoi ce ticket en est là ({ANSWERED_QUESTIONS}{ids}) :<ul>{items}</ul>"
        "Comment je décide : l'IA ne fait que lire le ticket (nom de l'application, région, équipe). "
        "Les décisions viennent de règles écrites dans mon code : région = celle de notre groupe de ressources, "
        "équipe golden, 2 applications au maximum en même temps (quota de 4 vCPU). "
        "Chaque décision est enregistrée avec son heure et sa raison." + _footer(None)
    )
