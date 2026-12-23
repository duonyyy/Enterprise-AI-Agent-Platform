"""Browser driver for the opt-in Knowledge case of the real index integration suite."""

import json
import sys
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect, sync_playwright


def main() -> None:
    config = json.load(sys.stdin)
    phase = config["phase"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_cookies(
            [
                {
                    "name": config["cookie_name"],
                    "value": config["token"],
                    "url": config["origin"],
                    "httpOnly": True,
                    "sameSite": "Lax",
                }
            ]
        )
        page = context.new_page()
        page.goto(config["url"], timeout=90_000)
        page.set_default_timeout(45_000)
        if phase == "upload":
            page.get_by_role("combobox", name="Kho tài liệu").select_option(config["base_id"])
            page.get_by_label("Tệp tài liệu").set_input_files(
                {
                    "name": "fixture.txt",
                    "mimeType": "text/plain",
                    "buffer": config["text"].encode(),
                }
            )
            writes = []

            def lose_upload_response(route):
                if route.request.method != "POST":
                    route.continue_()
                    return
                response = route.fetch()
                assert response.status == 202, (response.status, response.text())
                writes.append(response.json())
                route.abort()

            page.route("**/knowledge/bases/*/documents", lose_upload_response)
            page.get_by_role("button", name="Tải lên", exact=True).click()
            expect(page.get_by_text("Máy chủ đã tiếp nhận tệp.", exact=True)).to_be_visible()
            expect(page.get_by_text("Chờ xử lý", exact=True)).to_be_visible()
            assert len(writes) == 1
            page.reload()
            expect(page.get_by_text("Chờ xử lý", exact=True)).to_be_visible()
            print(json.dumps(writes[0]))
        else:
            other = context.new_page()
            other.goto(config["url"], timeout=90_000)
            for tab in (page, other):
                expect(tab.get_by_text("Đã xử lý và kiểm tra chỉ mục", exact=True)).to_be_visible()
                tab.get_by_role("button", name="Xem lại", exact=True).click()
                expect(tab.get_by_role("heading", name="Nội dung xem lại")).to_be_visible()
            page.screenshot(path=Path(config["evidence"]) / "browser-review.png")

            confirmed = []

            def lose_publish_response(route):
                response = route.fetch()
                assert response.status == 200, (response.status, response.text())
                confirmed.append(response.json())
                route.abort()

            page.route("**/publish", lose_publish_response)
            page.get_by_role("button", name="Xuất bản", exact=True).click()
            page.get_by_role("button", name="Kiểm tra xuất bản").click()
            expect(
                page.get_by_text("Máy chủ cho phép mở nguồn phiên bản này.", exact=False)
            ).to_be_visible()
            assert len(confirmed) == 1

            other.get_by_role("button", name="Xuất bản", exact=True).click()
            expect(other.get_by_text("Tài liệu đã thay đổi.", exact=False)).to_be_visible()
            expect(other.get_by_role("button", name="Xuất bản", exact=True)).to_have_count(0)

            page.set_viewport_size({"width": 390, "height": 844})
            page.get_by_label("Nội dung tìm kiếm").fill("nghỉ phép")
            with page.expect_response(lambda response: response.url.endswith("/search")) as search:
                page.get_by_role("button", name="Tìm kiếm", exact=True).click()
            hit = search.value.json()["hits"][0]
            opener = page.get_by_role("button", name="Mở nguồn", exact=True).first
            opener.focus()
            with page.expect_response(
                lambda response: "/source?chunk_id=" in response.url
            ) as opened:
                page.keyboard.press("Enter")
            source = opened.value.json()
            assert source["source"] == hit["source"]
            assert source["text"] in config["text"]
            dialog = page.get_by_role("dialog")
            expect(dialog.locator("pre")).to_have_text(source["text"])
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            bounds = dialog.bounding_box()
            assert bounds is not None
            assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= 390
            assert 0 <= bounds["y"] and bounds["y"] + bounds["height"] <= 844
            page.screenshot(path=Path(config["evidence"]) / "browser-source-mobile.png")
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
            expect(opener).to_be_focused()
            page.set_viewport_size({"width": 1280, "height": 900})

            held = []

            def hold_search(route):
                held.append(route)

            page.route("**/search", hold_search)
            with page.expect_request(lambda request: request.url.endswith("/search")):
                page.get_by_role("button", name="Tìm kiếm", exact=True).click()
            expect(page.get_by_role("button", name="Select workspace")).to_be_visible()
            page.get_by_role("button", name="Select workspace").click()
            assert len(held) == 1
            route = held[0]
            response = route.fetch()
            assert response.status == 200
            assert response.json()["hits"]
            page.get_by_role("option", name="Fixture B").click()
            page.wait_for_url(f"**/w/{config['other_workspace_id']}/*")
            expect(page.get_by_text("Chưa có kho khả dụng", exact=True)).to_be_visible()
            page.get_by_role("button", name="Select workspace").click()
            page.get_by_role("option").filter(has_text=config["workspace_id"]).click()
            page.wait_for_url(f"**/w/{config['workspace_id']}/knowledge")
            page.get_by_role("combobox", name="Kho tài liệu").select_option(config["base_id"])
            try:
                route.fulfill(response=response)
            except PlaywrightError:
                # Leaving the workspace already canceled the browser request.
                pass
            page.unroute("**/search", hold_search)
            expect(page.get_by_role("button", name="Mở nguồn", exact=True)).to_have_count(0)

            page.get_by_role("button", name="Chọn tài liệu", exact=True).click()
            expect(page.get_by_text("Đang phục vụ tìm kiếm", exact=False)).to_be_visible()
            page.get_by_role("button", name="Xóa tài liệu", exact=True).click()
            page.get_by_role("dialog").get_by_role("button", name="Xác nhận xóa").click()
            expect(page.get_by_role("button", name="Khôi phục", exact=True)).to_be_visible()
            assert page.request.get(opened.value.url).status == 404
            page.get_by_role("button", name="Khôi phục", exact=True).click()
            expect(page.get_by_text("Cần xem lại và xuất bản", exact=False)).to_be_visible()
            assert page.request.get(opened.value.url).status == 404
            page.get_by_role("button", name="Mở phiên bản 1", exact=True).click()
            page.get_by_role("button", name="Xem lại", exact=True).click()
            page.unroute("**/publish", lose_publish_response)
            page.get_by_role("button", name="Xuất bản", exact=True).click()
            expect(page.get_by_text("Đang phục vụ tìm kiếm", exact=False)).to_be_visible()
            assert page.request.get(opened.value.url).status == 200
            page.screenshot(path=Path(config["evidence"]) / "browser-history-restored.png")
            page.get_by_role("button", name="Sửa chỉ mục phiên bản 1", exact=True).click()
            expect(page.get_by_text("Đã khôi phục chỉ mục tìm kiếm.", exact=True)).to_be_visible(
                timeout=75_000
            )
            page.screenshot(path=Path(config["evidence"]) / "browser-rebuild-completed.png")
            assert page.request.get(opened.value.url).status == 200

            def reopen_source():
                page.get_by_label("Nội dung tìm kiếm").fill("nghỉ phép")
                page.get_by_role("button", name="Tìm kiếm", exact=True).click()
                page.get_by_role("button", name="Mở nguồn", exact=True).first.click()
                expect(page.get_by_role("dialog").locator("pre")).to_have_text(source["text"])

            reopen_source()
            grants_url = (
                f"{config['origin']}/v1/workspaces/{config['workspace_id']}"
                f"/knowledge/bases/{config['base_id']}/grants"
            )
            grants = page.request.get(grants_url)
            assert grants.ok
            read = next(grant for grant in grants.json()["items"] if grant["permission"] == "read")
            removed = page.request.delete(
                f"{grants_url}/{read['id']}",
                headers={"Origin": config["origin"], "If-Match": grants.headers["etag"]},
            )
            assert removed.status == 204
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(page.get_by_text("Bạn cần quyền đọc để tìm kiếm", exact=False)).to_be_visible()
            expect(page.get_by_role("dialog")).to_have_count(0)
            blocked = page.request.get(opened.value.url)
            assert blocked.status == 404

            restored = page.request.put(
                grants_url,
                data={key: read[key] for key in ("principal_kind", "principal_key", "permission")},
                headers={"Origin": config["origin"], "If-Match": removed.headers["etag"]},
            )
            assert restored.status == 201
            page.evaluate("window.dispatchEvent(new Event('focus'))")
            reopen_source()
            other.get_by_role("button", name="Đăng xuất", exact=True).click()
            page.wait_for_url("**/login**")
            expect(page.get_by_role("dialog")).to_have_count(0)
            print(json.dumps(confirmed[0]))


if __name__ == "__main__":
    main()
