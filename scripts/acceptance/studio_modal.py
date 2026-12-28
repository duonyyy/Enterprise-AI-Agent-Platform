"""Shared Modal browser regression; real components, isolated Next app, no backend.

Run with a Python environment containing Playwright and its Chromium binary:
    python scripts/acceptance/studio_modal.py
Requires the repository's installed Node dependencies. Creates only ignored
fixture/build/log files; never adds a test route to the application.
"""

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STUDIO = ROOT / "apps/studio-web"


def run_cases(page, origin):
    results = []

    def reset(kind):
        page.goto(origin)
        opener = page.locator(f"#open-{kind}")
        opener.focus()
        opener.press("Enter")
        expect(page.get_by_role("dialog")).to_be_visible()
        return opener, page.get_by_role("dialog")

    def passed(name):
        results.append(name)
        print(f"PASS {name}", flush=True)

    def pending(value):
        page.evaluate("value => window.dispatchEvent(new CustomEvent('fixture:pending', {detail: value}))", value)

    opener, dialog = reset("basic")
    expect(dialog).to_have_accessible_name("Shared fixture")
    expect(dialog).to_have_attribute("aria-modal", "true")
    expect(dialog).to_have_accessible_description("Fixture description")
    assert dialog.evaluate("e => e.closest('main') === null")  # portal
    expect(dialog).to_have_css("max-width", "620px")
    expect(dialog.get_by_role("button", name="Đóng hộp thoại")).to_be_focused()
    for key in ["Tab"] * 12 + ["Shift+Tab"] * 12:
        page.keyboard.press(key)
        assert dialog.evaluate("e => e.contains(document.activeElement)")
    page.locator("#last").focus()
    page.keyboard.press("Tab")
    expect(dialog.get_by_role("button", name="Đóng hộp thoại")).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(page.locator("#last")).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    passed("portal, ARIA, width, initial focus, Tab/Shift+Tab wrap, Escape and focus return")

    opener, dialog = reset("datafocus")
    expect(page.locator("#first")).to_be_focused()
    page.locator("#rerender").click()
    expect(page.locator("#rerender")).to_be_focused()
    expect(page.locator("#rerender")).to_have_text("Rerender 1")
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()
    passed("data-autofocus and rerender preserve focus without resetting lifecycle")

    opener, dialog = reset("disabled-focus")
    expect(dialog.get_by_role("button", name="Đóng hộp thoại")).to_be_focused()
    page.keyboard.press("Tab")
    assert dialog.evaluate("e => e.contains(document.activeElement)")
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()
    passed("disabled autofocus target falls back to Radix focus policy")

    opener, dialog = reset("empty")
    assert dialog.get_attribute("aria-describedby") is None
    for key in ["Tab", "Shift+Tab"]:
        page.keyboard.press(key)
        expect(dialog.get_by_role("button", name="Đóng hộp thoại")).to_be_focused()
    dialog.get_by_role("button", name="Đóng hộp thoại").click()
    expect(opener).to_be_focused()
    passed("empty body/no description keeps keyboard focus and header close works")

    opener, dialog = reset("basic")
    page.mouse.click(4, 4, button="right")
    expect(dialog).to_be_visible()
    page.mouse.click(4, 4)
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    passed("outside primary click dismisses; right click does not")

    opener, parent = reset("nested")
    page.locator("#open-child").click()
    child = page.get_by_role("dialog", name="Child fixture")
    expect(child).to_be_visible()
    assert child.evaluate("e => e.contains(document.activeElement)")
    page.keyboard.press("Escape")
    expect(child).to_have_count(0)
    parent = page.get_by_role("dialog", name="Shared fixture")
    expect(parent).to_be_visible()
    expect(page.locator("#open-child")).to_be_focused()
    assert page.evaluate("getComputedStyle(document.body).overflow === 'hidden'")
    page.keyboard.press("Escape")
    expect(parent).to_have_count(0)
    expect(opener).to_be_focused()
    assert page.evaluate("getComputedStyle(document.body).overflow !== 'hidden'")
    passed("nested Escape closes only top layer; focus and scroll lock restore in order")

    opener, dialog = reset("guarded")
    pending(True)
    expect(page.locator("#last")).to_be_disabled()
    page.locator("#first").fill("Retained data")
    page.keyboard.press("Escape")
    page.mouse.click(4, 4)
    dialog.get_by_role("button", name="Đóng hộp thoại").click()
    expect(page.locator("#requests")).to_have_text("3")
    expect(dialog).to_be_visible()
    expect(page.locator("#first")).to_have_value("Retained data")
    page.locator("#background").evaluate("e => e.focus()")
    assert dialog.evaluate("e => e.contains(document.activeElement)")
    pending(False)
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    passed("caller pending guard vetoes Escape/outside/header; data and focus remain contained")

    opener, dialog = reset("create")
    expect(page.locator("#new-agent-name")).to_be_focused()
    page.locator("#new-agent-name").fill("Unsaved draft")
    prompts = []

    def reject(prompt):
        prompts.append(prompt.message)
        prompt.dismiss()

    page.on("dialog", reject)
    page.keyboard.press("Escape")
    expect(dialog).to_be_visible()
    expect(page.locator("#new-agent-name")).to_have_value("Unsaved draft")
    page.locator("#agent-instructions").fill("Synthetic instructions")
    page.locator("#new-model-ref").fill("00000000-0000-4000-8000-000000000003")
    dialog.get_by_role("button", name="Tạo bản nháp", exact=True).click()
    expect(dialog.get_by_role("button", name="Hủy", exact=True)).to_be_disabled()
    expect(dialog.get_by_role("button", name="Tạo bản nháp", exact=True)).to_be_disabled()
    page.locator("#create-agent-form").evaluate("form => form.requestSubmit()")
    expect(page.locator("#submissions")).to_have_text("1")
    page.keyboard.press("Escape")
    page.mouse.click(4, 4)
    dialog.get_by_role("button", name="Đóng hộp thoại").click()
    expect(dialog).to_be_visible()
    assert len(prompts) == 1  # pending never reaches dirty confirmation
    page.evaluate("window.dispatchEvent(new Event('fixture:complete-create'))")
    expect(dialog.get_by_role("button", name="Tạo bản nháp", exact=True)).to_be_enabled()
    page.remove_listener("dialog", reject)
    page.once("dialog", lambda prompt: prompt.accept())
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(opener).to_be_focused()
    passed("real Agent Create: React autoFocus, dirty cancel/accept, all pending dismissal guards")

    for kind in ["publish", "promote"]:
        opener, dialog = reset(kind)
        pending(True)
        if kind == "promote":
            expect(dialog.locator("select")).to_be_disabled()
            expect(dialog.get_by_role("button", name="Hủy", exact=True)).to_be_disabled()
        else:
            expect(dialog.get_by_role("button", name="Đang niêm phong giao dịch...")).to_be_disabled()
        # Existing policy allows closing these dialogs during an operation;
        # operation-scope tests separately cover stale response suppression.
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(opener).to_be_focused()
        passed(f"real Agent {kind}: pending controls disabled, existing close policy retained")

    opener, dialog = reset("confirm")
    dialog.get_by_role("button", name="Xác nhận", exact=True).click()
    expect(dialog.get_by_role("button", name="Xác nhận", exact=True)).to_be_disabled()
    expect(dialog.get_by_role("button", name="Hủy bỏ", exact=True)).to_be_disabled()
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()
    passed("ConfirmDialog retains pending footer disable and caller-owned dismissal policy")

    page.set_viewport_size({"width": 390, "height": 844})
    _, dialog = reset("create")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    box = dialog.bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
    page.keyboard.press("Tab")
    assert dialog.evaluate("e => e.contains(document.activeElement)")
    passed("mobile viewport has no horizontal overflow and keeps keyboard focus")
    return results


def main():
    fixture_parent = STUDIO / "tests/.next"
    fixture_parent.mkdir(parents=True, exist_ok=True)
    evidence = ROOT / "artifacts/evidence/dr004-modal"
    evidence.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="modal-", dir=fixture_parent) as temporary:
        fixture = Path(temporary)
        (fixture / "app").mkdir()
        source = STUDIO / "tests/fixtures/modal/page.tsx"
        (fixture / "app/page.tsx").write_text(
            f'export {{ default }} from {json.dumps(source.as_posix())};\n', encoding="utf-8")
        css = (STUDIO / "src/styles/globals.css").as_posix()
        (fixture / "app/layout.tsx").write_text(
            f'import {json.dumps(css)};\n'
            'export default function Layout({children}: {children: React.ReactNode}) {'
            'return <html lang="vi"><body>{children}</body></html>;}', encoding="utf-8")
        (fixture / "package.json").write_text('{"private":true}', encoding="utf-8")
        (fixture / "next.config.mjs").write_text(
            'export default {reactStrictMode:true, transpilePackages:["@enterprise/ui","@enterprise/api-client"]};',
            encoding="utf-8")
        # Do not let Next auto-install TypeScript dependencies into the fixture.
        shutil.copyfile(STUDIO / "tsconfig.json", fixture / "tsconfig.json")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        env = {**os.environ, "NEXT_TELEMETRY_DISABLED": "1"}
        command = ["node", str(STUDIO / "node_modules/next/dist/bin/next"), "dev", str(fixture), "--hostname", "127.0.0.1", "--port", str(port)]
        with (evidence / "next.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(command, cwd=STUDIO, env=env, stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 120
                while True:
                    if process.poll() is not None:
                        raise RuntimeError(f"Fixture server exited; see {evidence / 'next.log'}")
                    try:
                        with urlopen(origin, timeout=2) as response:
                            if response.status == 200:
                                break
                    except (URLError, TimeoutError):
                        if time.monotonic() > deadline:
                            raise RuntimeError(f"Fixture startup timed out; see {evidence / 'next.log'}")
                        time.sleep(0.2)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(viewport={"width": 1280, "height": 900})
                    context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("console", lambda message: errors.append(message.text) if message.type in {"error", "warning"} else None)
                    try:
                        results = run_cases(page, origin)
                        assert not errors, errors
                        page.screenshot(path=str(evidence / "modal-mobile.png"))
                        (evidence / "results.json").write_text(json.dumps({"status": "PASS", "browser": browser.version, "cases": results, "errors": errors}, indent=2), encoding="utf-8")
                        print(f"{len(results)} browser cases PASS; no console/page errors", flush=True)
                    finally:
                        browser.close()
            finally:
                if process.poll() is None:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False)
                    else:
                        process.terminate()
                    if process.poll() is None:
                        process.kill()
                process.wait(timeout=15)


if __name__ == "__main__":
    main()
