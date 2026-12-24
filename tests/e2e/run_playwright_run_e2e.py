"""09-A browser driver. Input carries ephemeral fixture credentials; evidence never does."""

import json
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def main():
    config = json.loads(sys.stdin.readline())
    evidence = Path(config["evidence"])
    question = "Câu hỏi tổng hợp để kiểm tra đường chạy single-turn."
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
        page.set_default_timeout(60_000)
        base = f"{config['origin']}/w/{config['workspace']}/runs"
        page.goto(base + f"?agent={config['agent']}", timeout=90_000)
        expect(page.get_by_role("heading", name="Hỏi đáp với Agent", exact=True)).to_be_visible()
        expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
            "phiên bản 77"
        )
        page.get_by_label("Câu hỏi", exact=True).fill(question)
        writes = []

        def lose_ack(route):
            if route.request.method != "POST":
                route.continue_()
                return
            response = route.fetch()
            assert response.status == 202, response.status
            writes.append(
                {
                    "key": route.request.headers["idempotency-key"],
                    "body": route.request.post_data_json,
                    "response": response.json(),
                }
            )
            route.abort()

        page.route("**/runtime-api/v1/runs", lose_ack)
        page.get_by_role("button", name="Gửi câu hỏi", exact=True).dblclick()
        expect(page.get_by_role("button", name="Kiểm tra lại yêu cầu", exact=True)).to_be_enabled()
        assert len(writes) == 1
        page.reload()
        page.get_by_label("Câu hỏi", exact=True).fill(question)
        page.unroute("**/runtime-api/v1/runs", lose_ack)
        with page.expect_response(
            lambda response: response.url.endswith("/runtime-api/v1/runs")
        ) as replay:
            page.get_by_role("button", name="Kiểm tra lại yêu cầu", exact=True).click()
        response = replay.value.json()
        assert response["replayed"] is True
        assert response["run_id"] == writes[0]["response"]["run_id"]
        assert replay.value.request.headers["idempotency-key"] == writes[0]["key"]
        assert replay.value.request.post_data_json == writes[0]["body"]
        assert replay.value.request.post_data_json["agent_version_id"] == config["version"]
        assert replay.value.request.headers.get("cookie") is None
        assert replay.value.request.headers["authorization"].startswith("Bearer ")
        print(
            json.dumps({"run_id": response["run_id"], "operation_key": writes[0]["key"]}),
            flush=True,
        )
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible(timeout=120_000)
        page.reload()
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        page.screenshot(path=evidence / "run-result-desktop.png")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=evidence / "run-result-mobile.png")
        # The once worker has exited. The next real accepted run must stay queued until cancellation.
        page.get_by_role("combobox", name="Agent", exact=True).select_option(config["agent"])
        expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
            "phiên bản 77"
        )
        page.get_by_label("Câu hỏi", exact=True).fill("Câu hỏi tổng hợp sẽ được hủy.")
        page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
        page.get_by_role("button", name="Hủy lần chạy", exact=True).click()
        expect(page.get_by_text("Đã hủy", exact=True)).to_be_visible()
        # Simulated data remains plain text even when a model emits HTML.
        run_id = response["run_id"]
        page.route(
            f"**/runtime-api/v1/runs/{run_id}/result",
            lambda route: route.fulfill(
                json={
                    "run_id": run_id,
                    "status": "succeeded",
                    "outcome": "answer",
                    "output": {
                        "text": '<script>window.injected=true</script><img src="https://invalid.example/canary">'
                    },
                    "finished_at": "2026-12-23T00:00:00Z",
                }
            ),
        )
        page.goto(base + f"?run={run_id}")
        expect(
            page.get_by_text("<script>window.injected=true</script>", exact=False)
        ).to_be_visible()
        assert page.evaluate("window.injected === undefined")
        assert page.locator('img[src*="canary"]').count() == 0
        # Actual logout broadcasts to a second tab and removes protected content.
        other = context.new_page()
        other.goto(base + f"?run={run_id}")
        expect(other.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        logout = page.get_by_role("button", name="Đăng xuất", exact=False)
        if logout.count() == 0:
            logout = page.get_by_role("button", name="Logout", exact=False)
        logout.click()
        expect(other.get_by_text("Controlled answer.", exact=True)).to_have_count(0)
        expect(other).to_have_url(__import__("re").compile("/login"))
        browser.close()
    print(
        json.dumps(
            {
                "lost_ack_reload_same_identity": True,
                "double_click_one_submit": True,
                "published_version": True,
                "result_reload": True,
                "cancellation": True,
                "safe_text_fixture": True,
                "cross_tab_logout": True,
                "mobile_no_overflow": True,
            }
        )
    )


if __name__ == "__main__":
    main()
