# Sales Outreach Copilot (v2.1)

可直接开发使用的 CLI + Web 智能体产品（v2.1）：
- 导入线索
- 自动规划外联策略
- 生成个性化外联文案（支持 A/B 实验）
- 安全校验
- 导出结果
- 用量统计与分层套餐限制（free/pro/scale）
- 回复导入、意图识别与统计
- Stripe webhook（验签、幂等、账户套餐同步）
- FastAPI Web MVP（复用 service 层）

## 1. 环境要求
- Python 3.9+
- 建议使用虚拟环境

## 2. 安装
在项目目录执行：

```bash
python3 -m pip install pydantic-settings openai typer python-dotenv fastapi uvicorn python-multipart stripe pytest respx httpx
```

## 3. 配置
复制 `.env.example` 为 `.env` 后按需修改：

```env
API_KEY=your_api_key
API_BASE=https://resonance.fun/v1
MODEL=gpt-5.2
APP_ENV=development
AGENT_DB_PATH=./data/agent.db
BILLING_PROVIDER=noop
DEFAULT_ACCOUNT_NAME=default
PLAN_FREE_LEAD_LIMIT=50
PLAN_PRO_LEAD_LIMIT=500
PLAN_SCALE_LEAD_LIMIT=5000
STRIPE_API_KEY=
STRIPE_WEBHOOK_SECRET=
STRIPE_PRICE_ID_PRO=
STRIPE_PRICE_ID_SCALE=
```

> 当前实现遵循你指定的大模型配置默认值：
> - `api_key = os.getenv("API_KEY", "sk-HZNsBMfmhaVLQCqkV7beAcZXfrk9167c33rcz3KZdcUCETA6")`
> - `api_base = os.getenv("API_BASE", "https://resonance.fun/v1")`
> - `default_model = "gpt-5.2"`

## 4. CLI 使用
运行时请设置 `PYTHONPATH=src`：

```bash
PYTHONPATH=src python3 -m agent_app.cli init
PYTHONPATH=src python3 -m agent_app.cli account-create team_a --plan-tier pro
PYTHONPATH=src python3 -m agent_app.cli account-list
PYTHONPATH=src python3 -m agent_app.cli import-leads sample_leads.csv
PYTHONPATH=src python3 -m agent_app.cli plan-campaign "April Outbound" "CRO audit for SaaS" --tone professional --goal "book discovery call" --account-id 1
PYTHONPATH=src python3 -m agent_app.cli generate-drafts 1 --mode review --account-id 1
PYTHONPATH=src python3 -m agent_app.cli review 1
PYTHONPATH=src python3 -m agent_app.cli export 1 --output-path ./output/drafts.csv
PYTHONPATH=src python3 -m agent_app.cli import-replies 1 ./sample_replies.csv
PYTHONPATH=src python3 -m agent_app.cli classify-replies 1 --model rules
PYTHONPATH=src python3 -m agent_app.cli reply-stats 1
PYTHONPATH=src python3 -m agent_app.cli stats --account-id 1
```

`import-replies` 需要 CSV 列：
- `lead_id`（必填）
- `draft_id`（可选）
- `reply_text`（必填）

## 5. Web 使用
启动 FastAPI Web：

```bash
PYTHONPATH=src python3 -m uvicorn agent_app.web_app:app --reload --port 8000
```

常用页面：
- `GET /`：Dashboard
- `GET /accounts`：账户管理
- `GET /leads/import`：导入线索
- `GET /campaigns`：活动创建/查看
- `GET /campaigns/{id}/drafts`：草稿与生成
- `GET /campaigns/{id}/reply-stats`：回复统计
- `GET /stats?account_id=...`：用量统计

Stripe webhook endpoint：
- `POST /webhooks/stripe`
- Header 必须包含 `Stripe-Signature`

## 6. 测试验收
执行：

```bash
PYTHONPATH=src python3 -m pytest tests
```

## 7. 项目结构
- `src/agent_app/config.py`：配置管理
- `src/agent_app/llm_client.py`：OpenAI 兼容客户端
- `src/agent_app/planner.py`：策略规划
- `src/agent_app/executor.py`：执行生成（含稳定 A/B 分流）
- `src/agent_app/personalizer.py`：个性化文案构造（variant A/B）
- `src/agent_app/safety.py`：注入与输出风控
- `src/agent_app/storage.py`：SQLite 持久化 + 迁移
- `src/agent_app/billing.py`：分层套餐计量
- `src/agent_app/billing_provider.py`：计费 provider 抽象
- `src/agent_app/reply_classifier.py`：回复意图识别
- `src/agent_app/services.py`：CLI/Web 共用业务编排层
- `src/agent_app/webhooks.py`：Stripe webhook 处理（验签+幂等+套餐同步）
- `src/agent_app/web_app.py`：FastAPI Web 入口
- `src/agent_app/cli.py`：命令入口
- `tests/`：unit/integration/e2e

## 7. 安全说明
- 禁止在生产环境使用默认 API_KEY（`init` 命令会拦截）。
- 所有线索字段作为不可信输入，执行 prompt-injection 规则检测。
- 草稿输出进行敏感词与风险标记校验。
