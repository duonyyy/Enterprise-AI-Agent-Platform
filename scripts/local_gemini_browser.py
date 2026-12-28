"""Real browser OIDC provisioning and a single optional UI verification; no fake sessions."""

import json
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "artifacts/local-gemini"
ORIGIN = "http://127.0.0.1:3000"


def main():
    state = json.loads((DIRECTORY / "state.json").read_text(encoding="utf8"))
    private = json.loads((DIRECTORY / "secrets.json").read_text(encoding="utf8"))

    def save():
        (DIRECTORY / "state.json").write_text(json.dumps(state, indent=2), encoding="utf8")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(60000)
        page.goto(ORIGIN + "/v1/auth/login?redirect=true&return_to=/login")
        page.locator("#username").fill("local-owner")
        page.locator("#password").fill(private["login_password"])
        page.locator("#kc-login").click()
        page.wait_for_url(ORIGIN + "/**")

        def api(method, path, body=None, extra=None):
            response = context.request.fetch(
                ORIGIN + path, method=method, data=body, headers={"Origin": ORIGIN, **(extra or {})}
            )
            if response.status not in {200, 201}:
                raise RuntimeError(f"Local API {method} {path}: HTTP {response.status}")
            return response.json()

        me = api("GET", "/v1/auth/me")
        assert me["subject"] == state["realm_user_id"]
        if sys.argv[1] == "verify-r1c":
            pins = state["r1c_offline"]
            assert pins["model"] == "gemini-3.5-flash"
            page.goto(ORIGIN + f"/w/{state['workspace_id']}/runs?agent={pins['agent_id']}")
            page.get_by_label("Câu hỏi", exact=True).fill("Kiểm tra bộ đếm R1-C offline.")
            with page.expect_response(
                lambda r: r.url.endswith("/runtime-api/v1/runs") and r.request.method == "POST"
            ) as accepted:
                page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
            assert accepted.value.status == 202
            print(accepted.value.json()["run_id"], flush=True)
            expect(page.get_by_text("execution_backend_unavailable", exact=False).first).to_be_visible()
            return
        if sys.argv[1] == "r1c":
            prefix = f"/v1/workspaces/{state['workspace_id']}"
            slug = "r1c-flash-offline"
            target = "gemini-3.5-flash"
            model = next((m for m in api("GET", prefix + "/models")["items"]
                          if m["name"] == "R1-C Flash Offline"), None)
            if model is None:
                model = api("POST", prefix + "/models", {
                    "name": "R1-C Flash Offline", "provider": "gemini",
                    "providerModelId": target, "secretRef": "r1c-offline-disabled",
                    "settings": {"max_output_tokens": 2048},
                })
            assert (model["provider"], model["providerModelId"]) == ("gemini", target)
            agent = next((a for a in api("GET", prefix + "/agents")["items"]
                          if a["slug"] == slug), None)
            if agent is None:
                agent = api("POST", prefix + "/agents", {
                    "slug": slug, "display_name": "R1-C Flash Offline",
                    "spec": {"schemaVersion": "1.0", "kind": "Agent", "metadata": {"name": slug},
                             "mode": "fixed_plan", "modelRef": model["id"],
                             "persona": {"instructions": "Trả lời ngắn gọn bằng tiếng Việt."},
                             "limits": {"maxSteps": 1, "maxTotalTokens": 16000}},
                })
            path = prefix + f"/agents/{agent['agent_id']}"
            detail = api("GET", path)
            assert detail["spec"]["modelRef"] == model["id"]
            publications = api("GET", path + "/publications")["items"]
            current = next((p for p in publications if p["environment"] == "development"), None)
            if current is None:
                version = api("POST", path + "/publish", {"expected_revision": 1},
                              {"Idempotency-Key": str(uuid4())})
                api("POST", path + "/promotions", {
                    "agent_version_id": version["agent_version_id"], "environment": "development",
                    "expected_publication_revision": 0})
                current = next(p for p in api("GET", path + "/publications")["items"]
                               if p["environment"] == "development")
                assert current["agent_version_id"] == version["agent_version_id"]
            state["r1c_offline"] = {
                "agent_id": agent["agent_id"],
                "model_id": model["id"],
                "agent_version_id": current["agent_version_id"],
                "model": target,
            }
            save()
            print(state["r1c_offline"])
            return
        if sys.argv[1] == "verify-existing":
            run = json.loads((DIRECTORY / "ui-verification.json").read_text(encoding="utf8"))
            assert run["status"] == "PASS"
            page.goto(ORIGIN + f"/w/{state['workspace_id']}/runs?run={run['run_id']}")
            expect(page.get_by_role("region", name="Kết quả câu hỏi")).to_contain_text(
                "Gemini local đã sẵn sàng", timeout=60000
            )
            page.screenshot(path=DIRECTORY / "ui-after-restart.png", full_page=True)
            print("PASS: real login and existing answer readable after restart; no generation")
            browser.close()
            return
        if sys.argv[1] == "verify":
            page.goto(ORIGIN + f"/w/{state['workspace_id']}/runs?agent={state['agent_id']}")
            if (DIRECTORY / "ui-verification.json").exists():
                print("UI verification already submitted; no duplicate generation")
                return
            page.get_by_label("Câu hỏi", exact=True).fill(
                "Trả lời đúng một dòng: Gemini local đã sẵn sàng."
            )
            marker = DIRECTORY / "ui-verification.json"
            marker.write_text(json.dumps({"submission_started": True}), encoding="utf8")
            with page.expect_response(lambda r: r.url.endswith("/runtime-api/v1/runs")) as accepted:
                page.get_by_role("button", name="Gửi câu hỏi", exact=True).click()
            assert accepted.value.status == 202
            run = accepted.value.json()
            marker.write_text(json.dumps(run, indent=2), encoding="utf8")
            expect(page.get_by_role("region", name="Kết quả câu hỏi")).to_contain_text(
                "Gemini local đã sẵn sàng", timeout=120000
            )
            page.screenshot(path=DIRECTORY / "ui-ready.png", full_page=True)
            marker.write_text(json.dumps({**run, "status": "PASS"}, indent=2), encoding="utf8")
            print("PASS: real OIDC login and UI -> Gemini local answer")
            browser.close()
            return
        workspace = next(
            (w for w in me["workspaces"] if w["workspace_slug"] == "gemini-local"), None
        )
        if workspace is None:
            workspace = api(
                "POST",
                "/v1/workspaces",
                {
                    "slug": "gemini-local",
                    "name": "Gemini Local",
                    "tenant_slug": "gemini-local",
                    "tenant_name": "Local Development",
                },
            )
        state.update(workspace_id=workspace["workspace_id"], tenant_id=workspace["tenant_id"])
        save()
        prefix = f"/v1/workspaces/{state['workspace_id']}"
        models = api("GET", prefix + "/models")["items"]
        model = next((m for m in models if m["name"] == "Gemini Local"), None)
        if model is None:
            model = api(
                "POST",
                prefix + "/models",
                {
                    "name": "Gemini Local",
                    "provider": "gemini",
                    "providerModelId": state["model"],
                    "secretRef": "gemini-local-key",
                    "settings": {"max_output_tokens": 2048},
                },
            )
        assert model["provider"] == "gemini" and model["providerModelId"] == state["model"]
        state["model_id"] = model["id"]
        agents = api("GET", prefix + "/agents")["items"]
        agent = next((a for a in agents if a["slug"] == "gemini-local"), None)
        if agent is None:
            agent = api(
                "POST",
                prefix + "/agents",
                {
                    "slug": "gemini-local",
                    "display_name": "Gemini Local",
                    "spec": {
                        "schemaVersion": "1.0",
                        "kind": "Agent",
                        "metadata": {"name": "gemini-local"},
                        "mode": "fixed_plan",
                        "modelRef": model["id"],
                        "persona": {
                            "instructions": "Bạn là trợ lý local. Trả lời ngắn gọn bằng tiếng Việt. Nói rõ khi không đủ thông tin; không khẳng định đã đọc tài liệu nếu không có nguồn."
                        },
                        "limits": {"maxSteps": 1, "maxTotalTokens": 16000},
                    },
                },
            )
        state["agent_id"] = agent["agent_id"]
        state.setdefault("publish_key", str(uuid4()))
        save()
        path = prefix + f"/agents/{state['agent_id']}"
        if not state.get("agent_version_id"):
            version = api(
                "POST",
                path + "/publish",
                {"expected_revision": 1},
                {"Idempotency-Key": state["publish_key"]},
            )
            state["agent_version_id"] = version["agent_version_id"]
            save()
        publications = api("GET", path + "/publications")["items"]
        current = next((p for p in publications if p["environment"] == "development"), None)
        if current is None:
            api(
                "POST",
                path + "/promotions",
                {
                    "agent_version_id": state["agent_version_id"],
                    "environment": "development",
                    "expected_publication_revision": 0,
                },
            )
        else:
            assert current["agent_version_id"] == state["agent_version_id"]
        print("PASS: OIDC-authenticated workspace, model and published Gemini Agent")
        browser.close()


if __name__ == "__main__":
    main()
