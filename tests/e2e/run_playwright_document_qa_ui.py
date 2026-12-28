"""Drive document QA writes through the UI in a fresh Chromium context."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def main():
    config = json.loads(sys.stdin.readline())
    evidence = Path(config["evidence"])
    timeline = []
    network = []

    def checkpoint(page, action, **identities):
        timeline.append({"at": datetime.now(UTC).isoformat(), "action": action, **identities})
        (evidence / "timeline.json").write_text(json.dumps(timeline, indent=2), encoding="utf8")
        page.screenshot(path=evidence / f"checkpoint-{len(timeline):02d}.png")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        assert context.cookies() == []
        page = context.new_page()
        page.set_default_timeout(90000)

        # Capture only allowlisted metadata. No raw Playwright traces/HARs, headers,
        # query strings, request bodies or auth callback URLs are ever persisted.
        def observed(response):
            path = urlsplit(response.url).path
            if path.startswith(("/v1/", "/runtime-api/")):
                network.append(
                    {
                        "at": datetime.now(UTC).isoformat(),
                        "path": path,
                        "method": response.request.method,
                        "status": response.status,
                        "request_id": response.headers.get("x-request-id"),
                    }
                )
                (evidence / "network-sanitized.json").write_text(
                    json.dumps(network, indent=2), encoding="utf8"
                )

        page.on("response", observed)
        try:
            page.goto(config["origin"] + "/login")
            checkpoint(page, "login-opened")
            with page.expect_response(
                lambda r: urlsplit(r.url).path == "/v1/auth/me" and r.status == 200
            ) as authenticated:
                page.get_by_role("button", name="Đăng nhập qua SSO", exact=True).click()
            me = authenticated.value.json()
            assert me["user_id"] == config["user"], me
            assert any(
                w["workspace_id"] == config["workspace"] and w["tenant_id"] == config["tenant"]
                for w in me["workspaces"]
            )
            page.wait_for_url("**/w/*/agents")
            page.get_by_role("button", name="Select workspace", exact=True).click()
            page.get_by_role("option").filter(has_text=config["workspace"]).click()
            page.get_by_role("link", name="Knowledge Base", exact=True).click()
            page.wait_for_url(f"**/w/{config['workspace']}/knowledge")
            checkpoint(
                page,
                "oidc-session-workspace",
                user_id=config["user"],
                tenant_id=config["tenant"],
                workspace_id=config["workspace"],
            )
            page.get_by_role("combobox", name="Kho tài liệu").select_option(config["base"])
            page.get_by_label("Tệp tài liệu").set_input_files(
                {
                    "name": "continuous-ui.txt",
                    "mimeType": "text/plain",
                    "buffer": config["text"].encode(),
                }
            )
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/documents")
            ) as upload:
                page.get_by_role("button", name="Tải lên", exact=True).click()
            assert upload.value.status == 202
            receipt = upload.value.json()
            checkpoint(page, "upload-accepted", **receipt)
            print(json.dumps({"phase": "uploaded", "receipt": receipt}), flush=True)
            assert json.loads(sys.stdin.readline())["processed"]
            # KnowledgeVersion polls at up to 12s; Playwright expect defaults to 5s.
            # The worker barrier is complete, but the next UI read may still be scheduled.
            expect(page.get_by_text("Đã xử lý và kiểm tra chỉ mục", exact=True)).to_be_visible(
                timeout=20000
            )
            page.get_by_role("button", name="Xem lại", exact=True).click()
            expect(page.get_by_role("heading", name="Nội dung xem lại")).to_be_visible()
            checkpoint(page, "document-preview", document_version_id=receipt["document_version_id"])
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/publish")
            ) as document_published:
                page.get_by_role("button", name="Xuất bản", exact=True).click()
            assert document_published.value.status == 200
            page.keyboard.press("Escape")
            checkpoint(
                page, "document-published", document_version_id=receipt["document_version_id"]
            )
            page.locator(f'a[href="/w/{config["workspace"]}/agents"]').first.click()
            page.get_by_role("button", name="Tạo Agent mới (Nhấn C hoặc Alt+N)").click()
            page.get_by_label("Tên Agent *", exact=True).fill("Continuous Document QA")
            page.get_by_label("Hướng dẫn cho Agent *", exact=True).fill(
                "Trả lời câu hỏi từ tài liệu được cung cấp."
            )
            page.get_by_label("Model Config UUID *", exact=True).fill(config["model"])
            page.get_by_label("Số bước tối đa *", exact=True).fill("1")
            page.get_by_role("checkbox", name="Fixture", exact=True).check()
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/agents")
            ) as created:
                page.get_by_role("button", name="Tạo bản nháp", exact=True).click()
            assert created.value.status == 201, created.value.text()
            draft = created.value.json()
            assert draft["spec"]["knowledgeRefs"] == [config["base"]]
            agent = draft["agent_id"]
            checkpoint(
                page,
                "agent-draft-binding-saved",
                agent_id=agent,
                revision=draft["revision"],
                knowledge_refs=draft["spec"]["knowledgeRefs"],
            )
            page.get_by_role(
                "button", name="Chỉnh sửa bản nháp tác tử Continuous Document QA", exact=True
            ).click()
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/validate")
            ) as validated:
                page.get_by_role(
                    "button", name="Kiểm tra cấu hình Agent đã lưu", exact=True
                ).click()
            assert validated.value.status == 200
            validation = validated.value.json()
            assert validation["ready"], validation
            checkpoint(page, "agent-validated", agent_id=agent)
            page.keyboard.press("Escape")
            page.get_by_role(
                "button",
                name="Xuất bản phiên bản bất biến cho tác tử Continuous Document QA",
                exact=True,
            ).click()
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/publish")
            ) as published:
                page.get_by_role("button", name="Xuất bản phiên bản Agent", exact=True).click()
            assert published.value.status == 200, published.value.text()
            version = published.value.json()
            checkpoint(page, "agent-published", **version)
            page.keyboard.press("Escape")
            page.get_by_role(
                "button", name="Chỉnh sửa bản nháp tác tử Continuous Document QA", exact=True
            ).click()
            page.locator("#workshop-tab-history").click()
            page.get_by_role(
                "button", name="Điều chuyển hoặc quay lui phiên bản v1", exact=True
            ).click()
            page.get_by_label("Môi trường triển khai đích (Target Environment)").select_option(
                "development"
            )
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/promotions")
            ) as promoted:
                page.get_by_role(
                    "button", name="Xác nhận Điều chuyển (Promote)", exact=True
                ).click()
            assert promoted.value.status == 200, promoted.value.text()
            publication = promoted.value.json()
            checkpoint(page, "environment-promoted", **publication)
            page.get_by_role("link", name="Đặt câu hỏi với bản phát hành này", exact=True).click()
            expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
                "phiên bản 1"
            )
            page.get_by_label("Câu hỏi", exact=True).fill("Quy định nghỉ phép là gì?")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/runtime-api/v1/runs")
            ) as submitted:
                page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
            assert submitted.value.status == 202, submitted.value.text()
            accepted = submitted.value.json()
            checkpoint(page, "run-accepted", **accepted)
            print(
                json.dumps({"phase": "accepted", "run": accepted, "publication": publication}),
                flush=True,
            )
            answer = page.get_by_role("region", name="Kết quả câu hỏi")
            if config.get("live"):
                expect(page.get_by_role("button", name="Mở nguồn 1", exact=True)).to_be_visible(
                    timeout=120000
                )
                expect(answer).not_to_contain_text("Controlled answer.")
            else:
                expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible(
                    timeout=120000
                )

            def read_result():
                with page.expect_response(
                    lambda r: r.url.endswith(f"/runs/{accepted['run_id']}/result")
                ) as result:
                    # Keep this document alive while reading the response body.
                    # A reload can invalidate an in-flight pre-navigation CDP resource.
                    page.get_by_role("button", name="Kiểm tra trạng thái", exact=True).click()
                assert result.value.status == 200
                return result.value.json()

            result = read_result()
            page.reload()
            expect(answer).to_contain_text(result["output"]["text"])
            with page.expect_response(lambda r: "/source?chunk_id=" in r.url) as source:
                page.get_by_role("button", name="Mở nguồn 1", exact=True).click()
            assert source.value.status == 200
            opened = source.value.json()
            assert opened["source"] == result["output"]["sources"][0]
            assert opened["source"]["document_version_id"] == receipt["document_version_id"]
            expect(page.get_by_role("dialog").locator("pre")).to_have_text(opened["text"])
            checkpoint(
                page,
                "durable-result-exact-source",
                run_id=accepted["run_id"],
                source=opened["source"],
            )
            page.keyboard.press("Escape")
            deep_link = page.url
            page.goto(deep_link)
            expect(answer).to_contain_text(result["output"]["text"])
            assert (
                sum(n["method"] == "POST" and n["path"] == "/runtime-api/v1/runs" for n in network)
                == 1
            )
            checkpoint(page, "deep-link-reloaded-no-submit", run_id=accepted["run_id"])
            print(json.dumps({"phase": "finished", "result": result, "source": opened}), flush=True)
        except BaseException:
            page.screenshot(path=evidence / "failure.png")
            (evidence / "failure-body.txt").write_text(
                page.locator("body").inner_text(), encoding="utf8"
            )
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()
