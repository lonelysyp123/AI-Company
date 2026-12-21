"""界面简化契约：默认只看重点消息、次要操作收进「更多 / 管理」、轮询先走轻量心跳。"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
import server  # noqa: E402


class SimplifiedUiContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (APP / "index.html").read_text(encoding="utf-8")
        cls.js = (APP / "app.js").read_text(encoding="utf-8")
        cls.css = (APP / "styles.css").read_text(encoding="utf-8")
        cls.server = (APP / "server.py").read_text(encoding="utf-8")

    def test_default_filter_is_key_and_has_only_focus_options(self):
        select = re.search(r'<select id="msg-filter".*?</select>', self.html, re.S)
        self.assertIsNotNone(select)
        options = re.findall(r'<option value="([^"]+)"([^>]*)>', select.group(0))
        self.assertEqual([v for v, _ in options], ["key", "all", "pending", "trace"])
        self.assertIn("selected", options[0][1])
        self.assertIn("重点消息", select.group(0))
        self.assertIn("filter: 'key'", self.js)
        self.assertIn("function isKeyMessage", self.js)
        self.assertIn("function matchesMessageFilter", self.js)
        self.assertIn("data-show-all", self.js)

    def test_key_view_definition_keeps_boss_and_human_decisions(self):
        source = self.js
        for tag in ("ASK", "CLARIFY", "ANSWER", "RESULT", "HIRE", "ROLE_CARD", "RECOMMEND", "ONBOARD"):
            self.assertIn(f"'{tag}'", source)
        self.assertIn("if (message.from === 'user') return true;", source)
        self.assertIn("if (message.tag === 'RESULT') return true;", source)
        # 过程流水不进默认视图
        self.assertIn("const KEY_ORG_TAGS", source)
        self.assertNotIn("'ACTION'", re.search(r"KEY_TO_USER_TAGS = new Set\(\[(.*?)\]\)", source, re.S).group(1))

    def test_secondary_header_actions_live_inside_more_menu(self):
        self.assertEqual(self.html.count('id="chat-header"'), 1)
        header = self.html.split('<header id="chat-header"', 1)[1].split("</header>", 1)[0]
        self.assertIn('id="chat-more"', header)
        self.assertIn("<summary", header)
        more = header.split('id="chat-more"', 1)[1]
        for button_id in ("btn-export", "btn-rescan", "btn-toggle-status", "btn-theme", "btn-delete-group"):
            self.assertIn(f'id="{button_id}"', more, f"{button_id} 应位于「更多」菜单内")
        # 常用的留在外面
        outside = header.split('id="chat-more"', 1)[0]
        self.assertIn('id="msg-filter"', outside)
        self.assertIn('id="btn-pause"', outside)
        self.assertIn(".more-panel", self.css)
        self.assertIn("details.more-menu", self.js)

    def test_team_panel_has_primary_actions_and_manage_menu(self):
        panel = self.html.split('<aside id="team-panel"', 1)[1].split("</aside>", 1)[0]
        self.assertIn('id="btn-tasks"', panel)
        self.assertIn('id="btn-members"', panel)
        self.assertIn('id="team-more"', panel)
        manage = panel.split('id="team-more"', 1)[1].split("</details>", 1)[0]
        for button_id in ("btn-pool", "btn-employees", "btn-governance", "btn-hr"):
            self.assertIn(f'id="{button_id}"', manage, f"{button_id} 应在「管理」菜单内")
        self.assertNotIn('id="btn-pool"', panel.split('id="team-more"', 1)[0])
        self.assertIn('id="btn-role-doc"', self.html)

    def test_polling_uses_lightweight_pulse_with_fallback(self):
        self.assertIn('app.lastStamp', self.js)
        self.assertIn("function stateStamp", self.js)
        self.assertIn("'/api/pulse'", self.js)
        self.assertIn("pulse = null", self.js)  # 旧服务没有 /api/pulse 时退回 /api/state
        self.assertIn("await api('GET', '/api/state')", self.js)
        self.assertEqual(server.ROUTES.get(("GET", "/api/pulse")), "api_pulse")
        self.assertEqual(server.ROUTES.get(("GET", "/api/roles/doc")), "api_role_doc")
        self.assertIn('payload["rev"] = rev', self.server)
        self.assertIn("def api_pulse", self.server)
        self.assertIn("def api_role_doc", self.server)

    def test_role_doc_export_button_wired(self):
        self.assertIn("导出角色说明", self.html)
        self.assertIn("/api/roles/doc", self.js)
        self.assertIn("TOOL_LABELS", self.js)
        self.assertIn("角色卡未登记工具", self.js)


if __name__ == "__main__":
    unittest.main()
