# Nanobot 智能决策工作台

基于 **HKUDS/nanobot (`nanobot-ai` Python SDK)** 打造的轻量级智能决策工作台，底层默认集成 **Antigravity CLI (`agy.EXE` / `-gy`)**，默认模型为 **`gemini-4-neon-high`（Gemini 4 Neon High）**。

## 核心能力
1. **底层 Agent：Nanobot + Antigravity CLI (`-gy`)**
   - `antigravity_provider.py` 将本机 `agy.EXE` 封装为标准 `nanobot.providers.base.LLMProvider`，直接注入 Nanobot `AgentLoop`。
   - 默认启用 `gemini-4-neon-high`（并支持在网页右上角一键切换 `agy models` 中的任意模型，如 `gemini-4-neon-xhigh`、`claude-opus-5-5-high` 等，或切换至 DeepSeek / OpenAI / OpenRouter / 通义千问 / Ollama）。
   - 启动支持命令行参数：`.venv\Scripts\python.exe app.py -gy --model gemini-4-neon-high`。
2. **注册到 Nanobot `ToolRegistry` 的 3 个专业决策工具**
   - `weighted_decision_matrix`：多维度加权评分矩阵引擎
   - `risk_roi_evaluator`：收益 / 成本 / 风险 / 可逆性 ROI 评估器
   - `save_decision_record`：决策自动归档至 `workspace/decisions.jsonl`

## 启动方式
双击目录中的 `start.bat`，或运行：
```bash
cd C:\Users\admin\Desktop\nanobot-decision-workbench
.venv\Scripts\python.exe app.py -gy --model gemini-4-neon-high
```
然后访问 `http://127.0.0.1:8765`。
