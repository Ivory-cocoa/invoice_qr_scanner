# -*- coding: utf-8 -*-
"""
API REST Mobile pour le Scanner de Factures QR
Module: invoice_qr_scanner
Version: 1.0.0

Cette API permet de:
- S'authentifier depuis l'application mobile
- Scanner des QR-codes et créer des factures fournisseur
- Consulter l'historique des scans

Endpoints:
- POST /api/v1/invoice-scanner/auth/request-otp - Envoi du code de connexion
- POST /api/v1/invoice-scanner/auth/verify-otp - Authentification par code
- POST /api/v1/invoice-scanner/auth/logout - Déconnexion
- POST /api/v1/invoice-scanner/scan - Scanner et créer facture
- GET /api/v1/invoice-scanner/history - Historique des scans
- GET /api/v1/invoice-scanner/invoice/<id> - Détails d'une facture
- GET /api/v1/invoice-scanner/health - État de l'API
"""

import logging
import hashlib
import secrets
from datetime import datetime, timedelta
from functools import wraps

import psycopg2

from odoo import http, _, fields
from odoo.tools import config, escape_psql, html2plaintext
from odoo.http import request, Response
from odoo.exceptions import AccessError, AccessDenied
import json

from .scan_semaphore import (
    acquire_scan_slot, release_scan_slot,
    get_semaphore_status, SEMAPHORE_TIMEOUT,
)
from ..models.fne_api import FneApiError

_logger = logging.getLogger(__name__)

# Configuration
API_VERSION = "1.0.0"
TOKEN_EXPIRY_HOURS = 24 * 7  # 7 jours

# Connexion par code à usage unique (OTP) envoyé par email.
# Délai minimal entre deux demandes de code pour un même compte ; doit rester
# aligné sur le compte à rebours affiché par l'application mobile.
OTP_RESEND_SECONDS = 60

# Quotas de rate-limit, sous la forme (max_requests, window_s, block_s).
# Les compteurs sont adossés à PostgreSQL (`invoice.scanner.rate.limit`) :
# un compteur en mémoire serait multiplié par le nombre de workers.
#
# Les quotas par IP sont volontairement larges : tous les téléphones d'un même
# site sortent derrière le même NAT, un quota serré déconnecterait l'entrepôt
# entier. L'objectif est de stopper le flood automatisé, pas les humains — la
# protection fine est portée par la clé `login`.
RL_OTP_REQUEST_IP = (30, 3600, 600)
RL_OTP_REQUEST_LOGIN = (5, 300, 300)
# La vérification tolère un peu plus de tentatives par compte que le code
# lui-même (5 saisies), pour qu'une faute de frappe suivie d'un renvoi de code
# ne bloque pas l'utilisateur.
RL_OTP_VERIFY_IP = (60, 300, 300)
RL_OTP_VERIFY_LOGIN = (10, 300, 300)

# Statut HTTP renvoyé au client selon l'échec d'interrogation de la DGI.
# 502 par défaut : la panne est chez le tiers, pas chez nous — l'application
# doit le distinguer d'une erreur de saisie (4xx) pour proposer la saisie
# manuelle plutôt que de faire recommencer le scan.
FNE_ERROR_STATUS = {
    'FNE_NOT_FOUND': 404,
    'FNE_INCOMPLETE_DATA': 422,
    'FNE_DISABLED': 503,
}


def _rate_limited(key, quota):
    """True si `key` a dépassé `quota` = (max_requests, window_s, block_s).

    Chaque appel COMPTE comme un hit : pour le brute-force d'un code à 6
    chiffres, c'est le volume de tentatives qu'il faut plafonner, pas
    seulement celui des échecs.
    """
    max_requests, window_seconds, block_seconds = quota
    limited, _remaining = request.env['invoice.scanner.rate.limit'].sudo(
    ).check_and_record(key, max_requests, window_seconds, block_seconds)
    return limited


# ==================== HELPERS ====================

def api_response(data=None, message=None, success=True, status=200):
    """Générer une réponse API standardisée."""
    response_data = {
        'success': success,
        'api_version': API_VERSION,
        'timestamp': datetime.now().isoformat(),
    }
    if message:
        response_data['message'] = message
    if data is not None:
        response_data['data'] = data
    
    return Response(
        json.dumps(response_data, default=str, ensure_ascii=False),
        status=status,
        headers={'Content-Type': 'application/json; charset=utf-8'}
    )


def api_error(error_code, message, status=400, details=None, data=None):
    """Générer une réponse d'erreur API."""
    response_data = {
        'success': False,
        'error': {
            'code': error_code,
            'message': message,
        },
        'api_version': API_VERSION,
        'timestamp': datetime.now().isoformat(),
    }
    if details:
        response_data['error']['details'] = details
    if data is not None:
        response_data['data'] = data
    
    return Response(
        json.dumps(response_data, default=str, ensure_ascii=False),
        status=status,
        headers={'Content-Type': 'application/json; charset=utf-8'}
    )


def safe_error_message(e, generic=None):
    """Message d'erreur sûr pour les réponses API.

    Les UserError/ValidationError portent des messages métier destinés à
    l'utilisateur : on les renvoie tels quels. Toute autre exception
    (technique) est remplacée par un message générique pour ne pas
    divulguer de détails internes (le détail complet reste dans les logs).
    """
    from odoo.exceptions import UserError as _UserError, ValidationError as _ValidationError
    if isinstance(e, (_UserError, _ValidationError)):
        return str(e)
    return generic or _("Une erreur interne s'est produite. Contactez l'administrateur.")


def get_client_ip():
    """Adresse IP du client, pour les limites de tentatives et les journaux.

    `X-Forwarded-For` n'est lu que derrière le proxy (`proxy_mode`), et seule sa
    DERNIÈRE entrée compte : c'est celle qu'ajoute le proxy. Les précédentes
    viennent du client, qui peut les inventer pour échapper aux limites.
    """
    httprequest = request.httprequest
    if config.get('proxy_mode'):
        hops = [h.strip() for h in (httprequest.headers.get('X-Forwarded-For') or '').split(',')]
        if hops[-1]:
            return hops[-1]
    return httprequest.remote_addr or 'unknown'


def get_json_body():
    """Parser le corps JSON de la requête."""
    try:
        data = request.httprequest.get_data(as_text=True)
        if data:
            return json.loads(data)
        return {}
    except json.JSONDecodeError:
        return {}


def api_exception_handler(func):
    """Décorateur pour gérer les exceptions API."""
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (AccessError, AccessDenied) as e:
            _logger.warning(f"Accès refusé API invoice-scanner: {e}")
            return api_error(
                'ACCESS_DENIED',
                "Accès non autorisé",
                status=403
            )
        except Exception as e:
            _logger.error(f"Erreur API invoice-scanner: {e}", exc_info=True)
            return api_error(
                'INTERNAL_ERROR',
                "Une erreur interne s'est produite",
                status=500
            )
    return wrapper


def require_auth(func):
    """Décorateur pour vérifier l'authentification."""
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        auth_header = request.httprequest.headers.get('Authorization', '')
        
        if not auth_header.startswith('Bearer '):
            return api_error('AUTH_REQUIRED', "Token d'authentification requis", status=401)
        
        token = auth_header[7:]
        user = self._verify_api_token(token)
        
        if not user:
            return api_error('AUTH_INVALID', "Token invalide ou expiré", status=401)
        
        # Injecter l'utilisateur dans le contexte (Odoo 17+)
        request.update_env(user=user.id)
        return func(self, user=user, *args, **kwargs)
    
    return wrapper


def require_role(*group_xmlids):
    """Décorateur pour restreindre un endpoint à certains groupes de sécurité.

    À appliquer SOUS ``@require_auth`` (reçoit ``user=...``). Le groupe
    Manager (``group_invoice_scanner_manager``) a toujours accès.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(self, *args, user=None, **kwargs):
            if user is None:
                return api_error('AUTH_REQUIRED', "Token d'authentification requis", status=401)
            is_manager = user.has_group('invoice_qr_scanner.group_invoice_scanner_manager')
            if not is_manager and not any(user.has_group(g) for g in group_xmlids):
                return api_error(
                    'ACCESS_DENIED',
                    "Accès non autorisé pour votre rôle",
                    status=403,
                )
            return func(self, *args, user=user, **kwargs)
        return wrapper
    return decorator


def forbid_ot_manager_only(func):
    """Refuser un endpoint au profil « Gestionnaire OT » seul.

    Le Gestionnaire OT consulte les factures déjà scannées et les rattache à
    des OT. Il ne vérifie pas les factures (création du scan, contrôle de
    doublon) et ne les traite pas : ces gestes restent ceux du Vérificateur et
    du Traiteur. Un utilisateur qui CUMULE un de ces profils les garde.

    À appliquer SOUS ``@require_auth``. La règle vit ici, côté serveur : un
    ancien APK ou un appel direct à l'API est refusé de la même façon.
    """
    @wraps(func)
    def wrapper(self, *args, user=None, **kwargs):
        if user is not None and is_ot_manager_only(user):
            return api_error(
                'ACCESS_DENIED',
                "Le profil Gestionnaire OT ne vérifie pas et ne traite pas "
                "les factures : il consulte celles déjà scannées et les "
                "rattache aux OT.",
                status=403,
            )
        return func(self, *args, user=user, **kwargs)
    return wrapper


def is_ot_manager_only(user):
    """Vrai si l'utilisateur est Gestionnaire OT sans profil de scan."""
    if not user.has_group('invoice_qr_scanner.group_invoice_scanner_ot_manager'):
        return False
    return not any(user.has_group(group) for group in (
        'invoice_qr_scanner.group_invoice_scanner_manager',
        'invoice_qr_scanner.group_invoice_scanner_verificateur',
        'invoice_qr_scanner.group_invoice_scanner_traiteur',
    ))


def validate_date_param(value):
    """Valide une date de filtre (YYYY-MM-DD). Retourne la chaîne validée ou None."""
    if not value:
        return None
    try:
        datetime.strptime(str(value), '%Y-%m-%d')
        return str(value)
    except (ValueError, TypeError):
        return None


# ==================== CONTRÔLEUR API ====================

class InvoiceScannerMobileAPI(http.Controller):
    """Contrôleur API REST pour l'application mobile Flutter de scan de factures."""

    # ==================== UTILITAIRES INTERNES ====================

    def _generate_api_token(self):
        """Générer un token API sécurisé."""
        return secrets.token_urlsafe(64)

    def _hash_token(self, token):
        """Hasher un token pour le stockage."""
        return hashlib.sha256(token.encode()).hexdigest()

    def _verify_api_token(self, token):
        """Vérifier un token API et retourner l'utilisateur associé."""
        try:
            token_hash = self._hash_token(token)
            
            ApiToken = request.env['invoice.scanner.api.token'].sudo()
            token_record = ApiToken.search([
                ('token_hash', '=', token_hash),
                # Seuls les jetons émis par CETTE application (la table est
                # partagée avec d'autres apps mobiles, cf. champ `app`).
                ('app', '=', 'invoice_scanner'),
                ('expires_at', '>', fields.Datetime.now()),
                ('is_active', '=', True)
            ], limit=1)
            
            if token_record and token_record.user_id.active:
                # Throttle `last_used` writes : inutile de toucher la ligne
                # \u00e0 chaque requ\u00eate (cr\u00e9e des conflits "could not serialize
                # access due to concurrent update" quand plusieurs requ\u00eates
                # mobiles partagent le m\u00eame token). On \u00e9crit au max une fois
                # par minute, et on isole l'\u00e9criture dans un savepoint pour
                # qu'une collision ne corrompe pas la transaction principale.
                now = fields.Datetime.now()
                last_used = token_record.last_used
                if not last_used or (now - last_used).total_seconds() >= 60:
                    try:
                        with request.env.cr.savepoint():
                            token_record.write({'last_used': now})
                    except psycopg2.errors.SerializationFailure:
                        # Une autre requ\u00eate vient de mettre \u00e0 jour
                        # `last_used` : ignorer silencieusement.
                        _logger.debug(
                            "last_used skipped (concurrent update) for token %s",
                            token_record.id,
                        )
                    except Exception as e:
                        _logger.warning("Erreur MAJ last_used token %s: %s",
                                        token_record.id, e)
                return token_record.user_id
            
            return False
        except Exception as e:
            _logger.error(f"Erreur vérification token: {e}")
            return False

    # Groupes autorisés à voir le DÉTAIL d'un coût d'OT (type de coût, montant,
    # état) : les mêmes que ceux qui lisent `potting.cost.line` dans Odoo.
    # Les groupes de `potting_management` peuvent ne pas exister (module
    # optionnel) : `has_group` répond alors simplement non.
    _OT_COST_DETAIL_GROUPS = (
        'invoice_qr_scanner.group_invoice_scanner_ot_manager',
        'potting_management.group_potting_shipping',
        'potting_management.group_potting_accountant',
        'potting_management.group_potting_manager',
    )

    @classmethod
    def _user_sees_ot_cost_details(cls, user):
        """Vrai si l'utilisateur a le droit de voir le détail des coûts d'OT."""
        return any(user.has_group(group) for group in cls._OT_COST_DETAIL_GROUPS)

    @staticmethod
    def _format_ot_links(lines, with_details):
        """Met en forme les liens scan → OT pour l'application.

        Même règle que la liste des scans dans Odoo :

        - `with_details` vrai (Gestionnaire OT, Shipping, Comptable, Manager) :
          une entrée par ligne de coût, avec type de coût, montant et état ;
        - sinon (vérificateur, traiteur…) : la RÉFÉRENCE de l'OT seulement,
          une entrée par OT, sans type de coût ni montant. L'application
          affiche alors une simple puce « OT10532 », en lecture seule.

        Les clés renvoyées sont identiques dans les deux cas : les anciennes
        versions de l'application lisent la réponse sans changement.
        """
        links = []
        seen_ots = set()
        for line in lines:
            ot = line.transit_order_id
            reference = (ot.ot_reference or ot.name or '') if ot else ''
            if not with_details:
                if not ot or ot.id in seen_ots:
                    continue
                seen_ots.add(ot.id)
                links.append({
                    'cost_line_id': None,
                    'ot_id': ot.id,
                    'ot_reference': reference,
                    'cost_type': '',
                    'cost_type_code': '',
                    'amount': 0.0,
                    'currency': 'XOF',
                    'state': '',
                    'state_label': '',
                })
                continue
            links.append({
                'cost_line_id': line.id,
                'ot_id': ot.id if ot else None,
                'ot_reference': reference,
                'cost_type': line.cost_type_id.name or '',
                'cost_type_code': line.cost_type_id.code or '',
                'amount': line.amount or 0.0,
                'currency': line.currency_id.name if line.currency_id else 'XOF',
                'state': line.state,
                'state_label': dict(line._fields['state'].selection).get(line.state, ''),
            })
        return links

    def _get_scan_ot_links(self, record):
        """Retourne la liste des OT (Ordres de Transit) liés à un scan.

        Le lien est porté par `potting.cost.line.scan_record_id` (module
        `potting_management`). Ce module étant OPTIONNEL du point de vue de
        `invoice_qr_scanner`, on effectue une recherche SOUPLE : si le modèle
        n'est pas présent dans le registre, on renvoie une liste vide sans
        jamais casser l'endpoint.

        La lecture se fait en sudo (un vérificateur n'a aucun droit sur les
        coûts d'OT) ; c'est donc ICI que l'on décide de ce qui sort : tout le
        monde voit la référence de l'OT, seuls les groupes autorisés voient le
        type de coût et le montant.
        """
        env = request.env
        if 'potting.cost.line' not in env:
            return []
        try:
            lines = env['potting.cost.line'].sudo().search(
                [('scan_record_id', '=', record.id)],
                order='date desc, id desc',
            )
            return self._format_ot_links(
                lines, self._user_sees_ot_cost_details(env.user))
        except Exception as e:  # pragma: no cover - robustesse défensive
            _logger.warning("Lecture des OT liés au scan %s impossible: %s",
                            record.id, e)
            return []

    def _same_number_confirmation_error(self, record):
        """Réponse « confirmation requise » : rien n'a été modifié.

        L'application affiche l'avertissement et, si l'utilisateur confirme,
        rappelle la même route avec ``confirm_same_number: true``. Un APK qui
        ne connaît pas ce code affiche le message : il dit quoi faire.
        """
        warning = record._same_number_warning() or ''
        return api_error(
            'SAME_NUMBER_CONFIRMATION',
            warning + " Rien n'a été modifié : confirmez pour la transmettre "
            "quand même (application à jour, ou depuis Odoo).",
            data={
                'confirmation_required': True,
                'record': self._format_scan_record(record),
            },
            status=409,
        )

    def _format_scan_record(self, record):
        """Formater un enregistrement de scan pour l'API."""
        return {
            'id': record.id,
            'reference': record.reference,
            'qr_uuid': record.qr_uuid,
            'supplier_name': record.supplier_name or '',
            'supplier_code_dgi': record.supplier_code_dgi or '',
            'invoice_number_dgi': record.invoice_number_dgi or '',
            'invoice_date': record.invoice_date.isoformat() if record.invoice_date else None,
            'amount_ttc': record.amount_ttc,
            # Nature du document. `amount_ttc` est TOUJOURS positif : c'est
            # `document_type` qui porte le sens, et `amount_signed` qui doit
            # être additionné. Un client qui ignorerait ces champs afficherait
            # un avoir comme une facture — exactement le défaut d'origine.
            'document_type': record.document_type,
            'is_refund': record.document_type == 'refund',
            'amount_signed': record.amount_signed,
            'document_type_verified': record.document_type_verified,
            'origin_invoice_number_dgi': record.origin_invoice_number_dgi or '',
            'origin_scan_id': record.origin_scan_id.id if record.origin_scan_id else None,
            'origin_scan_reference': record.origin_scan_id.reference if record.origin_scan_id else '',
            'refund_count': record.refund_count,
            'currency': record.currency_id.name if record.currency_id else 'XOF',
            'state': record.state,
            'state_label': dict(record._fields['state'].selection).get(record.state, ''),
            'is_processed': record.state == 'processed',
            'processed_by': record.processed_by.name if record.processed_by else None,
            'processed_by_id': record.processed_by.id if record.processed_by else None,
            'processed_date': record.processed_date.isoformat() if record.processed_date else None,
            'invoice_id': record.invoice_id.id if record.invoice_id else None,
            'invoice_name': record.invoice_id.name if record.invoice_id else None,
            'invoice_state': record.invoice_id.state if record.invoice_id else None,
            'scan_date': record.scan_date.isoformat() if record.scan_date else None,
            'scanned_by': record.scanned_by.name if record.scanned_by else '',
            'error_message': record.error_message or '',
            # Mention libre du fournisseur : porte souvent la référence de l'OT
            'commercial_message': record.commercial_message or '',
            # Champs pour le suivi des doublons
            # Autre facture enregistrée avec le même numéro (même fournisseur) :
            # l'application avertit dès le résultat du scan.
            'same_number_count': record.same_number_count,
            'same_number_refs': record.same_number_refs or '',
            'same_number_warning': record._same_number_warning() or '',
            'duplicate_count': record.duplicate_count,
            'last_duplicate_attempt': record.last_duplicate_attempt.isoformat() if record.last_duplicate_attempt else None,
            'last_duplicate_user': record.last_duplicate_user_id.name if record.last_duplicate_user_id else '',
            # Champs pour le suivi des tentatives de retraitement
            'reprocess_attempt_count': record.reprocess_attempt_count,
            'last_reprocess_attempt': record.last_reprocess_attempt.isoformat() if record.last_reprocess_attempt else None,
            'last_reprocess_user': record.last_reprocess_user_id.name if record.last_reprocess_user_id else '',
            # Durée de vérification et saisie manuelle
            'verification_duration': record.verification_duration or 0,
            'is_manual_entry': record.is_manual_entry or False,
            # Liens vers les Ordres de Transit (OT) — module potting_management
            'ot_links': self._get_scan_ot_links(record),
        }

    def _format_invoice(self, invoice):
        """Formater une facture pour l'API."""
        return {
            'id': invoice.id,
            'name': invoice.name,
            'ref': invoice.ref or '',
            'partner_id': invoice.partner_id.id,
            'partner_name': invoice.partner_id.name,
            'invoice_date': invoice.invoice_date.isoformat() if invoice.invoice_date else None,
            'amount_total': invoice.amount_total,
            'amount_residual': invoice.amount_residual,
            'currency': invoice.currency_id.name,
            'state': invoice.state,
            'state_label': dict(invoice._fields['state'].selection).get(invoice.state, ''),
            'is_from_qr_scan': invoice.is_from_qr_scan,
            'qr_scan_uuid': invoice.qr_scan_uuid or '',
        }

    # ==================== ENDPOINTS AUTH ====================

    def _resolve_scanner_user(self, login):
        """Retrouve l'utilisateur du scanner à partir d'un identifiant ou email.

        Retourne le `res.users` s'il est actif, autorisé sur le module ET
        joignable par email ; sinon False. L'appelant NE DOIT PAS distinguer
        ces cas dans sa réponse (cf. `request_otp`).
        """
        login = (login or '').strip()
        if not login:
            return False
        Users = request.env['res.users'].sudo()
        # Égalité sans casse, jamais un motif : « % » et « _ » sont des jokers
        # pour ILIKE (« fact% » désignait un compte, « % » le premier venu, et
        # chaque variante échappait à la limite de demandes par identifiant).
        pattern = escape_psql(login)
        user = Users.search([('login', '=ilike', pattern)], limit=1)
        if not user:
            # Par l'e-mail, seulement s'il désigne un seul compte.
            users = Users.search([('email', '=ilike', pattern)], limit=2)
            user = users if len(users) == 1 else Users
        if not user or not user.active:
            return False
        if not self._compute_user_role(user):
            return False
        # Sans adresse email, aucun code ne peut être délivré.
        if not (user.email or '@' in (user.login or '')):
            return False
        return user

    def _compute_user_role(self, user):
        """Rôle et drapeaux d'accès du user, ou None s'il n'a pas accès au module.

        Extrait de l'ancienne route `login` pour être partagé avec `verify_otp`.
        """
        is_manager = user.has_group('invoice_qr_scanner.group_invoice_scanner_manager')
        is_verificateur = user.has_group('invoice_qr_scanner.group_invoice_scanner_verificateur')
        is_traiteur = user.has_group('invoice_qr_scanner.group_invoice_scanner_traiteur')
        is_ot_manager = user.has_group('invoice_qr_scanner.group_invoice_scanner_ot_manager')
        has_access = (
            is_manager or is_verificateur or is_traiteur or is_ot_manager
            or user.has_group('invoice_qr_scanner.group_invoice_scanner_user')
        )
        if not has_access:
            return None

        # Déterminer le rôle principal
        if is_manager:
            user_role = 'manager'
        elif is_verificateur and is_traiteur:
            user_role = 'manager'  # Les deux rôles = manager
        elif is_verificateur:
            user_role = 'verificateur'
        elif is_traiteur:
            user_role = 'traiteur'
        elif is_ot_manager:
            # Utilisateur uniquement Gestionnaire OT : rôle dédié
            # pour router vers OtManagerHomeScreen côté mobile.
            user_role = 'ot_manager'
        else:
            user_role = 'user'

        # Libellé affiché par l'application. Le rôle « manager » couvre deux
        # réalités : le Responsable Scanner, et la personne qui vérifie ET
        # traite les factures sans être responsable — le secrétariat.
        if is_manager:
            role_label = "Responsable"
        elif is_verificateur and is_traiteur:
            role_label = "Secrétariat"
        else:
            role_label = {
                'verificateur': "Vérificateur",
                'traiteur': "Traiteur",
                'ot_manager': "Gestionnaire OT",
            }.get(user_role, "Utilisateur")

        return {
            'role': user_role,
            'role_label': role_label,
            'is_ot_manager': is_ot_manager,
            'is_manager': is_manager,
            'is_verificateur': is_verificateur,
            'is_traiteur': is_traiteur,
        }

    @http.route('/api/v1/invoice-scanner/auth/request-otp', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    def request_otp(self, **kw):
        """Envoyer un code de connexion à usage unique par email.

        Body JSON:
        - login: Email ou identifiant

        Returns:
        - resend_after: délai (s) avant de pouvoir redemander un code

        La réponse est volontairement IDENTIQUE que le compte existe ou non :
        distinguer les deux permettrait d'énumérer les identifiants du parc.
        Un compte inconnu, désactivé, sans droit sur le module ou sans email
        reçoit donc le même « code envoyé » — sans qu'aucun email ne parte.
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        login = (data.get('login') or '').strip()

        if not login:
            return api_error('VALIDATION_ERROR', 'Identifiant requis', status=400)

        # Rate limiting : protège autant du flood d'emails que de l'énumération.
        # Chaque demande est comptée (et non les seuls échecs) : c'est le volume
        # d'emails déclenchés qu'il faut plafonner.
        client_ip = get_client_ip()
        limited = (
            _rate_limited(f'otpreq:ip:{client_ip}', RL_OTP_REQUEST_IP)
            or _rate_limited(f'otpreq:login:{login.lower()}', RL_OTP_REQUEST_LOGIN)
        )
        if limited:
            _logger.warning(
                "Rate limit demande OTP scanner atteint (ip=%s, login=%s)",
                client_ip, login,
            )
            return api_error(
                'TOO_MANY_ATTEMPTS',
                'Trop de demandes de code. Réessayez dans quelques minutes.',
                status=429,
            )

        generic_response = api_response(
            {'resend_after': OTP_RESEND_SECONDS},
            message="Si ce compte existe, un code vient d'être envoyé par email.",
        )

        user = self._resolve_scanner_user(login)
        if not user:
            _logger.info(
                "Demande OTP scanner pour un compte inconnu ou non autorisé "
                "(login=%s, ip=%s)", login, client_ip,
            )
            return generic_response

        otp = request.env['invoice.scanner.login.otp'].sudo()._get_or_create(user)
        if not otp._can_resend():
            return api_error(
                'OTP_TOO_SOON',
                "Un code vient d'être envoyé. Patientez un instant.",
                status=429,
            )

        try:
            otp.send_otp(ip_address=client_ip)
        except Exception as e:  # noqa: BLE001 — tout échec = code non délivré
            _logger.warning(
                "Échec d'envoi du code OTP scanner à %s : %s", user.login, e,
            )
            return api_error(
                'OTP_SEND_FAILED',
                "L'email n'a pas pu être envoyé. Réessayez dans un instant.",
                status=502,
            )

        return generic_response

    @http.route('/api/v1/invoice-scanner/auth/verify-otp', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    def verify_otp(self, **kw):
        """Échanger un code de connexion contre un token d'API.

        Body JSON:
        - login: Email ou identifiant
        - otp: Code à 6 chiffres reçu par email

        Returns:
        - token: Token d'authentification
        - user: Données utilisateur

        Contrairement à `request_otp`, un échec est explicite : à ce stade
        l'appelant détient déjà un code, l'énumération n'est plus l'enjeu.
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        login = (data.get('login') or '').strip()
        code = (data.get('otp') or '').strip()

        if not login or not code:
            return api_error('VALIDATION_ERROR', 'Identifiant et code requis', status=400)

        # Rate limiting : empêche le brute-force des 10^6 codes possibles,
        # en complément du compteur de tentatives porté par le code lui-même.
        client_ip = get_client_ip()
        limited = (
            _rate_limited(f'otpver:ip:{client_ip}', RL_OTP_VERIFY_IP)
            or _rate_limited(f'otpver:login:{login.lower()}', RL_OTP_VERIFY_LOGIN)
        )
        if limited:
            _logger.warning(
                "Rate limit vérification OTP scanner atteint (ip=%s, login=%s)",
                client_ip, login,
            )
            return api_error(
                'TOO_MANY_ATTEMPTS',
                'Trop de tentatives. Réessayez dans quelques minutes.',
                status=429,
            )

        user = self._resolve_scanner_user(login)
        if not user:
            return api_error('AUTH_FAILED', 'Code invalide ou expiré', status=401)

        Otp = request.env['invoice.scanner.login.otp'].sudo()
        otp = Otp.search([('user_id', '=', user.id)], limit=1)
        if not otp or not otp.verify_otp(code):
            return api_error('AUTH_FAILED', 'Code invalide ou expiré', status=401)

        role_info = self._compute_user_role(user)
        if not role_info:
            # Les droits ont pu changer entre l'envoi du code et sa saisie.
            return api_error(
                'ACCESS_DENIED',
                'Accès non autorisé au scanner de factures',
                status=403,
            )

        # Générer le token
        token = self._generate_api_token()
        token_hash = self._hash_token(token)
        expires_at = fields.Datetime.now() + timedelta(hours=TOKEN_EXPIRY_HOURS)

        # Sauvegarder le token
        request.env['invoice.scanner.api.token'].sudo().create({
            'user_id': user.id,
            'app': 'invoice_scanner',
            'token_hash': token_hash,
            'expires_at': expires_at,
            'device_info': request.httprequest.headers.get('User-Agent', '')[:200],
            'ip_address': client_ip,
        })

        return api_response({
            'token': token,
            # Suffixe 'Z' explicite : `fields.Datetime` est de l'UTC NAÏF, et
            # un client qui parserait « 2026-07-28T16:00:00 » sans marqueur
            # l'interpréterait en heure locale. Le décalage passerait inaperçu
            # en Côte d'Ivoire (UTC+0) et casserait ailleurs.
            'expires_at': expires_at.isoformat() + 'Z',
            'user': {
                'id': user.id,
                'name': user.name,
                'email': user.email or '',
                'login': user.login,
                **role_info,
            }
        })

    @http.route('/api/v1/invoice-scanner/auth/logout', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    def logout(self, **kw):
        """Déconnecter l'utilisateur en désactivant son token."""
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        auth_header = request.httprequest.headers.get('Authorization', '')
        
        if auth_header.startswith('Bearer '):
            token = auth_header[7:]
            token_hash = self._hash_token(token)
            
            request.env['invoice.scanner.api.token'].sudo().search([
                ('token_hash', '=', token_hash),
                ('app', '=', 'invoice_scanner'),
            ]).write({'is_active': False})
        
        return api_response(message='Déconnexion réussie')

    # ==================== ENDPOINTS SCAN ====================

    @http.route('/api/v1/invoice-scanner/scan-with-data', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def scan_with_data(self, user=None, **kw):
        """Scanner un QR-code avec données pré-extraites côté client.
        
        Le client a déjà extrait les données DGI (via WebView ou saisie manuelle).
        Le serveur valide, crée l'enregistrement et la facture sans appeler la DGI.
        
        Body JSON:
        - qr_url: URL extraite du QR-code (requis)
        - qr_uuid: UUID extrait (optionnel, sera extrait de l'URL sinon)
        - supplier_name: Nom du fournisseur (requis)
        - supplier_code_dgi: Code DGI fournisseur (optionnel)
        - customer_name: Nom du client (optionnel)
        - customer_code_dgi: Code DGI client (optionnel)
        - invoice_number_dgi: Numéro de facture DGI (requis)
        - invoice_date: Date de facturation (DD/MM/YYYY ou YYYY-MM-DD)
        - amount_ttc: Montant TTC (requis, nombre ; un montant négatif vaut avoir)
        - document_type: 'invoice' ou 'refund' (optionnel ; à défaut, le serveur
          demande la nature à la DGI)
        - verification_id: ID de vérification DGI (optionnel)
        - is_manual_entry: Boolean (true si saisie manuelle)
        - verification_duration: Durée de vérification en secondes (float)
        
        Returns:
        - scan_record: Enregistrement du scan
        - invoice: Facture créée
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        qr_url = data.get('qr_url', '').strip()
        
        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)
        
        if 'services.fne.dgi.gouv.ci' not in qr_url:
            return api_error('INVALID_URL', 'URL non reconnue. Seules les factures DGI sont supportées.', status=400)
        
        # Valider les champs requis
        supplier_name = data.get('supplier_name', '').strip()
        invoice_number_dgi = data.get('invoice_number_dgi', '').strip()
        amount_ttc = data.get('amount_ttc')
        
        if not supplier_name:
            return api_error('VALIDATION_ERROR', 'Le nom du fournisseur est requis', status=400)
        if not invoice_number_dgi:
            return api_error('VALIDATION_ERROR', 'Le numéro de facture DGI est requis', status=400)
        if amount_ttc is None:
            return api_error('VALIDATION_ERROR', 'Le montant TTC est requis', status=400)
        
        try:
            amount_ttc = float(str(amount_ttc).replace(' ', '').replace('\u00a0', ''))
        except (ValueError, TypeError):
            return api_error('VALIDATION_ERROR', 'Montant TTC invalide', status=400)

        # Un montant négatif n'est plus une erreur : c'est la signature d'un
        # AVOIR. Le refuser, c'était renvoyer l'utilisateur vers une saisie
        # manuelle qui le refusait tout autant ; l'accepter sans le qualifier,
        # c'était l'enregistrer en dette fournisseur. On le qualifie donc, et
        # le montant repart en valeur absolue.
        client_type = (data.get('document_type') or '').strip().lower()
        if client_type not in ('invoice', 'refund'):
            client_type = None
        document_type = client_type or ('refund' if amount_ttc < 0 else 'invoice')
        amount_ttc = abs(amount_ttc)
        
        # Parser la date
        invoice_date = None
        date_str = data.get('invoice_date', '').strip()
        if date_str:
            for fmt in ('%d/%m/%Y', '%Y-%m-%d'):
                try:
                    invoice_date = datetime.strptime(date_str, fmt).date()
                    break
                except ValueError:
                    continue
        
        # Extraire l'UUID
        ScanRecord = request.env['invoice.scan.record'].sudo()
        # Le `qr_uuid` fourni par le client prime sur l'extraction : le
        # normaliser explicitement, sinon toutes les recherches par UUID de
        # cette route (dédoublonnage compris) resteraient sensibles à la casse.
        qr_uuid = ScanRecord._normalize_qr_uuid(
            data.get('qr_uuid', '')) or ScanRecord.extract_uuid_from_url(qr_url)
        
        if not qr_uuid:
            return api_error('INVALID_URL', 'Impossible d\'extraire l\'UUID du QR-code', status=400)
        
        # Filet de sécurité pour les clients qui n'envoient pas la nature du
        # document (APK antérieurs à la 3.3.0, extraction par WebView) : le
        # serveur va la chercher à la source. C'est ce qui garantit qu'un avoir
        # scanné avec une ancienne version ne peut plus devenir une facture.
        nature = self._resolve_document_nature(qr_uuid, client_type, document_type)

        record_vals = {
            'supplier_name': supplier_name,
            'supplier_code_dgi': data.get('supplier_code_dgi', '').strip() or False,
            'customer_name': data.get('customer_name', '').strip() or False,
            'customer_code_dgi': data.get('customer_code_dgi', '').strip() or False,
            'invoice_number_dgi': invoice_number_dgi,
            'invoice_date': invoice_date,
            'verification_id': data.get('verification_id', '').strip() or False,
            'amount_ttc': amount_ttc,
            'document_type': nature['document_type'],
            'document_type_verified': nature['verified'],
            'origin_invoice_number_dgi': nature['origin_invoice_number_dgi'],
            'is_manual_entry': bool(data.get('is_manual_entry', False)),
            'verification_duration': verification_duration,
        }

        return self._create_scan_and_invoice(
            user, qr_url, qr_uuid, record_vals, origin='scan-with-data')

    def _resolve_document_nature(self, qr_uuid, client_type, fallback_type,
                                 verify_remote=True):
        """Nature du document, confirmée par la DGI chaque fois que possible.

        Trois cas, du plus sûr au moins sûr :

        1. la DGI répond → sa réponse fait foi, et `verified` est vrai ;
        2. la DGI est injoignable mais le client a déclaré la nature → on lui
           fait confiance, sans la marquer vérifiée ;
        3. ni l'un ni l'autre → repli sur le signe du montant, non vérifié.

        Dans les cas 2 et 3, `document_type_verified` reste faux : le scan
        remonte alors dans le filtre « Nature à confirmer » du back-office. Un
        doute assumé et visible vaut mieux qu'une certitude inventée.

        `verify_remote=False` saute l'appel réseau. Réservé aux traitements par
        LOT : `/sync-parsed` tient un slot du sémaphore pendant toute la boucle,
        et cinquante appels à la DGI à 12 s de délai maximum y bloqueraient le
        serveur pour tout le monde. Les lots n'interrogent donc la DGI que pour
        les items dont le client n'a pas déclaré la nature — les seuls, de fait,
        qui risquent l'inversion.
        """
        if not verify_remote:
            return {
                'document_type': client_type or fallback_type,
                'origin_invoice_number_dgi': False,
                'verified': False,
            }

        try:
            nature = request.env['fne.api.client'].sudo().fetch_document_nature(qr_uuid)
            return {
                'document_type': nature['document_type'],
                'origin_invoice_number_dgi': nature.get('origin_invoice_number_dgi') or False,
                'verified': True,
            }
        except FneApiError as exc:
            _logger.info(
                "Nature du document non confirmée par la DGI pour %s (%s) : "
                "repli sur la déclaration du client (%s)",
                qr_uuid, exc.code, client_type or fallback_type)
        except Exception as exc:  # pragma: no cover - robustesse défensive
            _logger.warning("Vérification de nature en échec (%s)", type(exc).__name__)

        return {
            'document_type': client_type or fallback_type,
            'origin_invoice_number_dgi': False,
            'verified': False,
        }

    def _create_scan_and_invoice(self, user, qr_url, qr_uuid, values, origin='scan'):
        """Réponse HTTP du parcours de scan (le travail est fait par `_process_scan`)."""
        result = self._process_scan(user, qr_url, qr_uuid, values, origin=origin)
        if result['ok']:
            return api_response(result['data'])
        return api_error(
            result['error_code'], result['message'],
            status=result['status'], data=result.get('data'),
            details=result.get('details'),
        )

    def _process_scan(self, user, qr_url, qr_uuid, values, origin='scan'):
        """Créer l'enregistrement de scan puis la facture fournisseur.

        Cœur COMMUN à toutes les façons d'obtenir les données DGI :
        - `scan-with-data` : extraites par le client (WebView Android ou saisie
          manuelle) ;
        - `scan` : extraites par le serveur via l'API FNE ;
        - `sync` : idem, pour un lot de scans faits hors ligne.

        Toutes doivent se comporter exactement pareil — dédoublonnage,
        réutilisation d'un scan en erreur, sémaphore, messages — d'où cette mise
        en facteur : une divergence entre deux entrées signifierait des factures
        fournisseur en double, ce que ce module existe pour empêcher.

        Args:
            values: dict des valeurs DGI, OU fonction sans argument le
                renvoyant. La forme fonction est résolue APRÈS le contrôle de
                doublon, pour ne pas interroger la DGI quand la facture est
                déjà connue.

        Returns:
            dict: ``{'ok': bool, 'data': ..., 'error_code': ..., 'message': ...,
            'status': ...}``. Un dict plutôt qu'une réponse HTTP, pour que
            `/sync` puisse enchaîner un lot d'items sur la même logique.
        """
        ScanRecord = request.env['invoice.scan.record'].sudo()
        # Le travail est fait par le modèle, que le poste de scan à la
        # douchette appelle aussi ; ici, seule la mise en forme pour l'API.
        outcome = ScanRecord._process_qr_scan(
            user, qr_url, qr_uuid, values, origin=origin)

        if outcome['ok']:
            record, invoice = outcome['record'], outcome['invoice']
            is_refund = record.document_type == 'refund'
            return {
                'ok': True,
                'data': {
                    'success': True,
                    'message': ("Avoir enregistré avec succès" if is_refund
                                else "Facture créée avec succès"),
                    'document_type': record.document_type,
                    'is_refund': is_refund,
                    # Enregistrement COMPLET (et non plus le seul couple
                    # id/référence) : sans lui, l'écran de résultat mobile n'a
                    # ni fournisseur, ni montant, ni nature à afficher.
                    'record': self._format_scan_record(record),
                    'invoice': {
                        'id': invoice.id,
                        'name': invoice.name,
                        'state': invoice.state,
                        'amount_total': invoice.amount_total,
                        'partner_name': invoice.partner_id.name,
                    },
                },
            }

        code = outcome['error_code']
        result = {
            'ok': False,
            'error_code': code,
            'message': outcome['message'],
        }
        if code == 'DUPLICATE':
            existing = outcome['existing']
            result.update(status=400, data={
                # Enregistrement COMPLET : le client doit pouvoir afficher
                # la nature du document (facture ou avoir) même sur un
                # doublon, sinon l'écran ment sur ce qu'il montre.
                'existing_record': self._format_scan_record(existing),
                'duplicate_count': existing.duplicate_count,
            })
        elif code == 'SERVER_BUSY':
            result.update(status=503, details=outcome['details'])
        elif code == 'INVOICE_ERROR':
            result.update(
                status=500,
                message='Erreur lors de la création de la facture: %s'
                        % safe_error_message(outcome['exception']))
        else:
            # Échec d'interrogation de la DGI : l'application bascule alors
            # sur la saisie manuelle.
            result.update(
                status=FNE_ERROR_STATUS.get(code, 502),
                data={'manual_entry_suggested': True})
        return result

    @http.route('/api/v1/invoice-scanner/scan', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def scan(self, user=None, **kw):
        """Scanner un QR-code : le SERVEUR interroge la DGI.

        C'est la route utilisée par la PWA, qui ne peut pas extraire les données
        elle-même (un navigateur ne peut pas lire une page d'un autre domaine).
        Le client n'envoie que l'URL du QR-code.

        `scan-with-data` reste disponible et inchangée : les APK déjà déployés
        continuent de fonctionner sans mise à jour.

        Body JSON:
        - qr_url: URL extraite du QR-code (requis)

        Returns:
        - record / invoice : identiques à `scan-with-data`
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        qr_url = (data.get('qr_url') or '').strip()

        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)

        if 'services.fne.dgi.gouv.ci' not in qr_url:
            return api_error('INVALID_URL', 'URL non reconnue. Seules les factures DGI sont supportées.', status=400)

        ScanRecord = request.env['invoice.scan.record'].sudo()
        qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
        if not qr_uuid:
            return api_error('INVALID_URL', "Impossible d'extraire l'UUID du QR-code", status=400)

        FneApi = request.env['fne.api.client'].sudo()
        return self._create_scan_and_invoice(
            user, qr_url, qr_uuid,
            lambda: FneApi.fetch_invoice(qr_uuid),
            origin='scan',
        )

    @http.route('/api/v1/invoice-scanner/check', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def check_qr_code(self, user=None, **kw):
        """Vérifier si un QR-code a déjà été scanné (sans créer de facture).
        
        Body JSON:
        - qr_url: URL extraite du QR-code
        
        Returns:
        - exists: Boolean
        - scan_record: Enregistrement existant si présent
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        qr_url = data.get('qr_url', '').strip()
        
        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
        
        if not qr_uuid:
            return api_error('INVALID_URL', 'URL invalide - UUID non trouvé', status=400)
        
        existing = ScanRecord.check_duplicate(qr_uuid)
        
        if existing:
            return api_response({
                'exists': True,
                'scan_record': self._format_scan_record(existing)
            })
        
        return api_response({
            'exists': False,
            'qr_uuid': qr_uuid
        })

    @http.route('/api/v1/invoice-scanner/scan/lookup', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_ot_manager')
    def lookup_scan(self, user=None, **kw):
        """Retrouver une facture DÉJÀ scannée à partir de son QR-code.

        Geste du Gestionnaire OT : il présente une facture pour savoir si elle
        est rattachée à un OT. Aucun scan ni facture n'est créé, la DGI n'est
        pas interrogée, le compteur de doublons ne bouge pas, et la réponse ne
        dit rien des doublons.

        Une facture inconnue n'est JAMAIS créée ici : la réponse dit qu'elle
        n'existe pas encore et renvoie vers le secrétariat, seul à vérifier
        les factures (création, ou signalement du doublon).

        Body JSON:
        - qr_url: contenu du QR-code (ou l'identifiant de vérification seul)

        Returns:
        - found: Boolean
        - record: la facture scannée, si elle existe et a été créée
        - reason: 'not_scanned' | 'not_ready' quand found est faux
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        qr_url = str(data.get('qr_url') or '').strip()
        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)

        ScanRecord = request.env['invoice.scan.record'].sudo()
        qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
        if not qr_uuid:
            return api_error(
                'INVALID_URL',
                "Ce QR-code n'est pas celui d'une facture certifiée DGI.",
                status=400)

        records = ScanRecord.search([
            ('qr_uuid', '=', qr_uuid),
            ('company_id', 'in', request.env.companies.ids),
        ], order='id desc')
        record = records.filtered(lambda r: r.state in ('done', 'processed'))[:1]
        if not record:
            # Facture inconnue : le secrétariat est prévenu qu'elle est
            # attendue (liste « Factures à vérifier »). Ce n'est ni un scan ni
            # une facture, et la consultation n'échoue jamais pour cela.
            notified = False
            if not records:
                notified = request.env['invoice.scan.pending.invoice']._register_request(
                    user, qr_uuid, origin='app')
            return api_response({
                'found': False,
                'qr_uuid': qr_uuid,
                'reason': 'not_ready' if records else 'not_scanned',
                'secretariat_notified': bool(notified),
            }, message=(
                # Dans les deux cas, la suite appartient au secrétariat, qui
                # vérifie toutes les factures FNE reçues : sa vérification
                # crée la facture, ou la signale comme doublon.
                "Cette facture a été présentée au secrétariat mais son "
                "enregistrement n'est pas terminé. Transmettez-la au "
                "secrétariat pour qu'il termine sa vérification." if records else
                "Cette facture n'existe pas encore dans Odoo. Transmettez-la "
                "au secrétariat pour vérification : elle y sera créée, ou "
                "signalée comme doublon si elle existe déjà."
            ))

        values = self._format_scan_record(record)
        # Le Gestionnaire OT ne contrôle pas les doublons : rien n'en sort.
        for key in [k for k in values if 'duplicate' in k
                    or 'reprocess' in k or 'same_number' in k]:
            values.pop(key)
        return api_response({'found': True, 'qr_uuid': qr_uuid, 'record': values})

    @http.route('/api/v1/invoice-scanner/report-duplicate', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def report_duplicate(self, user=None, **kw):
        """Signaler une tentative de scan doublon détectée côté client.
        
        Cet endpoint est appelé quand le client détecte un doublon dans son cache local.
        Il incrémente le compteur duplicate_count côté serveur pour maintenir la cohérence.
        
        Body JSON:
        - qr_url: URL extraite du QR-code
        
        Returns:
        - success: Boolean
        - record: Enregistrement mis à jour avec le nouveau compteur
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        qr_url = data.get('qr_url', '').strip()
        
        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
        
        if not qr_uuid:
            return api_error('INVALID_URL', 'URL invalide - UUID non trouvé', status=400)
        
        existing = ScanRecord.check_duplicate(qr_uuid)
        
        if not existing:
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        # Incrémenter le compteur de doublons
        existing.write({
            'duplicate_count': existing.duplicate_count + 1,
            'last_duplicate_attempt': fields.Datetime.now(),
            'last_duplicate_user_id': user.id,
        })
        
        # Log pour traçabilité
        existing.message_post(
            body=f"Tentative de scan doublon #{existing.duplicate_count} signalée par {user.name} (depuis le cache local)",
            message_type='notification'
        )
        
        return api_response({
            'success': True,
            'message': 'Doublon signalé avec succès',
            'duplicate_count': existing.duplicate_count,
            'record': {
                'id': existing.id,
                'reference': existing.reference,
                'supplier_name': existing.supplier_name or '',
                'supplier_code_dgi': existing.supplier_code_dgi or '',
                'invoice_number_dgi': existing.invoice_number_dgi or '',
                'amount_ttc': existing.amount_ttc or 0,
                'amount_signed': existing.amount_signed or 0,
                'document_type': existing.document_type,
                'is_refund': existing.document_type == 'refund',
                'state': existing.state,
                'state_label': dict(existing._fields['state'].selection).get(existing.state, ''),
                'invoice_id': existing.invoice_id.id if existing.invoice_id else None,
                'invoice_name': existing.invoice_id.name if existing.invoice_id else None,
                'scan_date': existing.scan_date.isoformat() if existing.scan_date else None,
                'scanned_by': existing.scanned_by.name if existing.scanned_by else '',
                'duplicate_count': existing.duplicate_count,
                'last_duplicate_attempt': existing.last_duplicate_attempt.isoformat() if existing.last_duplicate_attempt else None,
                'last_duplicate_user': user.name,
            }
        })

    # ==================== ENDPOINTS TRAITEMENT (MARQUAGE TRAITÉ) ====================

    @http.route('/api/v1/invoice-scanner/scan-to-process', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def scan_to_process(self, user=None, **kw):
        """Scanner un QR-code pour retrouver et traiter une facture existante (profil Traiteur).
        
        Body JSON:
        - qr_url: URL extraite du QR-code
        - confirm_same_number: true pour traiter malgré un même numéro de
          facture déjà enregistré (sinon erreur SAME_NUMBER_CONFIRMATION,
          rien n'est modifié)
        
        Returns:
        - record: Enregistrement trouvé avec ses détails
        - already_processed: Si la facture est déjà traitée
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        qr_url = data.get('qr_url', '').strip()
        
        if not qr_url:
            return api_error('VALIDATION_ERROR', 'URL du QR-code requise', status=400)
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
        
        if not qr_uuid:
            return api_error('INVALID_URL', 'URL invalide - UUID non trouvé', status=400)
        
        # Le travail est fait par le modèle, partagé avec le poste de scan à
        # la douchette ; ici, seule la mise en forme pour l'API.
        outcome = ScanRecord._process_qr_treatment(
            user, qr_uuid, "depuis l'application mobile",
            confirm_same_number=data.get('confirm_same_number') is True)
        existing = outcome['record']

        if not outcome['ok'] and outcome['error_code'] == 'SAME_NUMBER_CONFIRMATION':
            return self._same_number_confirmation_error(existing)

        if not outcome['ok'] and outcome['error_code'] == 'NOT_FOUND':
            return api_error(
                'NOT_FOUND',
                'Aucune facture trouvée pour ce QR-code. Le vérificateur doit d\'abord scanner cette facture.',
                status=404
            )

        if not outcome['ok']:
            return api_error(
                'ALREADY_PROCESSED',
                f'Cette facture a déjà été traitée par {existing.processed_by.name or "un utilisateur"} '
                f'le {existing.processed_date.strftime("%d/%m/%Y à %H:%M") if existing.processed_date else "N/A"}. '
                f'Tentative de retraitement #{existing.reprocess_attempt_count}.',
                data={'record': self._format_scan_record(existing)},
                status=409
            )

        return api_response({
            'already_processed': False,
            'message': 'Facture marquée comme traitée avec succès',
            'record': self._format_scan_record(existing),
        })

    @http.route('/api/v1/invoice-scanner/traiteur/pending', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def get_pending_for_processing(self, user=None, **kw):
        """Obtenir la liste des factures en attente de traitement (profil Traiteur).
        
        Query params ou Body JSON:
        - page: Numéro de page (défaut: 1)
        - limit: Nombre par page (défaut: 20, max: 100)
        
        Returns:
        - records: Liste des scans en attente de traitement
        - pagination: Informations de pagination
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        if request.httprequest.method == 'POST':
            data = get_json_body()
        else:
            data = dict(request.httprequest.args)
        
        try:
            page = max(1, int(data.get('page', 1)))
            limit = min(100, max(1, int(data.get('limit', 20))))
        except (ValueError, TypeError):
            page, limit = 1, 20
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        
        domain = [
            ('company_id', '=', request.env.company.id),
            ('state', '=', 'done'),
            ('processed_by', '=', False),
        ]
        
        total_count = ScanRecord.search_count(domain)
        offset = (page - 1) * limit
        records = ScanRecord.search(domain, limit=limit, offset=offset, order='scan_date desc')
        
        return api_response({
            'records': [self._format_scan_record(r) for r in records],
            'pagination': {
                'page': page,
                'limit': limit,
                'total_count': total_count,
                'total_pages': (total_count + limit - 1) // limit,
                'has_next': offset + limit < total_count,
                'has_previous': page > 1,
            }
        })

    @http.route('/api/v1/invoice-scanner/traiteur/stats', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def get_traiteur_stats(self, user=None, **kw):
        """Obtenir les statistiques du profil Traiteur."""
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        ScanRecord = request.env['invoice.scan.record'].sudo()
        company_id = request.env.company.id
        
        # Agrégations SQL (count + somme) en 3 requêtes au lieu de 5 + boucles Python
        pending_domain = [
            ('company_id', '=', company_id),
            ('state', '=', 'done'),
            ('processed_by', '=', False),
        ]
        my_processed_domain = [
            ('company_id', '=', company_id),
            ('state', '=', 'processed'),
            ('processed_by', '=', user.id),
        ]
        
        # Cumuls sur le montant SIGNÉ : un avoir se retranche du total.
        pending_res = ScanRecord._read_group(
            pending_domain, groupby=[], aggregates=['__count', 'amount_signed:sum'])
        my_processed_res = ScanRecord._read_group(
            my_processed_domain, groupby=[], aggregates=['__count', 'amount_signed:sum'])
        
        pending, pending_amount = pending_res[0] if pending_res else (0, 0.0)
        my_processed, processed_amount = my_processed_res[0] if my_processed_res else (0, 0.0)
        
        # Total traitées (tous traiteurs)
        all_processed = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', '=', 'processed'),
        ])
        
        return api_response({
            'pending_count': pending,
            'pending_amount': pending_amount or 0.0,
            'my_processed_count': my_processed,
            'my_processed_amount': processed_amount or 0.0,
            'all_processed_count': all_processed,
            'currency': 'XOF',
        })

    @http.route('/api/v1/invoice-scanner/mark-processed/<int:record_id>', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def mark_processed(self, record_id, user=None, **kw):
        """Marquer un scan comme traité/enregistré.
        
        Returns:
        - success: Boolean
        - record: Enregistrement mis à jour
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        ScanRecord = request.env['invoice.scan.record'].sudo()
        record = ScanRecord.browse(record_id)
        
        if not record.exists():
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.company_id.id != request.env.company.id:
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.state not in ('done',):
            return api_error(
                'INVALID_STATE',
                f"Seuls les scans avec facture créée peuvent être marqués comme traités (état actuel: {record.state})",
                status=400
            )
        
        # Second filet avant le paiement : même numéro déjà enregistré.
        same_number = bool(record.same_number_count)
        if same_number and get_json_body().get('confirm_same_number') is not True:
            return self._same_number_confirmation_error(record)

        record.write({
            'state': 'processed',
            'processed_by': user.id,
            'processed_date': fields.Datetime.now(),
        })

        body = f"Scan marqué comme traité par {user.name} (depuis l'application mobile)"
        if same_number:
            body += (f". Traité MALGRÉ un même numéro de facture déjà "
                     f"enregistré ({record.same_number_refs or '?'}) : "
                     f"confirmé par {user.name}.")
        record.message_post(body=body, message_type='notification')

        return api_response({
            'success': True,
            'message': 'Scan marqué comme traité',
            'record': self._format_scan_record(record),
        })

    @http.route('/api/v1/invoice-scanner/mark-unprocessed/<int:record_id>', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def mark_unprocessed(self, record_id, user=None, **kw):
        """Remettre un scan à l'état 'Facture créée' (non traité).
        
        Returns:
        - success: Boolean
        - record: Enregistrement mis à jour
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        ScanRecord = request.env['invoice.scan.record'].sudo()
        record = ScanRecord.browse(record_id)
        
        if not record.exists():
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.company_id.id != request.env.company.id:
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.state != 'processed':
            return api_error(
                'INVALID_STATE',
                f"Seuls les scans traités peuvent être remis à 'Facture créée' (état actuel: {record.state})",
                status=400
            )
        
        record.write({
            'state': 'done',
            'processed_by': False,
            'processed_date': False,
        })
        
        record.message_post(
            body=f"Scan remis à 'Facture créée' par {user.name} (depuis l'application mobile)",
            message_type='notification'
        )
        
        return api_response({
            'success': True,
            'message': 'Scan remis à l\'état non traité',
            'record': self._format_scan_record(record),
        })

    @http.route('/api/v1/invoice-scanner/bulk-mark-processed', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @require_role('invoice_qr_scanner.group_invoice_scanner_traiteur')
    def bulk_mark_processed(self, user=None, **kw):
        """Marquer plusieurs scans comme traités en masse.

        Le travail est délégué au moteur commun
        `invoice.scan.record._bulk_mark_processed` — le même que celui de
        l'assistant du back-office. Cet endpoint réimplémentait auparavant sa
        propre boucle : les messages de chatter divergeaient d'un canal à
        l'autre, et toute règle d'éligibilité ajoutée d'un côté manquait de
        l'autre.

        Body JSON:
        - record_ids: Liste des IDs à marquer (optionnel, sinon tous les 'done' éligibles)
        - max_records: Nombre maximum à traiter (défaut: 50, max: 200)

        Returns:
        - results: Résultat pour chaque enregistrement
        - summary: Résumé des résultats, `truncated` signalant que la borne
          `max_records` a écarté des scans éligibles.
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        record_ids = data.get('record_ids', [])
        try:
            max_records = min(200, max(1, int(data.get('max_records', 50))))
        except (ValueError, TypeError):
            max_records = 50

        ScanRecord = request.env['invoice.scan.record'].sudo()

        # Construire le domaine
        domain = [
            ('company_id', '=', request.env.company.id),
            ('state', '=', 'done'),
        ]

        if record_ids:
            domain.append(('id', 'in', record_ids))

        # La troncature à `max_records` doit être DITE : sans cela, un client
        # qui envoie 120 identifiants en voit 50 traités et croit le lot soldé.
        eligible_count = ScanRecord.search_count(domain)
        records = ScanRecord.search(domain, limit=max_records, order='scan_date asc')

        entries = records._bulk_mark_processed(
            user=user, origin="application mobile",
            confirm_same_number=data.get('confirm_same_number') is True)

        results = [
            {
                'record_id': entry['scan_id'],
                'reference': entry['reference'],
                'success': entry['status'] == 'done',
                # Même numéro déjà enregistré : laissé tel quel, à confirmer.
                'needs_confirmation': bool(entry.get('needs_confirmation')),
                **({} if entry['status'] == 'done' else {'error': entry['message']}),
            }
            for entry in entries
        ]
        successful = sum(1 for r in results if r.get('success'))
        needs_confirmation = sum(1 for r in results if r['needs_confirmation'])

        return api_response({
            'results': results,
            'summary': {
                'total_processed': len(results),
                'successful': successful,
                'failed': len(results) - successful,
                'needs_confirmation': needs_confirmation,
                'eligible_total': eligible_count,
                'truncated': eligible_count > len(records),
                'limit': max_records,
            }
        })

    # ==================== ENDPOINTS HISTORIQUE ====================

    @http.route('/api/v1/invoice-scanner/history', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    def get_history(self, user=None, **kw):
        """Obtenir l'historique des scans.
        
        Query params ou Body JSON (optionnel):
        - page: Numéro de page (défaut: 1)
        - limit: Nombre par page (défaut: 20, max: 100)
        - state: Filtrer par état (draft, done, duplicate, error)
        
        Returns:
        - records: Liste des scans
        - pagination: Informations de pagination
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        # Accepter les paramètres en GET ou POST
        if request.httprequest.method == 'POST':
            data = get_json_body()
        else:
            data = dict(request.httprequest.args)
        
        try:
            page = max(1, int(data.get('page', 1)))
            limit = min(100, max(1, int(data.get('limit', 20))))
        except (ValueError, TypeError):
            page, limit = 1, 20
        state = data.get('state')
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        
        # Construire le domaine
        domain = [('company_id', '=', request.env.company.id)]
        if state:
            # Valider la valeur du state
            valid_states = ('draft', 'done', 'processed', 'error')
            if state in valid_states:
                domain.append(('state', '=', state))
        
        # Comptage total
        total_count = ScanRecord.search_count(domain)
        
        # Récupérer les enregistrements
        offset = (page - 1) * limit
        records = ScanRecord.search(domain, limit=limit, offset=offset, order='create_date desc')
        
        return api_response({
            'records': [self._format_scan_record(r) for r in records],
            'pagination': {
                'page': page,
                'limit': limit,
                'total_count': total_count,
                'total_pages': (total_count + limit - 1) // limit,
                'has_next': offset + limit < total_count,
                'has_previous': page > 1,
            }
        })

    @http.route('/api/v1/invoice-scanner/invoice/<int:invoice_id>', type='http', auth='none',
                methods=['GET', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    def get_invoice_details(self, invoice_id, user=None, **kw):
        """Obtenir les détails d'une facture.
        
        Returns:
        - invoice: Détails de la facture
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        invoice = request.env['account.move'].sudo().browse(invoice_id)
        
        if not invoice.exists():
            return api_error('NOT_FOUND', 'Facture non trouvée', status=404)
        
        if invoice.company_id.id != request.env.company.id:
            return api_error('NOT_FOUND', 'Facture non trouvée', status=404)
        
        return api_response(self._format_invoice(invoice))

    # ==================== ENDPOINTS UTILITAIRES ====================

    @http.route('/api/v1/invoice-scanner/health', type='http', auth='none',
                methods=['GET', 'OPTIONS'], csrf=False, cors='*')
    def health_check(self, **kw):
        """Vérifier l'état de l'API."""
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        return api_response({
            'status': 'healthy',
            'api_version': API_VERSION,
            'module': 'invoice_qr_scanner',
            'semaphore': get_semaphore_status(),
        })

    # Codes de l'application dans le catalogue « Applications mobiles »
    # (module mobile_app_distribution, facultatif) : le premier actif gagne.
    APP_CODES = ('scanner_facture', 'facture_scanner')

    @http.route('/api/v1/invoice-scanner/app/update', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    def get_app_update(self, user=None, **kw):
        """Dernière version publiée de Facture Scanner : métadonnées, empreinte
        SHA-256 et URL de téléchargement signée (TTL court), pour le bandeau
        de mise à jour de l'application."""
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
        if 'mobile.app' not in request.env:
            return api_response({'available': False})
        app = request.env['mobile.app'].sudo().search(
            [('code', 'in', self.APP_CODES), ('active', '=', True)], limit=1)
        version = app.latest_version_id
        if not version:
            return api_response({'available': False})
        if app.group_ids and not (app.group_ids & user.groups_id):
            return api_response({'available': False})
        return api_response({
            'available': True,
            'version': version.version or '',
            'version_code': version.version_code or 0,
            'release_notes': html2plaintext(version.release_notes or '').strip(),
            'file_size': version.file_size or 0,
            'sha256': version.sha256 or '',
            'download_url': app._build_download_url(user),
        })

    @http.route('/api/v1/invoice-scanner/stats', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    def get_stats(self, user=None, **kw):
        """Obtenir les statistiques de scan."""
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        ScanRecord = request.env['invoice.scan.record'].sudo()
        company_id = request.env.company.id
        
        # Statistiques des enregistrements
        successful_scans = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', 'in', ['done', 'processed'])
        ])
        processed_scans = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', '=', 'processed')
        ])
        unprocessed_scans = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', '=', 'done')
        ])
        error_scans = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', '=', 'error')
        ])
        
        # Comptage total des tentatives de doublons (somme des duplicate_count)
        records_with_duplicates = ScanRecord.search([
            ('company_id', '=', company_id),
            ('duplicate_count', '>', 0)
        ])
        total_duplicate_attempts = sum(r.duplicate_count for r in records_with_duplicates)
        
        # Total scans = Réussis + Doublons + Erreurs (toutes les actions de scan)
        total_scans = successful_scans + total_duplicate_attempts + error_scans
        
        # Montant total des factures scannées
        records = ScanRecord.search([
            ('company_id', '=', company_id),
            ('state', 'in', ['done', 'processed'])
        ])
        total_amount = sum(r.amount_signed for r in records)
        
        # Durée moyenne de vérification
        records_with_duration = ScanRecord.search([
            ('company_id', '=', company_id),
            ('verification_duration', '>', 0),
            ('state', 'in', ['done', 'processed']),
        ])
        avg_verification_duration = 0
        manual_entry_count = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('is_manual_entry', '=', True),
        ])
        if records_with_duration:
            avg_verification_duration = round(
                sum(r.verification_duration for r in records_with_duration) / len(records_with_duration), 1
            )
        
        # Avoirs : comptés à part. `total_amount` est déjà net (les avoirs y
        # sont soustraits) ; sans ce détail, une baisse du total resterait
        # inexplicable pour qui lit l'écran.
        refund_records = records.filtered(lambda r: r.document_type == 'refund')
        unverified_type_count = ScanRecord.search_count([
            ('company_id', '=', company_id),
            ('state', 'in', ['done', 'processed']),
            ('document_type_verified', '=', False),
        ])

        return api_response({
            'total_scans': total_scans,
            'successful_scans': successful_scans,
            'processed_scans': processed_scans,
            'unprocessed_scans': unprocessed_scans,
            'error_scans': error_scans,
            'duplicate_attempts': total_duplicate_attempts,
            'records_with_duplicates': len(records_with_duplicates),
            # Montant NET : factures moins avoirs.
            'total_amount': total_amount,
            'refund_count': len(refund_records),
            'refund_amount': sum(abs(r.amount_ttc or 0) for r in refund_records),
            'unverified_type_count': unverified_type_count,
            'currency': 'XOF',
            'avg_verification_duration': avg_verification_duration,
            'manual_entry_count': manual_entry_count,
        })

    # ==================== ENDPOINT SYNC OFFLINE ====================

    @http.route('/api/v1/invoice-scanner/sync', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def sync_offline_scans(self, user=None, **kw):
        """Synchroniser les scans effectués hors ligne.
        
        Body JSON:
        - scans: Liste des scans à synchroniser
            - qr_url: URL du QR-code
            - scanned_at: Date/heure du scan (ISO format)
        
        Returns:
        - results: Résultat pour chaque scan
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        scans = data.get('scans', [])
        
        if not scans:
            return api_error('VALIDATION_ERROR', 'Liste de scans vide', status=400)
        
        if len(scans) > 50:
            return api_error('LIMIT_EXCEEDED', 'Maximum 50 scans par synchronisation', status=400)
        
        # Chaque item est traité par `_process_scan`, qui prend et rend lui-même
        # un slot du sémaphore autour de la seule création de facture. Ne pas en
        # prendre un ici pour tout le lot : les appels réseau à la DGI le
        # tiendraient occupé pendant plusieurs secondes par scan, bloquant les
        # scans interactifs des autres utilisateurs.
        ScanRecord = request.env['invoice.scan.record'].sudo()
        FneApi = request.env['fne.api.client'].sudo()
        results = []

        for scan in scans:
            qr_url = (scan.get('qr_url') or '').strip()
            scanned_at = scan.get('scanned_at')

            if not qr_url:
                results.append({
                    'qr_url': qr_url,
                    'success': False,
                    'error': 'URL manquante',
                    'error_code': 'VALIDATION_ERROR',
                })
                continue

            qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
            if not qr_uuid:
                results.append({
                    'qr_url': qr_url,
                    'scanned_at': scanned_at,
                    'success': False,
                    'error': "Impossible d'extraire l'UUID du QR-code",
                    'error_code': 'INVALID_URL',
                })
                continue

            # Extraction DGI côté serveur : c'est ce qui rend de nouveau
            # possible la synchronisation d'un scan fait hors ligne, où le
            # client n'a par définition pas pu joindre la DGI.
            result = self._process_scan(
                user, qr_url, qr_uuid,
                lambda uuid=qr_uuid: FneApi.fetch_invoice(uuid),
                origin='sync',
            )

            if result['ok']:
                results.append({
                    'qr_url': qr_url,
                    'scanned_at': scanned_at,
                    'success': True,
                    'record': result['data'].get('record'),
                    'invoice': result['data'].get('invoice'),
                })
            else:
                results.append({
                    'qr_url': qr_url,
                    'scanned_at': scanned_at,
                    'success': False,
                    'error': result['message'],
                    'error_code': result['error_code'],
                })

        # Résumé
        successful = sum(1 for r in results if r.get('success'))
        duplicates = sum(1 for r in results if r.get('error_code') == 'DUPLICATE')
        errors = len(results) - successful - duplicates
        
        return api_response({
            'results': results,
            'summary': {
                'total': len(results),
                'successful': successful,
                'duplicates': duplicates,
                'errors': errors,
            }
        })

    # ==================== ENDPOINT SYNC PARSED (pré-extrait côté client) ====================

    @http.route('/api/v1/invoice-scanner/sync-parsed', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def sync_parsed_scans(self, user=None, **kw):
        """Synchroniser les scans avec données DGI pré-extraites côté mobile.
        
        Le client a déjà chargé la page DGI, extrait les données (fournisseur,
        montant, etc.) via un WebView local. Le serveur n'a pas besoin de refaire
        le fetch DGI, il crée directement le fournisseur et la facture.
        
        Body JSON:
        - scans: Liste des scans avec données pré-parsées
            - qr_url: URL du QR-code
            - scanned_at: Date/heure du scan (ISO format)
            - parsed_data: Données DGI extraites côté client
                - supplier_name: Nom du fournisseur
                - supplier_code_dgi: Code DGI du fournisseur
                - customer_name: Nom du client
                - customer_code_dgi: Code DGI du client
                - invoice_number_dgi: Numéro de facture DGI
                - invoice_date: Date de facturation (DD/MM/YYYY)
                - verification_id: ID de vérification
                - amount_ttc: Montant TTC (valeur absolue)
                - document_type: 'invoice' ou 'refund'. Sur un LOT, le serveur
                  ne re-vérifie pas cette nature auprès de la DGI (il tiendrait
                  le sémaphore trop longtemps) : il la reprend telle quelle en
                  la marquant « à confirmer ». Son absence, elle, déclenche la
                  vérification — c'est le cas des clients anciens.
        
        Returns:
        - results: Résultat pour chaque scan
        - summary: Résumé (successful, duplicates, errors)
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        data = get_json_body()
        scans = data.get('scans', [])
        
        if not scans:
            return api_error('VALIDATION_ERROR', 'Liste de scans vide', status=400)
        
        if len(scans) > 50:
            return api_error('LIMIT_EXCEEDED', 'Maximum 50 scans par synchronisation', status=400)
        
        # Acquérir un slot du sémaphore pour toute la synchronisation
        if not acquire_scan_slot():
            _logger.warning("Sync-parsed rejeté (serveur occupé) pour user=%s, scans=%d", user.id, len(scans))
            return api_error(
                'SERVER_BUSY',
                'Le serveur traite actuellement plusieurs requêtes. Veuillez réessayer dans quelques secondes.',
                status=503,
                details=get_semaphore_status()
            )
        
        try:
            ScanRecord = request.env['invoice.scan.record'].sudo()
            results = []
            
            for scan in scans:
                qr_url = scan.get('qr_url', '').strip()
                scanned_at = scan.get('scanned_at')
                parsed_data = scan.get('parsed_data', {})
                
                if not qr_url:
                    results.append({
                        'qr_url': qr_url,
                        'success': False,
                        'error': 'URL manquante'
                    })
                    continue
                
                # Extraire l'UUID
                qr_uuid = ScanRecord.extract_uuid_from_url(qr_url)
                if not qr_uuid:
                    results.append({
                        'qr_url': qr_url,
                        'success': False,
                        'error': 'URL invalide - UUID non trouvé',
                        'error_code': 'INVALID_URL'
                    })
                    continue
                
                # Vérifier les doublons
                existing = ScanRecord.check_duplicate(qr_uuid)
                if existing:
                    existing.write({
                        'duplicate_count': existing.duplicate_count + 1,
                        'last_duplicate_attempt': fields.Datetime.now(),
                        'last_duplicate_user_id': user.id,
                    })
                    existing.message_post(
                        body=f"Tentative de scan doublon #{existing.duplicate_count} (sync pré-parsé) par {user.name}",
                        message_type='notification'
                    )
                    results.append({
                        'qr_url': qr_url,
                        'success': False,
                        'error': 'Cette facture a déjà été scannée',
                        'error_code': 'DUPLICATE',
                        'duplicate_count': existing.duplicate_count,
                    })
                    continue
                
                # Valider les données parsées côté serveur
                supplier_name = (parsed_data.get('supplier_name') or '').strip()
                supplier_code_dgi = (parsed_data.get('supplier_code_dgi') or '').strip()
                amount_ttc = parsed_data.get('amount_ttc', 0)
                invoice_number_dgi = (parsed_data.get('invoice_number_dgi') or '').strip()
                
                if not supplier_name and not invoice_number_dgi:
                    # Données insuffisantes - extraction serveur supprimée, retourner une erreur
                    results.append({
                        'qr_url': qr_url,
                        'scanned_at': scanned_at,
                        'success': False,
                        'error': 'Données pré-parsées insuffisantes. Veuillez rescanner avec la dernière version de l\'application.',
                        'error_code': 'INSUFFICIENT_DATA',
                    })
                    continue
                
                # Convertir la date si fournie (DD/MM/YYYY → date Python)
                invoice_date = None
                date_str = parsed_data.get('invoice_date')
                if date_str:
                    try:
                        parts = date_str.split('/')
                        if len(parts) == 3:
                            invoice_date = f"{parts[2]}-{parts[1]}-{parts[0]}"
                    except Exception:
                        pass
                
                # Vérifier s'il existe un enregistrement en erreur pour ce QR
                existing_error = ScanRecord.search([
                    ('qr_uuid', '=', qr_uuid),
                    ('state', '=', 'error'),
                    ('company_id', '=', request.env.company.id)
                ], limit=1)
                
                # Nature du document : même règle que `scan-with-data`, y
                # compris pour les lots synchronisés hors ligne — un avoir
                # scanné sans réseau reste un avoir une fois remonté.
                raw_amount = amount_ttc if isinstance(amount_ttc, (int, float)) else 0
                client_type = (parsed_data.get('document_type') or '').strip().lower()
                if client_type not in ('invoice', 'refund'):
                    client_type = None
                nature = self._resolve_document_nature(
                    qr_uuid, client_type,
                    'refund' if raw_amount < 0 else 'invoice',
                    verify_remote=client_type is None)

                # Créer l'enregistrement de scan avec les données pré-parsées
                record_vals = {
                    'qr_url': qr_url,
                    'supplier_name': supplier_name,
                    'supplier_code_dgi': supplier_code_dgi,
                    'customer_name': (parsed_data.get('customer_name') or '').strip(),
                    'customer_code_dgi': (parsed_data.get('customer_code_dgi') or '').strip(),
                    'invoice_number_dgi': invoice_number_dgi,
                    'invoice_date': invoice_date,
                    'verification_id': (parsed_data.get('verification_id') or '').strip(),
                    'amount_ttc': abs(raw_amount),
                    'document_type': nature['document_type'],
                    'document_type_verified': nature['verified'],
                    'origin_invoice_number_dgi': nature['origin_invoice_number_dgi'],
                    'scanned_by': user.id,
                    'state': 'draft',
                    'error_message': False,
                }
                
                try:
                    if existing_error:
                        existing_error.write(record_vals)
                        record = existing_error
                    else:
                        record_vals['qr_uuid'] = qr_uuid
                        record = ScanRecord.create(record_vals)
                    
                    record.message_post(
                        body="Scan synchronisé avec données pré-extraites côté mobile",
                        message_type='notification'
                    )
                    
                    # Créer la facture
                    invoice = record._create_invoice()
                    results.append({
                        'qr_url': qr_url,
                        'scanned_at': scanned_at,
                        'success': True,
                        'message': ('Avoir enregistré avec succès (données pré-parsées)'
                                    if record.document_type == 'refund'
                                    else 'Facture créée avec succès (données pré-parsées)'),
                        'record_id': record.id,
                        'document_type': record.document_type,
                        'is_refund': record.document_type == 'refund',
                        'invoice_id': invoice.id,
                        'invoice_name': invoice.name,
                    })
                except Exception as e:
                    _logger.warning(f"Erreur création facture (sync parsed) pour {qr_url}: {e}")
                    if existing_error or ScanRecord.search([('qr_uuid', '=', qr_uuid)], limit=1):
                        rec = existing_error or ScanRecord.search([('qr_uuid', '=', qr_uuid)], limit=1)
                        rec.write({'state': 'error', 'error_message': str(e)})
                    results.append({
                        'qr_url': qr_url,
                        'scanned_at': scanned_at,
                        'success': False,
                        'error': f'Erreur lors de la création de la facture: {safe_error_message(e)}',
                        'error_code': 'INVOICE_ERROR',
                    })
        finally:
            release_scan_slot()
        
        # Résumé
        successful = sum(1 for r in results if r.get('success'))
        duplicates = sum(1 for r in results if r.get('error_code') == 'DUPLICATE')
        errors = len(results) - successful - duplicates
        
        return api_response({
            'results': results,
            'summary': {
                'total': len(results),
                'successful': successful,
                'duplicates': duplicates,
                'errors': errors,
            }
        })

    # ==================== ENDPOINT ERREURS ====================

    @http.route('/api/v1/invoice-scanner/errors', type='http', auth='none',
                methods=['GET', 'POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    def get_errors(self, user=None, **kw):
        """Obtenir la liste des scans en erreur avec détails.
        
        Query params ou Body JSON (optionnel):
        - page: Numéro de page (défaut: 1)
        - limit: Nombre par page (défaut: 20, max: 100)
        - date_from: Date de début (format YYYY-MM-DD)
        - date_to: Date de fin (format YYYY-MM-DD)
        - retry_possible: Filtrer les erreurs pouvant être réessayées (true/false)
        
        Returns:
        - errors: Liste des scans en erreur avec détails
        - pagination: Informations de pagination
        - summary: Résumé des erreurs
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        # Accepter les paramètres en GET ou POST
        if request.httprequest.method == 'POST':
            data = get_json_body()
        else:
            data = dict(request.httprequest.args)
        
        try:
            page = max(1, int(data.get('page', 1)))
            limit = min(100, max(1, int(data.get('limit', 20))))
        except (ValueError, TypeError):
            page, limit = 1, 20
        date_from = validate_date_param(data.get('date_from'))
        date_to = validate_date_param(data.get('date_to'))
        retry_possible = data.get('retry_possible')
        
        ScanRecord = request.env['invoice.scan.record'].sudo()
        
        # Construire le domaine
        domain = [
            ('company_id', '=', request.env.company.id),
            ('state', '=', 'error')
        ]
        
        # Filtres optionnels
        if date_from:
            domain.append(('scan_date', '>=', f'{date_from} 00:00:00'))
        if date_to:
            domain.append(('scan_date', '<=', f'{date_to} 23:59:59'))
        if retry_possible == 'true':
            domain.append(('invoice_id', '=', False))
        
        # Comptage total
        total_count = ScanRecord.search_count(domain)
        
        # Récupérer les enregistrements
        offset = (page - 1) * limit
        records = ScanRecord.search(domain, limit=limit, offset=offset, order='scan_date desc')
        
        # Formater les erreurs avec plus de détails
        errors_data = []
        for r in records:
            errors_data.append({
                'id': r.id,
                'reference': r.reference,
                'qr_uuid': r.qr_uuid,
                'qr_url': r.qr_url,
                'supplier_name': r.supplier_name or '',
                'invoice_number_dgi': r.invoice_number_dgi or '',
                'amount_ttc': r.amount_ttc,
                'amount_signed': r.amount_signed,
                'document_type': r.document_type,
                'is_refund': r.document_type == 'refund',
                'error_message': r.error_message or 'Erreur inconnue',
                'error_type': self._classify_error(r.error_message),
                'scan_date': r.scan_date.isoformat() if r.scan_date else None,
                'scanned_by': r.scanned_by.name if r.scanned_by else '',
                'scanned_by_id': r.scanned_by.id if r.scanned_by else None,
                'can_retry': not r.invoice_id,  # Peut réessayer si pas de facture créée
                'retry_count': r.duplicate_count,  # Réutiliser pour compter les tentatives
            })
        
        # Résumé des types d'erreurs
        all_errors = ScanRecord.search([
            ('company_id', '=', request.env.company.id),
            ('state', '=', 'error')
        ])
        
        error_summary = {
            'total': len(all_errors),
            'dgi_errors': len(all_errors.filtered(lambda r: 'DGI' in (r.error_message or '').upper())),
            'network_errors': len(all_errors.filtered(lambda r: any(k in (r.error_message or '').lower() for k in ['timeout', 'connection', 'network', 'réseau']))),
            'parsing_errors': len(all_errors.filtered(lambda r: any(k in (r.error_message or '').lower() for k in ['parse', 'extract', 'format']))),
            'invoice_errors': len(all_errors.filtered(lambda r: any(k in (r.error_message or '').lower() for k in ['facture', 'invoice', 'compte', 'journal']))),
            'can_retry': len(all_errors.filtered(lambda r: not r.invoice_id)),
        }
        
        return api_response({
            'errors': errors_data,
            'pagination': {
                'page': page,
                'limit': limit,
                'total_count': total_count,
                'total_pages': (total_count + limit - 1) // limit,
                'has_next': offset + limit < total_count,
                'has_previous': page > 1,
            },
            'summary': error_summary,
        })

    def _classify_error(self, error_message):
        """Classifier le type d'erreur pour faciliter le filtrage."""
        if not error_message:
            return 'unknown'
        
        msg_lower = error_message.lower()
        
        if 'dgi' in msg_lower or 'fne' in msg_lower:
            return 'dgi_service'
        elif any(k in msg_lower for k in ['timeout', 'connection', 'network', 'réseau', 'connexion']):
            return 'network'
        elif any(k in msg_lower for k in ['parse', 'extract', 'format', 'uuid', 'url']):
            return 'parsing'
        elif any(k in msg_lower for k in ['facture', 'invoice', 'compte', 'journal', 'partner']):
            return 'invoice_creation'
        else:
            return 'other'

    @http.route('/api/v1/invoice-scanner/errors/<int:record_id>/retry', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def retry_error(self, record_id, user=None, **kw):
        """Réessayer la création de facture pour un scan en erreur.
        
        Returns:
        - success: Boolean
        - record: Enregistrement mis à jour
        - invoice: Facture créée (si succès)
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)
            
        ScanRecord = request.env['invoice.scan.record'].sudo()
        record = ScanRecord.browse(record_id)
        
        if not record.exists():
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.company_id.id != request.env.company.id:
            return api_error('NOT_FOUND', 'Enregistrement non trouvé', status=404)
        
        if record.state != 'error':
            return api_error('INVALID_STATE', f'L\'enregistrement n\'est pas en erreur (état: {record.state})', status=400)
        
        if record.invoice_id:
            return api_error('ALREADY_PROCESSED', 'Une facture existe déjà pour ce scan', status=400)
        
        # Réessayer la création de facture
        try:
            invoice = record._create_invoice()
            return api_response({
                'success': True,
                'message': 'Facture créée avec succès',
                'record': self._format_scan_record(record),
                'invoice': {
                    'id': invoice.id,
                    'name': invoice.name,
                    'state': invoice.state,
                    'amount_total': invoice.amount_total,
                    'partner_name': invoice.partner_id.name,
                }
            })
        except Exception as e:
            # Mettre à jour le message d'erreur
            _logger.error(f"Échec retry record {record.id}: {e}")
            record.write({
                'error_message': f'Nouvelle tentative échouée: {str(e)}'
            })
            return api_error(
                'RETRY_FAILED',
                f'Échec de la nouvelle tentative: {safe_error_message(e)}',
                status=400
            )

    @http.route('/api/v1/invoice-scanner/errors/bulk-retry', type='http', auth='none',
                methods=['POST', 'OPTIONS'], csrf=False, cors='*')
    @api_exception_handler
    @require_auth
    @forbid_ot_manager_only
    def bulk_retry_errors(self, user=None, **kw):
        """Réessayer en masse les scans en erreur.

        Délègue à `invoice.scan.record._bulk_create_invoice`, qui isole chaque
        création par un point de sauvegarde. La boucle d'origine n'en avait
        pas : une erreur de niveau base de données invalidait la transaction
        entière — emportant les pièces déjà créées ET l'écriture du motif
        d'échec — et la requête échouait en bloc.

        Body JSON:
        - record_ids: Liste des IDs à réessayer (optionnel, sinon tous les éligibles)
        - max_records: Nombre maximum à traiter (défaut: 10, max: 50)

        Returns:
        - results / summary : format historique
        - processed / successful / failed / details : mêmes chiffres À PLAT.
          C'est ce que lit `BulkRetryResult.fromJson` dans l'application, qui
          cherchait ces clés au premier niveau et affichait donc « 0/0 scan(s)
          traité(s) » quel que soit le résultat. Les émettre ici corrige
          l'APK déjà déployé, sans reconstruction.
        """
        if request.httprequest.method == 'OPTIONS':
            return Response(status=200)

        data = get_json_body()
        record_ids = data.get('record_ids', [])
        try:
            max_records = min(50, max(1, int(data.get('max_records', 10))))
        except (ValueError, TypeError):
            max_records = 10

        ScanRecord = request.env['invoice.scan.record'].sudo()

        # Construire le domaine
        domain = [
            ('company_id', '=', request.env.company.id),
            ('state', '=', 'error'),
            ('invoice_id', '=', False)  # Seulement ceux sans facture
        ]

        if record_ids:
            domain.append(('id', 'in', record_ids))

        eligible_count = ScanRecord.search_count(domain)
        records = ScanRecord.search(domain, limit=max_records, order='scan_date asc')

        # Acquérir un slot du sémaphore pour le traitement groupé
        if not acquire_scan_slot():
            _logger.warning("Bulk-retry rejeté (serveur occupé) pour user=%s, records=%d", user.id, len(records))
            return api_error(
                'SERVER_BUSY',
                'Le serveur traite actuellement plusieurs requêtes. Veuillez réessayer dans quelques secondes.',
                status=503,
                details=get_semaphore_status()
            )

        try:
            entries = records._bulk_create_invoice()
        finally:
            release_scan_slot()

        results = []
        for entry in entries:
            record = ScanRecord.browse(entry['scan_id'])
            success = entry['status'] == 'done'
            line = {
                'record_id': entry['scan_id'],
                'reference': entry['reference'],
                'success': success,
                'new_state': record.state,
            }
            if success:
                line['invoice_id'] = record.invoice_id.id
                line['invoice_name'] = record.invoice_id.name
            else:
                line['error'] = entry['message']
            results.append(line)

        successful = sum(1 for r in results if r.get('success'))
        summary = {
            'total_processed': len(results),
            'successful': successful,
            'failed': len(results) - successful,
            'eligible_total': eligible_count,
            'truncated': eligible_count > len(records),
            'limit': max_records,
        }

        return api_response({
            'results': results,
            'summary': summary,
            # Alias à plat : format attendu par l'écran « Erreurs » de l'APK.
            'processed': len(results),
            'successful': successful,
            'failed': len(results) - successful,
            'details': results,
        })

