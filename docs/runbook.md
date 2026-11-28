# 外语指路牌改版业务办理服务运行手册

本服务接收市民纠错与巡查记录，由名称主管核准术语、译审人员批准牌面、承制商回报制作、
安装人员与现场确认人登记实物动作、枢纽值班人确认导向链对外启用。审批、制作、实物在位、
对外启用四类状态分别保存，互不相同步覆盖。

纯 Python 3.11 标准库实现，无第三方依赖。所有数据为本地合成演练数据。

## 启动

```sh
# 印厂协作方协议回放（可选，但走印厂流水的检查需要）
python3 partner/server.py --port 8765 --state partner-state.sqlite3

# 业务办理服务
python3 service/app.py --port 8770 --db signrev.sqlite3 --partner http://127.0.0.1:8765
```

启动后输出实际端口；`GET /health` 查活。`--partner` 不配时印厂相关接口不可用，
承制商可改用人工事实回报（`production_ref`）。状态文件保留全部记录，重启后续办；
换全新文件即开始独立演练。业务数据与协议回放数据分别保管。

## 角色

| 身份 | 角色 | 职责 |
| --- | --- | --- |
| 市民/巡查员 | `reporter` | 提交纠错与巡查记录（不直接改官方名称） |
| 名称主管 | `term-authority` | 核准、改版、撤回适用范围内的规范名称 |
| 译审人员 | `translation-review` | 登记牌面、批准具体牌面文字+图形摘要+术语依据 |
| 承制商 | `printer` | 批次接单、开印、交付、退件、撤回、报废、改制 |
| 安装人员 | `installer` | 现场拆/装实物动作（施工人） |
| 现场确认人 | `site-review` | 确认实物动作、登记现存实物 |
| 枢纽值班人 | `duty-officer` | 派工单、核实接收、评估并启用导向链 |
| 财务 | `finance` | 确认处置事项及处置费用 |

先登记身份：`POST /api/principals {"id":"duty-A","role":"duty-officer"}`。

## 办理流程与接口

所有接口收发 JSON，错误返回 `{"error": "..."}` 及相应 HTTP 状态。

### 1. 纠错与巡查（任何人都能报，报了不改名）

```
POST /api/reports {"actor":"citizen-A","kind":"citizen_correction","position":"place-A","text":"建议改为 Eastern Terminal"}
POST /api/reports {"actor":"patrol-A","kind":"patrol","position":"place-B","text":"J2 出口仍是旧译名"}
GET  /api/reports?status=open
```

### 2. 术语核准与改版（名称主管）

术语由 `destination`+`language`+`context` 三元组限定适用范围，同一范围同一时刻只有一个现行版本。

```
POST /api/terms {"actor":"naming-A","destination":"terminal-east","language":"en",
                 "context":"wayfinding","text":"Eastern Terminal"}
POST /api/terms/withdraw {"actor":"naming-A","term_id":"term-A1"}
GET  /api/terms?destination=terminal-east&status=active
```

改版（即提交同范围新文本）会自动撤回上一版，并在响应 `impact` 中给出：

- `invalidated_approvals`：引用了旧词的批准（未用该词的牌面不一并作废）；
- `needs_reconfirm_faces`：需译审按现行术语重新确认的牌面；
- `withdrawn_items`：尚未开印、随之撤回的制作单块；
- `produced_disposals`：已开印或已交付的实物处置事项（含责任方与费用）；
- `broken_routes`：因此断路的已启用导向链。

### 3. 牌面与译审批准

```
POST /api/faces {"actor":"translator-A","position":"place-A","language":"en",
                 "text":"Eastern Terminal","graphic_digest":"<64位摘要>","arrow":"right",
                 "term_ids":["term-A2"]}
POST /api/faces/{id}/approve {"actor":"translator-A","text":"...","graphic_digest":"...",
                              "term_ids":["term-A2"]}
GET  /api/faces/{id}        # 含状态、批准、制作、实物与下一步办理人
```

批准绑定具体牌面的文字、图形文件摘要和术语依据，三者不符即拒绝。术语改版后，
待重确认的牌面可在批准时改用现行术语重新确认。箭头方向不同即另一块牌，
批准不能跨牌面搬用（制作批次会校验批准与牌面一一对应）。

### 4. 制作批次（承制商）

```
POST /api/batches {"actor":"printer-A","items":[{"face_id":"...","approval_id":"...",
                   "physical_id":"board-B-new","fee_fen":5000}]}
POST /api/items/{id}/accept        # 接单
POST /api/items/{id}/print         # 开印：{"via":"partner","command_id":"print-new"}
                                   #   或人工：{"production_ref":"PRESS-9"}
POST /api/items/{id}/reconcile     # 按原流水查明印厂观测
POST /api/items/{id}/cancel-print  # 请求印厂取消（已开印会被拒绝）
POST /api/items/{id}/deliver       # 交付（产生实物身份，状态 stored）
POST /api/items/{id}/receive       # 值班人/财务核实接收，确认实收费用
POST /api/items/{id}/withdraw      # 仅未开印可撤回
POST /api/items/{id}/reject        # 仅未开印可退件
POST /api/items/{id}/scrap|rework  # 已开印只能报废/改制，形成处置事项
```

要点：

- 印厂返回 504 或连接超时时，单块记为 `print_unknown`（结果不明），**不是**未开印；
  只能 `reconcile` 按原 `print_command_id` 查明，重发开印沿用同一流水，不会多印。
- 术语在开印后被撤回：批准失效，未开印单块自动撤回，已开印/已交付的形成
  `invalid_produced` 处置事项，责任方为承制商，费用走处置确认。
- 批准失效的单块不能开印、不能进入正常接收结算。

### 5. 实物与现场动作（施工人+确认人，幂等）

```
POST /api/physicals {"actor":"site-A","id":"board-old-1","kind":"old",
                     "position":"place-A","digest":"...","text":"East Terminal"}
POST /api/work-orders {"actor":"duty-A","physical_id":"board-A-new",
                       "approval_id":"apv-...","installer":"installer-A",
                       "expires_at":"2027-01-01T00:00:00+08:00"}
POST /api/field-actions {"actor":"installer-A","confirmer":"site-A",
                         "kind":"install_new","physical_id":"board-A-new",
                         "work_order_id":"wo-...","idempotency_key":"K-A1",
                         "fee_fen":800,"photo_digest":"..."}
```

- `kind` 为 `remove` / `install_temp` / `install_new`；每次动作都要施工人与
  不同的现场确认人。`photo_digest` 只是核对实物的凭据，与登记摘要不符即拒绝。
- `idempotency_key` 去重：同一实物的重复回报只认第一次，不重复计制作/安装费用。
- 工单过期或批准失效时仍登记"确已装上"的事实，实物记为
  `installed_pending_disposal` 并形成待处置事项，不计入导向链可用性。
- 已拆实物保持已拆；返工期间收到新更正不会把旧牌恢复成在位。

### 6. 导向链评估与启用（枢纽值班人）

```
POST /api/routes {"actor":"duty-A","id":"route-main","destination":"terminal-east",
                  "positions":["place-A","place-B"]}
GET  /api/routes/{id}                      # 逐路口连续性
POST /api/routes/{id}/enable {"actor":"duty-A"}
```

逐关键路口判定：同一版目的地称呼的新牌在位，或经确认的临时指引实际在位，
才算衔接；旧牌、制作完成但未安装的牌都不算。任一关键路口断则不可启用。
紧急拆牌、术语改版、实物动作都会触发重新判定：断路的已启用链记为 `broken`，
独立的替代路径不受影响；恢复衔接后需值班人重新启用，不存在"全批完成"式的一步掩盖。

### 7. 处置与费用（财务）

```
GET  /api/disposals?status=open
POST /api/disposals/{id}/confirm {"actor":"finance-A"}
GET  /api/fees/settlement?settlement=enablement   # 正常启用结算
GET  /api/fees/settlement?settlement=disposal     # 处置结算
```

费用单位为分。正常启用结算只含核实接收的制作与确认的安装；失效但已制作、
过期安装等费用必须经处置事项独立确认后进入处置结算，两套账不混。

### 8. 枢纽视图

```
GET /api/hubs/status
```

给出每条导向链当前状态与逐路口旅客实际可用的指引，以及未闭合的改版原因：
未处理纠错、待重确认牌面、未闭合处置、印厂流水不明单块、断路导向链。

## 可复现检查

```sh
python3 checks/check_flow.py        # 端到端场景，47 项断言
python3 -m unittest discover -s tests -v
```

检查使用临时状态文件，不影响正式数据；覆盖：报错不改名、摘要不符拒批、
批准不能搬牌、印厂超时查明、开印后撤词的处置、过期工单、幂等回报、
紧急拆牌重判、替代路径独立、费用分账、重启续办。
