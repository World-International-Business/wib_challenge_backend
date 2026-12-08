from datetime import timedelta
import secrets
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiResponse, OpenApiExample
from rest_framework import generics, filters, status, mixins, serializers
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.generics import get_object_or_404
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated, IsAuthenticatedOrReadOnly, IsAdminUser, AllowAny
from rest_framework.response import Response
from rest_framework.generics import GenericAPIView
from rest_framework.views import APIView
import os
import json
from urllib.parse import quote
import requests

from services.cv_analyzer import analyze_job_application
from apps.organizations.models import RecruitmentEmailInbox
from apps.organizations.serializers.email import EmailSyncSerializer
from services.generate_offer import generate_offer, OfferGenerationError
from services.users_job_suggestions import get_users_suggestions_for_job
from wib_challenge.pagination import paginated_response
from wib_challenge.permissions import ReadOnly
from .filters import JobOfferFilter, JobApplicationFilter
from .models import JobCategory, JobOffer, JobApplication, JobApplicationEvaluation, JobApplicationAnalysis, OfferConversation
from .permissions import CanAccessJobApplication, IsCompanyOwnerOrReadOnly
from .serializers import (
    JobCategorySerializer, JobCategoryListSerializer,
    JobOfferListSerializer, JobOfferDetailSerializer,
    JobOfferCreateUpdateSerializer, GenerateJobOfferSerializer, JobApplicationSerializer,
    OrganizationApplicationSerializer, RecruitmentDecisionEventSerializer,
    RecruitmentDecisionOptionsSerializer, RecruitmentDecisionRequestSerializer, OfferGenerationErrorSerializer,
    CandidateVerificationSerializer,
)
from ..accounts.permissions import IsOrganization
from ..accounts.serializers import UserSerializer
from .serializers import JobMatchRequestSerializer
from apps.evaluations.models import Candidate, EvaluationInvitation, SubmissionAttempt, Participant
from apps.evaluations.utils import send_invitation_email
from apps.accounts.models import User
from apps.organizations.models import Notification, UserNotification


logger = logging.getLogger(__name__)


@extend_schema(tags=['Offres d\'emploi'])
class JobCategoryViewSet(viewsets.ModelViewSet):
    """
    ViewSet pour les catégories d'emploi (lecture seule uniquement)
    """
    queryset = JobCategory.objects.annotate(
        job_count=Count('job_offers', filter=Q(job_offers__status='published'))
    )
    serializer_class = JobCategorySerializer
    permission_classes = [IsAdminUser | IsOrganization | ReadOnly]

    def get_serializer_class(self):
        if self.action == 'list':
            return JobCategoryListSerializer
        return JobCategorySerializer


@extend_schema(tags=['Offres d\'emploi'])
class JobOfferViewSet(viewsets.ModelViewSet):
    """
      ViewSet pour les offres d'emploi avec toutes les opérations CRUD
    """
    queryset = JobOffer.objects.select_related('company', 'poste')
    permission_classes = [IsAuthenticatedOrReadOnly, IsCompanyOwnerOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = JobOfferFilter
    search_fields = ['title', 'description', 'company__name', 'location']
    ordering_fields = ['created_at', 'published_at', 'salary']
    ordering = ['-created_at']

    def get_queryset(self):
        queryset = super().get_queryset()

        if hasattr(self.request.user, 'organization'):
            queryset = queryset.filter(
                Q(company=self.request.user.organization) |
                Q(status=JobOffer.Status.PUBLISHED)
            )
        else:
            queryset = queryset.filter(status=JobOffer.Status.PUBLISHED)

        return queryset

    def get_serializer_class(self):
        if self.action == 'list':
            return JobOfferListSerializer
        elif self.action == 'generate':
            return GenerateJobOfferSerializer
        elif self.action in ['create', 'update', 'partial_update']:
            return JobOfferCreateUpdateSerializer
        return JobOfferDetailSerializer

    def perform_create(self, serializer):
        serializer.save(company=self.request.user.organization)
    
    @action(detail=False, methods=['get'], url_path='slug/<slug:slug>/')
    def get_by_slug(self, request, slug=None):
        """Récupérer une offre d'emploi par son slug"""
        job = self.get_queryset().filter(slug=slug).first()
        if not job:
            return Response(status=status.HTTP_404_NOT_FOUND)

        serializer = self.get_serializer(instance=job)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def featured(self, request):
        """Récupérer les offres d'emploi mises en avant"""
        featured_jobs = self.get_queryset().filter(
            featured=True,
            status='published'
        ).order_by('-published_at')

        page = self.paginate_queryset(featured_jobs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(featured_jobs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def recent(self, request):
        """Récupérer les offres d'emploi récentes"""
        recent_jobs = self.get_queryset().filter(
            status='published'
        ).order_by('-published_at')

        page = self.paginate_queryset(recent_jobs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(recent_jobs, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def publish(self, request, pk=None):
        """Publier une offre d'emploi et déclencher la diffusion multi-canaux"""
        from services.offer_distribution import publish_offer

        job = self.get_object()
        result = publish_offer(job)
        OfferConversation.objects.filter(job_offer=job).update(state=OfferConversation.State.PUBLISHED)

        serializer = self.get_serializer(job)
        return Response({**result, 'offer': serializer.data})

    @action(detail=True, methods=['post'])
    def distribute(self, request, pk=None):
        """Relancer la diffusion d'une offre sur tous les canaux ou un canal précis"""
        from services.offer_distribution import distribute_offer

        job = self.get_object()
        channels = request.data.get('channels')
        if channels is not None and not isinstance(channels, list):
            return Response({'detail': "'channels' doit être une liste de noms de canaux."}, status=400)
        return Response({'channels': distribute_offer(job, channels=channels)})

    @action(detail=True, methods=['post'])
    def unpublish(self, request, pk=None):
        """Dépublier une offre d'emploi"""
        job = self.get_object()
        job.status = JobOffer.Status.DRAFT
        job.published_at = None
        job.save()

        serializer = self.get_serializer(job)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def mark_filled(self, request, pk=None):
        """Marquer une offre comme fermée"""
        job = self.get_object()
        job.status = JobOffer.Status.FILLED
        job.save()

        serializer = self.get_serializer(job)
        return Response(serializer.data)

    @extend_schema(
        request=GenerateJobOfferSerializer,
        responses={200: GenerateJobOfferSerializer, 429: OfferGenerationErrorSerializer,
                   502: OfferGenerationErrorSerializer, 503: OfferGenerationErrorSerializer,
                   504: OfferGenerationErrorSerializer}
    )
    @action(detail=False, methods=['post'])
    def generate(self, request):
        serializer = GenerateJobOfferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            prompt_description = serializer.validated_data.pop('prompt')
            data = generate_offer(prompt_description, serializer.validated_data)
            serializer = GenerateJobOfferSerializer(data=data)
            if not serializer.is_valid():
                raise OfferGenerationError('ai_invalid_response', 'Le fournisseur IA a renvoyé des champs invalides. Réessayez.')
            return Response({**data, **serializer.validated_data})
        except OfferGenerationError as exc:
            logger.warning('Offer generation failed: %s', exc.code)
            return Response({'error': str(exc), 'code': exc.code}, status=exc.status_code)
        except Exception as exc:
            logger.error('Unexpected offer generation failure: %s', type(exc).__name__)
            return Response({'error': 'Une erreur interne empêche la génération de l’offre.', 'code': 'offer_generation_failed'}, status=500)

    @extend_schema(
        request=JobApplicationSerializer,
        responses={200: JobApplicationSerializer}
    )
    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def apply(self, request, pk=None):
        """
        Permet à un candidat de postuler une offre d'emploi.
        Gère l'upload de documents dynamiques selon les required_documents de l'offre.
        """
        from django.core.files.storage import default_storage
        from rest_framework.exceptions import ValidationError as DRFValidationError
        
        job_offer = self.get_object()
        if job_offer.expires_at and job_offer.expires_at <= timezone.now():
            return Response(
                {'code': 'OFFER_EXPIRED', 'detail': 'Cette offre est expirée.', 'fieldErrors': {}, 'metadata': {}},
                status=status.HTTP_409_CONFLICT,
            )
        if job_offer.status != JobOffer.Status.PUBLISHED:
            return Response(
                {'code': 'JOB_OFFER_CLOSED', 'detail': "Cette offre n'accepte plus de candidatures.", 'fieldErrors': {}, 'metadata': {}},
                status=status.HTTP_409_CONFLICT,
            )
        if hasattr(request.user, 'organization') and job_offer.company_id == request.user.organization.id:
            return Response(
                {'code': 'PERMISSION_DENIED', 'detail': "Vous ne pouvez pas postuler à votre propre offre.", 'fieldErrors': {}, 'metadata': {}},
                status=status.HTTP_403_FORBIDDEN,
            )
        if JobApplication.objects.filter(job_offer=job_offer).filter(
            Q(user=request.user) | Q(applicant_email__iexact=request.user.email)
        ).exclude(
            status=JobApplication.ApplicationStatus.REJECTED
        ).exists():
            return Response(
                {'code': 'APPLICATION_ALREADY_EXISTS', 'detail': 'Une candidature active existe déjà.', 'fieldErrors': {}, 'metadata': {}},
                status=status.HTTP_409_CONFLICT,
            )
        required_docs = job_offer.required_documents or []
        
        # Valider que tous les documents requis sont fournis
        doc_labels = {
            'portfolio': 'Portfolio',
            'diploma': 'Diplôme',
            'id_card': 'Pièce d\'identité',
            'work_permit': 'Permis de travail',
            'recommendation_letter': 'Lettre de recommandation',
            'certificate': 'Certificat professionnel',
            'transcript': 'Relevé de notes'
        }
        
        missing_docs = []
        for doc_type in required_docs:
            # CV et cover_letter sont gérés séparément par le serializer
            if doc_type in ['cv', 'cover_letter']:
                continue
            
            file_key = f'document_{doc_type}'
            if file_key not in request.FILES:
                label = doc_labels.get(doc_type, doc_type)
                missing_docs.append(label)
        
        if missing_docs:
            raise DRFValidationError({
                'detail': f'Documents manquants: {", ".join(missing_docs)}'
            })
        
        # Créer l'application
        serializer = JobApplicationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        application = serializer.save(
            job_offer=job_offer,
            user=request.user,
            applicant_name=request.user.get_full_name() or request.user.email,
            applicant_email=request.user.email,
        )
        
        # Uploader et sauvegarder les documents additionnels
        documents_saved = {}
        for doc_type in required_docs:
            if doc_type in ['cv', 'cover_letter']:
                continue
                
            file_key = f'document_{doc_type}'
            if file_key in request.FILES:
                uploaded_file = request.FILES[file_key]
                # Sauvegarder le fichier dans le dossier job_documents
                file_path = f'job_documents/{application.id}/{doc_type}_{uploaded_file.name}'
                saved_path = default_storage.save(file_path, uploaded_file)
                documents_saved[doc_type] = default_storage.url(saved_path)
        
        # Mettre à jour l'application avec les URLs des documents
        if documents_saved:
            application.documents = documents_saved
            application.save(update_fields=['documents'])

        # Analyse CV en arrière-plan (optionnel)
        if job_offer.company.auto_analyze_applications and getattr(settings, 'USE_CELERY_FOR_CV_ANALYSIS', False):
            try:
                from apps.jobs.tasks import analyze_job_application_task

                analyze_job_application_task.delay(application.id, automatic=True)
            except Exception:
                # On ne bloque pas la candidature si Celery/Redis n'est pas disponible
                pass
        
        serializer = JobApplicationSerializer(instance=application)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=None,
        parameters=[
            OpenApiParameter(name='application_id', type=int, location=OpenApiParameter.PATH)
        ],
        responses={200: JobApplicationSerializer}
    )
    @action(detail=True, methods=['post'], url_path='analyze/<int:application_id>')
    def analyze(self, request, pk=None, application_id=None):
        """
        Permet à un candidat de postuler une offre d'emploi.
        """
        job_offer = self.get_object()
        job_application = get_object_or_404(job_offer.applications.all(), pk=application_id)
        job_application = analyze_job_application(job_application, job_offer)
        serializer = JobApplicationSerializer(instance=job_application)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        request=None,
        responses=UserSerializer(many=True)
    )
    @action(detail=True, methods=['get'], url_path='suggest-users')
    def suggest_users(self, request, pk=None):
        users = get_users_suggestions_for_job(self.get_object())
        return paginated_response(self, users, UserSerializer)

    @extend_schema(
        request=None,
        responses={
            200: OpenApiResponse(
                description="Liste des candidatures avec statistiques",
                examples=[
                    OpenApiExample(
                        'Exemple de réponse',
                        value={
                            "statistics": {
                                "total": 25,
                                "pending": 15,
                                "shortlisted": 5,
                                "accepted": 3,
                                "rejected": 2
                            },
                            "applications": []
                        }
                    )
                ]
            )
        }
    )
    @action(detail=True, methods=['get'], url_path='applications')
    def get_applications(self, request, pk=None):
        """
        Récupère toutes les candidatures d'une offre avec statistiques par statut.
        Filtres disponibles: ?status=pending&applicant_name=John
        """
        job_offer = self.get_object()
        applications = job_offer.applications.select_related(
            'user', 
            'user__profile', 
            'user__profile__profession'
        ).all()
        
        # Appliquer les filtres
        filterset = JobApplicationFilter(request.GET, queryset=applications)
        filtered_applications = filterset.qs
        
        # Calculer les statistiques
        stats = applications.aggregate(
            total=Count('id'),
            pending=Count('id', filter=Q(status='pending')),
            shortlisted=Count('id', filter=Q(status='shortlisted')),
            accepted=Count('id', filter=Q(status='accepted')),
            rejected=Count('id', filter=Q(status='rejected'))
        )
        
        # Sérialiser les candidatures filtrées
        serializer = JobApplicationSerializer(filtered_applications, many=True)
        
        return Response({
            'statistics': stats,
            'applications': serializer.data
        })

    @extend_schema(
        summary="(Re)lancer l'analyse CV / matching pour toutes les candidatures d'une offre",
        description=(
            "Déclenche l'analyse CV pour toutes les candidatures de l'offre. "
            "Si Celery est activé, les analyses sont queue en arrière-plan. "
            "Sinon, l'analyse est exécutée de manière synchrone (peut prendre du temps)."
        ),
        responses={
            200: OpenApiResponse(description="Résultat du batch (queued ou processed)")
        },
    )
    @action(detail=True, methods=['post'], url_path='applications/recompute')
    def recompute_applications(self, request, pk=None):
        job_offer = self.get_object()

        applications = job_offer.applications.select_related('job_offer').all()
        total = applications.count()

        failures = []
        queued = 0
        processed = 0

        if getattr(settings, 'USE_CELERY_FOR_CV_ANALYSIS', False):
            try:
                from apps.jobs.tasks import analyze_job_application_task

                for application in applications:
                    try:
                        analyze_job_application_task.delay(application.id)
                        queued += 1
                    except Exception as e:
                        failures.append({'application_id': application.id, 'error': str(e)})

                return Response(
                    {
                        'status': 'queued',
                        'total': total,
                        'processed': 0,
                        'queued': queued,
                        'failed': len(failures),
                        'failures': failures,
                    },
                    status=status.HTTP_200_OK,
                )
            except Exception as e:
                return Response(
                    {
                        'status': 'celery_error',
                        'detail': str(e),
                    },
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )

        # Fallback synchrone
        for application in applications:
            try:
                analyze_job_application(application, job_offer, save=True)
                processed += 1
            except Exception as e:
                failures.append({'application_id': application.id, 'error': str(e)})

        return Response(
            {
                'status': 'processed',
                'total': total,
                'processed': processed,
                'queued': 0,
                'failed': len(failures),
                'failures': failures,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Statistiques globales des offres d'emploi",
        description="Retourne les statistiques globales des offres d'emploi de l'organisation connectée",
        responses={
            200: OpenApiResponse(
                description="Statistiques des offres d'emploi",
                examples=[
                    OpenApiExample(
                        'Exemple de réponse',
                        value={
                            "total": 10,
                            "published": 8,
                            "draft": 2,
                            "candidates": 25
                        }
                    )
                ]
            )
        }
    )
    @action(detail=False, methods=['get'], url_path='my-stats')
    def my_stats(self, request):
        """
        Retourne les statistiques globales des offres d'emploi de l'organisation connectée
        """
        # Vérifier que l'utilisateur a une organisation
        if not hasattr(request.user, 'organization') or not request.user.organization:
            return Response(
                {'error': 'Utilisateur non associé à une organisation'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Statistiques des offres
        job_offers = JobOffer.objects.filter(company=request.user.organization)
        stats = job_offers.aggregate(
            total=Count('id'),
            published=Count('id', filter=Q(status='published')),
            draft=Count('id', filter=Q(status='draft')),
            expired=Count('id', filter=Q(status='expired')),
            filled=Count('id', filter=Q(status='filled'))
        )
        
        # Nombre total de candidatures
        total_candidates = JobApplication.objects.filter(
            job_offer__company=request.user.organization
        ).count()
        
        stats['candidates'] = total_candidates
        
        return Response(stats)

    @extend_schema(
        summary="Importer les candidats matchés",
        description=(
            "Appelle l'API de matching pour cette offre et crée automatiquement "
            "des candidatures pour chaque candidat matché. Les candidatures sont marquées "
            "avec source='matched' pour les différencier des candidatures spontanées."
        ),
        responses={
            200: OpenApiResponse(
                description="Liste des candidatures créées",
                examples=[
                    OpenApiExample(
                        'Exemple de réponse',
                        value={
                            "created": 5,
                            "skipped": 2,
                            "errors": 0,
                            "applications": []
                        }
                    )
                ]
            )
        }
    )
    @action(detail=True, methods=['post'], url_path='import-matched-candidates')
    def import_matched_candidates(self, request, pk=None):
        """
        Analyse les CV des candidats pour cette offre et met à jour le score de matching.

        Cette implémentation n'appelle plus le service externe de matching, mais utilise
        le module local `services.cv_analyzer.analyze_job_application` pour chaque
        candidature existante liée à cette offre.
        """
        job_offer = self.get_object()

        # Récupérer toutes les candidatures existantes pour cette offre
        applications = job_offer.applications.select_related('job_offer').all()

        analyzed_count = 0
        error_count = 0
        analyzed_applications = []

        for application in applications:
            try:
                # Utilise le module local d'analyse de CV pour mettre à jour
                # ai_analysis, ai_decision, match_score, is_matched, etc.
                analyze_job_application(application, job_offer, save=True)
                analyzed_applications.append(application)
                analyzed_count += 1
            except Exception:
                error_count += 1

        serializer = JobApplicationSerializer(analyzed_applications, many=True)

        return Response({
            'processed': applications.count(),
            'analyzed': analyzed_count,
            'errors': error_count,
            'applications': serializer.data,
        }, status=status.HTTP_200_OK)


@extend_schema(tags=['Offres d\'emploi'])
class MyJobOffersView(generics.ListAPIView):
    """
    Vue pour lister les offres d'emploi de l'organisation connectée
    """
    serializer_class = JobOfferListSerializer
    queryset = JobOffer.objects.none()
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'job_type', 'experience_level']
    search_fields = ['title', 'description']
    ordering_fields = ['created_at', 'published_at']
    ordering = ['-created_at']

    def get_queryset(self):
        if getattr(self, 'swagger_fake_view', False) or not self.request.user.is_authenticated:
            return JobOffer.objects.none()
        if not hasattr(self.request.user, 'organization'):
            return JobOffer.objects.none()
        return JobOffer.objects.filter(
            company=self.request.user.organization
        ).select_related('company', 'poste')


@extend_schema(tags=['Offres d\'emploi'])
class JobSearchView(generics.ListAPIView):
    """
    Vue dédiée à la recherche d'offres d'emploi
    """
    serializer_class = JobOfferListSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = JobOfferFilter
    search_fields = ['title', 'description', 'company__name', 'location', 'requirements']
    ordering_fields = ['created_at', 'published_at', 'salary']
    ordering = ['-published_at']

    def get_queryset(self):
        return JobOffer.objects.filter(
            status='published'
        ).select_related('company', 'poste')


@extend_schema(tags=['Offres d\'emploi'])
class JobApplicationViewSet(mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    """
    ViewSet pour les applications d'emploi
    """
    queryset = JobApplication.objects.all()
    serializer_class = JobApplicationSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = JobApplicationFilter
    permission_classes = [CanAccessJobApplication]
    search_fields = ['applicant_name', 'applicant_email']
    ordering_fields = ['submitted_at', 'status']
    ordering = ['-submitted_at']

    def get_queryset(self):
        queryset = JobApplication.objects.select_related(
            'job_offer',
            'job_offer__company',
            'user',
            'user__profile',
            'user__profile__profession'
        )
        if getattr(self, 'swagger_fake_view', False) or not self.request.user.is_authenticated:
            return queryset.none()
        if self.request.user.is_staff:
            return queryset
        if hasattr(self.request.user, 'organization'):
            return queryset.filter(job_offer__company=self.request.user.organization)
        return queryset.filter(user=self.request.user)

    @action(detail=False, methods=['get'], url_path='me')
    def me(self, request):
        queryset = self.filter_queryset(self.get_queryset().filter(user=request.user))
        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page if page is not None else queryset, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        summary="Lister toutes les candidatures de l'organisation",
        description=(
            "Retourne les candidatures de toutes les offres de l'organisation connectée, "
            "avec possibilité de filtrer par offre, source et recherche sur le nom/email candidat."
        ),
        parameters=[
            OpenApiParameter(name='organization', type=int, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='job_offer', type=int, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='source', type=str, location=OpenApiParameter.QUERY),
            OpenApiParameter(name='search', type=str, location=OpenApiParameter.QUERY),
        ],
        responses={200: OrganizationApplicationSerializer(many=True)},
    )
    @action(detail=False, methods=['get'], url_path='organization')
    def list_by_organization(self, request):
        """Endpoint `/jobs/applications/organization/` pour CvMails.

        Utilise l'organisation de l'utilisateur connecté comme source de vérité
        et applique les filtres demandés par le frontend.
        """
        from django.db.models import Q

        # Sécurité : l'utilisateur doit être lié à une organisation
        user_org = getattr(request.user, 'organization', None)
        if not user_org:
            return Response(
                {'detail': 'Utilisateur non associé à une organisation'},
                status=status.HTTP_403_FORBIDDEN,
            )

        org_param = request.query_params.get('organization')
        if org_param and str(org_param) != str(user_org.id):
            return Response(
                {'detail': "Vous ne pouvez consulter que les candidatures de votre organisation."},
                status=status.HTTP_403_FORBIDDEN,
            )

        queryset = self.filter_queryset(self.get_queryset().filter(job_offer__company=user_org))

        # Filtres supplémentaires
        job_offer_id = request.query_params.get('job_offer')
        source = request.query_params.get('source')
        search = request.query_params.get('search')

        if job_offer_id:
            queryset = queryset.filter(job_offer_id=job_offer_id)

        if source:
            queryset = queryset.filter(source=source)

        if search:
            queryset = queryset.filter(
                Q(applicant_name__icontains=search)
                | Q(applicant_email__icontains=search)
            )

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = OrganizationApplicationSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = OrganizationApplicationSerializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="Synchroniser les boîtes candidatures de l’organisation connectée",
        description=(
            "Compatibilité : demande une synchronisation asynchrone des connexions email activées et vérifiées "
            "de votre organisation uniquement. Consulter GET /api/email-inboxes/ pour suivre le résultat."
        ),
        request=None,
        responses={202: EmailSyncSerializer, 400: OpenApiResponse(description='Aucune boîte activée et vérifiée.'),
                   503: OpenApiResponse(description='File indisponible ; la synchronisation périodique réessaiera.')},
    )
    @action(detail=False, methods=['post'], url_path='sync-email-applications')
    def sync_email_applications(self, request):
        """Endpoint pour déclencher l'import des candidatures email (IMAP).

        À utiliser depuis le frontend via un bouton "Actualiser les candidatures email".
        Seuls les utilisateurs liés à une organisation peuvent l'appeler.
        """
        if not hasattr(request.user, 'organization') or not request.user.organization:
            return Response(
                {'detail': 'Accès réservé aux comptes organisation.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        ids = list(RecruitmentEmailInbox.objects.filter(
            organization=request.user.organization, enabled=True, verified_at__isnull=False,
        ).values_list('pk', flat=True))
        if not ids:
            return Response({'detail': 'Connectez, testez puis activez une boîte dans /api/email-inboxes/.'},
                            status=status.HTTP_400_BAD_REQUEST)
        RecruitmentEmailInbox.objects.filter(pk__in=ids).update(next_sync_at=timezone.now())
        try:
            from apps.jobs.tasks import sync_recruitment_inbox
            for inbox_id in ids:
                sync_recruitment_inbox.delay(inbox_id)
        except Exception:
            return Response({'status': 'pending', 'errorCode': 'queue_unavailable'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({'status': 'queued', 'inboxIds': ids}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="Données extraites et analyse IA pour une candidature",
        description=(
            "Retourne les données structurées extraites du CV ou du profil candidat, "
            "ainsi que l'analyse IA associée à une candidature donnée."
        ),
        responses={
            200: OpenApiResponse(
                description="Données d'analyse de la candidature",
            )
        },
    )
    @action(detail=True, methods=['get'], url_path='extracted-data')
    def extracted_data(self, request, pk=None):
        """Expose JobApplicationAnalysis.extracted_data et analysis_markdown pour le frontend.

        Permet d'afficher proprement les informations extraites du CV ou du profil
        du candidat, sans avoir à reparser le CV côté frontend.
        """
        application = self.get_object()

        try:
            analysis = JobApplicationAnalysis.objects.get(application=application)
        except JobApplicationAnalysis.DoesNotExist:
            if not application.job_offer.company.auto_analyze_applications:
                return Response({'detail': 'Analyse automatique désactivée. Lancez une analyse manuelle.'},
                                status=status.HTTP_404_NOT_FOUND)
            email_receipt = getattr(application, 'email_receipt', None)
            if email_receipt and email_receipt.analysis_state in ('pending', 'processing'):
                return Response({'status': email_receipt.analysis_state, 'detail': 'Analyse email en file de traitement.'},
                                status=status.HTTP_202_ACCEPTED)
            # Si aucune analyse n'existe encore, tenter de la lancer immédiatement
            try:
                analyze_job_application(application, application.job_offer, save=True)
                analysis = JobApplicationAnalysis.objects.get(application=application)
            except Exception as e:
                return Response(
                    {
                        'detail': "Aucune analyse disponible pour cette candidature et l'analyse automatique a échoué.",
                        'error': str(e),
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        return Response(
            {
                'id': application.id,
                'applicant_name': application.applicant_name,
                'applicant_email': application.applicant_email,
                'source': application.source,
                'job_offer': application.job_offer_id,
                'status': application.status,
                'match_score': application.match_score,
                'is_matched': application.is_matched,
                'ai_decision': application.ai_decision,
                'ai_analysis': application.ai_analysis,
                'analysis': {
                    'status': analysis.status,
                    'provider': analysis.provider,
                    'extracted_data': analysis.extracted_data,
                    'analysis_markdown': analysis.analysis_markdown,
                    'decision': analysis.decision,
                    'error': analysis.error,
                    'started_at': analysis.started_at,
                    'finished_at': analysis.finished_at,
                },
            }
        )

    @extend_schema(
        summary="Lancer (ou relancer) l'analyse CV d'une candidature",
        description=(
            "Queue l'analyse CV en arrière-plan via Celery si activé. "
            "Si Celery n'est pas activé/disponible, l'endpoint renvoie une réponse explicite."
        ),
        responses={200: OpenApiResponse(description="Analyse queue ou non disponible")},
    )
    @action(detail=True, methods=['post'], url_path='analyze')
    def queue_analysis(self, request, pk=None):
        application = self.get_object()

        if not getattr(settings, 'USE_CELERY_FOR_CV_ANALYSIS', False):
            try:
                analyze_job_application(application, application.job_offer, save=True)
                return Response({'status': 'processed'}, status=status.HTTP_200_OK)
            except Exception as e:
                from services.agent_workflow import set_human_review
                set_human_review(application.pk, reason='Analyse indisponible : intervention requise.')
                return Response(
                    {
                        'status': 'failed',
                        'detail': str(e),
                    },
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

        try:
            from apps.jobs.tasks import analyze_job_application_task

            analyze_job_application_task.delay(application.id)
            return Response({'status': 'queued'}, status=status.HTTP_200_OK)
        except Exception as e:
            return Response(
                {
                    'status': 'error',
                    'detail': str(e),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    @extend_schema(responses=RecruitmentDecisionOptionsSerializer)
    @action(detail=True, methods=['get'], url_path='decision-options')
    def decision_options(self, request, pk=None):
        from services.recruitment_decisions import decision_options

        return Response(decision_options(self.get_object(), request.user))

    @extend_schema(responses=RecruitmentDecisionEventSerializer(many=True))
    @action(detail=True, methods=['get'], url_path='decision-history')
    def decision_history(self, request, pk=None):
        from services.recruitment_decisions import require_recruiter

        application = self.get_object()
        require_recruiter(application, request.user)
        events = application.decision_events.all()
        page = self.paginate_queryset(events)
        if page is not None:
            return self.get_paginated_response(RecruitmentDecisionEventSerializer(page, many=True).data)
        return Response(RecruitmentDecisionEventSerializer(events, many=True).data)

    def destroy(self, request, *args, **kwargs):
        from django.db.models.deletion import ProtectedError
        from services.recruitment_decisions import require_recruiter

        application = self.get_object()
        require_recruiter(application, request.user)
        try:
            self.perform_destroy(application)
        except ProtectedError:
            return Response(
                {'detail': 'Cette candidature possède un historique protégé. Une procédure de conservation ou d’effacement est nécessaire.'},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=RecruitmentDecisionRequestSerializer, responses=JobApplicationSerializer)
    @action(detail=True, methods=['patch'], url_path='update-status')
    def update_status(self, request, pk=None):
        """
        Met à jour le statut d'une candidature et optionnellement les détails de recrutement.
        """
        application = self.get_object()
        new_status = request.data.get('status')
        recruitment_details = request.data.get('recruitment_details')
        
        if new_status not in dict(JobApplication.ApplicationStatus.choices):
            return Response(
                {'error': 'Statut invalide. Choix possibles: pending, shortlisted, accepted, rejected'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        from services.recruitment_decisions import change_application_status

        # Si des détails de recrutement sont fournis (pour le statut 'accepted')
        application, old_status = change_application_status(
            application_id=application.pk,
            actor=request.user,
            target=new_status,
            recruitment_details=recruitment_details,
            reason=request.data.get('reason', ''),
            expected_version=request.data.get('expected_version'),
        )
        
        # Créer des notifications pour le candidat selon le nouveau statut
        if application.user and old_status != new_status:
            from apps.organizations.models import UserNotification
            
            if new_status == 'accepted':
                UserNotification.objects.create(
                    user=application.user,
                    type='application_accepted',
                    title=f"Félicitations ! Vous êtes recruté(e)",
                    message=f"Votre candidature pour le poste de {application.job_offer.title} a été acceptée. Bienvenue dans l'équipe !",
                    related_application=application
                )
            elif new_status == 'rejected':
                UserNotification.objects.create(
                    user=application.user,
                    type='application_rejected',
                    title=f"Candidature pour {application.job_offer.title}",
                    message=f"Malheureusement, votre candidature pour le poste de {application.job_offer.title} n'a pas été retenue cette fois-ci.",
                    related_application=application
                )
            elif new_status == 'shortlisted':
                UserNotification.objects.create(
                    user=application.user,
                    type='application_shortlisted',
                    title=f"Candidature présélectionnée",
                    message=f"Bonne nouvelle ! Votre candidature pour le poste de {application.job_offer.title} a été présélectionnée.",
                    related_application=application
                )
        
        serializer = self.get_serializer(application)
        return Response(serializer.data)

    @extend_schema(
        summary="Contrôles de cohérence d'une candidature (vérifications)",
        description=(
            "GET : liste les 4 contrôles (references, diplomas, identity, legal) avec "
            "statut (pending, in_progress, validated, discrepancy), rapport et dates. "
            "POST {check_type} : relance manuellement un contrôle."
        ),
        request=None,
        responses={200: CandidateVerificationSerializer(many=True)},
    )
    @action(detail=True, methods=['get', 'post'], url_path='verifications')
    def verifications(self, request, pk=None):
        from services.candidate_verification import CHECK_TYPES, ensure_verifications, trigger_verification
        from services.recruitment_decisions import require_recruiter

        application = self.get_object()
        require_recruiter(application, request.user)
        if request.method == 'GET':
            checks = ensure_verifications(application)
            return Response(CandidateVerificationSerializer(checks, many=True).data)
        check_type = request.data.get('check_type') or request.data.get('checkType') or request.data.get('type')
        if check_type not in CHECK_TYPES:
            return Response(
                {'detail': "check_type attendu parmi : " + ', '.join(CHECK_TYPES)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        check = trigger_verification(application, check_type)
        return Response(CandidateVerificationSerializer(check).data, status=status.HTTP_202_ACCEPTED)

    @extend_schema(
        summary="Uploader / préparer le contrat (PDF) pour une candidature",
        request=None,
        responses={200: JobApplicationSerializer},
    )
    @action(detail=True, methods=['post'], url_path='contract/prepare', parser_classes=[MultiPartParser])
    def contract_prepare(self, request, pk=None):
        application = self.get_object()

        contract_file = request.FILES.get('contract_file')
        if not contract_file:
            return Response(
                {'error': 'contract_file est requis (multipart/form-data).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        application.contract_file = contract_file
        application.contract_status = JobApplication.ContractStatus.NOT_PREPARED
        application.save(update_fields=['contract_file', 'contract_status', 'updated_at'])

        serializer = self.get_serializer(application)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Envoyer le contrat par email au candidat (lien public tokenisé)",
        request=None,
        responses={200: OpenApiResponse(description="Contrat envoyé")},
    )
    @action(detail=True, methods=['post'], url_path='contract/send')
    def contract_send(self, request, pk=None):
        application = self.get_object()

        if not application.applicant_email:
            return Response(
                {'error': "Cette candidature n'a pas applicant_email."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not application.contract_file:
            return Response(
                {'error': "Aucun contrat n'est attaché à cette candidature. Uploadez d'abord contract_file."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        token = secrets.token_urlsafe(32)
        expires_at = timezone.now() + timedelta(days=7)

        application.contract_token = token
        application.contract_token_expires_at = expires_at
        application.contract_sent_at = timezone.now()
        application.contract_status = JobApplication.ContractStatus.SENT
        application.save(
            update_fields=[
                'contract_token',
                'contract_token_expires_at',
                'contract_sent_at',
                'contract_status',
                'updated_at',
            ]
        )

        frontend_base = os.getenv('FRONTEND_CONTRACT_URL', '').strip().rstrip('/')
        if frontend_base:
            contract_url = f"{frontend_base}/{token}"
        else:
            contract_url = request.build_absolute_uri(f"/api/jobs/contract/{token}/")

        org_name = getattr(getattr(request.user, 'organization', None), 'name', None) or "Notre équipe RH"
        job_title = application.job_offer.title
        candidate_name = application.applicant_name or ""
        deadline_str = expires_at.strftime('%d/%m/%Y à %H:%M')

        subject = f"Signature du contrat – {org_name} – {job_title}"

        text_message = (
            f"Bonjour {candidate_name},\n\n"
            f"Félicitations ! Suite à votre candidature, nous avons le plaisir de vous transmettre votre contrat pour le poste « {job_title} ».\n\n"
            f"Merci de le consulter et de le signer en suivant ce lien :\n"
            f"{contract_url}\n\n"
            f"Date limite de signature : {deadline_str}.\n\n"
            f"Si vous rencontrez la moindre difficulté (accès au lien, téléchargement, dépôt du document signé), répondez simplement à cet email et nous vous assisterons.\n\n"
            f"Cordialement,\n"
            f"{org_name}\n"
        )

        html_message = (
            f"<div style=\"font-family:Arial,Helvetica,sans-serif;line-height:1.5;color:#111\">"
            f"<p>Bonjour <strong>{candidate_name}</strong>,</p>"
            f"<p>Félicitations ! Suite à votre candidature, nous avons le plaisir de vous transmettre votre contrat pour le poste <strong>« {job_title} »</strong>.</p>"
            f"<p style=\"margin:20px 0\">"
            f"<a href=\"{contract_url}\" style=\"display:inline-block;padding:12px 18px;background:#0ea5e9;color:#fff;text-decoration:none;border-radius:8px\">Consulter et signer le contrat</a>"
            f"</p>"
            f"<p><strong>Date limite de signature :</strong> {deadline_str}.</p>"
            f"<p>En cas de difficulté (accès au lien, téléchargement, dépôt du document signé), répondez simplement à cet email et nous vous assisterons.</p>"
            f"<p>Cordialement,<br/>{org_name}</p>"
            f"</div>"
        )

        try:
            send_mail(
                subject,
                text_message,
                None,
                [application.applicant_email],
                html_message=html_message,
            )
        except Exception as e:
            return Response(
                {'error': 'Échec envoi email', 'detail': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        org = getattr(request.user, 'organization', None)
        if org:
            try:
                Notification.objects.create(
                    organization=org,
                    type=Notification.Types.CONTRACT_SENT,
                    title="Contrat envoyé",
                    message=(
                        f"Le contrat pour « {application.job_offer.title} » a été envoyé à "
                        f"{application.applicant_name} ({application.applicant_email})."
                    ),
                    related_application=application,
                )
            except Exception:
                pass

        if application.user_id:
            try:
                UserNotification.objects.create(
                    user=application.user,
                    type=UserNotification.Types.CONTRACT_SENT,
                    title="Contrat envoyé",
                    message=(
                        f"Votre contrat pour « {application.job_offer.title} » vous a été envoyé par email. "
                        f"Merci de le signer avant le {deadline_str}."
                    ),
                    related_application=application,
                )
            except Exception:
                pass

        return Response(
            {
                'status': 'sent',
                'token': token,
                'expiresAt': expires_at.isoformat(),
                'contractUrl': contract_url,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Assigner les 3 évaluations obligatoires (technique/psychotechnique/personnalité) à une candidature",
        request=None,
        responses={200: JobApplicationSerializer},
    )
    @action(detail=True, methods=['post'], url_path='assign-evaluations')
    def assign_evaluations(self, request, pk=None):
        application = self.get_object()
        job_offer = application.job_offer

        evaluations = [
            getattr(job_offer, 'technical_evaluation', None),
            getattr(job_offer, 'psychotech_evaluation', None),
            getattr(job_offer, 'personality_evaluation', None),
        ]

        if any(e is None for e in evaluations):
            return Response(
                {
                    'error': 'Les 3 évaluations ne sont pas configurées sur cette offre (technical/psychotech/personality).',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not application.applicant_email or not application.applicant_name:
            return Response(
                {
                    'error': 'Cette candidature ne contient pas applicant_email/applicant_name.',
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        from django.utils import timezone as dj_timezone
        from datetime import timedelta

        expires_at = dj_timezone.now() + timedelta(days=7)

        candidate, _ = Candidate.objects.get_or_create(
            email=application.applicant_email,
            defaults={
                'full_name': application.applicant_name,
                'owner': request.user,
            },
        )

        participant, _ = Participant.objects.get_or_create(
            candidate=candidate,
            defaults={'type': Participant.Type.CANDIDATE},
        )

        created_or_updated = []

        for evaluation in evaluations:
            invitation, _ = EvaluationInvitation.objects.update_or_create(
                evaluation=evaluation,
                candidate=candidate,
                defaults={
                    'expires_at': expires_at,
                },
            )

            SubmissionAttempt.objects.get_or_create(
                participant=participant,
                evaluation=evaluation,
            )

            jae, _ = JobApplicationEvaluation.objects.update_or_create(
                job_application=application,
                evaluation=evaluation,
                defaults={
                    'invitation': invitation,
                    'status': JobApplicationEvaluation.Status.ASSIGNED,
                },
            )

            created_or_updated.append(jae.id)

            try:
                send_invitation_email(request, invitation)
            except Exception:
                # En cas d'échec, on supprime l'invitation pour ne pas la voir dans les résultats
                invitation.delete()
                continue

        serializer = self.get_serializer(application)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Assigner une évaluation à une candidature",
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'evaluation_id': {'type': 'integer'},
                }
            }
        },
        responses={200: JobApplicationSerializer}
    )
    @action(detail=True, methods=['patch'], url_path='assign-evaluation')
    def assign_evaluation(self, request, pk=None):
        """
        Assigne une évaluation à une candidature.
        """
        application = self.get_object()
        evaluation_id = request.data.get('evaluation_id')
        
        if not evaluation_id:
            return Response(
                {'error': 'evaluation_id est requis'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            from apps.evaluations.models import Evaluation
            evaluation = Evaluation.objects.get(id=evaluation_id)
        except Evaluation.DoesNotExist:
            return Response(
                {'error': 'Évaluation non trouvée'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        application.assigned_evaluation = evaluation
        application.save(update_fields=['assigned_evaluation', 'updated_at'])

        # Créer ou récupérer un candidat externe à partir de la candidature
        # Le candidat n'est pas forcément un utilisateur inscrit dans le système
        if application.applicant_email and application.applicant_name:
            candidate, _ = Candidate.objects.get_or_create(
                email=application.applicant_email,
                defaults={
                    'full_name': application.applicant_name,
                    'owner': request.user,
                },
            )

            # Créer une invitation d'évaluation liée à ce candidat
            # Expiration par défaut : 7 jours à partir de maintenant
            from django.utils import timezone as dj_timezone
            from datetime import timedelta

            expires_at = dj_timezone.now() + timedelta(days=7)

            invitation, _ = EvaluationInvitation.objects.get_or_create(
                evaluation=evaluation,
                candidate=candidate,
                defaults={
                    'expires_at': expires_at,
                },
            )

            # Envoyer l'email d'invitation avec lien direct vers l'évaluation
            # Le contenu de l'email inclut déjà : nom du candidat, organisation, nom du test et lien
            try:
                send_invitation_email(request, invitation)
            except Exception:
                # En cas d'échec d'envoi de mail, on supprime l'invitation pour ne pas l'afficher côté résultats
                invitation.delete()

        # Créer une notification interne pour le candidat si c'est un utilisateur
        if application.user:
            from apps.organizations.models import UserNotification
            UserNotification.objects.create(
                user=application.user,
                type='evaluation_assigned',
                title=f"Évaluation assignée pour {application.job_offer.title}",
                message=f"Une évaluation '{evaluation.title}' vous a été assignée pour votre candidature au poste de {application.job_offer.title}.",
                related_application=application,
                related_evaluation=evaluation
            )

        serializer = self.get_serializer(application)
        return Response(serializer.data)

    @extend_schema(
        summary="Résultats d'évaluation pour une candidature",
        description=(
            "Retourne, pour une candidature donnée, les informations sur l'évaluation assignée "
            "et la dernière tentative du candidat (score, statut, etc.)."
        ),
        responses={200: JobApplicationSerializer}
    )
    @action(detail=True, methods=['get'], url_path='evaluation-results')
    def evaluation_results(self, request, pk=None):
        """Retourne les résultats d'évaluation d'une candidature (vue agrégée)."""
        application = self.get_object()

        job_offer = application.job_offer
        evaluations = [
            getattr(job_offer, 'technical_evaluation', None),
            getattr(job_offer, 'psychotech_evaluation', None),
            getattr(job_offer, 'personality_evaluation', None),
        ]

        evaluations = [e for e in evaluations if e is not None]
        if not evaluations:
            return Response({
                "applicationId": application.id,
                "jobOfferId": application.job_offer_id,
                "candidate": {
                    "name": application.applicant_name,
                    "email": application.applicant_email,
                },
                "evaluations": [],
                "globalScore": None,
            })

        from django.db.models import Q

        type_labels = {
            'technical': "Évaluation technique",
            'logical': "Évaluation logique",
            'personality': "Évaluation de personnalité",
            'psychotech': "Évaluation psychotechnique",
            'competition': "Compétition",
        }

        evaluation_payloads = []
        percent_scores = []

        for evaluation in evaluations:
            attempts_qs = SubmissionAttempt.objects.filter(evaluation=evaluation).select_related('submission', 'evaluation')
            candidate_filter = Q()
            if application.applicant_email:
                candidate_filter |= Q(participant__candidate__email=application.applicant_email)
            if application.user_id:
                candidate_filter |= Q(participant__user=application.user)
            attempts_qs = attempts_qs.filter(candidate_filter)

            latest_attempt = attempts_qs.order_by('-started_at').first()

            status_value = 'assigned'
            score = None
            max_score = evaluation.max_score
            avg_on_20 = None
            completed_at = None

            if latest_attempt:
                if latest_attempt.is_completed and latest_attempt.submission:
                    status_value = 'completed'
                    score = latest_attempt.submission.score
                    completed_at = latest_attempt.ended_at
                else:
                    status_value = 'started'

                if score is not None and max_score:
                    try:
                        avg_on_20 = float(score) * 20.0 / float(max_score)
                    except Exception:
                        avg_on_20 = None

            if score is not None and max_score:
                try:
                    percent_scores.append(float(score) * 100.0 / float(max_score))
                except Exception:
                    pass

            type_code = getattr(evaluation, 'evaluation_type', '') or ''
            type_label = type_labels.get(type_code, type_code or "Évaluation")

            evaluation_payloads.append({
                "evaluationId": evaluation.id,
                "attemptId": latest_attempt.id if latest_attempt else None,
                "type": type_code,
                "typeLabel": type_label,
                "title": evaluation.title,
                "status": status_value,
                "score": float(score) if score is not None else None,
                "maxScore": float(max_score) if max_score is not None else None,
                "averageOn20": avg_on_20,
                "completedAt": completed_at.isoformat() if completed_at else None,
            })

        global_score = None
        if len(percent_scores) == 3:
            try:
                global_score = sum(percent_scores) / 3.0
            except Exception:
                global_score = None

        payload = {
            "applicationId": application.id,
            "jobOfferId": application.job_offer_id,
            "candidate": {
                "name": application.applicant_name,
                "email": application.applicant_email,
            },
            "evaluations": evaluation_payloads,
            "globalScore": global_score,
        }

        return Response(payload, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Planifier un entretien pour une candidature",
        request={
            'application/json': {
                'type': 'object',
                'properties': {
                    'interview_date': {'type': 'string', 'format': 'date-time'},
                    'interview_duration': {'type': 'integer'},
                    'interview_link': {'type': 'string'},
                    'interview_type': {'type': 'string'},
                    'interview_notes': {'type': 'string'},
                }
            }
        },
        responses={200: JobApplicationSerializer}
    )
    @action(detail=True, methods=['patch'], url_path='schedule-interview')
    def schedule_interview(self, request, pk=None):
        """
        Planifie un entretien pour une candidature.
        """
        application = self.get_object()
        
        application.interview_date = request.data.get('interview_date')
        application.interview_duration = request.data.get('interview_duration', 40)
        application.interview_link = request.data.get('interview_link', '')
        application.interview_type = request.data.get('interview_type', 'individuel')
        application.interview_notes = request.data.get('interview_notes', '')
        
        application.save(update_fields=[
            'interview_date', 'interview_duration', 'interview_link', 
            'interview_type', 'interview_notes', 'updated_at'
        ])
        
        # Créer une notification pour le candidat
        if application.user and application.interview_date:
            from apps.organizations.models import UserNotification
            from datetime import datetime
            interview_date_str = datetime.fromisoformat(str(application.interview_date).replace('Z', '+00:00')).strftime('%d/%m/%Y à %H:%M')
            UserNotification.objects.create(
                user=application.user,
                type='interview_scheduled',
                title=f"Entretien programmé pour {application.job_offer.title}",
                message=f"Votre entretien pour le poste de {application.job_offer.title} est programmé le {interview_date_str}. Lien: {application.interview_link}",
                related_application=application
            )
        
        serializer = self.get_serializer(application)
        return Response(serializer.data)

    @extend_schema(
        summary="Récupérer tous les candidats recrutés de l'organisation",
        responses={200: JobApplicationSerializer(many=True)}
    )
    @action(detail=False, methods=['get'], url_path='recruited')
    def recruited(self, request):
        """
        Récupère tous les candidats avec le statut 'accepted' (recrutés) pour l'organisation connectée.
        """
        recruited_applications = self.get_queryset().filter(status='accepted').order_by('-updated_at')
        serializer = self.get_serializer(recruited_applications, many=True)
        return Response({'results': serializer.data})


@extend_schema(tags=["Offres d'emploi"], request=JobMatchRequestSerializer)
class JobMatchView(GenericAPIView):
    """Endpoint /jobs/match qui relaye une requête vers le service FastAPI de matching.

    Il prend un JSON réduit décrivant l'offre et l'encode dans le path
    de la route externe: http://celeryfastapi-213-32-91-101.traefik.me/match/{json}
    """
    serializer_class = JobMatchRequestSerializer
    permission_classes = []

    MATCH_SERVICE_URL = os.getenv(
        "JOB_MATCH_SERVICE_URL",
        "http://api-celery-fastapi-213-32-91-101.traefik.me/",
        # "http://localhost:8001",
    )

    @extend_schema(
        summary="Match d'un job avec des candidats",
        description=(
            "Effectue un matching entre une offre d'emploi et des candidats. "
            "Retourne une liste de candidats avec leurs informations de contact et d'éventuelles erreurs."
        ),
        request=JobMatchRequestSerializer,
        responses={
            200: OpenApiResponse(
                description="Liste des candidats avec leurs informations de contact",
                response={
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "candidateId": {"type": "string", "description": "Identifiant unique du candidat"},
                            "firstName": {"type": "string", "description": "Prénom du candidat"},
                            "lastName": {"type": "string", "description": "Nom de famille du candidat"},
                            "email": {"type": "string", "format": "email", "description": "Email du candidat"},
                            "phone": {"type": "string", "description": "Numéro de téléphone du candidat"},
                            "error": {"type": "string", "description": "Message d'erreur éventuel pour ce candidat"}
                        },
                        "required": ["candidateId", "firstName", "lastName", "email", "phone", "error"]
                    }
                }
            ),
            400: OpenApiResponse(description="Payload invalide"),
            502: OpenApiResponse(description="Erreur lors de l'appel au service externe"),
        },
        examples=[
            OpenApiExample(
                "Exemple de requête complète",
                value={
                    "title": "Senior Backend Engineer",
                    "description": "Développer des APIs scalables",
                    "responsibilities": "Concevoir, coder, tester",
                    "requirements": "5+ ans Python/Django",
                    "benefits": "Télétravail, BSPCE",
                    "jobType": "full_time",
                    "experienceLevel": "senior",
                    "location": "Paris",
                    "remoteAllowed": True,
                    "featured": True,
                    "skills": ["Python", "Django", "PostgreSQL"]
                },
                request_only=True
            ),
            OpenApiExample(
                "Exemple de réponse",
                value=[
                    {
                        "candidateId": "123e4567-e89b-12d3-a456-426614174000",
                        "firstName": "Jean",
                        "lastName": "Dupont",
                        "email": "jean.dupont@example.com",
                        "phone": "+33123456789",
                        "error": ""
                    },
                    {
                        "candidateId": "123e4567-e89b-12d3-a456-426614174001",
                        "firstName": "Marie",
                        "lastName": "Martin",
                        "email": "marie.martin@example.com",
                        "phone": "+33987654321",
                        "error": ""
                    }
                ],
                response_only=True
            )
        ],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Construire le JSON pour le service externe
        payload = serializer.validated_data
        # Adapter aux exigences du service FastAPI (champ 'id' requis et 'required_skills')
        # L'API FastAPI attend id en chaîne: convertissons systématiquement
        inbound_id = request.data.get("id", "0")
        try:
            outbound_id = str(inbound_id)
        except Exception:
            outbound_id = "0"

        outbound = {
            **payload,
            "id": outbound_id,
            "required_skills": payload.get("skills", []),
        }
        url = f"{self.MATCH_SERVICE_URL}/match"
        try:
            resp = requests.post(url, json=outbound, timeout=200)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_502_BAD_GATEWAY)

        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                data = resp.json()
            except Exception:
                data = {"raw": resp.text}
        else:
            data = {"raw": resp.text}

        # Si l'appel externe a échoué, renvoyer la réponse telle quelle
        if resp.status_code >= 400:
            return Response(data, status=resp.status_code)

        # Transformer la réponse (liste de {rank, candidateId, score}) en contacts candidats
        results = []
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        for item in items:
            try:
                # Supporter candidateId ou candidate_id
                cid_raw = None
                if isinstance(item, dict):
                    cid_raw = item.get("candidateId") if "candidateId" in item else item.get("candidate_id")
                cid_str = str(cid_raw) if cid_raw is not None else None

                if not cid_str:
                    results.append({
                        "candidateId": None,
                        "firstName": None,
                        "lastName": None,
                        "email": None,
                        "phone": None,
                        "error": "candidateId manquant"
                    })
                    continue

                user = User.objects.filter(pk=cid_str).first()
                if user is None:
                    results.append({
                        "candidateId": cid_str,
                        "firstName": None,
                        "lastName": None,
                        "email": None,
                        "phone": None,
                        "error": "candidat introuvable"
                    })
                else:
                    results.append({
                        "candidateId": str(user.id),
                        "firstName": user.first_name,
                        "lastName": user.last_name,
                        "email": user.email,
                        "phone": user.phone,
                    })
            except Exception as e:
                results.append({
                    "candidateId": None,
                    "firstName": None,
                    "lastName": None,
                    "email": None,
                    "phone": None,
                    "error": f"exception: {str(e)}"
                })

        return Response(results, status=status.HTTP_200_OK)


@extend_schema(tags=["Contrats"], exclude=False)
class PublicContractView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Récupérer les informations du contrat via un token public",
        responses={200: OpenApiResponse(description="Contrat trouvé"), 404: OpenApiResponse(description="Token invalide")},
    )
    def get(self, request, token: str):
        application = JobApplication.objects.filter(contract_token=token).select_related('job_offer').first()
        if not application:
            return Response({'detail': 'Token invalide'}, status=status.HTTP_404_NOT_FOUND)

        expires_at = application.contract_token_expires_at
        if expires_at and timezone.now() > expires_at:
            return Response({'detail': 'Token expiré'}, status=status.HTTP_410_GONE)

        contract_url = None
        try:
            contract_url = application.contract_file.url if application.contract_file else None
        except Exception:
            contract_url = None

        return Response(
            {
                'applicationId': application.id,
                'jobOfferId': application.job_offer_id,
                'jobTitle': application.job_offer.title,
                'candidate': {
                    'name': application.applicant_name,
                    'email': application.applicant_email,
                },
                'contractStatus': application.contract_status,
                'expiresAt': expires_at.isoformat() if expires_at else None,
                'contractFileUrl': contract_url,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(tags=["Contrats"], exclude=False)
class PublicContractUploadSignedView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = [MultiPartParser]

    @extend_schema(
        summary="Uploader le contrat signé (PDF) via token public",
        request=None,
        responses={200: OpenApiResponse(description="Contrat signé reçu")},
    )
    @transaction.atomic
    def post(self, request, token: str):
        from apps.jobs.agent_api import contract_application, contract_otp_verified
        from services.agent_workflow import record_event

        application = contract_application(token, lock=True)
        if not contract_otp_verified(application):
            return Response({'detail': 'Vérification OTP requise.'}, status=status.HTTP_403_FORBIDDEN)

        signed_file = request.FILES.get('signed_contract_file')
        if not signed_file:
            return Response(
                {'detail': 'signed_contract_file est requis (multipart/form-data).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if signed_file.size > 5 * 1024 * 1024 or signed_file.read(5) != b'%PDF-':
            return Response({'detail': 'Un PDF de 5 Mo maximum est requis.'}, status=400)
        signed_file.seek(0)
        application.signed_contract_file = signed_file
        application.contract_status = JobApplication.ContractStatus.SIGNED
        application.contract_signed_at = timezone.now()
        application.save(
            update_fields=['signed_contract_file', 'contract_status', 'contract_signed_at', 'updated_at']
        )

        record_event(application, 'contract.signed_pdf_received', human=True)
        if application.status == JobApplication.ApplicationStatus.ACCEPTED:
            from services.onboarding import initialize_onboarding
            initialize_onboarding(application)
        org = getattr(application.job_offer, 'company', None)
        if org:
            try:
                Notification.objects.create(
                    organization=org,
                    type=Notification.Types.CONTRACT_SIGNED,
                    title="Contrat signé reçu",
                    message=(
                        f"{application.applicant_name} ({application.applicant_email}) a déposé le contrat signé "
                        f"pour « {application.job_offer.title} »."
                    ),
                    related_application=application,
                )
            except Exception:
                pass

        if application.user_id:
            try:
                UserNotification.objects.create(
                    user=application.user,
                    type=UserNotification.Types.CONTRACT_SIGNED,
                    title="Contrat signé envoyé",
                    message=(
                        f"Votre contrat signé pour « {application.job_offer.title} » a bien été reçu par l'équipe RH."
                    ),
                    related_application=application,
                )
            except Exception:
                pass

        return Response(
            {
                'status': 'signed',
                'applicationId': application.id,
                'signedAt': application.contract_signed_at.isoformat() if application.contract_signed_at else None,
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(tags=['Métadonnées'], responses={200: serializers.Serializer})
class JobMetadataView(APIView):
    """
    Retourne les métadonnées pour les offres d'emploi (types, statuts, documents requis, etc.)
    Cette API permet au frontend d'afficher les listes déroulantes sans dupliquer les choix.
    """
    permission_classes = [AllowAny]
    serializer_class = serializers.Serializer
    
    def get(self, request):
        from apps.evaluations.models import ExperienceLevel
        
        # Utilisation de camelCase pour être cohérent avec le reste de l'API DRF
        return Response({
            'jobTypes': [
                {'value': choice[0], 'label': choice[1]} 
                for choice in JobOffer.JobType.choices
            ],
            'experienceLevels': [
                {'value': choice[0], 'label': choice[1]} 
                for choice in ExperienceLevel.choices
            ],
            'requiredDocumentTypes': [
                {'value': choice[0], 'label': choice[1]} 
                for choice in JobOffer.RequiredDocumentType.choices
            ],
            'statusChoices': [
                {'value': choice[0], 'label': choice[1]} 
                for choice in JobOffer.Status.choices
            ],
        })
