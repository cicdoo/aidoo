# -*- coding: utf-8 -*-
# Copyright 2026 CICDoo (https://cicdoo.com)
# SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
# Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
from odoo.tests.common import HttpCase, tagged


@tagged("post_install", "-at_install", "aidoo")
class TestAidooFrontend(HttpCase):
    def test_fab_in_chat_hub(self):
        """The "Ask Aidoo" button lives inside Discuss's ChatHub bubble column
        (no longer a separate overlay) and toggles the floating panel."""
        self.browser_js(
            "/odoo/action-base.action_partner_form",
            code="""
                (async () => {
                    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
                    const waitFor = async (pred, what) => {
                        const deadline = Date.now() + 15000;
                        while (!pred() && Date.now() < deadline) {
                            await sleep(100);
                        }
                        if (!pred()) { throw new Error("Timed out waiting for " + what); }
                    };
                    const sel = ".o-mail-ChatHub-bubbles .o_aidoo_fab_btn";
                    await waitFor(() => document.querySelector(sel), "Aidoo button in ChatHub");
                    if (document.querySelector(".o_aidoo_fab_wrap")) {
                        throw new Error("Legacy overlay FAB still rendered");
                    }
                    document.querySelector(sel).click();
                    await waitFor(() => document.querySelector(".o_aidoo_panel"), "panel to open");
                    document.querySelector(sel).click();
                    await waitFor(() => !document.querySelector(".o_aidoo_panel"), "panel to close");
                    console.log("test successful");
                })();
            """,
            login="admin",
        )
