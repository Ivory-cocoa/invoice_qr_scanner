# -*- coding: utf-8 -*-
{
    'name': 'Scanner QR Factures Fournisseur',
    'version': '17.0.1.18.1',
    'category': 'Accounting/Invoicing',
    'summary': 'Création de factures fournisseur par scan QR-code DGI',
    'description': """
Module de scan de QR-code pour créer des factures fournisseur
=============================================================

Ce module permet de :
- Scanner les QR-codes figurant sur les factures certifiées DGI
- Créer automatiquement des factures fournisseur uniques
- Éviter les doublons grâce à l'UUID de vérification
- Créer automatiquement le fournisseur s'il n'existe pas
- Tableau de bord OWL pour le Responsable Scanner
- Traitement groupé : assistant de traitement de plusieurs scans en une fois
  (marquage traité, création de la pièce comptable manquante, vérification de
  la nature auprès de la DGI) avec compte-rendu ligne à ligne
- Poste de scan à la douchette (lecteur USB ou Bluetooth) : scan des factures
  DGI depuis Odoo, sans application mobile ni programme à installer ; les
  autres modules y branchent leurs QR-codes (connaissements CCC); la lecture
  ne dépend ni du clavier réglé sur le poste ni du verrouillage des majuscules

Application mobile Flutter (APK Android) et application web installable
(PWA, servie sur /facture) pour les utilisateurs sans téléphone Android.

API REST pour application mobile Flutter :
- POST /api/v1/invoice-scanner/auth/request-otp - Envoi du code de connexion
- POST /api/v1/invoice-scanner/auth/verify-otp - Authentification par code
- POST /api/v1/invoice-scanner/auth/logout - Déconnexion
- POST /api/v1/invoice-scanner/scan - Scanner (extraction DGI par le serveur)
- POST /api/v1/invoice-scanner/scan-with-data - Scanner avec données pré-extraites
- GET /api/v1/invoice-scanner/history - Historique des scans
- GET /api/v1/invoice-scanner/stats - Statistiques
- GET /api/v1/invoice-scanner/invoice/<id> - Détails facture

Source des données : services.fne.dgi.gouv.ci (DGI Côte d'Ivoire)
""",
    'author': 'ICP',
    'website': 'https://www.icp.com',
    'license': 'LGPL-3',
    'depends': [
        'base',
        'mail',
        'account',
        'web',
    ],
    'data': [
        # Security
        'security/invoice_qr_scanner_security.xml',
        'security/ir.model.access.csv',
        # Data
        'data/ir_sequence_data.xml',
        'data/ir_cron_data.xml',
        'data/res_users_data.xml',
        # Wizards
        'wizards/invoice_scan_bulk_process_views.xml',
        'wizards/invoice_scan_same_number_confirm_views.xml',
        # Views
        'views/invoice_scan_record_views.xml',
        'views/invoice_scan_pending_invoice_views.xml',
        'views/invoice_scan_desk_views.xml',
        'views/account_move_views.xml',
        'views/res_config_settings_views.xml',
        'views/menu_views.xml',
        # Reports
        'reports/user_guide_report.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'invoice_qr_scanner/static/src/js/clipboard_fix.js',
            'invoice_qr_scanner/static/src/js/invoice_scanner_dashboard_improved.js',
            'invoice_qr_scanner/static/src/xml/invoice_scanner_dashboard_improved.xml',
            'invoice_qr_scanner/static/src/css/invoice_scanner_dashboard_improved.css',
            'invoice_qr_scanner/static/src/js/verificateur_dashboard.js',
            'invoice_qr_scanner/static/src/xml/verificateur_dashboard.xml',
            'invoice_qr_scanner/static/src/js/traiteur_dashboard.js',
            'invoice_qr_scanner/static/src/xml/traiteur_dashboard.xml',
            'invoice_qr_scanner/static/src/scan_desk/scan_desk.scss',
            'invoice_qr_scanner/static/src/scan_desk/scan_desk.xml',
            'invoice_qr_scanner/static/src/scan_desk/scan_desk.js',
            'invoice_qr_scanner/static/src/scan_list/scan_list.scss',
            'invoice_qr_scanner/static/src/scan_list/scan_list.xml',
            'invoice_qr_scanner/static/src/scan_list/scan_list.js',
        ],
        'web.assets_tests': [
            'invoice_qr_scanner/static/tests/tours/scan_desk_tour.js',
            'invoice_qr_scanner/static/tests/tours/scan_list_tour.js',
        ],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
}
