# YF-Agent · 闲鱼酒店客服

YF-Agent 处理酒店询价、预订、议价和常规咨询。买家可以分多条消息补充入住日期、房型和人数，也可以发订房截图。客服核对条件后查询房价，买家修改条件时重新核价，最终确认后转交人工下单。

[独立查价指南](docs/hotel-price.md) · [客服运行说明](docs/customer-runtime.md) · [本地 Qwen 训练与评测](docs/local-qwen.md) · [GPU 环境](docs/gpu-environment.md)

本分支提供闲鱼客服和独立查价工作台。Redis 会话恢复与候选酒店检索演示见 [main 分支](https://github.com/link080/YF-Agent/tree/main#readme)。

```powershell
git clone --branch codex/yellowfish-agent --single-branch https://github.com/link080/YF-Agent.git YF-Agent-local
cd YF-Agent-local
```

## 先试一次查价

在 Windows 上准备 Python 3.11，双击 [启动酒店查价.bat](启动酒店查价.bat)。首次运行会检查 Python 依赖并安装 Chromium，随后打开 [本地查价工作台](http://127.0.0.1:8081)。独立查价可直接使用本地规则解析条件，无需闲鱼账号或模型权重。

1. 输入「帮我查全季上海虹桥机场酒店，高级大床房，明天入住，住一晚」，或按 Ctrl+V 粘贴订房截图。
2. 核对门店、房型与日期后提交。遇到同名门店时，在查询卡片中选择具体分店。
3. 选择「基于此查询修改」，输入「换成双床房，住两晚」。每次查询独立显示进度和结果。

工作台从本地目录中匹配门店，再通过 Playwright 访问华住会详情页。实时查价需要网络，结果取决于官网当时可见的房型与价格。截图只用于提取查询条件。

<details>
<summary>查看查价工作台截图</summary>

![同时提交多组订房条件并分别查看进度](images/hotel-price-batch-preview.png)

</details>

## 运行客服

使用 Windows PowerShell 在项目根目录安装客服依赖。需要本地 Qwen 时，按 [GPU 环境说明](docs/gpu-environment.md) 创建带 CUDA 的环境。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

客服用 BGE-M3 做首轮意图分类。按 [模型配置](models/config.py) 准备 BGE-M3 基座，并将训练好的分类器权重放在 `models/output/train_model/intent_model/pytorch_model.bin`。基座路径需与该目录内的 `intent_config.json` 一致。仓库不随附模型权重和本地适配器。

| 场景 | Windows 入口 | 使用条件 |
| --- | --- | --- |
| 网页模拟 | [启动闲鱼客服测试.bat](启动闲鱼客服测试.bat) | 访问 [模拟聊天](http://127.0.0.1:8083/simulation)，可调用在线模型和实时查价服务 |
| 本地 Qwen 模拟 | [启动本地Qwen客服测试.bat](启动本地Qwen客服测试.bat) | 访问 [本地模型模拟页](http://127.0.0.1:8084/simulation)，另需 Qwen2.5-1.5B-Instruct 基座、LoRA 适配器与 NVIDIA GPU |
| 正式客服 | [启动闲鱼客服正式.bat](启动闲鱼客服正式.bat) | 连接闲鱼并自动回复真实买家，可在 [管理看板](http://127.0.0.1:8080/dashboard) 接管会话 |
| 微信监听管理 | [启动微信监听管理.bat](启动微信监听管理.bat) | 独立运行，需安装 [管理台依赖](requirements-wx-manager.txt) 并准备本机的 `wx.ipynb` |

在线模型模式从根目录 `.env` 读取 `API_KEY`、`MODEL_BASE_URL` 和 `MODEL_NAME`。正式接入闲鱼还需 `COOKIES_STR`。两个模拟入口都与闲鱼隔离，但查价仍可能访问酒店官网。**[启动后台.bat](启动后台.bat) 在配置保存或跳过后会进入正式客服。**

## 一次订房咨询如何处理

| 步骤 | 处理逻辑 | 代码 |
| --- | --- | --- |
| 接收消息 | 按会话合并连续文字和图片，优先处理取消与转人工请求 | [消息队列](customer/runtime.py) |
| 识别需求 | LangGraph 根据当前状态路由，结合 BGE-M3、规则与模型识别意图。RapidOCR 在本机提取截图字段 | [对话图](xianyu_graph.py) · [截图识别](customer/screenshots.py) |
| 更新条件 | 只合并本轮新增或修改的字段，条件不足时补问。换店、改期或换房型后重新核价 | [预订状态](customer/booking.py) |
| 查询与回复 | 校验门店、日期和房型，按工具返回值计算报价。模型负责组织措辞，校验失败时使用备用文案 | [房价计算](customer/rates.py) · [回复校验](customer/replies.py) |
| 确认与接管 | 在有效报价下完成最终核对，收到明确的下单口令后转人工。后台可查看会话、节点耗时与回退原因 | [管理看板](admin/server.py) · [检查点](customer/checkpoints.py) |

## Qwen 离线实验

两组实验使用 Qwen2.5-1.5B-Instruct，训练方式和评测目标不同。

| 实验 | 训练方式 | 开发集结果 |
| --- | --- | --- |
| [意图分类头](models/intent_probe.py) | 冻结基座，用隐藏向量训练逻辑回归分类头，训练样本从 320 条增加到 1,915 条 | 同一组 [48 条用例](models/intent_cases.json) 上，准确率从 79.2% 升至 83.3%，Macro-F1 从 0.794 升至 0.832 |
| [QLoRA 监督微调](models/yf_train.py) | 使用 2,734 条训练样本学习意图识别、订房字段提取和客服回复 | 同一量化基座启用 v2 适配器后，40 条字段用例中整组匹配由 3 条增至 36 条，字段微平均 F1 从 0.393 升至 0.970 |

v2 训练数据含 2,674 个不同输入和 60 条重复加权样本，其中 126 条来自 CrossWOZ 的单酒店询价轮次。完整复现实验需另备 CrossWOZ 处理数据。评测使用项目自建离线用例，线上表现仍需独立验证。详见 [数据构建](models/yf_data.py)、[评测脚本](models/yf_eval.py) 和 [实验记录](docs/local-qwen.md)。

## 测试

安装客服依赖后，双击 [运行自动化测试.bat](运行自动化测试.bat)，或在根目录执行以下命令。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

自动化测试覆盖跨轮查价、截图字段提取、消息合并、人工接管和管理后台。需要验证本地适配器时，按 [复现步骤](docs/local-qwen.md#复现) 运行独立评测与对话回放。

## 许可

[GNU GPL v3](LICENSE)
