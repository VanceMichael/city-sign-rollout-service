# 公共指路牌译名改版的制作与现场启用

牌面文件用摘要表示，无需图片识别。路径资料定义路口和实物位置，术语资料定义适用范围。

当前发布内容是合成资料、协作方协议回放工具和业务办理服务。

使用 Python 3.11，无需安装第三方包。领域字段及协作方约定见 [资料约定](docs/contracts.md)。`data/catalog.json` 保存原始记录和演练角色，`partner/commands.json` 保存外部已定义流水的观测片段。它们描述输入事实，不代表项目已对任何申请作出决定。

业务办理服务（`service/app.py`）接收市民纠错和巡查记录，由名称主管核准术语、译审批准牌面、承制商与安装人员回报制作和现场交付、枢纽值班人确认导向链对外启用。启动与办理流程见 [运行手册](docs/runbook.md)。

```sh
python3 service/app.py --port 8770 --db signrev.sqlite3 --partner http://127.0.0.1:8765
```

运行资料检查与业务端到端检查：

```sh
python3 -m unittest discover -s tests -v
python3 checks/check_flow.py
```

启动本地协作方：

```sh
python3 partner/server.py --port 8765 --state partner-state.sqlite3
```

启动后输出实际端口，`GET /health` 可查询存活。按 `docs/contracts.md` 发起协议请求及查询；重启使用同一状态文件会保留已受理流水。状态文件可在演练结束后另行留存，换全新文件可重新开始独立演练。业务数据和协议回放数据应分别保管。
