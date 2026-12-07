"""WebUI 自更新按钮「点了没反应」判据件（2026-12-07）。

现场（出资人截图）：面板显示「落后 1 笔／可快进」，点「请求更新」无任何反应；容器日志里
**没有任何 POST /api/system/update**（只有 GET check）。

根因：后端 `butler/update_gate.py:decide_action` 的取值是
`refuse / apply_only / apply_and_restart`（**没有 `apply`**），而前端 `app.js` 的门写成
`decision.action !== "apply"` ⇒ 日常 main 更新（`apply_only`）永远被挡在客户端，静默 return，
连请求都不发；`index.html` 的按钮 `:disabled` 同一口径。批199 那道形状门只查
`decision.action` 字样在不在，识别不出取值分叉 ⇒ 这枚洞一直没被咬住。

本档钉：① 前端门认「非 refuse 即可点」；② 前端引用 `apply_and_restart` 的提示分流；
③ 后端三值口径现读；④ 变异门（把前端口径改回旧形状必须红）。
"""
from __future__ import annotations

import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from butler import update_gate  # noqa: E402
from butler.api import update_routes  # noqa: E402

STATIC = REPO_ROOT / "butler" / "static"
APP_JS = STATIC / "js" / "app.js"
INDEX_HTML = STATIC / "index.html"
BEGIN = "批199 BEGIN"
END = "批199 END"


def block(text: str) -> str:
    start = text.index(BEGIN)
    return text[start:text.index(END, start)]


#: 旧形状（按钮死的根因）：必须被门咬住
OLD_GATE_SNIPPET = 'if (!this.upd || this.upd.decision.action !== "apply") return;'


def panel_gate_hits(app_block: str, html_block: str):
    """形状尺：命中即为不合格。"""
    bad = []
    joined = app_block + html_block
    if 'decision.action !== "apply"' in joined.replace("'", '"'):
        bad.append("gate-on-nonexistent-action-apply")
    if "canApplyUpdate" not in app_block:
        bad.append("no-canApplyUpdate-helper")
    if "canApplyUpdate()" not in html_block.replace("$store.app.", ""):
        bad.append("button-not-gated-on-canApplyUpdate")
    if "apply_and_restart" not in app_block:
        bad.append("no-restart-branch-in-toast")
    if '"refuse"' not in app_block.replace("'", '"'):
        bad.append("refuse-not-recognised")
    return bad


class BackendActionVocabulary(unittest.TestCase):
    def test_backend_emits_three_values(self):
        action, reason = update_gate.decide_action(enabled=True, dirty=0, fast_forward=True, ref="main")
        self.assertEqual(action, "apply_only", reason)
        action, reason = update_gate.decide_action(enabled=True, dirty=0, fast_forward=True, ref="v1.2.3")
        self.assertEqual(action, "apply_and_restart", reason)
        for kwargs in ({"enabled": False, "dirty": 0, "fast_forward": True, "ref": "main"},
                       {"enabled": True, "dirty": 2, "fast_forward": True, "ref": "main"},
                       {"enabled": True, "dirty": 0, "fast_forward": False, "ref": "main"}):
            action, _reason = update_gate.decide_action(**kwargs)
            self.assertEqual(action, "refuse", kwargs)

    def test_there_is_no_bare_apply_action(self):
        """`apply` 这个值后端从不返回——前端若拿它当门，按钮就永远点不动。"""
        seen = set()
        for kwargs in ({"enabled": True, "dirty": 0, "fast_forward": True, "ref": "main"},
                       {"enabled": True, "dirty": 0, "fast_forward": True, "ref": "v9.9.9"},
                       {"enabled": False, "dirty": 0, "fast_forward": True, "ref": "main"}):
            seen.add(update_gate.decide_action(**kwargs)[0])
        self.assertEqual(seen, {"apply_only", "apply_and_restart", "refuse"})
        self.assertNotIn("apply", seen)


class RealPanelShape(unittest.TestCase):
    def test_real_panel_passes(self):
        hits = panel_gate_hits(block(APP_JS.read_text(encoding="utf-8")),
                               block(INDEX_HTML.read_text(encoding="utf-8")))
        self.assertEqual(hits, [], "面板口径不合格：%s" % hits)

    def test_helpers_and_routes_still_wired(self):
        app = APP_JS.read_text(encoding="utf-8")
        for token in ("loadUpdate", "startUpdatePoll", "pollUpdate", "applyUpdate", "canApplyUpdate"):
            self.assertIn(token, app, "app.js 缺 %s" % token)
        self.assertIn("API.updateApply(", app)
        # 路由面未动（三条仍由 update_routes 注册）
        paths = {r.path for r in update_routes.routes()}
        self.assertIn("/api/system/update", paths)

    def test_asset_has_cache_busting_version(self):
        """静态件必须带 `?v=`：改了 app.js 不抬版本号时，浏览器会一直拿旧缓存（12-07 现场即如此）。"""
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertRegex(html, r'/js/app\.js\?v=\d+')
        self.assertRegex(html, r'/css/app\.css\?v=\d+')


class MutationGate(unittest.TestCase):
    """变异门：把前端口径改回旧形状（`!== "apply"`）⇒ 必须红。"""

    NEW_APP = ('async applyUpdate() {\n'
               '  if (!this.canApplyUpdate()) { return; }\n'
               '  const action = this.upd.decision.action;\n'
               '  this.showToast(action === "apply_and_restart" ? "a" : "b");\n'
               '},\n'
               'canApplyUpdate() { const d = this.upd && this.upd.decision;'
               ' return !!d && d.action !== "refuse"; },\n')
    NEW_HTML = '<button :disabled="!$store.app.canApplyUpdate()">请求更新</button>'

    def test_new_shape_is_clean(self):
        self.assertEqual(panel_gate_hits(self.NEW_APP, self.NEW_HTML), [])

    def test_old_gate_is_bitten(self):
        old_app = OLD_GATE_SNIPPET + "\nasync applyUpdate() {}\n"
        hits = panel_gate_hits(old_app, self.NEW_HTML)
        self.assertIn("gate-on-nonexistent-action-apply", hits, hits)
        self.assertIn("no-canApplyUpdate-helper", hits, hits)


if __name__ == "__main__":
    unittest.main()
