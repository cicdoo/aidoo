/** @odoo-module **/
// Copyright 2026 CICDoo (https://cicdoo.com)
// SPDX-License-Identifier: LGPL-3.0-or-later OR LicenseRef-Aidoo-Commercial
// Dual-licensed: open source (LGPL-3, see LICENSE) or commercial (see COMMERCIAL_LICENSE.md).
import { ChatHub } from "@mail/core/common/chat_hub";
import { AidooChatHubButton } from "./components/chat_hub_button";

// Embed the "Ask Aidoo" button in Discuss's bubble column (same pattern as
// im_livechat's LivechatButton) so it no longer overlays the chat bubbles.
ChatHub.components = { ...ChatHub.components, AidooChatHubButton };
