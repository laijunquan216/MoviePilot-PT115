"""在隔离 Chromium 中验证签入的 Vue 联邦资源。所有请求由测试夹具响应。"""

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


PLUGIN = Path(__file__).resolve().parents[1] / "plugins.v3" / "pt115orchestrator"
ASSETS = PLUGIN / "dist" / "assets"
HOST = Path(os.environ["PT115_FRONTEND_HOST"])
FONT = Path(os.environ["PT115_FRONTEND_FONT"])
SCREENSHOTS = os.environ.get("PT115_SCREENSHOTS")
MAINTENANCE = os.environ.get("PT115_MAINTENANCE_BROWSER_DATA")
MAINTENANCE_DATA = json.loads(Path(MAINTENANCE).read_text()) if MAINTENANCE else None
HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="/host.css"><link rel="stylesheet" href="/font/400.css">
<link rel="stylesheet" href="/font/700.css">
<style>.v-application {font-family: 'Noto Sans SC', sans-serif}</style>
<div id="app"></div>
<script type="module">
import { mount } from '/host.js'
const flags = new URL(location.href).searchParams
const config = flags.has('config')
const api = {
  async get(path, options = {}) {
    const params = new URLSearchParams(options.params || {})
    const response = await fetch('/api/' + path + '?' + params, { signal: options.signal })
    if (!response.ok) throw {response: {status: response.status, data: await response.json()}}
    return response.json()
  },
  async post(path, body, options = {}) {
    const params = new URLSearchParams(options.params || {})
    const response = await fetch('/api/' + path + '?' + params, { method: 'POST', body: JSON.stringify(body) })
    if (!response.ok) throw {response: {status: response.status, data: await response.json()}}
    return response.json()
  },
}
const props = { api, pluginId: 'PT115Orchestrator', ...(config ? {
  initialConfig: window.saved || { downloaders: 'demo' },
  onSave: value => { window.saved = value },
} : {}) }
await mount('/api/v1/plugin/file/PT115Orchestrator/dist/assets/remoteEntry.js', config ? 'Config' : flags.has('cloud') ? 'AppPageCloudIndex' : 'Page',
  props, flags.has('dark'))

</script>
"""
PREFIX = "/api/plugin/PT115Orchestrator"
TASK = {
    "id": 8, "title": "星海来信", "generation": 1, "downloader": "demo", "site_name": "示例站点",
    "media": {"title": "星海来信", "original_title": "Letters from the Stars", "year": 2025,
              "resolution_hint": "2160p", "codec_hint": "HEVC"},
    "completed_at": 1796891200000, "events": {"success": 1796891280000, "strm": 1796891290000},
    "status": "SELECTION_COMPLETE", "upload_summary": "PARTIAL", "total_bytes": "175921860444160",
    "selected_bytes": "500", "completed_bytes": "500",
}
SUMMARY = {
    "resource_count": 1, "estimated_bytes": None, "estimated_reason": "no_attributable_discount", "unknown_tasks": 1, "unknown_bytes": "100",
    "baseline_bytes": "175921860444160", "download_increment_bytes": "12628166656",
    "download_increment_intervals": 9, "free_bytes": "0", "discounted_bytes": "500",
    "task_capacity": {"completed_bytes": {"bytes": "500"}},
    "upload_rate": {"numerator": 8, "denominator": 10},
    "video_upload_rate": {"numerator": 8, "denominator": 10}, "instant_rate": {"numerator": 0, "denominator": 0},
    "pending_qb": 0, "unknown_size_intervals": 0, "upload": {"SUCCESS": 8, "FAILED": 2, "UNKNOWN": 5},
    "upload_modes": {"UNKNOWN": 1},
}
COVERAGE = {"unassigned_upload_events": 0, "open_gaps": 0, "gaps": []}


def run() -> None:
    requests = []
    errors = []
    replays = []
    scan = {"active": False, "paused": False, "polls": 0}

    def fixture(route):
        url = urlsplit(route.request.url)
        requests.append((url.path, url.query))
        if url.netloc != "pt115.test":
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
        if url.path in {"/host.js", "/host.css"}:
            return route.fulfill(path=HOST / Path(url.path).name,
                                 content_type="text/css" if url.path.endswith(".css") else "text/javascript")
        if url.path.startswith("/font/"):
            file = FONT / ("files" if "/files/" in url.path else "") / Path(url.path).name
            if file.is_file():
                return route.fulfill(path=file, content_type="text/css" if file.suffix == ".css" else "font/woff2")
        if url.path.startswith("/api/v1/plugin/file/PT115Orchestrator/dist/assets/"):
            file = ASSETS / Path(url.path).name
            if file.is_file():
                return route.fulfill(content_type="text/css" if file.suffix == ".css" else "text/javascript",
                                     path=file)
        if url.path == PREFIX + "/cloud/items/8/verify":
            assert parse_qs(url.query)["remote"] == ["false"]
            return route.fulfill(status=429, json={"message": "模拟请求受限，剩余 7 秒"})
        if url.path == PREFIX + "/cloud/items/8":
            return route.fulfill(json={
                "id": 8, "kind": "file", "adapter": "native", "path": "/films/云端示例.mkv", "provider_id": "44",
                "storage": "mock-115", "size": "123", "account_identity": "unknown", "has_pickcode": True,
                "paths": [], "revisions": [], "checks": [{"kind": "strm", "status": "candidate", "check_kind": "locator",
                    "outcome": "pass", "reason": "pickcode_matches", "reference": "/fixture/demo.strm", "checked_at": 1764800000000}],
            })
        if url.path == PREFIX + "/cloud/storages":
            return route.fulfill(json={"items": [{"id": "mock-115", "name": "示例网盘"}]})
        if url.path == PREFIX + "/cloud/browse":
            subdir = "films" in url.query
            return route.fulfill(json={"directory": {"path": "/films" if subdir else "/", "id": "11" if subdir else "0"},
                                       "items": [] if subdir else [{"id": "11", "path": "/films"}], "next_offset": None})
        if url.path == PREFIX + "/cloud/items":
            return route.fulfill(json={"total": 1, "items": [{
                "id": 8, "kind": "file", "name": "云端示例.mkv", "provider_id": "44", "storage": "mock-115",
                "path": "/films/云端示例.mkv", "size": "123", "sha1": None, "known_duplicates": None,
                "facts": [{"field": "tmdb_id", "value": "101", "source": "pt_upload_candidate"}],
                "links": [{"kind": "strm", "status": "candidate", "count": 1}],
            }]})
        if url.path == PREFIX + "/cloud/native/diagnostics":
            return route.fulfill(json={"items": [{"id": 1, "reason": "host_cooldown", "checked_at": 1764800000000}],
                                       "adapters": [{"state": "ready"}]})
        if url.path == PREFIX + "/cloud/native/duplicates":
            return route.fulfill(json={"items": [{"example_id": 8, "files": 2, "sha1": "a"*40, "size": "123",
                                                  "members": [{"id": 8, "path": "/films/云端示例.mkv"}]}]})
        if url.path == PREFIX + "/cloud/native/items/8/detail":
            return route.fulfill(json={"outcome": "matched"})
        if url.path == PREFIX + "/cloud/scans/78/control":
            scan["paused"] = parse_qs(url.query)["paused"] == ["true"]
            return route.fulfill(json={"paused": scan["paused"]})
        if url.path == PREFIX + "/cloud/scans":
            if route.request.method == "POST":
                scan["active"] = True
                return route.fulfill(json={"scan_id": 78})
            scan["polls"] += 1
            return route.fulfill(json={"enabled": True, "native_enabled": True, "native_rpm": 12,
                "native_sha1": {"known": 1, "files": 2}, "roots": [{
                "id": 1, "role": "library", "storage": "mock-115", "path": "/films", "coverage": "partial",
                "adapter": "native", "coverage_level": 1, "account_identity": "confirmed",
            }], "scans": [{"id": 78, "root_id": 1, "state": "running", "target_path": "/films",
                  "observed": scan["polls"], "pending": 1, "paused": scan["paused"], "reader_batches": 1,
                  "native_requests": 5, "files": 1, "directories": 1, "failure_count": 0}] if scan["active"] else []})
        if url.path == PREFIX + "/settings/discovery":
            return route.fulfill(json={"downloaders": ["demo", "qb-media"], "assistant_installed": True,
                                       "database": {"status": "readable", "version": 5},
                                       "collector": "observing",
                                       "sources": {"mp_history": True, "qb": True, "upload": False},
                                       "logs": ["/fixture/logs/p115strmhelper.log"],
                                       "path_suggestions": ["/fixture/downloads => /fixture/media"]})
        if url.path == PREFIX + "/settings/validate":
            return route.fulfill(json={"valid": route.request.post_data_json["path_maps"] != "invalid path mapping"})
        if url.path == PREFIX + "/settings/test-log":
            return route.fulfill(json={"readable": True})
        if url.path == PREFIX + "/settings/test-downloader":
            return route.fulfill(json={"connected": True})
        if url.path == PREFIX + "/sources":
            source = (MAINTENANCE_DATA or {}).get("sources", {"items": [{
                "path": "/fixture/p115strmhelper.log", "backfill": "caught_up", "size": 2235936,
                "offset": 2235936, "readable": True, "enabled": True, "recognized": 11, "unassigned": 1,
            }]})
            return route.fulfill(json=source)
        if url.path == PREFIX + "/upload-events":
            events = (MAINTENANCE_DATA or {}).get("events", {"items": [{
                "id": 1, "src": "/fixture/independent/fixture-test.mkv", "kind": "success",
            }], "total": 1})
            return route.fulfill(json=events)
        if url.path == PREFIX + "/sources/replay":
            replays.append(parse_qs(url.query))
            return route.fulfill(status=200 if len(replays) == 1 else 409, json={"status": "queued"})
        if url.path == PREFIX + "/core/library":
            return route.fulfill(json={
                "total": 1, "total_works": 1, "total_movies": 1, "total_episodes": 0, "total_pages": 1,
                "items": [{
                    "work_key": "movie:155", "tmdb_id": 155, "media_type": "movie", "title": "蝙蝠侠：黑暗骑士",
                    "year": "2008", "priority_label": "P11", "priority_rank": 11,
                    "cloud_path": "/媒体库/电影/外语电影/蝙蝠侠：黑暗骑士 (2008)/蝙蝠侠：黑暗骑士 (2008).mkv", "strm_status": "present",
                    "sha1": "a" * 40, "pickcode": "pkdarkknight00001", "size": 4500000000,
                }],
            })
        if url.path == PREFIX + "/core/jobs/latest":
            kind = parse_qs(url.query).get("kind", [""])[0]
            if kind == "package_screen":
                screen_job = {
                    "job_id": "package_screen-demo01", "kind": "package_screen", "status": "done", "phase": "done",
                    "progress": {"scanned_dirs": 12, "video_files": 2, "recognized": 2, "message": "筛选完成"},
                    "result": {
                        "scan": {"scanned_dirs": 12, "video_files": 2},
                        "summary": {"total": 2, "add": 1, "upgrade": 0, "executed": 1, "keep_in_package": 0},
                        "items": [
                            {
                                "object_id": "pkg-1", "work_key": "movie:547565", "name": "李茶的姑妈.2018.2160p.WEB-DL.HEVC.AAC.UltraLongReleaseName-DEMO.mp4",
                                "decision": "ADD", "decision_label": "新增入库", "resolution_label": "4K/2160p",
                                "priority": {"label": "P3", "pri_order": 98}, "executed": False,
                                "reason": "资源库缺失且命中 4K/2160p · P3，建议新增入库",
                                "target": {"target_path": "/影视资源/电影/华语电影/李茶的姑妈 (2018)/李茶的姑妈 (2018) - 2160p.mp4"},
                            },
                            {
                                "object_id": "pkg-2", "work_key": "movie:155", "name": "The.Dark.Knight.2008.2160p.REMUX.CHS.HEVC.mkv",
                                "decision": "ADD", "decision_label": "新增入库", "resolution_label": "4K/2160p",
                                "priority": {"label": "P1", "pri_order": 100}, "executed": True,
                                "executed_run_id": "run-live01",
                                "executed_target_path": "/影视资源/电影/外语电影/蝙蝠侠：黑暗骑士 (2008)/蝙蝠侠：黑暗骑士 (2008) - 2160p.mkv",
                                "reason": "资源库缺失且命中 4K/2160p · P1，建议新增入库",
                                "target": {"target_path": "/影视资源/电影/外语电影/蝙蝠侠：黑暗骑士 (2008)/蝙蝠侠：黑暗骑士 (2008) - 2160p.mkv"},
                            },
                        ],
                    },
                }
                return route.fulfill(json={"job": screen_job, "latest_done_job": screen_job})
            return route.fulfill(json={"job": None, "latest_done_job": None})
        if url.path == PREFIX + "/core/executions":
            return route.fulfill(json={
                "items": [{
                    "run_id": "run-live01", "mode": "live", "status": "completed",
                    "done_steps": 1, "failed_steps": 0, "rolled_back_steps": 0,
                    "steps": [{
                        "step_order": 1, "work_key": "movie:155", "decision": "ADD", "status": "done",
                        "target_path": "/影视资源/电影/外语电影/蝙蝠侠：黑暗骑士 (2008)/蝙蝠侠：黑暗骑士 (2008) - 2160p.mkv",
                        "strm_path": "/网盘/STRM/电影/外语电影/蝙蝠侠：黑暗骑士 (2008)/蝙蝠侠：黑暗骑士 (2008) - 2160p.strm",
                        "scraped": 1, "error": "",
                    }],
                }],
            })
        if url.path == PREFIX + "/core/config":
            return route.fulfill(json={
                "config": {
                    "u115_storage": "mock-115", "u115_library_roots": ["/媒体库"],
                    "u115_package_roots": ["/待处理"], "local_strm_root": "/strm",
                    "u115_staging_root": "/PT115洗版暂存", "priority_rule_group": "通用影视洗版规则组",
                    "strm_helper_origin": "http://127.0.0.1:3000", "strm_url_format": "pickcode",
                    "real_115_write_enabled": False,
                },
                "rule_groups": [{"name": "通用影视洗版规则组", "rule_string": "!BLU & !DOLBY & 4K"}],
                "storages": [{"id": "mock-115", "name": "示例网盘"}],
                "defaults": {"u115_staging_root": "/PT115洗版暂存", "strm_helper_origin": "http://127.0.0.1:3000"},
                "p115_helper_detected": True,
            })
        if url.path == PREFIX + "/core/import-p115-helper":
            return route.fulfill(json={
                "found": True,
                "imported": {
                    "u115_library_roots": ["/媒体库/电影"],
                    "local_strm_root": "/vol1/strm",
                    "strm_helper_origin": "http://192.168.1.5:3000",
                    "strm_url_format": "pickname",
                },
                "message": "已从 P115StrmHelper 导入 1 个 115 资源库目录及 STRM 配置",
            })
        if url.path == PREFIX + "/core/browse-local":
            return route.fulfill(json={
                "directory": {"path": "/vol1", "parent": "/"},
                "items": [{"name": "strm", "path": "/vol1/strm"}],
            })
        if url.path == PREFIX + "/core/executions":
            return route.fulfill(json={"items": []})
        if url.path == PREFIX + "/status":
            return route.fulfill(json={"status": "configured", "collector": "observing",
                                       "sources": {"upload": True}})

        if url.path == PREFIX + "/overview":
            params = parse_qs(url.query)
            if params.get("resource") == ["error"]:
                return route.fulfill(status=503, json={"detail": "fixture unavailable"})
            total = 0 if params.get("resource") == ["empty"] else 621
            rows = [TASK] if total else []
            if params.get("page") == ["2"]:
                rows = [{"id": 100 + i, "title": f"第 2 页样例 {i}", "downloader": "demo"}
                        for i in range(1, 21)]
            return route.fulfill(json={"available": True, "items": rows, "total": total,
                                       "summary": SUMMARY, "coverage": COVERAGE, "global_upload": {
                                           "attempts": 14, "results": {"SUCCESS": 11, "FAILED": 2, "UPLOADING": 1},
                                           "modes": {"NORMAL": 3, "UNKNOWN": 8}, "instant_evidence": 5,
                                           "success_rate": {"numerator": 11, "denominator": 13},
                                           "linked_terminals": 4, "unassigned_terminals": 9,
                                           "confirmed_bytes": None, "window": {}, "open_gaps": 1,
                                       }})
        if url.path == PREFIX + "/tasks/8/files":
            return route.fulfill(json={"task": TASK, "total": 1, "items": [
                {"file_key": "id:1", "name": "星海来信." + "Very.Long.Filename." * 7 + "mkv",
                 "size": "11565849064", "role": "video", "selected": 1,
                 "upload_result": "SUCCESS", "upload_mode": "UNKNOWN"},
            ]})
        return route.abort()

    def capture(page, name):
        # Also validate federation CSS when no screenshots are requested.
        expect(page.locator(".pt115-workspace").first).to_have_css("display", "grid")
        if "dashboard" in name:
            expect(page.locator(".summary-grid")).to_have_css("display", "grid")
        if SCREENSHOTS:
            page.evaluate("document.fonts.ready")
            page.screenshot(path=Path(SCREENSHOTS) / f"{HOST.name}-{name}.png",
                            full_page=True, animations="disabled")

    def create(browser, width, height, theme="light"):
        context = browser.new_context(timezone_id="Asia/Shanghai", service_workers="block",
                                      viewport={"width": width, "height": height}, color_scheme=theme)
        context.route("**/*", fixture)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        return page

    with sync_playwright() as playwright:
        with playwright.chromium.launch(timeout=15000) as browser:
            page = create(browser, 1320, 840)
            page.goto("http://pt115.test/", timeout=15000)
            expect(page.get_by_role("tab", name="资源库清单")).to_be_visible(timeout=10000)
            expect(page.get_by_role("tab", name="大包扫描与筛选")).to_be_visible()
            expect(page.get_by_role("tab", name="执行记录与回滚")).to_be_visible()
            expect(page.get_by_role("tab", name="通用配置")).to_be_visible()
            expect(page.get_by_text("蝙蝠侠：黑暗骑士", exact=False).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            capture(page, "core-library-light")
            page.get_by_role("tab", name="大包扫描与筛选").click()
            expect(page.get_by_text("李茶的姑妈.2018", exact=False)).to_be_visible()
            expect(page.get_by_text("已执行", exact=True).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            capture(page, "core-screening-light")
            page.get_by_role("tab", name="执行记录与回滚").click()
            expect(page.get_by_text("真实执行", exact=True).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            capture(page, "core-executions-light")
            page.get_by_role("tab", name="通用配置").click()
            expect(page.get_by_role("button", name="一键从 115网盘STRM助手 导入")).to_be_visible()
            page.get_by_role("button", name="一键从 115网盘STRM助手 导入").click()
            expect(page.get_by_text("已从 P115StrmHelper 导入", exact=False)).to_be_visible()
            page.get_by_role("button", name="选择目录").click()
            expect(page.get_by_text("选择 NAS 本地 STRM 输出根目录")).to_be_visible()
            page.get_by_role("button", name="选择当前目录").click()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            capture(page, "core-config-light")
            page.get_by_role("tab", name="辅助/观察").click()
            expect(page.get_by_text("预计 PT 消耗", exact=True)).to_be_visible(timeout=10000)
            expect(page.locator('[title="175,921,860,444,160 B"]').first).to_be_visible()
            expect(page.get_by_text("缺少站点倍率或区间归因证据")).to_be_visible()
            expect(page.get_by_text("全局 115 上传观察", exact=True)).to_be_visible()
            expect(page.locator(".pt115-workspace")).to_contain_text("84.6% · 11/13")
            capture(page, "dashboard-light")
            page.get_by_role("tab", name="下载管理").click()
            expect(page.get_by_text("星海来信", exact=True)).to_be_visible()
            with page.expect_response(lambda response: "/overview?page=2" in response.url):
                page.locator(".v-pagination__next button").click()
            expect(page.get_by_text("第 2 页样例 20", exact=True)).to_be_visible()
            with page.expect_response(lambda response: "/overview?page=1" in response.url):
                page.locator(".v-pagination__prev button").click()
            expect(page.get_by_text("星海来信", exact=True)).to_be_visible()
            page.get_by_role("button", name="文件详情", exact=True).click()
            expect(page.get_by_text("观察到生成", exact=True)).to_be_visible()
            expect(page.get_by_text("未实现任务采集")).to_have_count(2)
            expect(page.get_by_text("Very.Long.Filename", exact=False)).to_be_visible()
            capture(page, "downloads-light")
            page.get_by_role("button", name="关闭任务文件").click()
            for field, expected in [("empty", "没有符合条件的任务"), ("error", "读取 PT115 数据失败")]:
                page.get_by_label("影视名称或资源 ID").fill(field)
                page.get_by_role("button", name="查询", exact=True).click()
                expect(page.get_by_text(expected, exact=False).first).to_be_visible()
            page.get_by_role("tab", name="日志诊断").click()
            expect(page.get_by_text("11 条已入库", exact=False)).to_be_visible()
            expect(page.get_by_text("/fixture/independent/fixture-test.mkv", exact=True).first).to_be_visible()
            page.get_by_label("日志起始日期").fill("2026-12-10")
            page.get_by_label("日志结束日期").fill("2026-12-10")
            page.get_by_role("button", name="重扫历史日志").click()
            expect(page.get_by_text("历史重扫已排队", exact=False)).to_be_visible()
            assert replays[0]["from_day"] == replays[0]["to_day"] == ["2026-12-10"]
            capture(page, "log-diagnostics-light")
            page.get_by_role("button", name="重扫历史日志").click()
            expect(page.locator(".v-snackbar").get_by_text("重扫提交失败", exact=False)).to_be_visible()
            page.goto("http://pt115.test/?config", timeout=15000)
            expect(page.get_by_text("P115StrmHelper 已安装", exact=True)).to_be_visible()
            expect(page.get_by_text("115 日志 · 未接入", exact=True)).to_be_visible()
            page.get_by_label("启用只读观察").check()
            page.get_by_label("路径映射", exact=True).fill("invalid path mapping")
            page.get_by_role("button", name="验证并保存").click()
            expect(page.locator(".v-snackbar").get_by_text("配置校验未通过", exact=False)).to_be_visible()
            assert page.evaluate("window.saved") is None
            assert page.evaluate("window.scrollY > 0")
            toast = page.locator(".v-snackbar__content")
            expect(toast).to_be_in_viewport()
            assert "Noto Sans SC" in toast.locator("span").evaluate("node => getComputedStyle(node).fontFamily")
            page.evaluate("""() => {
              const mask = document.createElement('div')
              mask.id = 'dialog-overlay'
              mask.setAttribute('role','dialog')
              mask.style.cssText = 'position:fixed;inset:0;z-index:2500;background:white'
              document.body.appendChild(mask)
            }""")
            page.get_by_role("button", name="关闭通知").click(timeout=4000)
            page.evaluate("document.getElementById('dialog-overlay').remove()")
            page.get_by_label("路径映射", exact=True).clear()
            page.get_by_label("轮询间隔（秒）").fill("90")
            page.get_by_role("button", name="读取已配置的 115 存储").click()
            page.locator(".storage-picker .v-field").click(timeout=5000)
            page.get_by_text("示例网盘", exact=True).click()
            page.get_by_role("button", name="打开根目录").click()
            page.get_by_text("/films", exact=True).click()
            page.get_by_role("button", name="加入当前目录").click()
            expect(page.get_by_text("mock-115 · /films", exact=True)).to_be_visible()
            page.get_by_role("button", name="验证并保存").click()
            page.wait_for_function("window.saved?.enabled === true && window.saved.poll_seconds === 90")
            assert page.evaluate("JSON.parse(window.saved.cloud_roots_json)[0].id") == "11"
            capture(page, "settings-light")
            stored = page.evaluate("window.saved")
            page.add_init_script("window.saved = " + json.dumps(stored))
            page.reload()
            expect(page.get_by_label("启用只读观察")).to_be_checked()
            expect(page.get_by_text("r2 已停用", exact=False)).to_be_visible()
            page.goto("http://pt115.test/?cloud", timeout=15000)
            expect(page.get_by_text("云端示例.mkv", exact=True)).to_be_visible()
            page.get_by_role("button", name="云端示例.mkv").click()
            expect(page.get_by_text("STRM 定位 · 通过")).to_be_visible()
            expect(page.get_by_text("STRM 综合状态 · 综合证据不全")).to_be_visible()
            expect(page.get_by_role("button", name="远程字节校验")).to_have_count(0)
            expect(page.get_by_text("文件详情 · 增强索引")).to_be_visible()
            expect(page.get_by_text("远程字节校验已停用", exact=False)).to_be_visible()
            button = page.get_by_role("button", name="本地校验")
            button.evaluate("button => {button.click(); button.click()}")
            expect(page.locator(".v-snackbar").get_by_text("剩余 7 秒", exact=False)).to_be_in_viewport()
            assert sum(path.endswith("/8/verify") for path, _ in requests) == 1
            expect(page.get_by_text("STRM 定位 · 通过")).to_be_visible()
            expect(page.get_by_text("STRM 综合状态 · 综合证据不全")).to_be_visible()
            capture(page, "cloud-detail-light")
            expect(page.get_by_text("部分覆盖", exact=True)).to_be_visible()
            with page.expect_response(lambda response: "tmdb_id=101" in response.url):
                page.get_by_role("button", name="同 TMDB 版本").click()
            page.get_by_label("重扫目录 ID", exact=True).fill("42")
            with page.expect_response(
                lambda response: response.request.method == "POST" and "target_id=42" in response.url
            ):
                page.get_by_role("button", name="重新扫描").click()
            expect(page.get_by_text("扫描任务 #78 已提交")).to_be_visible()
            page.get_by_role("button", name="暂停", exact=True).click()
            expect(page.get_by_text("已暂停", exact=True)).to_be_visible()
            page.get_by_role("button", name="续扫", exact=True).click()
            expect(page.get_by_text("扫描中", exact=True)).to_be_visible()
            baseline = len(requests)
            with page.expect_response(lambda response: "/cloud/scans" in response.url, timeout=7000):
                pass
            assert [path for path, _ in requests[baseline:] if path.startswith(PREFIX)] == [PREFIX + "/cloud/scans"]
            scan["active"] = False
            page.get_by_role("button", name="刷新状态", exact=True).click()
            expect(page.get_by_role("button", name="暂停", exact=True)).to_have_count(0)
            capture(page, "cloud-light")
            page.get_by_role("button", name="读取诊断与精确重复候选").click()
            expect(page.get_by_text("宿主风控冷却", exact=True)).to_be_visible()
            expect(page.get_by_text("2 个相同内容候选", exact=False)).to_be_visible()
            expect(page.get_by_text("可信 SHA1 1 / 2 个增强文件", exact=True)).to_be_visible()
            page.get_by_role("button", name="读取诊断与精确重复候选").click()
            expect(page.locator(".v-snackbar").get_by_text("本页 1 组", exact=False)).to_be_in_viewport()
            capture(page, "native-index-light")

            mobile = create(browser, 390, 844, "dark")
            mobile.goto("http://pt115.test/?dark", timeout=15000)
            expect(mobile.get_by_role("tab", name="资源库清单")).to_be_visible()
            mobile.get_by_role("tab", name="辅助/观察").click()
            expect(mobile.get_by_text("预计 PT 消耗", exact=True)).to_be_visible()
            assert mobile.locator(".v-application").evaluate(
                "e => getComputedStyle(e).getPropertyValue('--v-theme-background').trim()"
            ) == {"3.3.0": "11,19,34", "3.3.2": "13,14,17"}[HOST.name]
            capture(mobile, "dashboard-dark-mobile")
            mobile.get_by_role("tab", name="下载管理").click()
            mobile.get_by_role("button", name="文件详情", exact=True).click()
            expect(mobile.get_by_text("Very.Long.Filename", exact=False)).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            active_page = mobile.locator(".v-pagination__item--is-active .v-btn__content")
            expect(active_page).to_have_css("color", "rgb(255, 255, 255)")
            capture(mobile, "downloads-dark-mobile")
            mobile.get_by_role("tab", name="日志诊断").click()
            expect(mobile.get_by_text("11 条已入库", exact=False)).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            capture(mobile, "log-diagnostics-dark-mobile")
            mobile.goto("http://pt115.test/?cloud&dark")
            expect(mobile.get_by_text("云端示例.mkv", exact=True)).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            mobile.get_by_role("button", name="读取诊断与精确重复候选").click()
            expect(mobile.get_by_text("宿主风控冷却", exact=True)).to_be_visible()
            expect(mobile.get_by_text("2 个相同内容候选", exact=False)).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            expect(mobile.locator(".v-snackbar__content")).to_be_in_viewport()
            capture(mobile, "native-index-dark-mobile")
            mobile.goto("http://pt115.test/?config&dark")
            expect(mobile.get_by_text("P115StrmHelper 已安装", exact=True)).to_be_visible()
            assert mobile.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            for viewport, appearance in ((390, "light"), (1320, "dark")):
                extra = create(browser, viewport, 844, appearance)
                extra.goto("http://pt115.test/?dark" if appearance == "dark" else "http://pt115.test/")
                expect(extra.get_by_role("tab", name="资源库清单")).to_be_visible()
                assert extra.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert not errors, errors
    assert (PREFIX + "/tasks/8/files") in {path for path, _ in requests}
    print(f"Chromium {HOST.name}，Vue 联邦、双主题、移动端、任务分页、生命周期、配置及索引通过")


if __name__ == "__main__":
    run()
