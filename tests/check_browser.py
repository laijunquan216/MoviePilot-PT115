"""在隔离 Chromium 中验证签入的 Vue 联邦资源。所有请求由测试夹具响应。"""

from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


PLUGIN = Path(__file__).resolve().parents[1] / "plugins.v3" / "pt115orchestrator"
ASSETS = PLUGIN / "dist" / "assets"
VUE = PLUGIN / "node_modules" / "vue" / "dist" / "vue.runtime.esm-browser.prod.js"
HTML = """<!doctype html><meta charset="utf-8"><div id="app"></div>
<script type="module">
import * as vue from '/vue.js'
import { init, get } from '/assets/remoteEntry.js'
init({ vue: { '3.5.44': { scope: 'default', get: () => Promise.resolve(() => vue) } } })
const flags = new URL(location.href).searchParams
const config = flags.has('config')
const factory = await get(config ? './Config' : flags.has('cloud') ? './AppPageCloudIndex' : './Page')
const component = factory()
const api = {
  async get(path, options = {}) {
    const params = new URLSearchParams(options.params || {})
    const response = await fetch('/api/' + path + '?' + params, { signal: options.signal })
    if (!response.ok) throw new Error('test response failed')
    return response.json()
  },
  async post(path, body, options = {}) {
    const params = new URLSearchParams(options.params || {})
    const response = await fetch('/api/' + path + '?' + params, { method: 'POST' })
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
PREFIX = "/api/plugin/PT115Orchestrator"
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
            return route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
        if url.path == "/vue.js":
            return route.fulfill(content_type="text/javascript", path=VUE)
        if url.path.startswith("/assets/"):
            file = ASSETS / Path(url.path).name
            if file.is_file():
                return route.fulfill(content_type="text/css" if file.suffix == ".css" else "text/javascript",
                                     path=file)
        if url.path == PREFIX + "/cloud/items":
            return route.fulfill(json={"total": 1, "items": [{
                "id": 8, "kind": "file", "name": "云端示例.mkv", "provider_id": "44", "storage": "mock-115",
                "path": "/films/云端示例.mkv", "size": "123", "sha1": None, "known_duplicates": None,
                "facts": [{"field": "tmdb_id", "value": "101", "source": "pt_upload_candidate"}],
                "links": [{"kind": "strm", "status": "candidate", "count": 1}],
            }]})
        if url.path == PREFIX + "/cloud/scans":
            if route.request.method == "POST":
                return route.fulfill(json={"scan_id": 78})
            return route.fulfill(json={"enabled": True, "roots": [{
                "id": 1, "role": "library", "storage": "mock-115", "path": "/films", "coverage": "partial",
            }], "scans": []})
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
            page.goto("http://pt115.test/?cloud", timeout=10000)
            expect(page.get_by_text("云端示例.mkv", exact=True)).to_be_visible(timeout=5000)
            expect(page.get_by_text("部分覆盖", exact=True)).to_be_visible()
            with page.expect_response(lambda response: "tmdb_id=101" in response.url):
                page.get_by_role("button", name="同 TMDB 版本").click()
            page.get_by_label("重扫目录 ID", exact=False).fill("42")
            with page.expect_response(
                lambda response: response.request.method == "POST" and "target_id=42" in response.url
            ):
                page.get_by_role("button", name="重新扫描").click()
            expect(page.get_by_text("扫描任务 #78 已提交")).to_be_visible()
            assert not errors, errors
    assert (PREFIX + "/tasks/8/files") in {path for path, _ in requests}
    print("Chromium Vue 联邦页面、旧版筛选分页、配置保存、云端索引和指定目录扫描通过")


if __name__ == "__main__":
    run()
