"""Synthetic RAG journey against real local services; no provider/tenant secrets in evidence."""

import json
import re
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    config = json.loads(sys.stdin.readline())
    evidence = Path(config["evidence"])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_cookies(
            [
                {
                    "name": config["cookie_name"],
                    "value": config["cookie"],
                    "url": config["origin"],
                    "httpOnly": True,
                    "sameSite": "Lax",
                }
            ]
        )
        page = context.new_page()
        page.set_default_timeout(90_000)
        url = f"{config['origin']}/w/{config['workspace']}/runs?agent={config['agent']}"
        page.goto(url, timeout=90_000)
        expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
            "phiên bản 1"
        )
        page.get_by_label("Câu hỏi", exact=True).fill("Quy định nghỉ phép là gì?")
        with page.expect_response(
            lambda response: response.url.endswith("/runtime-api/v1/runs")
        ) as accepted:
            page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
        assert accepted.value.status == 202
        print(json.dumps(accepted.value.json()), flush=True)
        answer = page.get_by_role("region", name="Kết quả câu hỏi")
        if config.get("live"):
            expect(answer).to_contain_text(re.compile("quản lý", re.IGNORECASE), timeout=120_000)
            expect(answer).not_to_contain_text("Controlled answer.")
        else:
            expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible(
                timeout=120_000
            )
        answer_text = answer.locator("[class*='answer']").inner_text()
        expect(page.get_by_role("region", name="Kết quả câu hỏi").locator("..")).to_have_css(
            "display", "grid"
        )
        with page.expect_response(lambda response: "/source?chunk_id=" in response.url) as opened:
            source_button = page.get_by_role("button", name="Mở nguồn 1", exact=True)
            source_button.focus()
            source_button.press("Enter")
        assert opened.value.json()["source"]["document_version_id"] == config["version"]
        expect(page.get_by_role("dialog")).to_be_visible()
        expect(
            page.get_by_role("dialog").get_by_text("Quy định nghỉ phép", exact=False)
        ).to_be_visible()
        page.screenshot(path=evidence / "qa-source-desktop.png")
        for _ in range(8):
            page.keyboard.press("Tab")
            assert page.evaluate("!!document.activeElement?.closest('[role=dialog]')")
        page.keyboard.press("Escape")
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(source_button).to_be_focused()
        page.reload()
        expect(page.get_by_role("button", name="Mở nguồn 1", exact=True)).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=evidence / "qa-result-mobile.png")
        page.set_viewport_size({"width": 1280, "height": 900})
        run_url = page.url
        run_id = accepted.value.json()["run_id"]
        # Delay a real response past a workspace A -> B -> A SPA switch.
        page.evaluate(
            """(id) => {
          const original = window.fetch.bind(window);
          window.delayedReady = false;
          window.fetch = async (...args) => {
            const response = await original(...args);
            if (String(args[0]).endsWith('/runtime-api/v1/runs/' + id) && !window.delayedReady) {
              window.delayedReady = true;
              await new Promise(resolve => { window.releaseDelayed = resolve; });
            }
            return response;
          };
        }""",
            run_id,
        )
        page.get_by_role("button", name="Kiểm tra trạng thái", exact=True).click()
        page.wait_for_function("window.delayedReady === true")
        page.get_by_role("button", name="Select workspace", exact=True).click()
        page.get_by_role("option").filter(has_text=config["other_workspace"]).click()
        page.wait_for_url(f"**/w/{config['other_workspace']}/runs")
        expect(page.get_by_role("heading", name="Hỏi đáp với Agent", exact=True)).to_be_visible()
        expect(page.get_by_text(answer_text, exact=True)).to_have_count(0)
        page.get_by_role("button", name="Select workspace", exact=True).click()
        page.get_by_role("option").filter(has_text=config["workspace"]).click()
        page.wait_for_url(f"**/w/{config['workspace']}/runs")
        page.evaluate("window.releaseDelayed()")
        expect(page.get_by_role("heading", name="Hỏi đáp với Agent", exact=True)).to_be_visible()
        expect(page.get_by_text(answer_text, exact=True)).to_have_count(0)
        page.goto(run_url)
        expect(page.get_by_text(answer_text, exact=True)).to_be_visible()
        # This is an explicit UI outage simulation, separate from real backend denial cases.
        page.route(
            "**/knowledge/document-versions/*/source?chunk_id=*",
            lambda route: route.fulfill(
                status=503, json={"detail": {"code": "backend_unavailable"}}
            ),
        )
        page.get_by_role("button", name="Mở nguồn 1", exact=True).click()
        expect(page.get_by_text(answer_text, exact=True)).to_have_count(0)
        expect(page.get_by_text("Chưa xác minh được nguồn.", exact=False)).to_be_visible()
        page.unroute("**/knowledge/document-versions/*/source?chunk_id=*")
        page.goto(run_url)
        expect(page.get_by_text(answer_text, exact=True)).to_be_visible()
        print(json.dumps({"phase": "source_revoke"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        # No focus, reload or click: post-terminal reauthorization must catch real source deletion.
        expect(page.get_by_text(answer_text, exact=True)).to_have_count(0, timeout=30_000)
        expect(page.get_by_text("Kết quả không còn được phép xem", exact=False)).to_be_visible()
        browser.close()
    print(
        json.dumps(
            {
                "answer": True,
                "source_opened": True,
                "reload": True,
                "mobile": True,
                "workspace_late_response": True,
                "source_outage_ui_fixture": True,
                "source_deleted_terminal_periodic_clear": True,
                "keyboard_dialog_focus_trap_escape_return": True,
            }
        )
    )


if __name__ == "__main__":
    main()
