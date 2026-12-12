"""官方静态页面通过 Chromium 路由加载，API 直连共享的断网回环。"""
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

origin = "http://127.0.0.1:3001"
public = Path("/public")


def route_request(route):
    url = urlsplit(route.request.url)
    if url.netloc != "127.0.0.1:3001":
        return route.abort()
    if url.path.startswith("/api/"):
        return route.continue_()
    file = (public / (url.path.lstrip("/") or "index.html")).resolve()
    if file.is_relative_to(public) and file.is_file():
        return route.fulfill(path=file)
    return route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(service_workers="block", viewport=dict(width=1480, height=980))
    page.route("**/*", route_request)
    page.goto(origin + "/#/login", wait_until="domcontentloaded")
    page.locator('[name=username]').fill("labadmin")
    page.locator('[name=password]').fill(Path("/password").read_text())
    page.locator('[name=password]').press("Enter")
    page.wait_for_url(lambda url: "#/login" not in url)
    page.goto(origin + "/#/plugin-app/PT115Orchestrator/cloud-index")
    button = page.get_by_text("刷新状态", exact=True).first
    with page.expect_response(lambda r: "/cloud/scans" in r.url and r.status == 200):
        button.click()
    page.wait_for_timeout(800)
    page.screenshot(path="/out/live.png")
    print("MoviePilot 3.3.2 登录及索引刷新 HTTP 200")
    browser.close()
