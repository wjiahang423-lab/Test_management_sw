# 产线测试软件与 MES 生产系统对接需求文档

版本：V1.1
日期：2026-12-07
编制依据：`~/Test_management_sw` 现有实现（report.py / engine.py / plan_settings.py 实际代码）
读者对象：MES 开发方、产线软件维护方、工艺/品质需求提出人

---

## 0. 版本变更说明（V1.0 → V1.1）

| 变更 | 内容 | 原因 |
| --- | --- | --- |
| 删除 | **原接口 A（逐用例 JSON 上报，`multipart/form-data` + `det_data` 字段）** | 与接口 C 内容重复（C 是 A 的汇总视图）。两套报文意味着两套字段命名、两套鉴权、两次入库，MES 侧还需自行去重，维护成本高于收益 |
| 保留并升级 | 接口 C 由「结果汇总」升级为**唯一测试数据上报通道**，吸收原 A 的逐用例明细 `records[]` | A 删除后 C 必须承载明细，否则逐用例数据无处落地；同时彻底消除 A/C 字段命名冲突 |
| 收敛 | 只保留三个接口：**C（数据上报）/ D（报告上传）/ E（按 SN 查询）** | 报文面收敛为「一写数据、二存文件、三读历史」，接口边界清晰 |
| 调整 | 接口 D **只上传 HTML 报告，不再上传运行日志** | 报告单文件即可自证结论；日志含设备调试细节，不适合外传，且体积波动大 |
| 影响 | 运行日志不再有任何外传通道，改为**仅本地留存**（保留期需同步延长，见 3.4） | 避免失败追溯链断裂 |

> 迁移提示：若 MES 侧已按 V1.0 的接口 A 或旧版接口 C（`station_id`/`total` 下划线风格）开发，需按本文第 4 章重新对齐字段；旧接口请直接下线，不要并行。

---

## 1. 文档目的与范围

### 1.1 目的

把「产线测试软件（EOL）与 MES 生产系统对接」的口头需求，整理为可评审、可开发、可验收的需求条目，
明确**传什么、怎么传、传给谁、传完怎么查回来**四件事，并标注每一项在当前软件中的实现现状，作为双方接口开发的依据。

### 1.2 范围

| 编号 | 接口 | 方向 | 用途 | 现状 |
| --- | --- | --- | --- | --- |
| 接口 C | `POST /eol_api/det/upload`（JSON Body） | 产线 → MES | 上报本轮测试数据：结论汇总 + 逐用例明细 | 传输具备，需新增 `records[]`、统一字段命名 |
| 接口 D | `POST /eol_api/report/upload`（multipart） | 产线 → MES | 上传 HTML 报告至独立存储空间 | 传输具备，缺配置界面与元信息字段 |
| 接口 E | `GET /eol_api/sn/{sn}` | 产线 ← MES | 按 SN 查询该 SN 的全部测试内容与其他数据 | **未实现**，需新建 |

不在本文范围：MES 侧工单/物料/BOM 主数据同步、MES 内部工序编排逻辑、产线软件的测试用例设计、运行日志的外传。

### 1.3 术语

| 术语 | 说明 |
| --- | --- |
| EOL | 产线端测试软件运行形态（PyQt5 桌面程序，工位触摸屏运行） |
| SN | 产品唯一序列号，扫码枪录入 |
| 工位（station） | 产线最小作业位置，以 `stationId` 标识，在【计划设置 → 产线 / 工位 / 产品系列】中按计划下拉选择 |
| 产线（line） | 工位所属产线，以 `lineId` 标识 |
| 工序 / 站序 | MES 中该机型规定的生产过站顺序 |
| 独立空间 | MES 侧为报告文件单独划定的存储目录/对象桶，与业务数据库分离存放 |
| records | 接口 C 报文中的逐用例明细数组，一条执行用例一条记录 |

---

## 2. 对接总体说明

### 2.1 传输方式（有线网络 / 无线网络）

产线软件不区分有线与无线，统一使用 **HTTP/1.1（生产环境建议 HTTPS）** 访问 MES 服务地址；物理链路为工位一体机的
有线网口或厂区 WiFi，属部署环境选择，应用层无差异。

| 项目 | 要求 |
| --- | --- |
| 协议 | HTTP/1.1，报文 UTF-8；生产环境建议 HTTPS（自签证书需提供 CA 给产线端预置） |
| 承载 | 有线以太网（推荐主用，100/1000M 自协商）／无线 WiFi（建议 5G 频段，与产线 AP 同网段） |
| 地址形态 | `http://<MES_IP>:<PORT><接口路径>`，IP 与端口由 MES 方固定分配，产线端在【计划设置】填写完整 URL |
| 网络要求 | 工位与 MES 三层可达；不经需认证的代理；直接用 IP，避免依赖 DNS |
| 双网策略 | 有线优先、无线备份（由操作系统路由决定，软件层不做切换） |
| 单次负载 | C：50～200 KB（按 272 条用例估算）；D：50～500 KB（报告单文件，含内嵌截图） |
| 超时取值 | C：30 s；D：15 s；E：5 s（E 是扫码节拍瓶颈，须短） |
| 断网影响 | 不阻断本地测试流程；C 进入待传队列，D 报告本地留档（见 5.6） |

### 2.2 传输形式与内容

| 编号 | 内容 | 形式 | Content-Type | 频率 |
| --- | --- | --- | --- | --- |
| C | 测试数据（汇总 + 逐用例明细） | 纯 JSON Body | `application/json` | 每轮测试结束 1 次 |
| D | HTML 测试报告 | 单文件上传 | `multipart/form-data` | 每轮测试结束 1 次（可配） |
| E | 按 SN 查询历史数据 | 请求/响应 JSON | `application/json` | 每次扫码 1 次（可缓存 60 s） |

> 无文件字段的接口（C、E）一律走纯 JSON，不再使用 `multipart/form-data` 包裹 JSON 字符串。
> 这是本次收敛的额外收益：MES 侧可直接用框架的标准 JSON 解析，不必把表单字段二次反序列化。

---

## 3. 触发时机与数据流

### 3.1 单轮时序

```
扫码 → 接口 E 查询（查重/跳站校验）→ 执行用例 → 生成 HTML 报告
                                                   ↓
            ① 接口 D 上传报告 → 拿到 reportUrl
                                                   ↓
            ② 接口 C 上报数据（records 外层回写 reportUrl）
```

**顺序要求：D 先于 C。** 因为 C 报文需携带报告的 `reportUrl`，实现「数据记录 ↔ 报告文件」双向可追。
若 D 失败，C 仍必须发送，`reportUrl` 留空并在 `reportUploadStatus` 标注失败原因，不得因报告失败而丢数据。

### 3.2 独立性与失败隔离

| 接口 | 失败时产线端动作 | 是否影响本地测试结论 |
| --- | --- | --- |
| E | 按降级策略处理（默认阻断，可配放行并标记） | 可能阻断本轮（见 6.6） |
| D | 报告保留本地 + 进入重传队列，C 照常发送 | 不影响 |
| C | 数据进入待传队列，下次测试启动时重传（最多 3 次） | 不影响 |

### 3.3 数据流示意

```
       ┌──────────────┐   E: GET /sn/{sn}    ┌──────────────┐
       │  产线工位端   │ ──────────────────▶ │     MES      │
       │   （EOL）     │ ◀────────────────── │              │
       │              │   历史工序/明细/参数   │  ┌────────┐  │
       │              │                      │  │ 业务库  │  │
       │              │   C: POST JSON       │  └────────┘  │
       │              │ ──────────────────▶ │       ▲      │
       │              │   测试数据+明细       │       │      │
       │              │                      │  ┌────────┐  │
       │              │   D: POST 报告文件    │  │报告空间│  │
       │              │ ──────────────────▶ │  └────────┘  │
       └──────────────┘   reportUrl 回写 C   └──────────────┘
```

### 3.4 日志留存（因 D 不再传日志的补偿措施）

D 接口取消日志上传后，运行日志只存在于产线本机。当前软件日志保留期为 **1 天**（`report_retention_days`），
不足以支撑事后追溯，需配套调整：

| 措施 | 要求 | 说明 |
| --- | --- | --- |
| 延长本地保留 | 报告与日志保留期调整为 **≥ 30 天**（可配，上限受磁盘容量约束） | 272 用例/轮 ≈ 200 KB 日志，按 100 台/天估算 30 天约 600 MB，可接受 |
| 报告自证 | HTML 报告必须包含每个失败用例的 `detail` 详情文本 | 报告是唯一外传证据，不能只有 PASS/FAIL 标记 |
| 失败快照 | 关键失败用例建议在报告中内嵌截图（data URI 方式，单文件自包含） | 无需额外接口，避免 D 接口再增文件字段 |
| 磁盘告警 | 剩余空间 < 5 GB 时执行页提示并告警 | 防止长跑写满 |

---

## 4. 接口 C：测试数据上报（唯一数据通道）

### 4.1 请求

```
POST  <计划设置 → 数据上报地址，例：http://10.5.66.77/prod-api/eol_api/det/upload>
Content-Type: application/json; charset=utf-8
```

| 项 | 值 |
| --- | --- |
| 方法 | POST |
| 频率 | 每轮测试结束 1 次（同一轮内所有用例一次性提交，不逐条发） |
| 认证 | Token 优先：请求头 `Authorization: Bearer <token>`；未启用 Token 时用 HTTP Basic |
| 密钥 | 报文体内 `key` 字段（一 SN 一组，由测试脚本 `set_upload_key()` 回填，缺省取计划设置） |
| 幂等 | 以 `productSn + stationId + detTime` 为业务唯一键，重复提交返回 `code=0` 且 `duplicated=true`（见 4.5） |

成功判定：产线端只认 **HTTP 2xx**（`requests` 的 `resp.ok`），响应体不解析业务 `code`。
但仍要求 MES 在 2xx 之外返回结构化 JSON，便于人工核对与后续扩展。

### 4.2 完整报文示例

```json
{
  "key": "SECRET-KEY-001",
  "lineId": 101,
  "stationId": 22,
  "stationName": "机械臂分装01工位",
  "productSn": "ZNR-20261207-0001",
  "batchId": 20261207,
  "seriesId": 1001,
  "deviceId": 0,
  "detTime": "2026-12-07 09:41:52",
  "overall": false,
  "dtcCode": "E2103",
  "total": 3,
  "passed": 2,
  "failed": 1,
  "skipped": 0,
  "isFinal": false,
  "finalBom": [],
  "plan": "机械臂分装线",
  "softwareVersion": "1.3.0",
  "reportUrl": "http://10.5.66.77/files/eol_reports/101/22/20261207/ZNR-20261207-0001_20261207_094152_FAIL.html",
  "reportUploadStatus": "SUCCESS",
  "records": [
    {
      "caseId": "2-1",
      "caseNo": "2-1",
      "caseName": "关节1通信自检",
      "category": "measurement",
      "block_number": "B01",
      "standard": {"lower": 1, "upper": 1, "expected": "通信成功"},
      "actualInput": {"values": [1]},
      "result": 0,
      "durationMs": 320,
      "testTime": "2026-12-07 09:40:11",
      "deviceId": 0,
      "detail": "通信正常"
    },
    {
      "caseId": "3-2",
      "caseNo": "3-2",
      "caseName": "腰部电压测量",
      "category": "measurement",
      "standard": {"lower": 11.0, "upper": 13.0},
      "actualInput": {"values": [10.42]},
      "result": 1,
      "durationMs": 1500,
      "testTime": "2026-12-07 09:41:03",
      "deviceId": 0,
      "detail": "实测 10.42V，低于下限 11.0V"
    },
    {
      "caseId": "4-1",
      "caseNo": "4-1",
      "caseName": "地盘标定确认",
      "category": "action",
      "standard": {},
      "actualInput": {"rmse": 0.006, "threshold": 0.01, "passed": true},
      "result": 0,
      "durationMs": 8600,
      "testTime": "2026-12-07 09:41:44",
      "deviceId": 0,
      "detail": "RMSE 0.006 < 0.01",
      "extrinsic": {"x": 0.0, "y": 0.0, "z": 0.05, "roll": 0.0, "pitch": 0.0, "yaw": 0.0},
      "parameters": {"rmse": 0.006, "threshold": 0.01}
    }
  ]
}
```

### 4.3 顶层字段说明

| 字段 | 类型 | 必填 | 取值来源 | 说明 |
| --- | --- | --- | --- | --- |
| key | string | 否 | 脚本 `set_upload_key()`，缺省取计划设置 `json_upload_key` | 上报密钥，一 SN 一组；MES 据此校验归属 |
| lineId | long | 是 | 计划设置 → 产线ID（下拉） | 数据来自哪条产线 |
| stationId | long | 是 | 计划设置 → 工位ID（下拉） | **数据来自哪个工位**，MES 过站判定的关键；全系统统一为数字 |
| stationName | string | 否 | 系统设置 → 工位名称 | 便于人工核对，MES 可用作展示字段 |
| productSn | string | 是 | 扫码结果 | 本轮被测产品 SN |
| batchId | long | 是 | 计划设置 → 当前批次 | 生产批次；非数字批次（如 `A-20260814`）须由 MES 明确处理方式（见 9.3） |
| seriesId | long | 是 | 计划设置 → 产品系列ID（下拉） | 机型/系列，MES 用于匹配工艺路线 |
| deviceId | long | 是 | 预留，当前恒为 0 | 检测终端 ID；若需按设备区分必须补真实值 |
| detTime | string | 是 | 软件当前时间 | 检测时间 `YYYY-MM-DD HH:MM:SS`（Asia/Shanghai，不带时区后缀） |
| overall | bool | 是 | 用例结果汇总 | `true`=通过（全部执行用例通过）；`false`=不通过 |
| dtcCode | string | 是 | 计划设置 → 故障码 | 失败时的故障码；通过时为 `""` |
| total | int | 是 | 执行用例数（不含跳过） | 原字段 `caseNum` |
| passed | int | 是 | 通过数 | 原字段 `passNum` |
| failed | int | 是 | 失败数 | 原字段 `failNum` |
| skipped | int | 是 | 跳过数 | 新增：原报文缺失，MES 无法区分「跳过」与「未执行」 |
| isFinal | bool | 是 | 计划设置 → 是否总装线 | 总装线需上传 BOM 关联 |
| finalBom | array | 是 | 计划设置 → BOM 清单 | 元素 `{subSn, subLineId}`；分装线为空数组 |
| plan | string | 是 | 计划名称 | 即工序名（如「机械臂分装线」），MES 可与工单工序映射 |
| softwareVersion | string | 否 | 软件版本号 | 建议必填：便于定位「软件版本变更导致的判定差异」 |
| reportUrl | string | 否 | 接口 D 返回值 | 报告访问地址；D 失败时为 `""` |
| reportUploadStatus | string | 否 | `SUCCESS` / `FAILED` / `SKIPPED` | 报告上传结果，MES 可据此发起补采 |
| records | array | 是 | 逐用例明细 | 一条执行用例一条记录，结构见 4.4 |

> 原方案中 `detResult`（0/1）与 `overall`（bool）语义重复，本文合并为单字段 `overall`，不再保留 `detResult`。

### 4.4 records 元素字段

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| caseId | string | 是 | 用例 ID（计划内唯一，如 `2-1`） |
| caseNo | string | 是 | 用例编号（与 `caseId` 同值时为冗余，便于按编号排序） |
| caseName | string | 是 | 用例名称（如「关节1通信自检」） |
| category | string | 是 | 用例类型枚举：`action` / `delay` / `pop` / `measurement` / `loop` |
| block_number | string | 否 | 用例所属手动序列号/块号；计划未填写时该字段**不出现**（保持原有行为） |
| standard | object | 是 | 判定标准，**真实 JSON 对象**：`{"lower": 11, "upper": 13, "expected": "..."}`；无阈值时 `{}` |
| actualInput | object | 是 | 实测值：测量类 `{"values": [...]}` 或 `{"键": 值}`；动作类为脚本返回负载；否则 `{"value": 值}` |
| result | int | 是 | `0`=通过，`1`=失败 |
| durationMs | int | 是 | 该用例耗时（毫秒，取整） |
| testTime | string | 是 | 用例测试时间，缺省回退顶层 `detTime` |
| deviceId | long | 是 | 预留，恒为 0 |
| detail | string | 否 | 判定详情文本（失败原因、实测说明），**新增**：旧报文未外传，导致 MES 只能看到 0/1 无法解释原因 |
| curveData | object | 否 | 仅 `loop` 类型：`{"xAxis":"index","yAxis":"value","points":[...]}`，`points` 为该轮各子项实测点数组 |
| extrinsic / intrinsic / parameters | object | 否 | 标定类脚本返回的结构化结果（外参矩阵/内参/其他参数），原样入库可追溯 |

阈值写法与 `standard` 的映射规则：

| 计划中的阈值写法 | lower | upper | 判定方式 |
| --- | --- | --- | --- |
| `5` | 5 | 5 | 等于 |
| `11~13` 或 `11,13` | 11 | 13 | 区间内 |
| `>200` | 200 | null | 大于 |
| `<0.5` | null | 0.5 | 小于 |
| `pass` / `OK` 等文本 | null | null | 非数值，按文本比对 |

各用例类型与 records 条数的对应关系：

| 用例类型 | 条数 | 特殊字段 |
| --- | --- | --- |
| measurement | 1 | `actualInput.values` 收各返回项实测值；阈值并入 `standard` |
| loop | 1 | `curveData.points` 收各子项实测点；`actualInput.values` 收实测值 |
| action | 1 | 脚本返回 dict 时附带 `extrinsic/intrinsic/parameters` |
| pop / delay | 1 | delay 仅流程等待，MES 可过滤不入库（建议保留 `category` 由 MES 侧决定） |

### 4.5 响应与幂等

成功：

```json
{"code": 0, "message": "ok", "data": {"recordId": "2026120700123", "duplicated": false}}
```

重复提交（同 `productSn + stationId + detTime` 已存在）：

```json
{"code": 0, "message": "duplicated", "data": {"recordId": "2026120700123", "duplicated": true}}
```

失败：返回 4xx/5xx（如密钥错误 `401`、字段缺失 `422`），产线端将暂存并重传。
注意必须用**非 2xx** 表达失败，仅靠响应体 `code!=0` 产线端不会重试。

### 4.6 现状与改造点（接口 C）

| 编号 | 改造项 | 说明 |
| --- | --- | --- |
| C-1 | 报文由 `multipart/form-data(det_data)` 改为纯 JSON Body | 去掉 `json.dumps` 后塞表单字段的二次封装 |
| C-2 | 字段命名统一为驼峰（`stationId`/`total`/`passed`/`failed`/`skipped`） | 旧报文的 `station_id`、`sn`、`time`、`results` 全部废弃；`sn` → `productSn`、`time` → `detTime`、`results` → `records` |
| C-3 | 新增 `records[]`（原逐用例明细能力迁入） | 直接复用现有 `_build_record()` 逻辑，无需重写 |
| C-4 | 新增 `skipped` / `detail` / `softwareVersion` / `reportUrl` / `reportUploadStatus` / `stationName` / `plan` / `batchId` / `seriesId` / `isFinal` / `finalBom` / `dtcCode` / `key` | 旧汇总报文缺少批次、机型、BOM、故障码，MES 无法关联工单 |
| C-5 | 触发条件由 `storage_mode=remote` 改为「启用数据上报即发送」 | 去掉与「存储模式」的耦合，避免现场误配导致静默不报 |
| C-6 | 失败日志不再随报文上传 | 删除 `log_file` 相关代码路径 |

---

## 5. 接口 D：HTML 报告上传（独立存储空间）

### 5.1 需求描述

每轮测试结束，将本地生成的 HTML 报告上传到 MES 服务器上**为本项目单独划分的存储空间**，实现：

1. 报告文件与业务数据分离存放，不占用 MES 业务库；
2. 可通过 SN / 工位 / 日期检索并在线打开，无需登录产线一体机；
3. 保留期由 MES 统一管理（建议 ≥ 180 天），产线本地只留 30 天（见 3.4）。

**本接口只上传 HTML 报告单文件**，不上传运行日志、不上传截图等附加文件。
报告本身必须自包含（logo 与截图以 data URI 内嵌），保证单文件离线可打开。

### 5.2 请求

```
POST  <计划设置 → 报告上传地址，例：http://10.5.66.77/prod-api/eol_api/report/upload>
Content-Type: multipart/form-data
```

| 表单字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| report | file | 是 | HTML 报告，表单文件名固定 `report.html`，MIME `text/html` |
| sn | string | 是 | 产品 SN，用于服务端归档路径拼装与检索 |
| plan | string | 是 | 测试计划名（即工序名，如「机械臂分装线」） |
| stationId | string | 是 | 工位 ID，**新增**：按工位归档与检索的主键之一 |
| stationName | string | 否 | 工位名称，便于目录可读 |
| lineId | string | 是 | 产线 ID，**新增** |
| detTime | string | 是 | 测试时间 `YYYY-MM-DD HH:MM:SS`，**新增**：用于日期目录与排序 |
| overall | string | 是 | `PASS` / `FAIL`，**新增**：便于按结果筛选与统计 |

> 与 V1.0 的差异：**删除 `log` 字段**；**新增 `stationId`/`stationName`/`lineId`/`detTime`/`overall`**。
> 缺这 4 个元信息字段时，MES 无法按工位建索引，且同计划同 SN 的复测报告会同名覆盖。

### 5.3 请求示例

```bash
curl -X POST http://10.5.66.77/prod-api/eol_api/report/upload \
  -H "Authorization: Bearer <token>" \
  -F "report=@ZNR-20261207-0001_20261207_094152_FAIL.html;type=text/html;filename=report.html" \
  -F "sn=ZNR-20261207-0001" \
  -F "plan=机械臂分装线" \
  -F "stationId=22" \
  -F "stationName=机械臂分装01工位" \
  -F "lineId=101" \
  -F "detTime=2026-12-07 09:41:52" \
  -F "overall=FAIL"
```

认证：Token 优先（`Authorization: Bearer <token>`），未启用时用 HTTP Basic，与接口 C 完全一致。

### 5.4 独立空间的约定（需 MES 侧明确）

| 项目 | 建议值 | 说明 |
| --- | --- | --- |
| 存储位置 | `/data/eol_reports/{lineId}/{stationId}/{yyyyMMdd}/{sn}_{yyyyMMdd_HHmmss}_{PASS\|FAIL}.html` | 或等价对象桶前缀 `eol-reports/line101/station22/20261207/...` |
| 文件命名 | `{sn}_{yyyyMMdd_HHmmss}_{PASS\|FAIL}.html` | 含时间戳，天然避免覆盖；产线本地导出的文件名沿用同一规则 |
| 同名策略 | 禁止覆盖；同名时追加 `_1`、`_2` 序号 | 复测报告必须全部留存 |
| 单文件上限 | 5 MB（当前实际 50～200 KB，内嵌截图后可能到 500 KB） | 超限返回 `413` |
| 保留期 | ≥ 180 天，按日期目录整体过期清理 | 由 MES 定时任务执行 |
| 访问方式 | 返回可访问 URL；或另提供按 SN/日期/工位的列表接口 | 产线端只用返回值，不做检索 |
| 权限 | 产线端**只写不读**；人工查询走 MES 页面（登录态） | 避免产线端持有读取密钥 |
| 编码 | 文件名与路径统一 UTF-8；SN 中若含 `/`、`\`、空格须转义为 `_` | 产线端已做替换，MES 侧仍需二次校验 |

### 5.5 响应要求

成功：

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "reportUrl": "http://10.5.66.77/files/eol_reports/101/22/20261207/ZNR-20261207-0001_20261207_094152_FAIL.html",
    "reportId": "RPT-20261207-000123",
    "fileSize": 87321,
    "uploadTime": "2026-12-07 09:41:53"
  }
}
```

要求：

1. **必须返回 `reportUrl`（或 `reportId`）**。产线端需把它写回接口 C 的 `reportUrl` 字段，形成数据与报告的双向索引；只返回 `code=0` 视为无效响应，产线端将标记 `reportUploadStatus=FAILED`。
2. 产线端以 HTTP 2xx 判成功；失败按 5.6 处理。
3. 若报告已存在（同 SN 同时间戳重复上传），返回已有 `reportUrl` 并置 `duplicated=true`，不要报错。

### 5.6 失败与重传

| 场景 | 产线端行为 |
| --- | --- |
| 网络中断 / 超时 | 报告文件保留本地，进入待传队列，下次测试开始时重传（最多 3 次，间隔 1 s） |
| MES 返回 4xx | 不重传（视为报文错误），写执行日志并高亮告警，`reportUploadStatus=FAILED` |
| MES 返回 5xx | 重传，进入待传队列 |
| 连续 3 次失败 | 停止重传，文件保留至本地保留期满（30 天），日志留痕 |
| 上传成功但未返回 URL | 视为失败，进入待传队列，并告警 |

> 现状缺口：报告上传失败**没有**进入待传队列（`data/pending_uploads/` 目前只暂存 JSON 数据），
> 失败仅打印一行日志即丢失。本需求要求报告与数据共用待传机制。

### 5.7 现状缺口清单（接口 D）

| 编号 | 缺口 | 影响 | 处理 |
| --- | --- | --- | --- |
| D-1 | 【计划设置】界面**没有**「报告上传」开关与地址输入框（`remote_storage_enabled`/`remote_storage_url` 仅有代码读取，UI 未暴露） | 现场无法开启 | 补 3 个控件：启用开关、地址、上传策略（每轮/仅失败） |
| D-2 | 上传字段仅 `report`/`log`/`plan`/`sn` | MES 无法建索引、复测报告覆盖 | 删 `log`，补 5 个元信息字段（见 5.2） |
| D-3 | 只支持 Basic 认证 | 与接口 C 鉴权方式不一致 | 复用 Token 逻辑 |
| D-4 | 无失败待传队列 | 断网时报告丢失 | 与 C 共用待传机制 |
| D-5 | 未回写 `reportUrl` 到接口 C | 数据与报告无关联 | C 报文增加 `reportUrl` |
| D-6 | 报告文件名无工位/时间前缀 | 多工位同名报告混杂 | 按 5.4 命名规则 |
| D-7 | 上传内容选项含 `log_only` / `both` | 与「只传 HTML」冲突 | 移除该选项，固定为仅报告 |

---

## 6. 接口 E：按 SN 获取该 SN 的全部测试内容与其他数据

### 6.1 业务目的

扫码后立即向 MES 拉取该 SN 的历史数据，用于四个场景：

1. **查重**：该 SN 在本工位已测过 → 提示并决定是否允许复测（防止同工位重复过站）；
2. **跳站拦截**：前道工序未完成 → 拒绝开始测试，提示缺哪一站；
3. **参数继承**：把前道标定/测量结果（如外参矩阵、电池编号）带进本工位用例，作为判定输入；
4. **报告合并**：本地 HTML 报告展示该 SN 全流程数据，替代人工翻多个工位记录。

### 6.2 交互时序

```
扫码枪/手输 → 软件取 SN → [接口 E 查询] → MES
                              ↓
                 ┌────────────┴─────────────┐
        正常返回（200）                 超时/不可达
                 ↓                          ↓
      本地规则判定（放行/拦截/预警）   按降级策略处理
                 ↓                          ↓
        允许 → 开始执行用例          默认：阻断并提示（可配为放行+标记未校验）
        拦截 → 弹窗说明原因，写日志 → 结束
```

### 6.3 接口定义（建议稿，需 MES 确认）

**方案 A（推荐，单次拉全量）**

```
GET  /prod-api/eol_api/sn/{sn}?lineId=101&stationId=22
Header: Authorization: Bearer <token>
```

**方案 B（MES 已有按 SN 查询接口则直接复用）**

```
POST /prod-api/eol_api/sn/query
Body: {"sn": "...", "lineId": 101, "stationId": 22}
```

> 查询参数带 `stationId` 是必要的：MES 需据此返回「本工位是否已测」「本工位是否为当前工序」的判定依据。

### 6.4 响应结构（建议稿）

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "sn": "ZNR-20261207-0001",
    "exists": true,
    "productInfo": {
      "seriesId": 1001, "seriesName": "ZNR-机械臂",
      "batchId": 20261207, "workOrderNo": "WO-20261207-03",
      "lineId": 101, "lineName": "机械臂分装线",
      "status": "IN_PROCESS",
      "currentProcess": 3, "totalProcess": 5
    },
    "processes": [
      {
        "processNo": 1, "processName": "头部分装",
        "lineId": 101, "stationId": 11, "stationName": "头部分装01工位",
        "result": "PASS", "overall": true,
        "startTime": "2026-12-07 08:20:11", "endTime": "2026-12-07 08:41:03",
        "dtcCode": "",
        "reportUrl": "http://10.5.66.77/files/eol_reports/101/11/20261207/xxx.html"
      }
    ],
    "testRecords": [
      {
        "processNo": 1, "stationId": 11,
        "caseId": "2-1", "caseNo": "2-1", "caseName": "关节1通信自检",
        "category": "measurement",
        "standard": {"lower": 1, "upper": 1},
        "actualInput": {"values": [1]},
        "result": 0, "durationMs": 320,
        "testTime": "2026-12-07 08:31:20", "deviceId": 0,
        "detail": "通信正常"
      }
    ],
    "otherData": {
      "extrinsic": {"x": 0.0, "y": 0.0, "z": 0.05, "roll": 0.0, "pitch": 0.0, "yaw": 0.0},
      "intrinsic": {},
      "parameters": {"rmse": 0.006, "threshold": 0.01},
      "curveData": {"xAxis": "index", "yAxis": "value", "points": [1.01, 1.02, 0.99]},
      "images": [{"name": "joint1.png", "url": "http://10.5.66.77/img/xxx.png"}],
      "rework": [{"time": "2026-12-05 14:10:00", "reason": "电压超差返修", "operator": "OP1023"}]
    },
    "summary": {
      "testedProcesses": 1, "totalProcesses": 5,
      "totalCases": 88, "passCases": 86, "failCases": 2,
      "lastTestTime": "2026-12-07 08:41:03",
      "thisStationTested": false, "thisStationResult": null
    }
  }
}
```

SN 不存在时：返回 **HTTP 200** + `{"code": 0, "data": {"sn": "...", "exists": false}}`，
便于产线端区分「查无此 SN」与「接口故障」两种情形，走不同的处理分支。

### 6.5 字段要求

| 分组 | 字段 | 必要性 | 用途 |
| --- | --- | --- | --- |
| 存在性 | `exists` | 必须 | 区分查无此 SN 与接口异常 |
| 产品信息 | seriesId、batchId、workOrderNo、lineId、status、currentProcess/totalProcess | 必须 | 判定机型工艺路线是否匹配本工位 |
| 工序清单 | processNo、processName、stationId、result、startTime/endTime、dtcCode | 必须 | 跳站判定、全流程展示 |
| 工序清单 | reportUrl | 建议 | 报告独立空间的检索入口（与接口 D 衔接） |
| 测试明细 | caseId、caseName、category、standard、actualInput、result、testTime、detail | 必须 | 与接口 C 同构，便于合并报告 |
| 其他数据 | extrinsic / intrinsic / parameters | 建议 | 参数继承（标定值下传） |
| 其他数据 | curveData.points | 可选 | 曲线复现（数据量大，按需拉取） |
| 其他数据 | images、rework | 可选 | 品质追溯 |
| 汇总 | testedProcesses、totalCases、passCases、failCases、lastTestTime | 必须 | 扫码页快速展示 |
| 汇总 | thisStationTested、thisStationResult | 必须 | 产线端查重判定，避免自己遍历 processes 猜测 |

> `testRecords` 建议默认只返回最近 N 条（如 200 条）并给 `truncated` 标记，
> 单 SN 全流程明细可能上千条，全量返回会拖慢扫码节拍。

### 6.6 产线端处理规则（核心逻辑，请评审）

| MES 返回情形 | 产线端动作 | 可否配置 |
| --- | --- | --- |
| `exists=false` | 提示「MES 无此 SN」，按 `unknown_sn_policy` 决定阻断或放行 | 是 |
| 本工位已有 PASS 记录 | 提示「该 SN 本工位已测试通过，是否复测？」，需人工确认并记录复测原因 | 是（允许复测开关） |
| 本工位已有 FAIL 记录 | 提示「上次失败：<dtcCode>」，允许复测 | 否 |
| 前置工序未完成 | 阻断，提示缺失工序号与名称 | 是（强制过站开关） |
| 前置工序 FAIL | 阻断，提示需返修放行 | 是 |
| 工序顺序颠倒（本工位非当前工序） | 阻断，提示当前应为第 N 站 | 是 |
| 接口超时 / 不可达 | 按降级策略：默认阻断；可配「放行 + 标记未校验」，并在报告中注明 | 是 |
| 返回数据缺字段 | 记日志，按缺省值处理，不阻断 | 否 |

### 6.7 性能与缓存

- 单次查询响应建议 ≤ 1 s，超时阈值 5 s（扫码是节拍瓶颈，不能让操作员等）；
- `curveData.points` 超过 500 点时建议 MES 分页或按需二次拉取；
- 产线端对同一 SN 缓存 60 s，复测时强制刷新。

---

## 7. 需求条目汇总

| 编号 | 需求 | 优先级 | 现状 | 责任方 |
| --- | --- | --- | --- | --- |
| R-01 | 支持有线/无线网络访问 MES 固定地址，HTTP(S) | P0 | 具备（应用层无差异） | 部署 / 网络 |
| R-02 | 测试数据以纯 JSON 上报，含汇总 + 逐用例明细（接口 C） | P0 | 传输具备，报文需改造 | 产线软件 |
| R-03 | 上报字段补 `skipped`/`detail`/`plan`/`batchId`/`seriesId`/`dtcCode`/`finalBom`/`softwareVersion` | P0 | **待改造** | 双方 |
| R-04 | 上报失败本地暂存 + 启动时续传（3 次） | P1 | 已实现 | 产线软件 |
| R-05 | 鉴权 Token 优先、Basic 兜底、`key` 字段校验 | P0 | 已实现 | 双方 |
| R-06 | 幂等：`productSn + stationId + detTime` 唯一 | P1 | **待开发** | MES |
| R-07 | HTML 报告上传独立空间，**仅 HTML 不传日志**（接口 D） | P0 | 传输具备，配置与字段缺失 | 双方 |
| R-08 | 报告上传补 `stationId`/`lineId`/`detTime`/`overall` 元信息 | P0 | **待开发** | 双方 |
| R-09 | 报告上传失败重传 + `reportUrl` 回写接口 C | P1 | **待开发** | 产线软件 |
| R-10 | 报告归档命名与保留期（≥180 天）约定 | P1 | 待约定 | MES |
| R-11 | 报告在线检索（按 SN / 日期 / 工位） | P2 | 待约定 | MES |
| R-12 | 按 SN 查询 MES 全量数据（接口 E） | P0 | **待开发** | MES + 产线软件 |
| R-13 | 扫码查重 / 跳站拦截 / 参数继承 / 报告合并 | P0 | **待开发**（`scan_sn.py` 内仅占位函数） | 产线软件 |
| R-14 | 查询失败降级策略可配置 | P1 | 待开发 | 产线软件 |
| R-15 | 本地日志保留期延长至 ≥30 天（因日志不再外传） | P0 | 默认 1 天，**待调整** | 产线软件 |
| R-16 | 磁盘空间告警（<5 GB 提示） | P2 | 待开发 | 产线软件 |

---

## 8. 非功能需求

| 类别 | 要求 |
| --- | --- |
| 时延 | 单轮上报（D + C）总耗时 ≤ 3 s（不含重试），不得影响下一台产品扫码节拍 |
| 可用性 | MES 不可用不得阻断本地测试（接口 E 按配置可阻断）；本地结论必须能独立产出 |
| 数据完整性 | 上报与报告一一对应，可凭 `productSn + stationId + detTime` 定位；任何失败均有本地留痕 |
| 一致性 | 同一 SN 的 `stationId`、`lineId` 在 C / D / E 三个接口中**类型与取值必须一致**（统一为数字） |
| 安全 | 生产环境 HTTPS；密钥不落明文日志；报告访问需登录态；日志不外传 |
| 时区 / 时间 | 统一 `Asia/Shanghai`，格式 `YYYY-MM-DD HH:MM:SS`，不带时区后缀 |
| 编码 | 全部 UTF-8，中文不转义 |
| 可观测 | 每次上报在本地执行日志中记录：URL、报文摘要、HTTP 状态、耗时 |

---

## 9. 待确认问题清单（对接会议用）

| # | 问题 | 影响 | 建议 |
| --- | --- | --- | --- |
| 1 | 旧接口 A 是否确认下线？MES 侧是否已有依赖？ | 数据断链 | 确认无消费方后立即下线，不并行 |
| 2 | 接口 C 字段由下划线改驼峰，MES 侧表结构是否需同步调整？ | 迁移返工 | 一次改到位，不做双字段兼容 |
| 3 | 批次号是否允许字母（如 `A-20260814`）？ | 当前上报为 0 | MES 放宽字段类型，或产线改用数字批次 |
| 4 | 幂等键 `productSn + stationId + detTime` 是否可接受？ | 良率虚高 | 接受；重复提交返回 `duplicated=true` |
| 5 | 接口 E 路径、鉴权、字段是否按 6.3/6.4 落地？ | 需求二无法开发 | 一周内出接口文档 |
| 6 | 「其他数据」是否包含图片与返修记录？ | 数据量、存储 | 一期只做标定参数与测量明细 |
| 7 | `testRecords` 是否需要分页/截断？ | 扫码节拍 | 默认最近 200 条 + `truncated` 标记 |
| 8 | 跳站规则由 MES 判定还是产线判定？ | 逻辑归属 | MES 返回 `thisStationTested`/`currentProcess` + 原因码，产线只执行 |
| 9 | MES 不可达时是否允许放行测试？ | 停线风险 | 默认阻断，可配置放行并标记 |
| 10 | 报告独立空间位置、命名、保留期？ | 归档规范 | 按 5.4 执行 |
| 11 | 报告 URL 是否需鉴权访问？产线端是否需回读？ | 权限模型 | 产线只写；人工检索走 MES 页面 |
| 12 | 日志不再外传，MES 侧是否接受？失败追溯是否够用？ | 追溯能力 | 报告内必须含失败 `detail`；必要时内嵌截图 |
| 13 | 报告内含 data URI 截图后单文件可能到 500 KB，是否超限？ | 上传耗时 | 上限设 5 MB，无需压缩 |
| 14 | 是否需要上报软件版本、工装编号、操作员工号？ | 追溯完整性 | `softwareVersion` 已纳入；工装与工号建议二期 |

---

## 10. 附录

### 10.1 代码改造清单（产线软件侧）

| 编号 | 对象 | 改造内容 |
| --- | --- | --- |
| M-1 | `app/core/report.py::send_json_cases()`（L737） | 改为纯 JSON POST；字段改驼峰；并入 `records[]`；删除 `log_file` 逻辑 |
| M-2 | `app/core/report.py::_send_json()`（L867） | 删除 `files=` 表单封装，改 `json=payload` |
| M-3 | `app/core/report.py::send_remote_report()`（L1033） | 与 M-1 合并为唯一函数，删除旧的汇总报文 |
| M-4 | `app/core/report.py::upload_reports()`（L1062） | 删除 `log` 字段；补 5 个元信息字段；返回并解析 `reportUrl` |
| M-5 | `app/core/report.py::save_pending_data()` / `engine._retry_pending_uploads` | 待传队列扩展支持报告文件 |
| M-6 | `app/core/engine.py::_do_report_impl()`（L1326） | 调整为 D → C 顺序；`reportUrl` 传入 C；删除原 A 调用分支 |
| M-7 | `app/core/plan_model.py`（L107-136） | 删除 `storage_mode`、`remote_storage_content`；`remote_storage_*` 语义改为「报告上传」 |
| M-8 | `app/ui/plan_settings.py` | 删除「测试结果上报（JSON）」独立分组，与「远程接口配置」合并；补报告上传 3 个控件；移除日志上传选项 |
| M-9 | `app/core/settings_manager.py` | `report_retention_days` 默认 1 → 30，并加磁盘阈值校验 |
| M-10 | `scripts/scan_sn.py::check_sn_in_database()`（L411） | 按接口 E 重写，去掉硬编码 URL |
| M-11 | `app/core/engine.py` 扫码前置 | 接入接口 E，实现查重/跳站/参数继承，新增配置项与降级策略 |
| M-12 | `scripts/cloud_driver.py` | 同步改造为纯 JSON 上报，`STATION_ID`/`DEVICE_ID` 由配置注入，不再写死 |

### 10.2 代码位置索引（现状核对用）

| 功能 | 文件 | 关键函数/位置 |
| --- | --- | --- |
| 逐用例明细构造（迁入 C） | `app/core/report.py` | `_build_record()`（L449）、`_build_standard()`（L515）、`_build_actual_input()`（L563） |
| 原 JSON 上报（待改造） | `app/core/report.py` | `send_json_cases()`（L737）、`_send_json()`（L867） |
| 原 MES 汇总（待合并） | `app/core/report.py` | `send_remote_report()`（L1033） |
| 报告上传 | `app/core/report.py` | `upload_reports()`（L1062） |
| 失败暂存/续传 | `app/core/report.py`、`app/core/engine.py` | `save_pending_data()`、`cleanup_old_pending()`、`_do_report_impl()`（L1326） |
| 认证 | `app/core/report.py` | `basic_auth()`（L583）、`login_token()`（L595） |
| 配置项定义 | `app/core/plan_model.py` | `TestPlan.settings`（L107-136） |
| 配置界面 | `app/ui/plan_settings.py` | 「远程接口配置」「测试结果上报（JSON）」「服务器连接认证」「Token 认证」 |
| 工位/产线设置 | `app/ui/plan_settings.py`、`app/core/interface_options.py` | 计划设置中的产线ID / 工位ID / 产品系列ID 下拉（选项在 `config/interface_options.yaml`） |
| 查重/跳站占位 | `scripts/scan_sn.py` | `check_sn_in_database()`（L411，硬编码 URL，未接入） |

### 10.3 与《服务器对接接口文档》的关系

`docs/服务器对接接口文档.md`（V1.3）定义的是**改造前**的四接口方案（A/B/C/D）。
本文 V1.1 之后：

| 旧接口 | 处置 |
| --- | --- |
| 接口一（逐用例 JSON，`det_data` 表单） | **删除**，能力并入本文接口 C |
| 接口二（HTML 报告 + 日志上传） | 改造为本文接口 D（删除日志、补元信息） |
| 接口三（日志单独上传） | **取消**，日志仅本地留存 |
| 接口四（MES 汇总） | 并入本文接口 C |
| 新增 | 本文接口 E（按 SN 查询） |

建议在旧文档首页加注「已被《MES对接需求文档 V1.1》替代」，避免两份文档同时被引用。
