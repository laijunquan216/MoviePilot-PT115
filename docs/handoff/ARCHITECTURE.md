# PT115 技术架构

## 目录
`plugins.v3/pt115orchestrator/`为插件业务与前端，`tests/`为单元/契约/回归，`tools/worker/`为隔离开发调度，`runtime/`保存本地状态、证据、任务副本和候选包。

## 主要模块
`native_*`负责MP/U115薄适配。`cloud_index/scan/verify`负责只读索引和校验。`package_identity/recognition/titles`负责识别。`package_duplicates/cross/versions`负责去重和版本决策。`package_plan/preflight/simulation`负责整理计划、只读预检和模拟。`package_schema/store`负责SQLite。

## 115索引
```mermaid
flowchart LR
A[RootProof与授权] --> B[U115只读适配器]
B --> C[目录ID/父链/路径/大小/SHA1/PickCode]
C --> D[SQLite cloud index]
D --> E[审计摘要与复核]
```

## 整理计划
```mermaid
flowchart LR
A[145项索引] --> B[身份与媒体类型]
B --> C[SHA1/大小精确重复]
C --> D[疑似重复与版本比较]
D --> E[分类目标]
E --> F[preflight只读计划]
F --> G[manual_review/actual_eligible门禁]
```

## Worker任务
```mermaid
flowchart LR
A[任务JSON] --> B[独立副本]
B --> C[模型/本地测试]
C --> D[结果事件]
D --> E[检查点]
E --> F[合并主分支]
```

## 失败恢复
```mermaid
flowchart LR
A[异常] --> B[保留原始证据]
B --> C[有限重试]
C -->|成功|D[继续任务]
C -->|失败|E[blocked记录并跳过]
```

## 安装验收
```mermaid
flowchart LR
A[构建插件] --> B[隔离MP3.3.0/3.3.2]
B --> C[页面断言/截图]
C --> D[重启回读]
D --> E[候选包+SHA256]
```
