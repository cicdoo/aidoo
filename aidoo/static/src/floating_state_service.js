/** @odoo-module **/
// Copyright 2026 CICDoo (https://cicdoo.com)
// SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
// Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
import { registry } from "@web/core/registry";
import { EventBus, reactive } from "@odoo/owl";

// Shared open/closed state of the floating Aidoo panel. The button lives in the
// Discuss ChatHub bubble column (see chat_hub_patch.js) while the panel stays in
// the FloatingAidoo main component; both talk through this service.
export const aidooFloatingService = {
    start() {
        const state = reactive({ open: false });
        const bus = new EventBus();
        return {
            state,
            bus,
            toggle() {
                bus.trigger("toggle");
            },
        };
    },
};

registry.category("services").add("aidoo_floating", aidooFloatingService);
