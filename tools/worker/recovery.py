"""PT115 有限任务共享的恢复判据。只持久化摘要及脱敏诊断。"""
import hashlib
import json
import re

RULES = """
PT115 产品规则以 AGENTS.md 第20节为准。优先 MoviePilot SDK、原生服务、薄适配。禁止重复完整识别体系。旧 NFO 辅助默认关闭，非可信冲突不因旧附件阻塞模拟，不读取115。分开预览与执行，未经授权不扩展阶段。

仅在现有授权范围、原轮次账本及同一工作树内续接。每轮先查检查点和实际失败证据，自行定位故障，最小修复，针对复测后回归。不要覆盖历史失败。每个根因最多三种有新证据的修复，依次查直接原因、上游假设、独立复核替代方案。不能原样重试。到限隔离该模块，继续独立模块。连续三轮无业务进展停止。只改文档、测试数或统计口径不算进展。通道沿用原退避。禁止删除审计、降低验证标准、伪造证据、修改CPA或派生任务。
每阶段自行复查真实入口、数据授权、实际输出、未接线、硬编码、保护和新回归，区分合成与真实。模型声明不代替独立验收。只有外部登录、扩权或写操作、生产环境、核心需求变化、新成本、次数耗尽、无法恢复可信状态或进入新阶段才请求人工。普通技术异常自行解决。
"""


def intact(log, result):
    log.seek(0)
    try:
        events = [json.loads(line) for line in log]
        types = [e['type'] for e in events]
        messages = [e['item']['text'] for e in events if e['type'] == 'item.completed'
                    and e['item']['type'] == 'agent_message']
        usage = events[-1]['usage']
        return (types[:2] == ['thread.started', 'turn.started'] and
                types[-1] == 'turn.completed' and types.count('turn.completed') == 1
                and all(t in ('item.started','item.completed','item.updated') for t in types[2:-1])
                and type(usage.get('output_tokens')) is int and usage['output_tokens'] > 0
                and messages[-1].strip() == result.read_text().strip()
                and messages[-1].splitlines()[0] in ('PT115_DONE', 'PT115_NEXT'))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError):
        return False


def transport(rows):
    posts = {}
    warnings = {}
    for idx, row in enumerate(rows):
        warn = 'upstream execution failed' in row
        if not warn and not re.search(r'POST\s+"/v1/responses"', row):
            continue
        key = row[23:31]
        if not re.fullmatch('[a-f0-9]{8}', key) or row[21:23]!=' [' or row[31:32]!=']':
            return 0
        if warn:
            if (key in warnings or re.search(r'\] \d{3} \|', row) or
                    not re.search(r'(?:stream error: stream ID \d+; PROTOCOL_ERROR; received from peer|utls: TLS handshake: EOF)\s*$',row)):
                return 0
            warnings[key] = idx
        elif key in posts or not re.search(r'\] 200 \|', row):
            return 0
        else:
            posts[key] = idx
    return len(warnings) if all(posts.get(k,-1)>v for k,v in warnings.items()) else 0


def plan(history, cause, evidence):
    """相同依据不重复尝试。返回此次诊断方向，空值表示隔离。"""
    attempts = history.setdefault(cause, [])
    digest = hashlib.sha256(evidence).hexdigest()
    if digest in attempts or len(attempts)>=3:
        return None
    attempts.append(digest)
    return ('定位直接故障','重新核对上游依赖和原始假设','独立复核整体实现并改用替代方案')[len(attempts)-1]
