# -*- coding: utf-8 -*-
# Copyright 2026 CICDoo (https://cicdoo.com)
# SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
# Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
"""A record that owns a provider login through a dedicated service user.

Provider credentials are keyed by ``res.users`` (per-user home dir +
``aidoo.credential`` row), so anything that needs its own provider account (a
persona, a shared account) gets a non-login portal service user
(``bot_user_id``) and connects it from the backend form with the same adapter
``_auth_*`` methods a human uses from the chat.

Inheriting models define ``bot_user_id`` (Many2one res.users) and ``provider``.
"""
import re

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError


class AidooCredentialHolder(models.AbstractModel):
    _name = "aidoo.credential.holder"
    _description = "Aidoo Provider Account Holder (service user + connect flow)"

    # Login prefix and fallback display name of the provisioned service user.
    _bot_login_prefix = "aidoo_account"
    _bot_default_name = "Aidoo Account"

    authenticated = fields.Boolean(
        string="Account Connected", compute="_compute_authenticated",
        help="Whether this provider account has usable credentials.")

    # Inputs for the backend connect flow. Secret inputs are cleared right after
    # use (in the same request) so keys/credentials do not linger in the database.
    api_key_input = fields.Char(string="API Key", copy=False)
    creds_input = fields.Text(string="Credentials JSON", copy=False)
    code_input = fields.Char(string="Login Code", copy=False)
    auth_hint = fields.Char(
        string="Login Instructions", readonly=True, copy=False,
        help="URL / device code returned by the provider's login start step.")

    # ------------------------------------------------------------------
    # Provider adapter + auth state
    # ------------------------------------------------------------------
    def _adapter(self):
        self.ensure_one()
        return self.env["aidoo.provider.%s" % self.provider]

    def _credential_user(self):
        """The user whose on-disk credentials this record runs under."""
        self.ensure_one()
        return self.bot_user_id

    @api.depends("provider", "bot_user_id")
    def _compute_authenticated(self):
        for rec in self:
            try:
                rec.authenticated = bool(
                    rec.bot_user_id and rec.provider
                    and rec._adapter()._is_authenticated(rec.bot_user_id.sudo()))
            except Exception:  # noqa: BLE001
                rec.authenticated = False

    # ------------------------------------------------------------------
    # Service-account provisioning
    # ------------------------------------------------------------------
    @api.model
    def _unique_login(self, name):
        slug = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
        base = "%s_%s" % (self._bot_login_prefix, slug or "account")
        login, n = base, 1
        Users = self.env["res.users"].sudo().with_context(active_test=False)
        while Users.search_count([("login", "=", login)]):
            n += 1
            login = "%s_%s" % (base, n)
        return login

    @api.model
    def _provision_bot_user(self, name, partner=None):
        """Create the dedicated non-login **portal** service user.

        It is a portal (share) user, not internal: it never logs in and never acts
        (tools run as the invoking user), so it consumes no internal seat and only
        holds provider credentials (+ a persona's Discuss identity). When
        ``partner`` is given, the user adopts that existing partner (used by the
        default persona to keep the historical ``@aidoo`` identity)."""
        # Assign only the portal group so ``share`` computes to True; omit
        # ``password`` (a user without one cannot log in, and password=False would
        # trip res.users' password-hash inverse). Portal users must notify by
        # email (mail DB constraint).
        vals = {
            "name": name or _(self._bot_default_name),
            "login": self._unique_login(name),
            "active": True,
            "groups_id": [(6, 0, self.env.ref("base.group_portal").ids)],
            "notification_type": "email",
        }
        if partner:
            vals["partner_id"] = partner.id
        return self.env["res.users"].sudo().with_context(
            no_reset_password=True).create(vals)

    def _check_manager(self):
        if not (self.env.su or self.env.user.has_group("aidoo.group_ai_manager")):
            raise AccessError(_(
                "Only an AI Assistant Manager can manage AI provider accounts."))

    # ------------------------------------------------------------------
    # Backend connect flow — reuse the provider adapter _auth_* methods,
    # scoped to the service account instead of the current user.
    # ------------------------------------------------------------------
    def _notify(self, message, title=None, sticky=False, kind="info"):
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": title or _("Aidoo"),
                "message": message,
                "type": kind,
                "sticky": sticky,
            },
        }

    def action_auth_set_key(self):
        self.ensure_one()
        self._check_manager()
        key = (self.api_key_input or "").strip()
        if not key:
            raise UserError(_("Enter an API key first."))
        self._adapter()._auth_set_key(self.bot_user_id.sudo(), key)
        self._adapter()._cred_sync(self.bot_user_id.sudo(), force=True)
        self.api_key_input = False  # never persist the secret
        self._compute_authenticated()
        return self._notify(
            _("%s is now connected.") % self.display_name,
            title=self.display_name, kind="success")

    def action_auth_import(self):
        self.ensure_one()
        self._check_manager()
        blob = (self.creds_input or "").strip()
        if not blob:
            raise UserError(_("Paste the credentials JSON first."))
        self._adapter()._auth_import(self.bot_user_id.sudo(), blob)
        self._adapter()._cred_sync(self.bot_user_id.sudo(), force=True)
        self.creds_input = False
        self._compute_authenticated()
        return self._notify(
            _("%s is now connected.") % self.display_name,
            title=self.display_name, kind="success")

    def action_auth_start(self):
        self.ensure_one()
        self._check_manager()
        adapter = self._adapter()
        res = adapter._auth_start(self.bot_user_id.sudo()) or {}
        url = res.get("url") or ""
        code = res.get("code")
        hint = url
        if code:
            hint = _("Open %(url)s and enter code %(code)s") % {
                "url": url, "code": code}
        help_text = getattr(adapter, "_auth_code_help", "")
        if help_text and hint:
            hint = "%s\n\n%s" % (hint, help_text)
        self.auth_hint = hint
        return self._notify(
            hint or _("Follow the provider login, then paste the code below."),
            title=_("Complete login"), sticky=True)

    def action_auth_complete(self):
        self.ensure_one()
        self._check_manager()
        code = (self.code_input or "").strip()
        self._adapter()._auth_complete(self.bot_user_id.sudo(), code or None)
        self._adapter()._cred_sync(self.bot_user_id.sudo(), force=True)
        self.code_input = False
        self.auth_hint = False
        self._compute_authenticated()
        return self._notify(
            _("%s is now connected.") % self.display_name,
            title=self.display_name, kind="success")

    def action_auth_logout(self):
        self.ensure_one()
        self._check_manager()
        self._adapter()._auth_logout(self.bot_user_id.sudo())
        self._adapter()._cred_sync(self.bot_user_id.sudo(), force=True)
        self._compute_authenticated()
        return self._notify(
            _("%s has been disconnected.") % self.display_name,
            title=self.display_name, kind="warning")
