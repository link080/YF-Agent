# 独立酒店查价工作台

工作台独立运行，可从文字、表单或截图提取订房条件，查询华住会门店的实时报价。

支持在输入框旁点击“上传截图”，或直接 Ctrl+V 粘贴截图。复用自动客服的 `customer/screenshots.py` 本地 RapidOCR 识别及字段提取逻辑，自动填入酒店、房型、入住和离店日期；核对后点“提交查询”。支持 PNG、JPG、WebP，最大 8 MB、1600 万像素。多个候选或识别不清的字段会留空供补充，截图中的价格不作为实时查询结果。识别过程不保存截图，不发送到模型接口，也不会覆盖识别期间正在编辑的新条件；需要时可点按钮手动应用结果。

## Windows 快速启动

双击根目录的 `启动酒店查价.bat`。首次会安装独立虚拟环境和 Chromium，完成后自动打开 [本地查价页面](http://127.0.0.1:8081)。手动启动时，在项目根目录执行以下命令。

```powershell
python -m venv .venv-hotel
.\.venv-hotel\Scripts\python.exe -m pip install -r requirements-hotel.txt
$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\.hotel-browsers"
.\.venv-hotel\Scripts\python.exe -m playwright install chromium
.\.venv-hotel\Scripts\python.exe hotel_price_app.py --open-browser
```

截图 OCR 要求 Python 3.10–3.12。启动脚本优先复用项目中已安装全部依赖的 `.venv` 客服环境，否则使用 `.venv-hotel`；手动创建环境时请选受支持的 Python 版本。端口可用 `--port 8085` 修改。只监听 `127.0.0.1`。依赖使用 `requirements-hotel.txt`，不需要安装主项目的 Torch、FAISS 和 LangGraph，不需要闲鱼 Cookie。

## 并行查询与条件修改

可以输入“帮我查全季上海虹桥机场酒店，高级大床房，明天入住，住一晚”。每次提交立即生成一张独立查询卡片，输入框与右侧条件表单始终可用，可以连续提交下一家。桌面宽度足够时卡片并排展示，窄屏自动换行；卡片固定按提交顺序排列，每条完成后独立显示结果，不会等待前一条结束。

默认用 3 个线程同时查询（包括条件解析与官网抓价），其余自动排队，最多接受 50 条未完成任务；超出时当前卡片会明确提示，可稍后重新查询。可在 `.env` 配置 `HOTEL_QUERY_WORKERS=5` 调整并发数，支持 1–8，修改后重启服务生效。每条任务拥有独立的条件快照；较早的结果返回时不会覆盖用户正在编辑的新条件；Excel 保存使用同一写入锁，避免并发覆盖。

信息不完整或需要修改时，点击对应卡片的“补充此查询”或“基于此查询修改”，再输入“改成双床房”“改到下周五入住”“住两晚”；门店匹配不唯一时，直接在该卡片中选择酒店。点击“开始新的查询”仅清空输入条件，保留已提交的卡片和后台任务。仅提供入住日期时默认住一晚，并在结果中注明。改入住日期时沿用此前住宿晚数。

## 门店目录与更新

查询范围为 `data/hotels.xlsx` 中的华住会门店，目前随项目提供 9,999 条记录。每次查价重新访问华住会详情页，复用 `utils/hotel_tools.py` 的 Playwright 抓取和 `data/hotel_prices.xlsx` 保存逻辑；旧 Excel 价格不会作为实时结果返回。房价按官网抓取的原文展示，不推算早餐、会员价、退款条件或多晚总价。页面未取得价格时会明确提示，不能仅凭抓取失败判断满房。

本地库未命中时，如果名称中有明确城市，会自动调用华住会官网的门店名称检索接口，核对品牌和城市后补录真实门店 ID 到 `data/hotel_lookup_cache.json`，以后直接复用。括号式门店名与官网标准名称按同一规则匹配；多个候选仍由用户选择，不能用同地名的其他品牌替代。官网检索返回的参考价不参与实时报价，最终仍按所选门店 ID、入住和离店日期抓价。官网检索不可用与本地缺失会分别说明。

可主动批量补录华住会官网门店。命令在项目根目录运行，使用已装有项目依赖的 Python 环境。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m hotel_price.sync_catalog --city 长春 --city 上海 --brand 桔子 --max-requests 4
.\.venv\Scripts\python.exe -X utf8 -m hotel_price.sync_catalog --all --max-requests 10 --interval 10
```

补录程序一次只发一个请求，至少间隔 8 秒，每次默认最多 10 次。遇到官网拒绝、限流或响应异常时结束本批，按响应中的 `Retry-After` 或本地冷却时间暂停。已成功的查询保留进度，七天内跳过，重复运行优先处理从未扫描的城市。可用 `--dry-run` 只预览数量，此时仍记录请求节奏，酒店记录和完成进度不写入。

官网返回的正式酒店 ID 按城市核对并去重，补录到 `data/hotel_catalog.db`，下次查价或客服匹配时自动加载。官网搜索结果的数量有上限，也未提供开业年份筛选。可用 `--brand` 补查指定品牌，分批扩大覆盖。

可选沿用根目录 `.env` 的 `API_KEY`、`MODEL_BASE_URL`、`MODEL_NAME`，使用项目原有的兼容模型接口抽取自然语言条件；只向模型发送本条查询文字。没有配置或接口失败时使用本地规则，支持常见的酒店名、房型、数字日期、今天/明天/后天、周几和晚数；规则不能识别的复杂描述可以通过条件表单补充。报价始终来自抓取工具，模型只解析条件。

## 代码与接口

```text
hotel_price_app.py                 独立启动入口，读取原项目 .env
hotel_price/
  server.py                        Flask 页面、任务提交和结果轮询接口
  jobs.py                          有界线程池、排队与每条任务的结果存储
  parser.py                        规则 / 可选模型抽取，复用现有日期引擎
  service.py                       条件校验、酒店消歧、房型筛选、调用共享工具
  templates/index.html             对话工作台
  static/app.css, app.js            响应式样式与交互
utils/hotel_tools.py               原有酒店库、官网抓价与 Excel 保存
models/RAG Entity Extraction/
  date_parser.py                   原有轻量日期规则（不加载本地模型）
tests/test_hotel_price.py           独立业务和接口测试
```

页面通过 `POST /api/jobs` 提交查询，立即返回 HTTP 202 和任务 `id`；通过 `GET /api/jobs?ids=<id1>,<id2>` 批量轮询（每次最多 50 个 ID）。任务状态为 `queued`、`running`、`completed`、`failed`；完成后 `response` 内含原有的 `status`、`reply`、`state` 和 `candidates` / `result`。任务结果在服务内存中保留最多 1 小时、约 200 条记录，过期或服务重启后查询返回 `expired`，页面提示重新查询。页面卡片和草稿在刷新后重置，已写入 Excel 的查价记录保留。

兼容保留同步接口 `POST /api/query`，接收 `message`、上一轮响应的 `state`、可选的 `fields`（hotel_name、room_type、check_in、check_out）及 `selected_hotel_id`；返回 `status`、`reply`、`state`，以及待选 `candidates` 或实时报价 `result`。业务状态包含 `needs_input`、`select_hotel`、`not_found`、`success`、`unavailable`、`error`。

## 验证查价逻辑

```powershell
.\.venv-hotel\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_hotel_price.py" -v
```

测试使用模拟官网响应验证业务边界；实际取价仍需要可访问华住会官网和可用的 Chromium。抓取不依赖整页 `domcontentloaded` / `networkidle` 事件，而是等待实际房型与价格出现；导航等待超时后仍会检查已加载的数据，未取得报价时换新页面重试一次。抓取阶段设有 95 秒超时，最终失败时尽可能将截图保存到 `data/hotel_debug/`，便于排查网络或页面问题。页面结构变化或站点访问限制仍可能导致查询失败。更新代码后需重启查价服务才能生效。
