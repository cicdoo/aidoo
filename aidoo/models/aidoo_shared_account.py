# -*- coding: utf-8 -*-
# Copyright 2026 CICDoo (https://cicdoo.com)
# SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
# Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
"""Shared AI provider accounts.

An administrator connects one provider account (Claude, Codex, Gemini, ...)
centrally, and users who have not connected their own login for that provider
chat on it instead. A personal login always wins; the shared account is only the
fallback (see ``aidoo.session._credential_user``).

Like a persona, each shared account owns a dedicated non-login portal service
user that holds the credentials, so every provider's login flow and the
multi-node credential sync work unchanged. Tools still run as the invoking user:
the shared account only supplies the AI subscription / API key.
"""
import logging

from odoo import api, fields, models, _

from .aidoo_session import PROVIDERS

_logger = logging.getLogger(__name__)


class AidooSharedAccount(models.Model):
    _name = "aidoo.shared.account"
    _inherit = ["aidoo.credential.holder"]
    _description = "Aidoo Shared Provider Account"
    _order = "sequence, id"
    _bot_login_prefix = "aidoo_shared"
    _bot_default_name = "Shared AI Account"

    name = fields.Char(required=True)
    provider = fields.Selection(PROVIDERS, required=True, default="claude")
    sequence = fields.Integer(
        default=10,
        help="When several shared accounts of the same provider allow a user, "
             "the first connected one in this order is used.")
    active = fields.Boolean(default=True)
    bot_user_id = fields.Many2one(
        "res.users", string="Service Account", copy=False, readonly=True,
        ondelete="cascade", index=True,
        help="Dedicated non-login user that holds this account's provider "
             "credentials. Created automatically on save.")
    allowed_user_ids = fields.Many2many(
        "res.users", "aidoo_shared_account_user_rel", "account_id", "user_id",
        string="Allowed Users",
        domain=[("share", "=", False)],
        help="Users who may chat on this account when they have no personal "
             "login for the provider. Leave both Allowed Users and Allowed "
             "Groups empty to allow every AI Assistant user.")
    allowed_group_ids = fields.Many2many(
        "res.groups", "aidoo_shared_account_group_rel", "account_id", "group_id",
        string="Allowed Groups",
        help="Members of these groups may chat on this account when they have "
             "no personal login for the provider.")
    note = fields.Text()

    _sql_constraints = [
        ("bot_user_uniq", "unique(bot_user_id)",
         "Each shared account must have its own dedicated service account."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        # Create/write/unlink are restricted to AI managers by the ACL; this
        # override only provisions the service user.
        for vals in vals_list:
            if not vals.get("bot_user_id"):
                vals["bot_user_id"] = self._provision_bot_user(
                    vals.get("name")).id
        return super().create(vals_list)

    def write(self, vals):
        res = super().write(vals)
        if "name" in vals:
            for rec in self.filtered("bot_user_id"):
                rec.bot_user_id.sudo().name = rec.name
        return res

    def unlink(self):
        bots = self.bot_user_id
        res = super().unlink()
        bots.sudo().unlink()
        return res

    # ------------------------------------------------------------------
    # Resolution
    # ------------------------------------------------------------------
    def _allows(self, user):
        """Whether ``user`` may chat on this account."""
        self.ensure_one()
        if not user:
            return False
        if not self.allowed_user_ids and not self.allowed_group_ids:
            return user.has_group("aidoo.group_ai_user")
        return bool(user in self.allowed_user_ids
                    or (user.groups_id & self.allowed_group_ids))

    @api.model
    def _for_user(self, user, provider):
        """The shared account ``user`` falls back to for ``provider``: the first
        active, connected account (by sequence) that allows them. Empty
        recordset when there is none."""
        if not user or not provider:
            return self.browse()
        accounts = self.sudo().search([("provider", "=", provider)])
        for account in accounts:
            if not account._allows(user.sudo()):
                continue
            if account.authenticated:
                return account
        return self.browse()
