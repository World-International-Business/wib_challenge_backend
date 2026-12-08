import base64
import hashlib
import imaplib
import ipaddress
import logging
import re
import socket
import ssl
import unicodedata
import uuid
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser

import fitz
import requests
from decouple import config
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.jobs.models import AgentEvent, JobApplication, JobApplicationAnalysis, JobOffer
from apps.organizations.models import RecruitmentEmailInbox, RecruitmentEmailMessage
from services.channel_crypto import decrypt_secret, encrypt_secret

MAX_EMAIL_BYTES = 10 * 1024 * 1024
MAX_RESUME_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_EXTRA_ATTACHMENTS = 10
BATCH_SIZE = 25

GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GMAIL_API = 'https://gmail.googleapis.com/gmail/v1/users/me'
GMAIL_READONLY_SCOPE = 'https://www.googleapis.com/auth/gmail.readonly'

CV_FILENAME = re.compile(r'cv|resume|curriculum|vitae|parcours', re.IGNORECASE)
CANDIDACY_SUBJECT = re.compile(
    r'\b(?:candidatures?|postulation|postuler|job application|application for|applying for|apply for|'
    r'stages?|stagiaires?|internships?|pfe|alternances?|alternants?|apprentissages?|apprentis)\b')
JOB_REFERENCE = re.compile(r'\[(?:JOB|ORG)-\d+\]', re.IGNORECASE)

logger = logging.getLogger(__name__)


def _google_error_detail(response):
    """Extrait le motif d'erreur Google sans jamais journaliser de token."""
    try:
        payload = response.json()
    except Exception:
        return response.text[:300]
    error = payload.get('error')
    if isinstance(error, dict):
        return {k: error.get(k) for k in ('status', 'message', 'reason') if error.get(k)}
    return payload.get('error_description') or error


class MailboxError(Exception):
    pass


def public_address(host):
    try:
        addresses = socket.getaddrinfo(host, 993, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        parsed = [ipaddress.ip_address(ip) for ip in ips]
        if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in parsed):
            raise MailboxError('unsafe_host')
        return ips[0]
    except (OSError, ValueError) as exc:
        raise MailboxError('host_unreachable') from exc


class PublicIMAP(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        address = public_address(self.host)
        connection = socket.create_connection((address, self.port), timeout=timeout)
        try:
            return self.ssl_context.wrap_socket(connection, server_hostname=self.host)
        except Exception:
            connection.close()
            raise


def open_inbox(inbox):
    connection = None
    try:
        password = decrypt_secret(inbox.secret)
        if not password:
            raise MailboxError('credentials_unavailable')
        connection = PublicIMAP(inbox.host, 993, ssl_context=ssl.create_default_context(), timeout=15)
        connection.login(inbox.username, password)
        status, _ = connection.select('"' + inbox.folder.replace('\\', '\\\\').replace('"', '\\"') + '"', readonly=True)
        if status != 'OK':
            raise MailboxError('folder_unavailable')
        return connection
    except Exception as exc:
        if connection:
            close_inbox(connection)
        if isinstance(exc, MailboxError):
            raise
        code = 'authentication_failed' if isinstance(exc, imaplib.IMAP4.error) else 'connection_failed'
        raise MailboxError(code) from exc


def close_inbox(connection):
    try:
        connection.logout()
    except Exception:
        pass


def _google_client():
    client_id = config('GOOGLE_OAUTH_CLIENT_ID', default='')
    client_secret = config('GOOGLE_OAUTH_CLIENT_SECRET', default='')
    if not client_id or not client_secret:
        raise MailboxError('oauth_not_configured')
    return client_id, client_secret


def _google_token(data):
    client_id, client_secret = _google_client()
    try:
        response = requests.post(GOOGLE_TOKEN_URL, timeout=15,
                                 data={'client_id': client_id, 'client_secret': client_secret, **data})
        payload = response.json()
    except MailboxError:
        raise
    except Exception as exc:
        raise MailboxError('oauth_exchange_failed') from exc
    if response.status_code != 200 or not payload.get('access_token'):
        logger.warning('google token exchange failed: %s', _google_error_detail(response))
        raise MailboxError('oauth_token_rejected')
    return payload


def gmail_access_token(inbox):
    refresh = decrypt_secret(inbox.oauth_secret)
    if not refresh:
        raise MailboxError('credentials_unavailable')
    try:
        return _google_token({'grant_type': 'refresh_token', 'refresh_token': refresh})['access_token']
    except MailboxError as exc:
        raise MailboxError('oauth_token_invalid' if str(exc) == 'oauth_token_rejected' else str(exc))


def gmail_api(access_token, path, params=None):
    try:
        response = requests.get(f'{GMAIL_API}{path}', params=params or {}, timeout=20,
                                headers={'Authorization': f'Bearer {access_token}'})
    except Exception as exc:
        raise MailboxError('connection_failed') from exc
    if response.status_code in (401, 403):
        logger.warning('gmail api %s rejected: %s', path, _google_error_detail(response))
        raise MailboxError('oauth_token_invalid')
    if response.status_code != 200:
        logger.warning('gmail api %s failed (%s): %s', path, response.status_code, _google_error_detail(response))
        raise MailboxError('connection_failed')
    return response.json()


def gmail_label_id(access_token, folder):
    if folder.upper() == 'INBOX':
        return 'INBOX'
    labels = gmail_api(access_token, '/labels').get('labels', [])
    match = next((label for label in labels if label.get('name', '').casefold() == folder.casefold()), None)
    if not match:
        raise MailboxError('folder_unavailable')
    return match['id']


def gmail_uid(message_id):
    return int(message_id, 16) % (2 ** 62)


def gmail_raw_message(access_token, message_id):
    payload = gmail_api(access_token, f'/messages/{message_id}', {'format': 'raw'})
    encoded = payload.get('raw') or ''
    try:
        return base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))
    except Exception as exc:
        raise MailboxError('fetch_failed') from exc


def gmail_profile_email(access_token):
    email = (gmail_api(access_token, '/profile').get('emailAddress') or '').strip().lower()
    if not email:
        raise MailboxError('oauth_token_invalid')
    return email


def audit(inbox, action, *, actor=None, data=None):
    AgentEvent.objects.create(
        organization_id=inbox.organization_id, target_id=f'email-inbox:{inbox.pk}',
        action=action, actor='human' if actor else 'agent', human_validator=actor,
        input_data=data or {},
    )


def test_inbox(inbox):
    if inbox.provider == RecruitmentEmailInbox.Provider.GMAIL:
        gmail_label_id(gmail_access_token(inbox), inbox.folder)
        RecruitmentEmailInbox.objects.filter(pk=inbox.pk).update(verified_at=timezone.now(), error_code='')
        return {'status': 'connected', 'readOnly': True, 'provider': 'gmail'}
    connection = open_inbox(inbox)
    close_inbox(connection)
    RecruitmentEmailInbox.objects.filter(pk=inbox.pk).update(verified_at=timezone.now(), error_code='')
    return {'status': 'connected', 'readOnly': True}


class ApplicationHTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'head'):
            self.hidden += 1
        if tag in ('br', 'p', 'div', 'li'):
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'head') and self.hidden:
            self.hidden -= 1
        if tag in ('p', 'div', 'li'):
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def normalized_words(value):
    text = ''.join(char for char in unicodedata.normalize('NFKD', value.casefold()) if not unicodedata.combining(char))
    return re.sub(r'[^\w+#]+', ' ', text).strip()


def parse_message(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    name, sender = parseaddr(str(message.get('From', '')))
    try:
        validate_email(sender)
    except ValidationError as exc:
        raise MailboxError('invalid_sender') from exc
    body = message.get_body(preferencelist=('plain', 'html'))
    try:
        text = body.get_content()[:50000] if body else ''
        if body and body.get_content_type() == 'text/html':
            parser = ApplicationHTMLText()
            parser.feed(text)
            text = ''.join(parser.parts)
    except (LookupError, UnicodeError):
        text = ''
    return message, name[:255] or sender, sender, text


def offer_is_open(offer):
    return (offer.status == JobOffer.Status.PUBLISHED
            and (offer.expires_at is None or offer.expires_at > timezone.now()))


def _offer_ids_in_text(text):
    ids = set()
    for match in re.finditer(r'(?:offres?|jobs?|emplois?|postes?)/(\d+)', text, re.IGNORECASE):
        ids.add(int(match.group(1)))
    for match in re.finditer(r'[?&](?:offer|job|offre|emploi|poste|offer_id|job_id)=(\d+)', text, re.IGNORECASE):
        ids.add(int(match.group(1)))
    return ids


def _closed_offer_error(offer):
    if offer.status == JobOffer.Status.EXPIRED or (offer.expires_at and offer.expires_at <= timezone.now()):
        return 'offer_expired'
    return 'offer_closed'


def resolve_offer(inbox, subject, body='', attachment_names=()):
    """Identifie l'offre ciblée par une candidature. Retourne (offre, code_erreur).

    Signaux : références [JOB-x]/[ORG-x], liens contenant un id d'offre
    (/offres/12, ?job_id=12...), titre exact d'une offre du catalogue.
    Objet, corps et noms des pièces jointes sont exploités. Une offre
    n'est retenue que si elle est publiée et non expirée ; plusieurs
    candidates → ambiguë ; introuvable/fermée/expirée → code dédié.
    """
    text = '\n'.join([subject, body, ' '.join(attachment_names)])
    organizations = {int(value) for value in re.findall(r'\[ORG-(\d+)\]', text, flags=re.IGNORECASE)}
    if organizations - {inbox.organization_id}:
        return None, 'offer_not_found'
    job_refs = {int(value) for value in re.findall(r'\[JOB-(\d+)\]', text, flags=re.IGNORECASE)}
    org_offers = list(JobOffer.objects.filter(company_id=inbox.organization_id))
    by_id = {offer.pk: offer for offer in org_offers}
    if job_refs:
        if any(offer_id not in by_id for offer_id in job_refs):
            return None, 'offer_not_found'
        if len(job_refs) > 1:
            return None, 'offer_ambiguous'
        offer = by_id[next(iter(job_refs))]
        return (offer, '') if offer_is_open(offer) else (None, _closed_offer_error(offer))
    url_ids = _offer_ids_in_text(text)
    own_ids = {offer_id for offer_id in url_ids if offer_id in by_id}
    if url_ids and not own_ids:
        return None, 'offer_not_found'
    if own_ids:
        if len(own_ids) > 1:
            return None, 'offer_ambiguous'
        offer = by_id[next(iter(own_ids))]
        return (offer, '') if offer_is_open(offer) else (None, _closed_offer_error(offer))
    haystack = f' {normalized_words(text)} '
    open_candidates = []
    closed_candidates = []
    for offer in org_offers:
        title = normalized_words(offer.title)
        if title and f' {title} ' in haystack:
            (open_candidates if offer_is_open(offer) else closed_candidates).append(offer)
    open_candidates = {offer.pk: offer for offer in open_candidates}
    if len(open_candidates) == 1:
        return next(iter(open_candidates.values())), ''
    if len(open_candidates) > 1:
        return None, 'offer_ambiguous'
    if closed_candidates:
        return None, 'offer_expired' if any(
            offer.status == JobOffer.Status.EXPIRED
            or (offer.expires_at and offer.expires_at <= timezone.now())
            for offer in closed_candidates) else 'offer_closed'
    return None, 'offer_not_found'


def is_application_subject(inbox, subject, body=''):
    """Nomenclature candidature : objet ou corps (candidature/postulation,
    stage/internship/PFE/alternance, référence [JOB-x]/[ORG-x], lien d'offre)
    ou titre exact d'une offre publiée non expirée."""
    text = f'{subject}\n{body}'
    if CANDIDACY_SUBJECT.search(normalized_words(text)) or JOB_REFERENCE.search(text):
        return True
    haystack = f' {normalized_words(text)} '
    offers = list(JobOffer.objects.filter(company_id=inbox.organization_id, status=JobOffer.Status.PUBLISHED).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())))
    if any(normalized_words(offer.title) and f' {normalized_words(offer.title)} ' in haystack
           for offer in offers):
        return True
    open_ids = {offer.pk for offer in offers}
    return bool(_offer_ids_in_text(text) & open_ids)


def _valid_pdf(content):
    if len(content) > MAX_RESUME_BYTES or not content.startswith(b'%PDF-'):
        return None
    try:
        with fitz.open(stream=content, filetype='pdf') as document:
            if (not document.is_encrypted and 0 < document.page_count <= 50 and not document.embfile_count()
                    and any(page.get_text().strip() or page.get_images() or page.get_drawings() for page in document)):
                return content
    except Exception:
        return None
    return None


def application_attachments(message):
    """Extrait le CV PDF (obligatoire, un seul) et les pièces jointes supplémentaires."""
    parts = []
    for part in message.walk():
        filename = part.get_filename()
        if not filename:
            continue
        content = part.get_payload(decode=True) or b''
        if not content or len(content) > MAX_ATTACHMENT_BYTES:
            continue
        parts.append({'name': str(filename)[:255], 'content': content,
                      'content_type': part.get_content_type()})
    pdfs = [(item, _valid_pdf(item['content'])) for item in parts if item['name'].lower().endswith('.pdf')]
    valid = [(item, content) for item, content in pdfs if content]
    named = [(item, content) for item, content in valid if CV_FILENAME.search(item['name'])]
    if len(named) == 1:
        cv_item, cv_content = named[0]
    elif not named and len(valid) == 1:
        cv_item, cv_content = valid[0]
    elif valid:
        raise MailboxError('resume_ambiguous')
    else:
        raise MailboxError('missing_or_unsupported_resume')
    extras = [item for item in parts if item is not cv_item][:MAX_EXTRA_ATTACHMENTS]
    return cv_content, extras


def application_parts(raw, inbox):
    message, name, sender, body = parse_message(raw)
    subject = str(message.get('Subject', ''))
    if not is_application_subject(inbox, subject, body):
        raise MailboxError('candidacy_subject_required')
    content, extras = application_attachments(message)
    return message, name, sender, body, content, extras


def _store_extra_attachments(receipt, extras):
    stored = []
    for index, item in enumerate(extras):
        base, dot, ext = item['name'].rpartition('.')
        suffix = re.sub(r'[^\w]', '', ext)[:10] if dot else ''
        filename = f'{uuid.uuid4().hex}-{index}' + (f'.{suffix}' if suffix else '')
        path = receipt.resume_file.storage.save(filename, ContentFile(item['content']))
        stored.append({'name': item['name'], 'path': path, 'size': len(item['content']),
                       'contentType': item['content_type']})
    return stored


@transaction.atomic
def assign_message(message_id, offer, *, actor=None):
    receipt = RecruitmentEmailMessage.objects.select_for_update().select_related('inbox__organization').get(pk=message_id)
    inbox = receipt.inbox
    if offer.company_id != inbox.organization_id:
        raise MailboxError('offer_not_found')
    if actor and (not actor.is_authenticated or getattr(actor, 'organization', None) != inbox.organization):
        raise MailboxError('permission_denied')
    if receipt.status == 'imported':
        if receipt.application and receipt.application.job_offer_id != offer.pk:
            raise MailboxError('already_assigned')
        return receipt
    if receipt.status == 'ignored':
        raise MailboxError('automated_message')
    if offer.status != JobOffer.Status.PUBLISHED or (offer.expires_at and offer.expires_at <= timezone.now()):
        raise MailboxError('offer_not_open')
    if not receipt.raw_secret:
        raise MailboxError(receipt.error_code or 'message_unavailable')
    raw = base64.b64decode(decrypt_secret(receipt.raw_secret))
    message, name, sender, body, content, extras = application_parts(raw, inbox)
    if JobApplication.objects.filter(job_offer=offer, applicant_email__iexact=sender).exclude(
            status=JobApplication.ApplicationStatus.REJECTED).exists():
        raise MailboxError('duplicate_application')
    try:
        with transaction.atomic():
            application = JobApplication.objects.create(
                job_offer=offer, applicant_name=name, applicant_email=sender.lower(), cover_letter=body,
                source=JobApplication.ApplicationSource.EMAIL,
            )
    except IntegrityError:
        raise MailboxError('duplicate_application')
    receipt.resume_file.save(f'{uuid.uuid4().hex}.pdf', ContentFile(content), save=False)
    receipt.extra_attachments = _store_extra_attachments(receipt, extras)
    receipt.application = application
    receipt.status = 'imported'
    receipt.error_code = ''
    receipt.analysis_state = 'pending' if inbox.organization.auto_analyze_applications else 'manual'
    receipt.save(update_fields=['application', 'status', 'error_code', 'analysis_state', 'resume_file', 'extra_attachments'])
    audit(inbox, 'email.application_imported', actor=actor, data={'message_id': receipt.pk, 'application_id': application.pk})
    return receipt


@transaction.atomic
def ingest_message(inbox, validity, uid, raw):
    fingerprint = hashlib.sha256(raw).hexdigest()
    existing = RecruitmentEmailMessage.objects.filter(inbox=inbox, fingerprint=fingerprint).first()
    if existing:
        return existing, False
    message = BytesParser(policy=policy.default).parsebytes(raw)
    _, sender = parseaddr(str(message.get('From', '')))
    receipt = RecruitmentEmailMessage.objects.create(
        inbox=inbox, fingerprint=fingerprint, uid_validity=validity, uid=uid,
        sender=sender[:254], subject=str(message.get('Subject', ''))[:255],
        raw_secret=encrypt_secret(base64.b64encode(raw).decode()),
    )
    platform_sender = parseaddr(settings.DEFAULT_FROM_EMAIL)[1].lower()
    automated = (str(message.get('Auto-Submitted', 'no')).lower().strip() != 'no'
                 or bool(message.get('List-Id')) or message.get_content_type() == 'multipart/report'
                 or (platform_sender and sender.lower() == platform_sender))
    if automated:
        receipt.status = 'ignored'
        receipt.error_code = 'automated_message'
        receipt.save(update_fields=['status', 'error_code'])
        return receipt, True
    try:
        message, _, _, body = parse_message(raw)
        subject = str(message.get('Subject', ''))
        if not is_application_subject(inbox, subject, body):
            raise MailboxError('candidacy_subject_required')
    except MailboxError as exc:
        receipt.status = 'incomplete'
        receipt.analysis_state = 'manual'
        receipt.error_code = str(exc)
        receipt.save(update_fields=['status', 'analysis_state', 'error_code'])
        audit(inbox, 'email.application_incomplete', data={'message_id': receipt.pk, 'error_code': receipt.error_code})
        return receipt, True
    try:
        application_attachments(message)
    except MailboxError as exc:
        receipt.status = 'incomplete'
        receipt.analysis_state = 'manual'
        receipt.error_code = str(exc)
        receipt.save(update_fields=['status', 'analysis_state', 'error_code'])
        audit(inbox, 'email.application_incomplete', data={'message_id': receipt.pk, 'error_code': receipt.error_code})
        return receipt, True
    attachment_names = [str(part.get_filename())[:255] for part in message.walk() if part.get_filename()]
    offer, offer_error = resolve_offer(inbox, subject, body, attachment_names)
    if offer is None:
        receipt.status = 'rejected'
        receipt.error_code = offer_error
        receipt.analysis_state = 'manual'
        receipt.save(update_fields=['status', 'error_code', 'analysis_state'])
        audit(inbox, 'email.application_rejected',
              data={'message_id': receipt.pk, 'error_code': receipt.error_code})
        return receipt, True
    if JobApplication.objects.filter(job_offer=offer, applicant_email__iexact=receipt.sender).exclude(
            status=JobApplication.ApplicationStatus.REJECTED).exists():
        receipt.status = 'ignored'
        receipt.error_code = 'duplicate_application'
        receipt.analysis_state = 'manual'
        receipt.save(update_fields=['status', 'error_code', 'analysis_state'])
        audit(inbox, 'email.application_ignored',
              data={'message_id': receipt.pk, 'error_code': receipt.error_code})
        return receipt, True
    try:
        receipt = assign_message(receipt.pk, offer)
    except MailboxError as exc:
        receipt.error_code = str(exc)
        if receipt.error_code == 'duplicate_application':
            receipt.status = 'ignored'
            receipt.analysis_state = 'manual'
            receipt.save(update_fields=['status', 'error_code', 'analysis_state'])
        else:
            receipt.save(update_fields=['error_code'])
    return receipt, True


def _record_sync_failure(inbox, token, exc, result):
    code = str(exc) if isinstance(exc, MailboxError) else 'sync_failed'
    logger.warning('email sync failed inbox=%s org=%s code=%s', inbox.pk, inbox.organization_id, code)
    RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token).update(
        error_code=code, failures=inbox.failures + 1,
        next_sync_at=timezone.now() + timedelta(seconds=min(3600, 60 * 2 ** min(inbox.failures, 6))),
    )
    audit(inbox, 'email.sync_failed', data={'error_code': code})
    result.update(status='failed', errorCode=code)


def sync_inbox(inbox_id):
    now = timezone.now()
    token = str(uuid.uuid4())
    claimed = RecruitmentEmailInbox.objects.filter(pk=inbox_id, enabled=True, verified_at__isnull=False).filter(
        Q(locked_until__isnull=True) | Q(locked_until__lt=now),
    ).update(locked_until=now + timedelta(minutes=15), lease_token=token)
    if not claimed:
        return {'status': 'busy_or_disabled', 'processed': 0, 'created': 0}
    inbox = RecruitmentEmailInbox.objects.select_related('organization').get(pk=inbox_id)
    try:
        if inbox.provider == RecruitmentEmailInbox.Provider.GMAIL:
            return _sync_gmail(inbox, token)
        return _sync_imap(inbox, token)
    finally:
        RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token).update(locked_until=None, lease_token='')


def _sync_gmail(inbox, token):
    result = {'status': 'synced', 'processed': 0, 'created': 0, 'rejected': 0}
    try:
        access = gmail_access_token(inbox)
        label = gmail_label_id(access, inbox.folder)
        listed = gmail_api(access, '/messages', {'labelIds': label, 'maxResults': 100}).get('messages', [])
        candidates = {gmail_uid(item['id']): item['id'] for item in listed if item.get('id')}
        known = set(RecruitmentEmailMessage.objects.filter(
            inbox=inbox, uid_validity='gmail', uid__in=list(candidates)).values_list('uid', flat=True))
        pending = [candidates[uid] for uid in candidates if uid not in known][:BATCH_SIZE]
        for message_id in pending:
            if not RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token, enabled=True).exists():
                break
            raw = gmail_raw_message(access, message_id)
            uid = gmail_uid(message_id)
            if len(raw) > MAX_EMAIL_BYTES:
                RecruitmentEmailMessage.objects.get_or_create(
                    inbox=inbox, uid_validity='gmail', uid=uid,
                    defaults={'fingerprint': hashlib.sha256(f'oversize:gmail:{message_id}'.encode()).hexdigest(),
                              'status': 'error', 'error_code': 'message_too_large'},
                )
            else:
                try:
                    receipt, created = ingest_message(inbox, 'gmail', uid, raw)
                except IntegrityError:
                    result['processed'] += 1
                    continue
                result['created'] += int(created and receipt.status == 'imported')
                result['rejected'] += int(created and receipt.status == 'rejected')
            result['processed'] += 1
        RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token).update(
            last_sync_at=timezone.now(), verified_at=timezone.now(), error_code='', failures=0,
            next_sync_at=timezone.now() + timedelta(seconds=60),
        )
        audit(inbox, 'email.sync_completed', data=result)
        logger.info('gmail sync completed inbox=%s org=%s %s', inbox.pk, inbox.organization_id, result)
    except Exception as exc:
        _record_sync_failure(inbox, token, exc, result)
    return result


def _sync_imap(inbox, token):
    result = {'status': 'synced', 'processed': 0, 'created': 0, 'rejected': 0}
    connection = None
    try:
        connection = open_inbox(inbox)
        _, values = connection.response('UIDVALIDITY')
        validity = values[0].decode() if values and values[0] else ''
        if not validity.isdigit():
            raise MailboxError('uid_validity_unavailable')
        cursor = inbox.last_uid if inbox.uid_validity == validity else 0
        status, values = connection.uid('search', None, f'UID {cursor + 1}:*')
        if status != 'OK':
            raise MailboxError('search_failed')
        uids = sorted(int(value) for value in (values[0] or b'').split() if int(value) > cursor)[:BATCH_SIZE]
        for uid in uids:
            if not RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token, enabled=True).exists():
                break
            status, sizes = connection.uid('fetch', str(uid), '(RFC822.SIZE)')
            match = re.search(rb'RFC822.SIZE (\d+)', b' '.join(item for item in sizes if isinstance(item, bytes))) if sizes else None
            if status != 'OK' or not match:
                raise MailboxError('fetch_failed')
            if int(match.group(1)) > MAX_EMAIL_BYTES:
                RecruitmentEmailMessage.objects.get_or_create(
                    inbox=inbox, uid_validity=validity, uid=uid,
                    defaults={'fingerprint': hashlib.sha256(f'oversize:{validity}:{uid}'.encode()).hexdigest(),
                              'status': 'error', 'error_code': 'message_too_large'},
                )
            else:
                status, data = connection.uid('fetch', str(uid), '(BODY.PEEK[])')
                raw = next((item[1] for item in data if isinstance(item, tuple)), None) if data else None
                if status != 'OK' or not isinstance(raw, bytes) or len(raw) > MAX_EMAIL_BYTES:
                    raise MailboxError('fetch_failed')
                receipt, created = ingest_message(inbox, validity, uid, raw)
                result['created'] += int(created and receipt.status == 'imported')
                result['rejected'] += int(created and receipt.status == 'rejected')
            result['processed'] += 1
            RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token).update(
                uid_validity=validity, last_uid=uid, locked_until=timezone.now() + timedelta(minutes=15))
        RecruitmentEmailInbox.objects.filter(pk=inbox.pk, lease_token=token).update(
            last_sync_at=timezone.now(), verified_at=timezone.now(), error_code='', failures=0,
            next_sync_at=timezone.now() + timedelta(seconds=60),
        )
        audit(inbox, 'email.sync_completed', data=result)
        logger.info('imap sync completed inbox=%s org=%s %s', inbox.pk, inbox.organization_id, result)
    except Exception as exc:
        _record_sync_failure(inbox, token, exc, result)
    finally:
        if connection:
            close_inbox(connection)
    return result


def _select_redirect_uri(redirect_uri, origin=''):
    """Choisit la redirect_uri autorisée : celle fournie si autorisée, celle
    correspondant à l'origine de la requête, ou l'entrée https en production."""
    from urllib.parse import urlparse
    allowed = [u.strip() for u in (config('GOOGLE_OAUTH_REDIRECT_URI', default='') or '').split(',') if u.strip()]
    if redirect_uri in allowed:
        return redirect_uri
    if not allowed:
        return redirect_uri
    origin_host = urlparse(origin or '').netloc.lower()
    if origin_host:
        match = next((uri for uri in allowed if urlparse(uri).netloc.lower() == origin_host), None)
        if match:
            return match
    if not settings.DEBUG:
        https_uri = next((uri for uri in allowed if uri.startswith('https://')), None)
        if https_uri:
            return https_uri
    return allowed[0]


def connect_gmail_inbox(organization, code, redirect_uri, *, folder='INBOX', enabled=True, actor=None, origin=''):
    """Crée ou réactive une connexion Gmail OAuth pour l'organisation."""
    redirect_uri = _select_redirect_uri(redirect_uri, origin)
    payload = _google_token({'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri})
    if GMAIL_READONLY_SCOPE not in (payload.get('scope') or '').split():
        raise MailboxError('gmail_scope_missing')
    refresh = payload.get('refresh_token')
    if not refresh:
        raise MailboxError('oauth_refresh_missing')
    email_address = gmail_profile_email(payload['access_token'])
    gmail_label_id(payload['access_token'], folder)
    with transaction.atomic():
        inbox, created = RecruitmentEmailInbox.objects.update_or_create(
            organization=organization, provider=RecruitmentEmailInbox.Provider.GMAIL,
            host='gmail', username=email_address, folder=folder,
            defaults={'oauth_secret': encrypt_secret(refresh), 'secret': '',
                      'enabled': bool(enabled), 'verified_at': timezone.now(), 'error_code': '', 'failures': 0,
                      'next_sync_at': timezone.now()})
        audit(inbox, 'email.inbox_connected', actor=actor, data={'provider': 'gmail', 'created': created})
    logger.info('gmail inbox connected org=%s inbox=%s created=%s', organization.pk, inbox.pk, created)
    return inbox


def connect_gmail_from_login(user, token_payload):
    """Connecte la boîte Gmail quand le login OAuth inclut le scope lecture mail."""
    organization = getattr(user, 'organization', None)
    refresh = token_payload.get('refresh_token')
    access = token_payload.get('access_token')
    if not (organization and refresh and access
            and GMAIL_READONLY_SCOPE in (token_payload.get('scope') or '').split()):
        return None
    email_address = gmail_profile_email(access)
    inbox, created = RecruitmentEmailInbox.objects.get_or_create(
        organization=organization, provider=RecruitmentEmailInbox.Provider.GMAIL,
        host='gmail', username=email_address, folder='INBOX',
        defaults={'oauth_secret': encrypt_secret(refresh), 'enabled': True,
                  'verified_at': timezone.now(), 'next_sync_at': timezone.now()})
    if not created:
        RecruitmentEmailInbox.objects.filter(pk=inbox.pk).update(
            oauth_secret=encrypt_secret(refresh), verified_at=timezone.now(), error_code='')
        inbox.refresh_from_db()
    audit(inbox, 'email.inbox_connected', data={'provider': 'gmail', 'via': 'login', 'created': created})
    logger.info('gmail inbox connected via login org=%s inbox=%s created=%s', organization.pk, inbox.pk, created)
    return inbox


def analyze_pending_messages(inbox_id=None):
    now = timezone.now()
    eligible = RecruitmentEmailMessage.objects.filter(
        application__isnull=False, inbox__enabled=True, inbox__organization__auto_analyze_applications=True,
        analysis_state__in=['pending', 'processing'],
    ).filter(Q(analysis_next_attempt_at__isnull=True) | Q(analysis_next_attempt_at__lte=now)).filter(
        Q(analysis_locked_until__isnull=True) | Q(analysis_locked_until__lt=now))
    if inbox_id is not None:
        eligible = eligible.filter(inbox_id=inbox_id)
    completed = 0
    for message_id in list(eligible.order_by('pk').values_list('pk', flat=True)[:BATCH_SIZE]):
        with transaction.atomic():
            receipt = RecruitmentEmailMessage.objects.select_for_update().select_related('inbox__organization').get(pk=message_id)
            if receipt.analysis_locked_until and receipt.analysis_locked_until > timezone.now():
                continue
            if not receipt.application_id:
                receipt.analysis_state = 'cancelled'
                receipt.save(update_fields=['analysis_state'])
                continue
            if (receipt.analysis_state not in ('pending', 'processing') or not receipt.inbox.organization.auto_analyze_applications
                    or not receipt.inbox.enabled or (receipt.analysis_next_attempt_at and receipt.analysis_next_attempt_at > timezone.now())):
                continue
            if JobApplicationAnalysis.objects.filter(application_id=receipt.application_id, status='done').exists():
                receipt.analysis_state = 'done'
                receipt.analysis_locked_until = None
                receipt.error_code = ''
                receipt.save(update_fields=['analysis_state', 'analysis_locked_until', 'error_code'])
                completed += 1
                continue
            if receipt.analysis_attempts >= 5:
                receipt.analysis_state = 'failed'
                receipt.analysis_locked_until = None
                receipt.error_code = 'analysis_failed'
                receipt.save(update_fields=['analysis_state', 'analysis_locked_until', 'error_code'])
                from services.agent_workflow import set_human_review
                set_human_review(receipt.application_id, reason='Analyse email interrompue après plusieurs tentatives : intervention requise.')
                continue
            receipt.analysis_state = 'processing'
            receipt.analysis_attempts += 1
            receipt.analysis_locked_until = timezone.now() + timedelta(minutes=15)
            receipt.save(update_fields=['analysis_state', 'analysis_attempts', 'analysis_locked_until'])
        try:
            from services.cv_analyzer import analyze_job_application
            analyze_job_application(receipt.application, receipt.application.job_offer, save=True)
            if receipt.application.analysis.status == 'failed':
                raise MailboxError('analysis_failed')
        except Exception:
            final = receipt.analysis_attempts >= 5
            RecruitmentEmailMessage.objects.filter(pk=receipt.pk).update(
                analysis_state='failed' if final else 'pending', error_code='analysis_failed',
                analysis_next_attempt_at=timezone.now() + timedelta(minutes=2 ** receipt.analysis_attempts),
                analysis_locked_until=None,
            )
            if final:
                from services.agent_workflow import set_human_review
                set_human_review(receipt.application_id, reason='Analyse email en échec après plusieurs tentatives : intervention requise.')
        else:
            RecruitmentEmailMessage.objects.filter(pk=receipt.pk).update(
                analysis_state='done', error_code='', analysis_locked_until=None, analysis_next_attempt_at=None)
            completed += 1
    return {'analyzed': completed}
