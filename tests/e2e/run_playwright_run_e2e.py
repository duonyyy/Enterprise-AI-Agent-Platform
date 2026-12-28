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
        unwanted_requests = []
        leaked_console = []
        page.on(
            "request",
            lambda req: unwanted_requests.append(req.url) if "invalid.example" in req.url else None,
        )
        page.on(
            "console", lambda msg: leaked_console.append(msg.text) if "canary" in msg.text else None
        )
        # Instrument only metadata. Real Runtime bytes still travel through the same-origin proxy.
        # One controlled client EOF after event 1 proves reconnect uses the processed sequence.
        page.add_init_script("""(() => {
          const original = window.fetch.bind(window);
          window.streamEvidence = {requests: [], active: 0, cut: true};
          window.fetch = async (...args) => {
            const response = await original(...args);
            const path = String(args[0]);
            if (!path.endsWith('/events') || !response.ok || !response.body) return response;
            const evidence = window.streamEvidence;
            const entry = {cursor: new Headers(args[1]?.headers).get('Last-Event-ID'),
              status: response.status, sequences: [], chunks: 0};
            evidence.requests.push(entry); evidence.active++;
            const reader = response.body.getReader();
            let closed = false, pending = ''; const decoder = new TextDecoder();
            const close = () => { if (!closed) { closed = true; evidence.active--; } };
            return new Response(new ReadableStream({
              async pull(controller) {
                try {
                  const part = await reader.read();
                  if (part.done) { close(); controller.close(); return; }
                  entry.chunks++; pending += decoder.decode(part.value, {stream: true});
                  let boundary;
                  while ((boundary = pending.indexOf('\\n\\n')) >= 0) {
                    const frame = pending.slice(0, boundary); pending = pending.slice(boundary + 2);
                    const match = frame.match(/^id: ([0-9]+)$/m);
                    if (match) entry.sequences.push(Number(match[1]));
                  }
                  controller.enqueue(part.value);
                  if (evidence.cut && entry.sequences.includes(1)) {
                    evidence.cut = false; close(); controller.close(); await reader.cancel();
                  }
                } catch (error) { close(); controller.error(error); }
              },
              async cancel() { close(); await reader.cancel(); }
            }), {status: response.status, headers: response.headers});
          };
        })();""")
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
        # The run is still queued: a real frame must arrive before worker/terminal/result.
        try:
            page.wait_for_function(
                "window.streamEvidence.requests.some(r => r.sequences.includes(1))", timeout=20_000
            )
            page.wait_for_function(
                "window.streamEvidence.requests.some(r => r.cursor === '1' && r.status === 200)",
                timeout=20_000,
            )
        except Exception:
            (evidence / "sse-browser-failure.json").write_text(
                json.dumps(page.evaluate("window.streamEvidence"), indent=2), encoding="utf-8"
            )
            page.screenshot(path=evidence / "sse-browser-failure.png")
            raise
        expect(page.get_by_text("Đã tiếp nhận, đang chờ", exact=True)).to_be_visible()
        page.wait_for_function("window.streamEvidence.active === 1")
        first_streams = page.evaluate("window.streamEvidence.requests")
        print(
            json.dumps({"run_id": response["run_id"], "operation_key": writes[0]["key"]}),
            flush=True,
        )
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible(timeout=120_000)
        page.wait_for_function("window.streamEvidence.active === 0")
        assert len(page.get_by_text("Controlled answer.", exact=True).all()) == 1
        (evidence / "sse-browser.json").write_text(
            json.dumps(
                {
                    "before_terminal": first_streams,
                    "after_terminal": page.evaluate("window.streamEvidence"),
                    "real_runtime_proxy": True,
                    "controlled_client_eof": True,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        page.reload()
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        page.screenshot(path=evidence / "run-result-desktop.png")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=evidence / "run-result-mobile.png")
        page.get_by_role("combobox", name="Agent", exact=True).select_option(config["agent"])
        expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
            "phiên bản 77"
        )
        # Within the upload limit but beyond the configured model's input allowance.
        page.get_by_label("Câu hỏi", exact=True).fill("x" * 16000)
        with page.expect_response(
            lambda response: (
                response.url.endswith("/runtime-api/v1/runs") and response.request.method == "POST"
            )
        ) as long_question:
            page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
        long_run = long_question.value.json()["run_id"]
        print(json.dumps({"phase": "long_question", "run_id": long_run}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"]
        expect(page.get_by_text("Hãy rút ngắn câu hỏi", exact=False)).to_be_visible()
        expect(page.get_by_text("Controlled answer.", exact=True)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # The once worker has exited. The next run stays queued until cancellation.
        page.get_by_label("Câu hỏi", exact=True).fill("Câu hỏi tổng hợp sẽ được hủy.")
        page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
        cancel = page.get_by_role("button", name="Hủy lần chạy", exact=True)
        cancel.focus()
        cancel.press("Enter")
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
                        "text": '<script>window.injected=true</script><img src="https://invalid.example/canary"> '
                        "[link](javascript:alert(1)) ![image](https://invalid.example/exfil) "
                        "[data](data:text/html,canary) ```benign code```"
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
        assert page.locator('a[href^="javascript:"], a[href^="data:"]').count() == 0
        page.unroute(f"**/runtime-api/v1/runs/{run_id}/result")
        page.goto(base + f"?run={run_id}")
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        # Parent mutates only this owned fixture's membership. No focus/reload triggers the check.
        print(json.dumps({"phase": "terminal_revoke"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        expect(page.get_by_text("Controlled answer.", exact=True)).to_have_count(0, timeout=30_000)
        expect(page.get_by_text("Kết quả không còn được phép xem", exact=False)).to_be_visible()
        print(json.dumps({"phase": "restore"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        page.goto(base + f"?agent={config['agent']}")
        expect(page.get_by_label("Môi trường và phiên bản đã phát hành")).to_contain_text(
            "phiên bản 77"
        )
        page.get_by_label("Câu hỏi", exact=True).fill("Run tổng hợp để kiểm tra thu hồi stream.")
        with page.expect_response(lambda res: res.url.endswith("/runtime-api/v1/runs")) as active:
            page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
        active_run = active.value.json()["run_id"]
        page.wait_for_function("window.streamEvidence.requests.some(r => r.cursor === '1')")
        print(json.dumps({"phase": "stream_revoke", "run_id": active_run}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        expect(page.get_by_text("Kết quả không còn được phép xem", exact=False)).to_be_visible(
            timeout=10_000
        )
        page.wait_for_function("window.streamEvidence.active === 0")
        print(json.dumps({"phase": "restore"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        reconnect = page.get_by_role("button", name="Thử kết nối lại", exact=True)
        reconnect.focus()
        reconnect.press("Enter")
        expect(page.get_by_text("Đã kết nối cập nhật trạng thái.", exact=True)).to_be_visible()
        print(json.dumps({"phase": "auth_outage"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        expect(page.get_by_text("Không thể xác minh quyền", exact=False)).to_be_visible(
            timeout=10_000
        )
        page.wait_for_function("window.streamEvidence.active === 0")
        print(json.dumps({"phase": "auth_restore"}), flush=True)
        assert json.loads(sys.stdin.readline())["ready"] is True
        page.goto(base + f"?run={run_id}")
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        # Switch authenticated actor inside the same workspace without remounting the whole tab.
        context.add_cookies(
            [
                {
                    "name": config["cookie_name"],
                    "value": config["peer_cookie"],
                    "url": config["origin"],
                    "httpOnly": True,
                    "sameSite": "Lax",
                }
            ]
        )
        with page.expect_response(lambda res: res.url.endswith("/v1/auth/me")) as identity:
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        assert identity.value.json()["user_id"] == config["peer_user"]
        expect(page.get_by_text("Controlled answer.", exact=True)).to_have_count(0)
        expect(page.get_by_text("Kết quả không còn được phép xem", exact=False)).to_be_visible()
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
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        expect(page.get_by_text("Controlled answer.", exact=True)).to_be_visible()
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
        print(json.dumps({"phase": "relogin"}), flush=True)
        new_session = json.loads(sys.stdin.readline())
        context.add_cookies(
            [
                {
                    "name": config["cookie_name"],
                    "value": new_session["cookie"],
                    "url": config["origin"],
                    "httpOnly": True,
                    "sameSite": "Lax",
                }
            ]
        )
        other.goto(base + f"?run={run_id}")
        expect(other.get_by_text("Controlled answer.", exact=True)).to_be_visible()
        assert unwanted_requests == []
        assert leaked_console == []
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
                "sse_before_terminal_and_cursor_reconnect": True,
                "one_active_stream_and_terminal_cleanup": True,
                "terminal_periodic_real_membership_revocation": True,
                "active_stream_real_membership_revocation": True,
                "same_workspace_actor_switch_no_old_content": True,
                "keyboard_cancel_and_manual_reconnect": True,
                "real_redis_auth_outage_fail_closed": True,
                "new_session_after_logout_reauthorizes_result": True,
                "no_content_network_exfiltration_or_console_canary": True,
            }
        )
    )


if __name__ == "__main__":
    main()
