/** @odoo-module **/
// Copyright 2026 CICDoo (https://cicdoo.com)
// SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
// Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
import { Component, onWillStart, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { user } from "@web/core/user";

// "Ask Aidoo" button rendered as the bottom-most bubble of Discuss's ChatHub.
// A thin view: it only toggles the panel owned by FloatingAidoo.
export class AidooChatHubButton extends Component {
    static template = "aidoo.ChatHubButton";
    static props = {};

    setup() {
        this.view = useState(useService("aidoo_view_context").state);
        this.floating = useService("aidoo_floating");
        this.floatingState = useState(this.floating.state);
        this._allowed = false;
        onWillStart(async () => {
            this._allowed = await user.hasGroup("aidoo.group_ai_user");
        });
    }

    // Same rule as FloatingAidoo.showFab: only on data views.
    get visible() {
        return this._allowed && !!this.view.current;
    }

    get open() {
        return this.floatingState.open && this.visible;
    }

    onClick() {
        this.floating.toggle();
    }
}
