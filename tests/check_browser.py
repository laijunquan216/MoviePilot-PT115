"""在隔离 Chromium 中验证签入的 Vue 联邦资源。所有请求由测试夹具响应。"""

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


HOST_BUNDLE = os.environ.get("PT115_FRONTEND_HOST_BUNDLE")
REMOTE_PATH = "/api/v1/plugin/file/PT115Orchestrator/dist/assets/"

PLUGIN = Path(__file__).resolve().parents[1] / "plugins.v3" / "pt115orchestrator"
ASSETS = PLUGIN / "dist" / "assets"
VUE = PLUGIN / "node_modules" / "vue" / "dist" / "vue.runtime.esm-browser.prod.js"
HTML = """<!doctype html><meta charset="utf-8"><div id="app"></div>
<script type="module">
import * as vue from '/vue.js'
const config = new URL(location.href).searchParams.has('config')
const expose = config ? 'Config' : 'Page'
const remoteEntry = '/api/v1/plugin/file/PT115Orchestrator/dist/assets/remoteEntry.js'
let component
if (__USE_HOST_BUNDLE__) {
  const { load } = await import('/host-bundle.js')
  component = await load(location.origin + remoteEntry, expose, vue)
} else {
  const { init, get } = await import(remoteEntry)
  init({ vue: { '3.5.44': { scope: 'default', get: () => Promise.resolve(() => vue) } } })
  component = (await get('./' + expose))()
}
const api = {
  async get(path, options = {}) {
    const params = new URLSearchParams(options.params || {})
    const response = await fetch('/api/v1/' + path + '?' + params, { signal: options.signal })
    if (!response.ok) throw new Error('test response failed')
    return response.json()
  },
}
const props = config ? {
  initialConfig: { downloaders: 'demo' },
  onSave: value => { window.saved = value },
} : { api, pluginId: 'PT115Orchestrator' }
vue.createApp(component, props).mount('#app')
</script>
"""
PREFIX = "/api/v1/plugin/PT115Orchestrator"
TASK = {
    "id": 8, "title": "离线样例", "generation": 1, "downloader": "demo", "site_name": "示例站点",
    "status": "SELECTION_COMPLETE", "upload_summary": "PARTIAL", "total_bytes": "1000",
    "selected_bytes": "500", "completed_bytes": "500",
}
SUMMARY = {
    "resource_count": 1, "estimated_bytes": "250", "unknown_tasks": 1, "unknown_bytes": "100",
    "baseline_bytes": "500", "free_bytes": "0", "discounted_bytes": "500",
    "task_capacity": {"completed_bytes": {"bytes": "500"}},
    "upload_rate": {"numerator": 1, "denominator": 1}, "instant_rate": {"numerator": 0, "denominator": 0},
    "pending_qb": 0, "unknown_size_intervals": 0, "upload": {"SUCCESS": 1, "PENDING": 1},
    "upload_modes": {"UNKNOWN": 1},
}
COVERAGE = {"unassigned_upload_events": 0, "open_gaps": 0, "gaps": []}


def run() -> None:
    requests = []
    errors = []

    def fixture(route):
        url = urlsplit(route.request.url)
        requests.append((url.path, url.query))
        if url.netloc != "pt115.test":
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html; charset=utf-8",
                                 body=HTML.replace("__USE_HOST_BUNDLE__", "true" if HOST_BUNDLE else "false"))
        if url.path == "/host-bundle.js" and HOST_BUNDLE:
            return route.fulfill(content_type="text/javascript", path=HOST_BUNDLE)
        if url.path == "/vue.js":
            return route.fulfill(content_type="text/javascript", path=VUE)
        if url.path.startswith(REMOTE_PATH):
            file = ASSETS / Path(url.path).name
            if file.is_file():
                return route.fulfill(content_type="text/css" if file.suffix == ".css" else "text/javascript",
                                     path=file)
        if url.path == PREFIX + "/status":
            return route.fulfill(json={"status": "configured", "collector": "observing"})
        if url.path == PREFIX + "/overview":
            filtering = "result=SUCCESS" in url.query
            return route.fulfill(json={"available": True, "items": [TASK], "total": 1 if filtering else 21,
                                       "summary": SUMMARY, "coverage": COVERAGE})
        if url.path == PREFIX + "/tasks/8/files":
            return route.fulfill(json={"task": TASK, "total": 1, "items": [
                {"file_key": "id:1", "name": "示例视频.mkv", "size": "500",
                 "selected": 1, "upload_result": "SUCCESS", "upload_mode": "UNKNOWN"},
            ]})
        return route.abort()

    with sync_playwright() as playwright:
        with playwright.chromium.launch(timeout=10000) as browser:
            context = browser.new_context(timezone_id="Asia/Shanghai", service_workers="block")
            context.route("**/*", fixture)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://pt115.test/", timeout=10000)
            expect(page.get_by_text("离线样例")).to_be_visible(timeout=5000)
            expect(page.get_by_role("button", name="下一页")).to_be_enabled()
            with page.expect_response(lambda response: "/overview?page=2" in response.url):
                page.get_by_role("button", name="下一页").click()
            page.get_by_label("上传结果", exact=True).select_option("SUCCESS")
            with page.expect_response(lambda response: "result=SUCCESS" in response.url):
                page.get_by_role("button", name="查询").click()
            page.get_by_role("button", name="查看", exact=True).click()
            expect(page.get_by_text("示例视频.mkv")).to_be_visible()
            page.get_by_role("button", name="关闭任务文件").click()
            expect(page.get_by_text("示例视频.mkv")).to_have_count(0)
            page.goto("http://pt115.test/?config", timeout=10000)
            expect(page.get_by_label("下载器实例名（每行一个）")).to_have_value("demo")
            page.get_by_label("启用只读观察").check()
            page.get_by_label("轮询间隔（秒）").fill("90")
            page.get_by_role("button", name="保存").click()
            assert page.evaluate("window.saved.enabled") is True
            assert page.evaluate("window.saved.poll_seconds") == 90
            assert not errors, errors
    assert (PREFIX + "/tasks/8/files") in {path for path, _ in requests}
    assert all(any(path.startswith(REMOTE_PATH + "__federation_expose_" + part)
                   and path.endswith(".css") for path, _ in requests) for part in ("Page", "Config"))
    print("Chromium Vue 联邦页面及样式加载、筛选、分页、文件详情和配置保存事件通过")


if __name__ == "__main__":
    run()
