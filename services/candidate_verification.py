"""Contrôles de cohérence d'un dossier de candidature.

Wiba lance automatiquement les quatre contrôles (références, diplômes,
identité, conformité légale) quand une candidature passe shortlisted ou
accepted, et un recruteur peut les relancer manuellement. Chaque contrôle
produit un statut (validated/discrepancy) et un rapport explicite ; une
incohérence marque le dossier needs_human_review pour alerter le recruteur.
Ces contrôles sont déterministes et documentaires : ils vérifient la
présence et la cohérence des pièces fournies, pas l'authenticité externe
des documents.
"""
import logging

from django.db import transaction
from django.utils import timezone

from apps.jobs.models import CandidateVerification, JobApplication

logger = logging.getLogger(__name__)

CHECK_TYPES = [choice.value for choice in CandidateVerification.CheckType]

# Mots-clés recherchés dans les noms des pièces jointes email
_DOC_KEYWORDS = {
    'diploma': ('diplom',),
    'id_card': ('identit', 'id_card', 'piece'),
    'work_permit': ('permis', 'permit'),
    'recommendation_letter': ('recommand', 'recommend', 'reference'),
}


def ensure_verifications(application):
    """Crée les 4 contrôles manquants en statut pending. Renvoie la liste complète."""
    for check_type in CHECK_TYPES:
        CandidateVerification.objects.get_or_create(application=application, check_type=check_type)
    return list(application.verifications.order_by('check_type'))


def _provided_documents(application):
    """Types de documents fournis : application.documents (web) + noms des PJ email."""
    provided = set((application.documents or {}).keys())
    receipt = getattr(application, 'email_receipt', None)
    names = [str(item.get('name', '')).casefold() for item in (receipt.extra_attachments if receipt else [])]
    for doc_type, keywords in _DOC_KEYWORDS.items():
        if any(keyword in name for keyword in keywords for name in names):
            provided.add(doc_type)
    return provided, names


def _check_identity(application, provided, _names):
    if application.applicant_name.strip() and application.applicant_email.strip():
        note = '' if application.user_id else ' (candidat externe sans compte : identité à confirmer si exigée)'
        if 'id_card' in application.job_offer.required_documents and 'id_card' not in provided:
            return 'discrepancy', "Pièce d'identité exigée par l'offre mais absente du dossier."
        return 'validated', f'Identité déclarée complète : {application.applicant_name} <{application.applicant_email}>.{note}'
    return 'discrepancy', 'Nom ou email du candidat manquant : identité non exploitable.'


def _check_diplomas(application, provided, _names):
    required = 'diploma' in application.job_offer.required_documents
    if 'diploma' in provided:
        return 'validated', 'Diplôme fourni et joint au dossier.'
    if required:
        return 'discrepancy', "Diplôme exigé par l'offre mais absent du dossier."
    return 'validated', "Aucun diplôme exigé par l'offre ; pièce non fournie."


def _check_references(application, provided, _names):
    required = 'recommendation_letter' in application.job_offer.required_documents
    if 'recommendation_letter' in provided:
        return 'validated', 'Lettre de recommandation jointe au dossier.'
    if required:
        return 'discrepancy', "Lettre de recommandation exigée mais absente du dossier."
    if application.cover_letter.strip():
        return 'validated', 'Aucune référence exigée ; lettre de motivation présente pour appréciation manuelle.'
    return 'validated', 'Aucune référence exigée ni fournie ; vérification manuelle possible.'


def _check_legal(application, provided, _names):
    required = 'work_permit' in application.job_offer.required_documents
    if 'work_permit' in provided:
        return 'validated', "Permis de travail fourni ; conformité documentaire respectée."
    if required:
        return 'discrepancy', "Permis de travail exigé par l'offre mais absent du dossier."
    return 'validated', "Aucun permis de travail exigé par l'offre."


_CHECKS = {
    'identity': _check_identity,
    'diplomas': _check_diplomas,
    'references': _check_references,
    'legal': _check_legal,
}


@transaction.atomic
def run_candidate_verification(check_id):
    """Exécute un contrôle et enregistre statut + rapport. En cas d'incohérence,
    le dossier passe en revue humaine (alerte recruteur via ReviewNotification)."""
    check = CandidateVerification.objects.select_for_update().select_related(
        'application__job_offer', 'application__user').get(pk=check_id)
    application = check.application
    provided, names = _provided_documents(application)
    status_value, report = _CHECKS[check.check_type](application, provided, names)
    check.status = status_value
    check.report = report
    check.checked_at = timezone.now()
    check.save(update_fields=['status', 'report', 'checked_at', 'updated_at'])
    if status_value == CandidateVerification.Status.DISCREPANCY:
        from services.agent_workflow import record_event, set_human_review
        set_human_review(
            application.pk,
            reason=f'Incohérence détectée au contrôle « {check.get_check_type_display()} » : {report}',
        )
        record_event(application, 'verification.discrepancy',
                     data={'check_id': check.pk, 'check_type': check.check_type, 'report': report})
    return check


def launch_candidate_verifications(application_id):
    """Crée les 4 contrôles et les lance (Celery si disponible, sinon en ligne)."""
    application = JobApplication.objects.select_related('job_offer').get(pk=application_id)
    checks = ensure_verifications(application)
    for check in checks:
        if check.status != CandidateVerification.Status.PENDING:
            continue
        check.status = CandidateVerification.Status.IN_PROGRESS
        check.save(update_fields=['status', 'updated_at'])
        try:
            from apps.jobs.tasks import run_candidate_verification_task
            run_candidate_verification_task.delay(check.pk)
        except Exception:  # broker indisponible : exécution synchrone contrôlée
            logger.warning('verification queue unavailable, running check %s inline', check.pk)
            try:
                run_candidate_verification(check.pk)
            except Exception:
                logger.exception('verification %s failed', check.pk)
    return checks


def trigger_verification(application, check_type):
    """Relance manuelle d'un contrôle par un recruteur."""
    if check_type not in CHECK_TYPES:
        raise ValueError('check_type inconnu')
    check, _ = CandidateVerification.objects.get_or_create(application=application, check_type=check_type)
    check.status = CandidateVerification.Status.IN_PROGRESS
    check.report = ''
    check.checked_at = None
    check.save(update_fields=['status', 'report', 'checked_at', 'updated_at'])
    try:
        from apps.jobs.tasks import run_candidate_verification_task
        run_candidate_verification_task.delay(check.pk)
    except Exception:
        logger.warning('verification queue unavailable, running check %s inline', check.pk)
        run_candidate_verification(check.pk)
    return CandidateVerification.objects.get(pk=check.pk)
