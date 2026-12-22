# YellowFish 本地 GPU 环境

项目在 Windows x64 上使用 Python 3.11 的独立环境 `.venv`。本机继承 Test311 的解释器，不共享其第三方包。请保留 Test311。系统默认 Python 仍可用于其他项目。

## 日常使用

双击根目录的 [启动后台.bat](../启动后台.bat) 会优先使用项目环境，找不到解释器时沿用 Test311。客服主图继续使用当前 BGE 分类器。启动脚本的选择不会改变已经运行的进程。

从项目根目录打开 PowerShell，使用完整解释器路径即可，无需修改系统 PATH 或执行策略。

```powershell
.\.venv\Scripts\python.exe -X utf8 models\check_gpu.py
.\.venv\Scripts\python.exe -X utf8 models\intent_probe.py bge --dynamic
.\.venv\Scripts\python.exe -X utf8 models\intent_probe.py qwen
```

第一条用本地 Qwen2.5-1.5B-Instruct 做 NF4 量化生成，再用单条合成输入分别跑一步 QLoRA 监督微调和 DPO。检查实际参数变化，不保存训练权重或上传数据。后两条是四分类离线评估，分别读取 BGE 权重和 Qwen 权重，需要本地已有的 sampled_labels.json。Qwen 评估中的特征提取在 GPU 上进行，逻辑回归在 CPU 上拟合。

执行训练前先退出其他占用显存的模型进程。8 GB 显存优先用 4-bit、微批 1 和短序列起步。验收时短样本的显存用量不能用于推断完整数据集的峰值。原有 `models/train_model.py` 做 BGE 全参数训练，会写回模型目录，不作为环境测试命令。

## 2026-12-13 验收记录

RTX 5070 Laptop（sm_120），PyTorch 2.10.0+cu128，Python 3.11.14。pip check 通过。离线导入了 17 个图节点、后台和工具，未连接线上客服。使用合成短样本验证 Qwen NF4 生成、SFT 和 DPO，两个训练步骤均检测到 LoRA 参数变化，PyTorch 峰值分配分别约 1.94 和 2.17 GiB。

同一批 48 条用例单次运行，时延含分词和分类，不含加载、训练和客服回复。

| 配置 | 答对 | GPU 中位耗时 | P95 |
|---|---:|---:|---:|
| BGE，当前单条接口 | 38/48 | 18.3 ms | 36.2 ms |
| BGE，动态填充 | 38/48 | 12.8 ms | 14.1 ms |
| Qwen2.5 FP16，分类头使用全部 1,915 条样本（加 --per-class 0） | 40/48 | 39.7 ms | 71.1 ms |

## 在新目录重建

需要可用的 NVIDIA 驱动和 uv。以下命令仅用于新环境。先安装 [PyTorch 官方 CUDA 12.8 版](https://pytorch.org/get-started/previous-versions/)，随后从 PyPI 补齐其余依赖。独立的 CUDA Toolkit 和 nvcc 不参与这些预编译包的运行。Windows 的 4-bit 训练使用 [bitsandbytes](https://huggingface.co/docs/bitsandbytes/en/installation)。

```powershell
uv venv --python 3.11 .venv
uv pip install --python .venv\Scripts\python.exe --no-deps --index-url https://download.pytorch.org/whl/cu128 torch==2.10.0+cu128
uv pip install --python .venv\Scripts\python.exe --index-url https://pypi.org/simple -r requirements-gpu.txt pip
uv pip check --python .venv\Scripts\python.exe
```

环境文件不包含模型和酒店网页浏览器。新电脑需要另备本地权重，若需要查价，可用该环境的 `python -m playwright install chromium`。训练用的本地 Qwen 目录为 `models/models--Qwen2.5-1.5B-Instruct/`。
