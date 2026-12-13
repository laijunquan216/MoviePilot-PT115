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
    faults=[]
    console=[]
    responses=[]
    page.on("pageerror",lambda e:faults.append(type(e).__name__))
    def classify(m):
        if m.type!="error":
            return
        loc=urlsplit(m.location.get("url",""))
        kind="external" if loc.netloc and loc.netloc!="127.0.0.1:3001" else "host"
        if "/PT115Orchestrator/" in loc.path:
            kind="plugin"
        if "ERR_FAILED" in m.text or "ERR_BLOCKED" in m.text:
            kind+="-blocked"
        elif "403" in m.text:
            kind+="-403"
        elif "404" in m.text:
            kind+="-404"
        console.append(kind)
    page.on("console",classify)
    def inspect(response):
        url=urlsplit(response.url)
        if "/PT115Orchestrator/" in url.path and response.status>=400:
            responses.append((url.path.rsplit("/",1)[-1],response.status))
    page.on("response",inspect)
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
    print("MoviePilot 登录及索引刷新 HTTP 200")
    page.get_by_text("PT115 资源包", exact=True).first.click(timeout=7000)
    page.get_by_role("heading",name="PT115 资源包",exact=True).wait_for(timeout=7000)
    page.get_by_label("本地根编号").and_(page.locator("input")).fill("1")
    with page.expect_response(lambda r:"/packages/preview" in r.url and r.status==403,timeout=10000):
        page.get_by_role("button",name="读取首页").click()
    page.get_by_text("预览不可用",exact=False).first.wait_for(timeout=5000)
    page.screenshot(path="/out/live-packages.png")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    print("实际管理员资源包专页，未授权预览 403，错误提示可见")
    print("page errors",len(faults),"console errors (including expected denial)",len(console),
          "plugin errors",[code for _,code in responses])
    print("console categories",{k:console.count(k) for k in set(console)})
    assert not faults and responses==[("preview",403)]
    browser.close()
