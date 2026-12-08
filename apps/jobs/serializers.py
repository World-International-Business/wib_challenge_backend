from django.urls import reverse
from drf_writable_nested import WritableNestedModelSerializer
from rest_framework import serializers

from apps.organizations.models import Organization
from .models import JobCategory, JobOffer, JobApplication, RecruitmentDecisionEvent, CandidateVerification
from ..core.models import Technology
from ..core.serializers import TagsSerializerField
from apps.evaluations.models import SubmissionAttempt


class RecruitmentDecisionOptionsSerializer(serializers.Serializer):
    status = serializers.CharField()
    version = serializers.IntegerField()
    policy_version = serializers.CharField()
    allowed_statuses = serializers.ListField(child=serializers.CharField())
    reason_required_for = serializers.ListField(child=serializers.CharField())


class RecruitmentDecisionRequestSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=JobApplication.ApplicationStatus.choices)
    reason = serializers.CharField(required=False, allow_blank=True)
    expected_version = serializers.IntegerField(required=False, min_value=0)
    recruitment_details = serializers.CharField(required=False, allow_blank=True)


class RecruitmentDecisionEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = RecruitmentDecisionEvent
        fields = ['id', 'actor', 'created_at', 'from_status', 'to_status', 'reason', 'policy_version']
        read_only_fields = fields


class JobCategorySerializer(serializers.ModelSerializer):
    job_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = JobCategory
        fields = "__all__"
        read_only_fields = ['slug']


class JobCategoryListSerializer(serializers.ModelSerializer):
    class Meta:
        model = JobCategory
        fields = ['id', 'title', 'slug']


class OrganizationBasicSerializer(serializers.ModelSerializer):
    class Meta:
        model = Organization
        fields = ['id', 'name', 'logo', 'city', 'country']


class JobOfferListSerializer(serializers.ModelSerializer):
    company = OrganizationBasicSerializer(read_only=True)
    poste = JobCategoryListSerializer(read_only=True)
    applicants_count = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = JobOffer
        fields = [
            'id', 'title', 'slug', 'company', 'poste', 'job_type',
            'experience_level', 'location', 'remote_allowed', 'salary',
            'currency', 'featured', 'published_at','expires_at','status','updated_at','skills',
            'attachments', 'required_documents', 'applicants_count'
        ]

    def get_applicants_count(self, obj):
        """Retourne le nombre de candidatures pour cette offre"""
        return obj.applications.count()


class JobOfferDetailSerializer(serializers.ModelSerializer):
    company = OrganizationBasicSerializer(read_only=True)
    poste = JobCategorySerializer(read_only=True)
    skills = serializers.SlugRelatedField(slug_field='name', read_only=True, many=True)

    class Meta:
        model = JobOffer
        fields = [
            'id', 'title', 'slug', 'company', 'poste', 'description',
            'responsibilities', 'requirements', 'benefits', 'salary',
            'currency', 'job_type', 'experience_level',
            'location', 'remote_allowed', 'application_url', 'application_email',
            'status', 'featured', 'created_at', 'updated_at', 'published_at',
            'expires_at', 'skills', 'attachments', 'required_documents',
            'technical_evaluation', 'psychotech_evaluation', 'personality_evaluation'
        ]


class PosteFlexibleField(serializers.PrimaryKeyRelatedField):
    """Accepte un ID de catégorie ou un titre (résolu/créé automatiquement)."""

    def to_internal_value(self, data):
        if isinstance(data, str) and not data.strip().isdigit():
            obj, _ = JobCategory.objects.get_or_create(title=data.strip()[:100])
            return obj
        return super().to_internal_value(data)


class JobOfferCreateUpdateSerializer(WritableNestedModelSerializer):
    skills = TagsSerializerField(slug_field='name', many=True, queryset=Technology.objects.all(), required=False)
    poste = PosteFlexibleField(queryset=JobCategory.objects.all(), required=False, allow_null=True)
    poste_title = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = JobOffer
        fields = [
            'title', 'poste', 'description', 'responsibilities',
            'requirements', 'benefits', 'salary',
            'currency', 'job_type', 'experience_level', 'location',
            'remote_allowed', 'application_url', 'application_email',
            'status', 'featured', 'expires_at', 'skills', 'attachments', 'required_documents',
            'technical_evaluation', 'psychotech_evaluation', 'personality_evaluation', 'poste_title'
        ]

    def validate(self, attrs):
        title = attrs.pop('poste_title', '')
        if not attrs.get('poste'):
            title = title or (self.instance.poste.title if self.instance and self.instance.poste_id else '')
            if not title:
                raise serializers.ValidationError({'poste': 'Ce champ est obligatoire.'})
            attrs['poste'], _ = JobCategory.objects.get_or_create(title=title.strip()[:100])
        return attrs


class OfferGenerationErrorSerializer(serializers.Serializer):
    error = serializers.CharField()
    code = serializers.CharField()


class GenerateJobOfferSerializer(serializers.Serializer):
    prompt = serializers.CharField(write_only=True, max_length=20000)
    title = serializers.CharField(required=False, allow_blank=True, max_length=255)
    poste = serializers.CharField(required=False, allow_blank=True, max_length=100)
    description = serializers.CharField(required=False, allow_blank=True, max_length=20000)
    responsibilities = serializers.CharField(required=False, allow_blank=True, max_length=20000)
    requirements = serializers.CharField(required=False, allow_blank=True, max_length=20000)
    benefits = serializers.CharField(required=False, allow_blank=True, max_length=20000)
    analyze = serializers.CharField(read_only=True)
    skills = serializers.ListField(child=serializers.CharField(max_length=100), required=False, max_length=50)



def email_resume_url(application):
    receipt = getattr(application, 'email_receipt', None)
    if receipt and receipt.resume_file and not application.resume:
        return reverse('organizations:email-inboxes-resume', kwargs={'pk': receipt.inbox_id, 'message_id': receipt.pk})
    return None


class CandidateVerificationSerializer(serializers.ModelSerializer):
    """Lecture seule : id, type de contrôle, statut, rapport et dates."""

    class Meta:
        model = CandidateVerification
        fields = ['id', 'check_type', 'status', 'report', 'checked_at', 'created_at', 'updated_at']
        read_only_fields = fields


class JobApplicationSerializer(serializers.ModelSerializer):
    use_profile = serializers.BooleanField(required=False, write_only=True)
    profession = serializers.SerializerMethodField(read_only=True)
    location = serializers.SerializerMethodField(read_only=True)
    tech_test_status = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = JobApplication
        fields = '__all__'
        validators = []
        extra_kwargs = {
            'ai_analysis': {'read_only': True},
            'ai_decision': {'read_only': True},
            'job_offer': {'required': False},
            'user': {'required': False}
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        private_resume = email_resume_url(instance)
        if private_resume:
            data['resume'] = private_resume
        return data

    def get_profession(self, obj):
        """Retourne la profession du candidat depuis son profil"""
        if obj.user and hasattr(obj.user, 'profile'):
            return obj.user.profile.profession.title if obj.user.profile.profession else None
        return None

    def get_location(self, obj):
        """Retourne l'adresse du candidat depuis son profil"""
        if obj.user and hasattr(obj.user, 'profile'):
            return obj.user.profile.location
        return None

    def get_tech_test_status(self, obj: JobApplication) -> str:
        """Retourne le statut du test technique associé à cette candidature.

        Valeurs possibles pour le frontend :
        - not_sent    : aucun test assigné
        - sent        : test assigné mais aucune tentative encore
        - in_progress : tentative en cours, non terminée
        - passed      : test terminé avec score jugé suffisant
        - failed      : test terminé avec score insuffisant
        """

        evaluation = getattr(obj, 'assigned_evaluation', None)
        if not evaluation:
            return "not_sent"

        # Récupérer les tentatives pour cette évaluation et ce candidat
        from django.db.models import Q

        attempts_qs = SubmissionAttempt.objects.filter(
            evaluation=evaluation,
        )

        # Lier la tentative soit via le candidat externe (email), soit via l'utilisateur
        candidate_filter = Q()
        if obj.applicant_email:
            candidate_filter |= Q(participant__candidate__email=obj.applicant_email)
        if obj.user_id:
            candidate_filter |= Q(participant__user=obj.user)

        attempts_qs = attempts_qs.filter(candidate_filter).select_related('submission')

        if not attempts_qs.exists():
            # Test assigné mais aucune tentative encore
            return "sent"

        latest = attempts_qs.order_by('-started_at').first()

        if not latest:
            return "sent"

        if latest.is_completed and latest.submission:
            # Calculer une moyenne sur 20 pour décider passed / failed
            score = latest.submission.score or 0
            max_score = evaluation.max_score or 1
            try:
                avg_on_20 = float(score) * 20.0 / float(max_score)
            except Exception:
                avg_on_20 = 0.0

            # Seuil simple : 10/20 et plus = réussite
            return "passed" if avg_on_20 >= 10.0 else "failed"

        # Une tentative existe mais n'est pas encore complétée
        return "in_progress"

    def validate(self, attrs):
        # Validation CV/profil
        if not attrs.get('use_profile') and not attrs.get('resume'):
            raise serializers.ValidationError('Vous devez fournir un cv ou un profil')
        if attrs.get('use_profile') and attrs.get('resume'):
            raise serializers.ValidationError('Vous ne pouvez pas fournir un cv et un profil')
        attrs.pop('use_profile', None)
        
        # Note: La validation des documents additionnels est gérée dans la vue apply()
        # car les fichiers ne sont pas dans attrs mais dans request.FILES
        
        return attrs


class JobMatchRequestSerializer(serializers.Serializer):
    """Schéma réduit d'une offre d'emploi pour l'endpoint /jobs/match."""
    title = serializers.CharField()
    description = serializers.CharField()
    responsibilities = serializers.CharField()
    requirements = serializers.CharField()
    benefits = serializers.CharField()
    # Le service de match accepte n'importe quelle chaîne pour jobType
    jobType = serializers.CharField(required=False, allow_blank=True, default="")
    experienceLevel = serializers.CharField(required=False, allow_blank=True, default="")
    location = serializers.CharField()
    remoteAllowed = serializers.BooleanField(required=False, default=False)
    featured = serializers.BooleanField(required=False, default=False)
    skills = serializers.ListField(child=serializers.CharField(), allow_empty=True, required=False, default=list)


class JobOfferMiniSerializer(serializers.ModelSerializer):
    category = serializers.SerializerMethodField()

    class Meta:
        model = JobOffer
        fields = ['id', 'title', 'category']

    def get_category(self, obj):
        poste = getattr(obj, 'poste', None)
        return poste.title if poste else None


class OrganizationApplicationSerializer(serializers.ModelSerializer):
    candidateName = serializers.CharField(source='applicant_name')
    candidateEmail = serializers.EmailField(source='applicant_email')
    resumeUrl = serializers.SerializerMethodField()
    receivedAt = serializers.DateTimeField(source='submitted_at')
    jobOffer = JobOfferMiniSerializer(source='job_offer', read_only=True)

    class Meta:
        model = JobApplication
        fields = [
            'id',
            'candidateName',
            'candidateEmail',
            'resumeUrl',
            'receivedAt',
            'source',
            'is_matched',
            'match_score',
            'jobOffer',
            'needs_human_review', 'review_reason', 'decision_version',
        ]

    def get_resumeUrl(self, obj: JobApplication):
        private_resume = email_resume_url(obj)
        if private_resume:
            return private_resume
        resume = getattr(obj, 'resume', None)
        try:
            return resume.url if resume else None
        except Exception:
            return None
