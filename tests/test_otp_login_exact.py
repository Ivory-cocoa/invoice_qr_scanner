# -*- coding: utf-8 -*-
"""Connexion par code : l'identifiant désigne un compte EXACT.

« % » et « _ » sont des jokers pour ILIKE : sans les neutraliser, « api% »
envoyait un code à un autre compte, « % » au premier venu, et chaque
variante échappait à la limite de demandes par identifiant.
"""

import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

URL = '/api/v1/invoice-scanner/auth/request-otp'


@tagged('post_install', '-at_install', 'invoice_qr_scanner', 'api')
class TestOtpLoginExact(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        groups = [cls.env.ref('base.group_user').id,
                  cls.env.ref('invoice_qr_scanner.group_invoice_scanner_user').id]

        def user(login, email):
            return cls.env['res.users'].create({
                'name': login, 'login': login, 'email': email,
                'groups_id': [(6, 0, groups)]})

        cls.user_a = user('scan_agent_a', 'agent.a@example.com')
        cls.user_b = user('scan_agent_b', 'agent.b@example.com')
        cls.env['ir.config_parameter'].sudo().set_param(
            'mail.default.from', 'no-reply@example.com')

    def _sent_for(self, login):
        """Comptes qui reçoivent un code pour une demande avec ``login``."""
        Otp = self.env['invoice.scanner.login.otp'].sudo()
        Otp.search([]).unlink()
        self.env['invoice.scanner.rate.limit'].sudo().search([]).unlink()
        sent = []
        with patch.object(type(Otp), '_send_otp_email',
                          lambda otp, code, app_label=None: sent.append(otp.user_id.login)):
            response = self.url_open(URL, data=json.dumps({'login': login}),
                                     headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status_code, 200, response.text)
        return sent

    def test_jokers_ne_designent_personne(self):
        for joker in ('scan_agent%', 'scan_agent__', '%', '%@example.com',
                      'scan\\_agent\\_a'):
            self.assertEqual(self._sent_for(joker), [], joker)

    def test_identifiant_et_email_exacts_sans_casse(self):
        self.assertEqual(self._sent_for('SCAN_AGENT_A'), ['scan_agent_a'])
        self.assertEqual(self._sent_for('Agent.B@Example.com'), ['scan_agent_b'])

    def test_email_partage_ne_designe_personne(self):
        self.user_b.email = self.user_a.email
        self.assertEqual(self._sent_for(self.user_a.email), [])
        self.assertEqual(self._sent_for('scan_agent_a'), ['scan_agent_a'])
