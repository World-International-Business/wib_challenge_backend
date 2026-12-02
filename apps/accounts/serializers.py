import json
import logging
import mimetypes
import urllib.request
import uuid
from traceback import print_exception

from decouple import config
from django.contrib.auth.hashers import make_password
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.utils.http import urlsafe_base64_decode
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import inline_serializer
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import User

logger = logging.getLogger(__name__)


class WithUserTokenObtainPairSerializer(TokenObtainPairSerializer):

    def validate(self, attrs):
        data = super().validate(attrs)
        data['data'] = UserSerializer(self.user, context=self.context).data
        return data


class PublisherSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(source='get_full_name', read_only=True)

    class Meta:
        model = User
        fields = ['id', 'username', 'role', 'picture', 'full_name']
        read_only_fields = ['id', 'username', 'role', 'picture']


class UserSerializer(serializers.ModelSerializer):
    profile = serializers.PrimaryKeyRelatedField(read_only=True)
    organization = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = User
        exclude = ('groups', 'user_permissions', 'is_superuser')
        read_only_fields = ['id', 'date_joined', 'last_login', 'is_active']
        extra_kwargs = {
            'password': {'write_only': True},
        }

    def validate_role(self, value):
        if value == User.Roles.ADMIN:
            raise serializers.ValidationError(
                _("Vous ne pouvez pas créer un compte admin."))
        return value

    def create(self, validated_data):
        from django.db import transaction
        with transaction.atomic():
            return User.objects.create_user(**validated_data)


class PasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        try:
            user = User.objects.get(email=value)
        except User.DoesNotExist:
            raise serializers.ValidationError(
                _("Il n'existe pas d'utilisateur avec cet email."))

        if not user.is_active:
            raise serializers.ValidationError(
                _("Cet utilisateur est désactivé."))

        return value


PasswordResetResponseSerializer = inline_serializer('PasswordResetResponseSerializer', fields={
    'detail': serializers.CharField(),
    'uidb64': serializers.CharField(),
    'token': serializers.CharField(),
    'verification_code': serializers.CharField(required=False)
})


class PasswordResetByCodeSerializer(serializers.Serializer):
    uidb64 = serializers.CharField()
    token = serializers.CharField()
    code = serializers.CharField(min_length=6, max_length=6)
    password = serializers.CharField(min_length=8)
    password_confirm = serializers.CharField()

    @staticmethod
    def _cache_key(user):
        return f'password_reset_code:{user.pk}'

    def validate_password_confirm(self, value):
        if value != self.initial_data.get('password'):
            raise serializers.ValidationError(_("Les mots de passe ne correspondent pas."))
        return value

    def validate(self, attrs):
        try:
            uid = urlsafe_base64_decode(attrs['uidb64']).decode()
            user = User.objects.get(pk=uid, is_active=True)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            raise serializers.ValidationError(_("L'utilisateur n'existe pas."))

        if not default_token_generator.check_token(user, attrs['token']):
            raise serializers.ValidationError(_("Le token est expiré ou invalide."))

        expected = cache.get(self._cache_key(user))
        if expected is None or str(expected) != attrs['code']:
            raise serializers.ValidationError({'code': _("Code de vérification invalide ou expiré.")})

        self.user = user
        return attrs

    def save(self):
        self.user.set_password(self.validated_data['password'])
        self.user.save(update_fields=['password'])
        cache.delete(self._cache_key(self.user))


class PasswordResetConfirmSerializer(serializers.Serializer):
    uidb64 = serializers.CharField()
    token = serializers.CharField()
    password = serializers.CharField(min_length=8)

    def validate(self, attrs):
        try:
            uid = urlsafe_base64_decode(attrs['uidb64']).decode()
            user = User.objects.filter(pk=uid).only('id').first()

            if not user:
                raise serializers.ValidationError(
                    _("L'utilisateur n'existe pas."))

            if not default_token_generator.check_token(user, attrs['token']):
                raise serializers.ValidationError(
                    _("Le token est expiré ou invalide."))

            User.objects.filter(pk=uid).update(
                password=make_password(attrs['password']))

        except (TypeError, ValueError, OverflowError):
            raise serializers.ValidationError(_("L'utilisateur n'existe pas."))

        return attrs


class PasswordChangeSerializer(serializers.Serializer):
    old_password = serializers.CharField()
    new_password = serializers.CharField(min_length=8)

    def validate_old_password(self, value):
        if self.context['request'].user.is_staff:
            return value

        if not self.context['request'].user.check_password(value):
            raise serializers.ValidationError(
                _("Le mot de passe actuel est incorrect."))
        return value

    def validate_new_password(self, value):
        if self.context['request'].user.check_password(value):
            raise serializers.ValidationError(
                _("Le nouveau mot de passe doit être différent de l'ancien."))
        return value

    def save(self, **kwargs):
        user = self.context['request'].user
        user.set_password(self.validated_data['new_password'])
        user.save(update_fields=['password'])

    @property
    def data(self):
        return {'message': _('Mot de passe changé')}


def _google_user_from_info(info, role=User.Roles.USER):
    """Crée ou récupère un User à partir des claims Google vérifiés."""
    email = info.get('email')
    if not email:
        raise ValidationError("Email introuvable dans le token")
    if not info.get('email_verified'):
        raise ValidationError("Email Google non vérifié")

    try:
        username = str(uuid.UUID(int=int(info.get('sub')), version=4)) if info.get('sub') else uuid.uuid4().hex
    except (TypeError, ValueError):
        username = uuid.uuid4().hex

    user, created = User.objects.get_or_create(email=email, defaults={
        "username": username,
        "first_name": info.get('given_name', info.get('name', '')).capitalize(),
        'last_name': info.get('family_name', '').capitalize(),
        "role": role
    })

    picture = info.get('picture')
    if created and picture:
        try:
            picture = (picture[:picture.rfind('=')] if '=' in picture else picture) + '=s1024-nu-c-d'
            response = urllib.request.urlopen(picture, timeout=5)
            ext = mimetypes.guess_extension(response.info().get_content_type()) or '.png'
            user.picture.save(name=str(info.get('sub')) + ext, content=ContentFile(response.read()))
        except Exception:
            pass
    return user


def _google_jwt_response(user, context):
    refresh = RefreshToken.for_user(user)
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "data": UserSerializer(user, context=context).data
    }


class GoogleLoginSerializer(serializers.Serializer):
    id_token = serializers.CharField(required=True)
    role = serializers.ChoiceField(choices=User.Roles.choices, required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        id_token_str = attrs.get('id_token')
        role = attrs.get('role', User.Roles.USER)

        if role and role == User.Roles.ADMIN:
            raise ValidationError("Vous ne pouvez pas créer un compte admin.")

        client_id = config('GOOGLE_OAUTH_CLIENT_ID', default=None)
        if not client_id:
            raise APIException("Authentification Google non configurée", code='google_auth_not_configured')

        try:
            info = id_token.verify_oauth2_token(
                id_token_str,
                google_requests.Request(),
                audience=client_id,
                clock_skew_in_seconds=120
            )
        except ValueError as exc:
            logger.warning('google id_token verification rejected: %s', exc)
            raise ValidationError("Token invalide")
        except Exception:
            logger.exception('google id_token verification failed')
            raise APIException("Vérification du token Google impossible", code='google_verification_failed')

        user = _google_user_from_info(info, role)
        return _google_jwt_response(user, self.context)


class GoogleAuthCodeSerializer(serializers.Serializer):
    """Échange un authorization code Google contre les JWT WIB.

    Le frontend reçoit `code` sur sa route callback (redirect_uri déclarée dans
    Google Cloud), puis le poste ici. GOOGLE_OAUTH_REDIRECT_URI doit correspondre
    exactement à l'URI de redirection configurée côté Google.
    """
    code = serializers.CharField(required=True)
    role = serializers.ChoiceField(choices=User.Roles.choices, required=False)
    redirect_uri = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        role = attrs.get('role', User.Roles.USER)
        if role == User.Roles.ADMIN:
            raise ValidationError("Vous ne pouvez pas créer un compte admin.")

        client_id = config('GOOGLE_OAUTH_CLIENT_ID', default=None)
        client_secret = config('GOOGLE_OAUTH_CLIENT_SECRET', default=None)
        allowed = [u.strip() for u in
                   (config('GOOGLE_OAUTH_REDIRECT_URI', default='') or '').split(',') if u.strip()]
        if not all([client_id, client_secret, allowed]):
            raise APIException("Authentification Google non configurée", code='google_auth_not_configured')

        # Le frontend peut préciser la redirect_uri utilisée (doit être dans la liste
        # autorisée) ; 'postmessage' est le pseudo-URI du flux popup GSI. Sinon on
        # prend la première configurée.
        requested = (attrs.get('redirect_uri') or '').strip()
        redirect_uri = requested if requested in allowed or requested == 'postmessage' else allowed[0]

        import requests
        try:
            resp = requests.post('https://oauth2.googleapis.com/token', data={
                'code': attrs['code'],
                'client_id': client_id,
                'client_secret': client_secret,
                'redirect_uri': redirect_uri,
                'grant_type': 'authorization_code',
            }, timeout=15)
            payload = resp.json()
        except Exception:
            logger.exception('google code exchange failed')
            raise APIException("Échange du code Google impossible", code='google_exchange_failed')
        if resp.status_code != 200 or 'id_token' not in payload:
            detail = payload.get('error_description') or payload.get('error')
            logger.warning('google code exchange rejected: %s', detail)
            raise ValidationError(f"Code Google invalide ou expiré ({detail})" if detail else "Code Google invalide ou expiré")

        try:
            info = id_token.verify_oauth2_token(
                payload['id_token'],
                google_requests.Request(),
                audience=client_id,
                clock_skew_in_seconds=120
            )
        except ValueError as exc:
            logger.warning('google id_token verification rejected: %s', exc)
            raise ValidationError("Token invalide")
        except Exception:
            logger.exception('google id_token verification failed')
            raise APIException("Vérification du token Google impossible", code='google_verification_failed')

        user = _google_user_from_info(info, role)
        try:
            from services.recruitment_email import connect_gmail_from_login
            connect_gmail_from_login(user, payload)
        except Exception:
            logger.exception('gmail auto-connect failed for user=%s', user.pk)
        return _google_jwt_response(user, self.context)


UserRegisterResponse = inline_serializer('UserRegisterResponse', fields={
    'access': serializers.CharField(),
    'refresh': serializers.CharField(),
    'data': UserSerializer()
})
