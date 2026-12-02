"""用真实 Chromium 验证 Web Review 的优先级入口。

这是一个按需运行的浏览器冒烟脚本，不进入 pytest：
`uv run --with playwright python scripts/check_web_priority.py`
默认使用系统 Chromium；可通过 CHROMIUM 环境变量指定其他可执行文件。
"""

import os
import shutil
import tempfile
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from specify.config import load_yaml
from specify.paths import RepoPaths
from specify.web import ReviewServer

REPO = Path(__file__).resolve().parents[1]
tmp = Path(tempfile.mkdtemp(prefix="specify-web-"))
shutil.copytree(REPO / "example_specs/spec", tmp / "spec")
server = ReviewServer(RepoPaths(tmp))
Thread(target=server.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{server.server_port}"
change_dir = tmp / "spec/changes"
shots = Path(tempfile.mkdtemp(prefix="specify-web-shots-"))


def meta(status: str, kind: str, change_id: str) -> dict:
    return load_yaml(change_dir / status / kind / change_id / "meta-data.yaml")


def badge(page, change_id: str):
    return page.locator(f'[data-change-priority="{change_id}"]')


def menu(page):
    return page.locator("[data-priority-menu]")


def option(page, priority: str):
    return page.locator(f'[data-priority-option="{priority}"]')


try:
    with sync_playwright() as playwright:
        chromium = os.environ.get("CHROMIUM", "/usr/bin/chromium-browser")
        launch = {"executable_path": chromium} if Path(chromium).exists() else {}
        browser = playwright.chromium.launch(**launch)
        page = browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        # 用相同项目和视口记录三个视图，供前端迁移前后逐像素比较。
        for name, query, ready in (
            (
                "layout-change",
                "?change=show-recovery-delivery-state",
                "[data-change-priority]",
            ),
            ("layout-spec", "?spec=scenario%3Aaccount-recovery", "#review"),
            ("layout-graph", "?graph=", ".spec-graph-node"),
        ):
            page.goto(f"{base}/{query}")
            expect(page.locator(ready).first).to_be_visible()
            page.evaluate("document.fonts.ready")
            page.screenshot(path=str(shots / f"{name}.png"))

        # 1. 徽章点击打开菜单，当前档位被标记
        page.goto(f"{base}/?change=show-recovery-delivery-state")
        badge(page, "show-recovery-delivery-state").click()
        expect(menu(page)).to_be_visible()
        expect(option(page, "P0")).to_have_attribute("aria-checked", "true")
        expect(badge(page, "show-recovery-delivery-state")).to_have_attribute(
            "aria-expanded", "true"
        )
        print("1 徽章打开菜单、当前档位标记: ok")

        # 2. 键盘 ↓ + Enter 把它从 P0 调到 P1，页面自动刷新
        page.keyboard.press("ArrowDown")
        expect(option(page, "P1")).to_be_focused()
        page.keyboard.press("Enter")
        expect(badge(page, "show-recovery-delivery-state")).to_have_attribute(
            "data-priority", "P1"
        )
        expect(menu(page)).to_be_hidden()
        assert (
            meta("processing", "feat", "show-recovery-delivery-state")["priority"]
            == "P1"
        )
        print("2 键盘选择写入并刷新: ok")

        # 3. 右键条目打开同一份菜单，改到 P3 并检查同组排序
        page.goto(f"{base}/?change=show-recovery-delivery-state")
        page.locator('[data-change-item="explain-delivery-receipt-outcomes"]').click(
            button="right"
        )
        expect(menu(page)).to_be_visible()
        expect(option(page, "P1")).to_have_attribute("aria-checked", "true")
        option(page, "P0").click()
        expect(badge(page, "explain-delivery-receipt-outcomes")).to_have_attribute(
            "data-priority", "P0"
        )
        order = page.eval_on_selector_all(
            "[data-change-item]", "items => items.map(item => item.dataset.changeItem)"
        )
        assert order.index("explain-delivery-receipt-outcomes") < order.index(
            "add-passkey-login"
        ), order
        assert (
            meta("implemented", "feat", "explain-delivery-receipt-outcomes")["priority"]
            == "P0"
        )
        print("3 右键菜单 + 同组重新排序: ok")

        # 4. Esc 关闭菜单并把焦点还给徽章
        target = badge(page, "add-passkey-login")
        target.focus()
        page.keyboard.press("Enter")
        expect(menu(page)).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu(page)).to_be_hidden()
        expect(target).to_be_focused()
        print("4 Esc 关闭并归还焦点: ok")

        # 5. 点击页面其他位置关闭菜单
        target.click()
        expect(menu(page)).to_be_visible()
        page.locator("main h2").first.click()
        expect(menu(page)).to_be_hidden()
        print("5 点击外部关闭: ok")

        # 6. 已归档 change 没有可点击徽章
        page.goto(f"{base}/?change=reorganize-auth-files")
        assert badge(page, "reorganize-auth-files").count() == 0
        expect(
            page.locator('[data-change-item="reorganize-auth-files"] .priority-badge')
        ).to_have_attribute("aria-label", "已归档，优先级 P2")
        print("6 归档 change 只显示标记: ok")

        # 7. 筛选不再匹配时去掉 priority，让结果保持可见
        page.goto(f"{base}/?change=preview-audit-export&priority=P2")
        badge(page, "preview-audit-export").click()
        option(page, "P4").click()
        page.wait_for_url(lambda url: "priority=" not in url)
        assert page.url.endswith("/?change=preview-audit-export"), page.url
        expect(badge(page, "preview-audit-export")).to_have_attribute(
            "data-priority", "P4"
        )
        assert meta("proposed", "feat", "preview-audit-export")["priority"] == "P4"
        print("7 筛选不匹配时仍能看到结果: ok")

        # 8. 失败响应弹窗展示原因，且不刷新、不丢当前 URL
        blocked_url = page.url
        page.route(
            "**/change/priority",
            lambda route: route.fulfill(
                status=409,
                content_type="application/json",
                body='{"error":"preview-audit-export 已归档，不能调整优先级"}',
            ),
        )
        badge(page, "preview-audit-export").click()
        option(page, "P1").click()
        dialog = page.locator("[data-action-error]")
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-action-error-message]")).to_have_text(
            "preview-audit-export 已归档，不能调整优先级"
        )
        assert page.url == blocked_url
        expect(menu(page)).to_be_hidden()
        dialog.get_by_role("button", name="关闭").click()
        expect(dialog).to_be_hidden()
        page.unroute("**/change/priority")
        print("8 失败弹窗（不刷新、原因可读）: ok")

        # 9. 关闭弹窗后仍可继续调整，说明页面没有进入坏状态
        badge(page, "preview-audit-export").click()
        option(page, "P2").click()
        expect(badge(page, "preview-audit-export")).to_have_attribute(
            "data-priority", "P2"
        )
        assert not errors, errors
        print("9 失败后继续调整 + 无 JavaScript 错误: ok")

        # 10. 展开项在写入后的刷新中保留
        page.goto(f"{base}/?change=show-recovery-delivery-state")
        details = page.locator("[data-review-details]").first
        ref = details.get_attribute("data-review-details")
        if details.get_attribute("open") is None:
            details.locator("summary").click()
        expect(details).to_have_attribute("open", "")
        badge(page, "show-recovery-delivery-state").click()
        option(page, "P2").click()
        expect(badge(page, "show-recovery-delivery-state")).to_have_attribute(
            "data-priority", "P2"
        )
        expect(page.locator(f'[data-review-details="{ref}"]')).to_have_attribute(
            "open", ""
        )
        print("10 写入后保留展开项: ok")

        # 11. 截图：页面、菜单、失败弹窗
        page.screenshot(path=str(shots / "page.png"))
        page.goto(f"{base}/?change=show-recovery-delivery-state")
        badge(page, "show-recovery-delivery-state").click()
        page.screenshot(path=str(shots / "menu.png"))
        page.route(
            "**/change/priority",
            lambda route: route.fulfill(
                status=409,
                content_type="application/json",
                body='{"error":"show-recovery-delivery-state 已归档，不能调整优先级"}',
            ),
        )
        option(page, "P0").click()
        expect(page.locator("[data-action-error]")).to_be_visible()
        page.screenshot(path=str(shots / "dialog.png"))
        page.unroute("**/change/priority")
        print(f"11 截图已写入 {shots}")

        # 12. 菜单不会溢出窗口
        page.goto(f"{base}/?change=add-passkey-login")
        badge(page, "add-passkey-login").click()
        box = menu(page).bounding_box()
        viewport = page.viewport_size
        assert box["x"] >= 0 and box["x"] + box["width"] <= viewport["width"]
        assert box["y"] >= 0 and box["y"] + box["height"] <= viewport["height"]
        print("12 菜单保持在视口内: ok")

        # 项目文件变化时，打开的菜单仍应接受鼠标点击。
        page.goto(f"{base}/?change=preview-audit-export")
        badge(page, "preview-audit-export").click()
        expect(menu(page)).to_be_visible()
        change_body = change_dir / "proposed/feat/preview-audit-export/change.md"
        with change_body.open("a", encoding="utf-8") as handle:
            handle.write("\n浏览器测试触发项目刷新。\n")
        page.wait_for_timeout(1800)
        expect(menu(page)).to_be_visible()
        option(page, "P3").click()
        expect(badge(page, "preview-audit-export")).to_have_attribute(
            "data-priority", "P3"
        )
        assert meta("proposed", "feat", "preview-audit-export")["priority"] == "P3"
        print("13 文件更新不会中断鼠标选择: ok")

        # 浏览器禁止页面存储时，也能打开菜单并写入优先级。
        page.add_init_script("""
            Object.defineProperty(window, "sessionStorage", {
                get() { throw new DOMException("Storage blocked", "SecurityError"); },
            });
        """)
        page.goto(f"{base}/?change=preview-audit-export")
        badge(page, "preview-audit-export").click()
        option(page, "P2").click()
        expect(badge(page, "preview-audit-export")).to_have_attribute(
            "data-priority", "P2"
        )
        assert meta("proposed", "feat", "preview-audit-export")["priority"] == "P2"
        assert not errors, errors
        print("14 存储禁用时仍可用鼠标修改优先级: ok")

        browser.close()
finally:
    server.shutdown()
    server.server_close()
