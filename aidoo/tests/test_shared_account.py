# -*- coding: utf-8 -*-
# Copyright 2026 CICDoo (https://cicdoo.com)
# SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
# Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
"""Shared provider accounts: personal login first, shared account as fallback,
limited by allowed users / groups. Uses Z.AI (an API-key file, no network)."""
import json
import os
import tempfile
import time
from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install", "aidoo")
class TestSharedAccount(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The legacy global key would make everyone "personally" connected.
        cls.env["ir.config_parameter"].sudo().set_param("aidoo.zai.api_key", "")
        cls.zai = cls.env["aidoo.provider.zai"]
        cls.alice = new_test_user(cls.env, login="shared_alice",
                                  groups="base.group_user,aidoo.group_ai_user")
        cls.bob = new_test_user(cls.env, login="shared_bob",
                                groups="base.group_user,aidoo.group_ai_user")
        cls.team = cls.env["res.groups"].create({"name": "Shared AI team"})
        cls.Shared = cls.env["aidoo.shared.account"]

    def setUp(self):
        super().setUp()
        # Key files live on disk and survive the per-test rollback: give every
        # test its own home root so one test's personal key can't leak.
        self.env["ir.config_parameter"].sudo().set_param(
            "aidoo.zai.home_root", tempfile.mkdtemp(prefix="aidoo_shared_"))

    def _shared(self, name="Team Z.AI", key="sk-shared", **vals):
        acc = self.Shared.create(dict({"name": name, "provider": "zai"}, **vals))
        if key:
            acc.api_key_input = key
            acc.action_auth_set_key()
        return acc

    def _session(self, user):
        return self.env["aidoo.session"].with_user(user).create(
            {"user_id": user.id, "provider": "zai"})

    def test_service_user_provisioned_and_connected(self):
        acc = self._shared()
        self.assertTrue(acc.bot_user_id)
        self.assertTrue(acc.bot_user_id.share, "service user must be portal")
        self.assertTrue(acc.bot_user_id.login.startswith("aidoo_shared_"))
        self.assertTrue(acc.authenticated)
        self.assertFalse(acc.api_key_input, "the key must not linger in the DB")
        self.assertEqual(self.zai._api_key(acc.bot_user_id), "sk-shared")

    def test_fallback_to_shared_when_no_personal_login(self):
        acc = self._shared()
        session = self._session(self.alice)
        self.assertEqual(session._credential_user(), acc.bot_user_id)
        self.assertEqual(self.alice._ai_shared_account("zai"), acc)

    def test_personal_login_wins(self):
        acc = self._shared()
        self.zai._auth_set_key(self.alice, "sk-alice")
        session = self._session(self.alice)
        self.assertEqual(session._credential_user(), self.alice)
        self.assertNotEqual(session._credential_user(), acc.bot_user_id)

    def test_allowed_users_and_groups(self):
        self._shared(allowed_user_ids=[(6, 0, self.alice.ids)])
        self.assertTrue(self.alice._ai_shared_account("zai"))
        self.assertFalse(self.bob._ai_shared_account("zai"))
        self.assertEqual(self._session(self.bob)._credential_user(), self.bob)

        self.bob.groups_id = [(4, self.team.id)]
        self.Shared.search([]).allowed_group_ids = [(6, 0, self.team.ids)]
        self.assertTrue(self.bob._ai_shared_account("zai"))

    def test_empty_allow_lists_need_ai_user_group(self):
        self._shared()
        outsider = new_test_user(self.env, login="shared_outsider",
                                 groups="base.group_user")
        self.assertFalse(outsider._ai_shared_account("zai"))

    def test_unconnected_and_other_provider_skipped(self):
        self._shared(name="Empty", key=None, sequence=1)
        self.assertFalse(self.alice._ai_shared_account("zai"))
        self.assertFalse(self.alice._ai_shared_account("claude"))
        second = self._shared(name="Connected", sequence=5)
        self.assertEqual(self.alice._ai_shared_account("zai"), second)

    def test_sequence_order(self):
        self._shared(name="Late", key="sk-late", sequence=20)
        early = self._shared(name="Early", key="sk-early", sequence=1)
        self.assertEqual(self.alice._ai_shared_account("zai"), early)

    def test_logout_and_archive_stop_fallback(self):
        acc = self._shared()
        acc.action_auth_logout()
        self.assertFalse(acc.authenticated)
        self.assertFalse(self.alice._ai_shared_account("zai"))
        acc.api_key_input = "sk-again"
        acc.action_auth_set_key()
        self.assertTrue(self.alice._ai_shared_account("zai"))
        acc.active = False
        self.assertFalse(self.alice._ai_shared_account("zai"))

    def test_send_without_any_account_raises(self):
        session = self._session(self.alice)
        with self.assertRaisesRegex(UserError, "no shared account"):
            session.send_message("hi")

    def _persona_session(self, user, persona):
        return self.env["aidoo.session"].create({
            "user_id": user.id, "provider": "zai", "persona_id": persona.id})

    def test_persona_own_login_wins(self):
        self._shared()
        persona = self.env["aidoo.persona"].create(
            {"name": "SharedTestBot", "provider": "zai"})
        self.assertTrue(persona.bot_user_id.login.startswith("aidoo_persona_"))
        # Connect flow still works on personas after moving it to the mixin.
        persona.api_key_input = "sk-persona"
        persona.action_auth_set_key()
        self.assertTrue(persona.authenticated)
        session = self._persona_session(self.alice, persona)
        self.assertEqual(session._credential_user(), persona.bot_user_id)

    def test_disconnected_persona_falls_back_for_allowed_caller(self):
        acc = self._shared(allowed_user_ids=[(6, 0, self.alice.ids)])
        persona = self.env["aidoo.persona"].create(
            {"name": "SharedTestBot", "provider": "zai"})
        persona.api_key_input = "sk-persona"
        persona.action_auth_set_key()
        persona.action_auth_logout()
        self.assertFalse(persona.authenticated)
        self.assertEqual(self._persona_session(self.alice, persona)._credential_user(),
                         acc.bot_user_id)
        # The caller (not the persona) must be allowed.
        self.assertEqual(self._persona_session(self.bob, persona)._credential_user(),
                         persona.bot_user_id)

    def test_plain_users_cannot_manage(self):
        acc = self._shared()
        with self.assertRaises(AccessError):
            acc.with_user(self.alice).read(["name"])
        with self.assertRaises(AccessError):
            acc.with_user(self.alice).action_auth_logout()

    def test_rename_follows_service_user(self):
        acc = self._shared()
        acc.name = "Renamed"
        self.assertEqual(acc.bot_user_id.name, "Renamed")

    def test_unlink_removes_service_user(self):
        acc = self._shared()
        bot = acc.bot_user_id
        acc.unlink()
        self.assertFalse(bot.exists())


@tagged("post_install", "-at_install", "aidoo")
class TestClaudeDeadRefresh(TransactionCase):
    """A refresh refused with invalid_grant drops the login so a shared account
    can take over; any other refusal keeps it."""

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "aidoo.claude.home_root", tempfile.mkdtemp(prefix="aidoo_dead_"))
        self.claude = self.env["aidoo.provider.claude"]
        self.user = new_test_user(self.env, login="dead_refresh_user",
                                  groups="base.group_user,aidoo.group_ai_user")
        path = self.claude._credentials_path(self.user)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"claudeAiOauth": {
                "accessToken": "at", "refreshToken": "rt",
                "expiresAt": int((time.time() - 3600) * 1000)}}, f)
        self.path = path

    def _refuse(self, body):
        resp = MagicMock(status_code=400, text=json.dumps(body))
        resp.json.return_value = body
        return patch("odoo.addons.aidoo.models.providers.claude.requests.post",
                     return_value=resp)

    def test_invalid_grant_drops_login(self):
        self.assertTrue(self.claude._is_authenticated(self.user))
        with self._refuse({"error": "invalid_grant",
                           "error_description": "Refresh token expired"}):
            with self.assertRaises(UserError):
                self.claude._refresh_credentials(self.user)
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(self.claude._is_authenticated(self.user))

    def test_other_refusal_keeps_login(self):
        with self._refuse({"error": "invalid_request"}):
            with self.assertRaises(UserError):
                self.claude._refresh_credentials(self.user)
        self.assertTrue(os.path.exists(self.path))
