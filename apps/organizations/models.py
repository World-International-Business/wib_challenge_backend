from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from services.email_storage import RecruitmentResumeStorage


def default_preferred_channels():
    return ['site_carriere']


class Organization(models.Model):
    class Meta:
        verbose_name = _('Organization')
        verbose_name_plural = _('Organizations')

    COMPANY_SIZE_CHOICES = [
        ('micro', _('Micro-entreprise (1 à 9 employés)')),
        ('small', _('Petite entreprise (10 à 49 employés)')),
        ('medium', _('Entreprise moyenne (50 à 249 employés)')),
        ('large', _('Grande entreprise (250 à 999 employés)')),
        ('enterprise', _('Très grande entreprise (1000+ employés)')),
    ]

    name = models.CharField(_('Nom'), max_length=255)
    sector = models.CharField(_("Secteur d'activité"), max_length=255, blank=True)
    company_size = models.CharField(_("Taille de l'entreprise"), max_length=20, choices=COMPANY_SIZE_CHOICES, blank=True, null=True)
    email = models.EmailField(_("Email de l'entreprise"), blank=True)
    phone = models.CharField(_("Téléphone de l'entreprise"), max_length=20, blank=True)
    website = models.URLField(_('Site web'), blank=True)
    country = models.CharField(_('Pays'), max_length=100, blank=True)
    city = models.CharField(_('Ville'), max_length=100, blank=True)
    neighborhood = models.CharField(_('Quartier'), max_length=255, blank=True)
    description = models.TextField(_('Description'), blank=True, null=True)
    logo = models.ImageField(_('Logo'), upload_to='companies/logos/', blank=True, null=True)
    account = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='organization',
                                   verbose_name=_('Compte'))
    preferred_channels = models.JSONField(_('Canaux de diffusion'), default=default_preferred_channels, blank=True,
                                          help_text=_("Canaux de diffusion des offres : site_carriere, linkedin, emploi_cm. "
                                                      "site_carriere est toujours diffusé."))
    linkedin_page_url = models.URLField(_('Page LinkedIn'), blank=True, null=True)
    emploi_cm_account = models.CharField(_('Compte Emploi.cm'), max_length=255, blank=True, null=True)
    hr_alert_email = models.EmailField(_('Email alertes RH'), blank=True, null=True)
    auto_analyze_applications = models.BooleanField(default=True)
    notify_blocking_cases = models.BooleanField(default=True)

    @property
    def require_human_approval_for_rejection(self):
        return True

    created_at = models.DateTimeField(_('Date de création'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Date de mise à jour'), auto_now=True)

    def __str__(self):
        return self.name


class RecruitmentEmailInbox(models.Model):
    class Provider(models.TextChoices):
        IMAP = 'imap', _('IMAP (mot de passe d’application)')
        GMAIL = 'gmail', _('Gmail (OAuth Google)')

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='email_inboxes')
    provider = models.CharField(max_length=20, choices=Provider.choices, default=Provider.IMAP)
    host = models.CharField(max_length=253)
    username = models.CharField(max_length=254)
    secret = models.TextField(blank=True, default='')
    oauth_secret = models.TextField(blank=True, default='')
    folder = models.CharField(max_length=255, default='INBOX')
    default_offer = models.ForeignKey('jobs.JobOffer', null=True, blank=True, on_delete=models.SET_NULL)
    enabled = models.BooleanField(default=False)
    verified_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    error_code = models.CharField(max_length=50, blank=True)
    failures = models.PositiveIntegerField(default=0)
    uid_validity = models.CharField(max_length=30, blank=True)
    last_uid = models.PositiveBigIntegerField(default=0)
    lease_token = models.CharField(max_length=36, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['organization', 'host', 'username', 'folder'], name='unique_recruitment_inbox')]


class RecruitmentEmailMessage(models.Model):
    inbox = models.ForeignKey(RecruitmentEmailInbox, on_delete=models.CASCADE, related_name='messages')
    fingerprint = models.CharField(max_length=64)
    uid_validity = models.CharField(max_length=30)
    uid = models.PositiveBigIntegerField()
    sender = models.CharField(max_length=254, blank=True)
    subject = models.CharField(max_length=255, blank=True)
    raw_secret = models.TextField(blank=True)
    resume_file = models.FileField(storage=RecruitmentResumeStorage(), upload_to='', blank=True)
    extra_attachments = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=30, default='unassigned')
    error_code = models.CharField(max_length=50, blank=True)
    application = models.OneToOneField('jobs.JobApplication', null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name='email_receipt')
    analysis_state = models.CharField(max_length=20, default='manual', db_index=True)
    analysis_attempts = models.PositiveIntegerField(default=0)
    analysis_next_attempt_at = models.DateTimeField(null=True, blank=True)
    analysis_locked_until = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_at']
        constraints = [
            models.UniqueConstraint(fields=['inbox', 'fingerprint'], name='unique_recruitment_email_content'),
            models.UniqueConstraint(fields=['inbox', 'uid_validity', 'uid'], name='unique_recruitment_email_uid'),
        ]


class OrganizationChannelCredential(models.Model):
    """Secret de connexion d'une organisation à un canal de diffusion externe.

    Les secrets sont chiffrés (Fernet) avant stockage — utiliser set_secret /
    get_secret, jamais le champ brut. Jamais sérialisés dans l'API.
    """

    class Channel(models.TextChoices):
        LINKEDIN = 'linkedin', 'LinkedIn'
        EMPLOI_CM = 'emploi_cm', 'Emploi.cm'

    class Status(models.TextChoices):
        CONNECTED = 'connected', _('Connecté')
        PENDING = 'pending', _('En attente')
        EXPIRED = 'expired', _('Expiré')
        FAILED = 'failed', _('Échec')

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name='channel_credentials',
        verbose_name=_('Organisation'))
    channel = models.CharField(_('Canal'), max_length=30, choices=Channel.choices)
    external_id = models.CharField(_('Identifiant externe'), max_length=255, blank=True, default='',
                                   help_text=_('URN de la page LinkedIn ou identifiant Emploi.cm (non secret)'))
    secret = models.TextField(_('Secret chiffré'), help_text=_("Token d'accès ou clé API, chiffré"))
    refresh_secret = models.TextField(_('Refresh token chiffré'), blank=True, default='')
    status = models.CharField(_('Statut'), max_length=20, choices=Status.choices, default=Status.PENDING)
    last_error = models.TextField(_('Dernière erreur'), blank=True, default='')
    expires_at = models.DateTimeField(_('Expiration du token'), null=True, blank=True)
    created_at = models.DateTimeField(_('Date de création'), auto_now_add=True)
    updated_at = models.DateTimeField(_('Date de mise à jour'), auto_now=True)

    class Meta:
        verbose_name = _('Credential de canal')
        verbose_name_plural = _('Credentials de canaux')
        constraints = [models.UniqueConstraint(fields=['organization', 'channel'], name='unique_org_channel')]

    def set_secret(self, value: str):
        from services.channel_crypto import encrypt_secret
        self.secret = encrypt_secret(value) if value else ''

    def get_secret(self) -> str:
        from services.channel_crypto import decrypt_secret
        return decrypt_secret(self.secret) if self.secret else ''

    def set_refresh_secret(self, value: str):
        from services.channel_crypto import encrypt_secret
        self.refresh_secret = encrypt_secret(value) if value else ''

    def get_refresh_secret(self) -> str:
        from services.channel_crypto import decrypt_secret
        return decrypt_secret(self.refresh_secret) if self.refresh_secret else ''

    def __str__(self):
        return f'{self.organization} / {self.channel} ({self.status})'


class Notification(models.Model):
    class Types(models.TextChoices):
        INTERVIEW_REMINDER = 'interview_reminder', _("Rappel d'entretien")
        TEST_COMPLETED = 'test_completed', _("Test terminé")
        NEW_APPLICATION = 'new_application', _("Nouvelle candidature")
        CONTRACT_SENT = 'contract_sent', _("Contrat envoyé")
        CONTRACT_SIGNED = 'contract_signed', _("Contrat signé")

    organization = models.ForeignKey(
        'organizations.Organization', on_delete=models.CASCADE, related_name='notifications', verbose_name=_('Organisation')
    )
    type = models.CharField(_('Type de notification'), max_length=50, choices=Types.choices)
    title = models.CharField(_('Titre'), max_length=255)
    message = models.TextField(_('Message'))
    is_read = models.BooleanField(_('Lu'), default=False)
    created_at = models.DateTimeField(_('Date de création'), auto_now_add=True)

    related_application = models.ForeignKey(
        'jobs.JobApplication', on_delete=models.CASCADE, related_name='notifications', verbose_name=_('Candidature associée'),
        null=True, blank=True
    )
    related_evaluation = models.ForeignKey(
        'evaluations.Evaluation', on_delete=models.CASCADE, related_name='notifications', verbose_name=_('Évaluation associée'),
        null=True, blank=True
    )

    class Meta:
        verbose_name = _('Notification')
        verbose_name_plural = _('Notifications')
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.get_type_display()}] {self.title}"


class UserNotification(models.Model):
    """Notifications pour les candidats/utilisateurs"""
    class Types(models.TextChoices):
        EVALUATION_ASSIGNED = 'evaluation_assigned', _("Évaluation assignée")
        INTERVIEW_SCHEDULED = 'interview_scheduled', _("Entretien programmé")
        APPLICATION_ACCEPTED = 'application_accepted', _("Candidature acceptée - Recruté")
        TRAINING_ASSIGNED = 'training_assigned', _("Formation assignée")
        APPLICATION_REJECTED = 'application_rejected', _("Candidature rejetée")
        APPLICATION_SHORTLISTED = 'application_shortlisted', _("Candidature présélectionnée")
        CONTRACT_SENT = 'contract_sent', _("Contrat envoyé")
        CONTRACT_SIGNED = 'contract_signed', _("Contrat signé")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='user_notifications', verbose_name=_('Utilisateur')
    )
    type = models.CharField(_('Type de notification'), max_length=50, choices=Types.choices)
    title = models.CharField(_('Titre'), max_length=255)
    message = models.TextField(_('Message'))
    is_read = models.BooleanField(_('Lu'), default=False)
    created_at = models.DateTimeField(_('Date de création'), auto_now_add=True)

    related_application = models.ForeignKey(
        'jobs.JobApplication', on_delete=models.CASCADE, related_name='user_notifications', verbose_name=_('Candidature associée'),
        null=True, blank=True
    )
    related_evaluation = models.ForeignKey(
        'evaluations.Evaluation', on_delete=models.CASCADE, related_name='user_notifications', verbose_name=_('Évaluation associée'),
        null=True, blank=True
    )
    related_training = models.ForeignKey(
        'learning.Course', on_delete=models.CASCADE, related_name='user_notifications', verbose_name=_('Formation associée'),
        null=True, blank=True
    )

    class Meta:
        verbose_name = _('Notification Utilisateur')
        verbose_name_plural = _('Notifications Utilisateur')
        ordering = ['-created_at']

    def __str__(self):
        return f"[{self.get_type_display()}] {self.title} - {self.user.email}"
