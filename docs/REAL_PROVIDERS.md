# 真实模型接入（当前卡点与解锁步骤）

> 本文件只记录**已跑过的事实**。未执行的部分明确标注"未验证"，不做推测。

## 1. 现状：协议层是真的，但还没有钥匙

| 检查项 | 结果 | 证据 |
|---|---|---|
| 本机是否装了本地模型 | 否 | 11434（Ollama）、1234（LM Studio）、8080 均连接失败 |
| 环境变量里是否有厂商 Key | 否 | 只有 `DOUBAO_OFFICE_CLI_TOKEN` / `DOUBAO_OFFICE_USER_ACCESS_TOKEN`（均为 724 字符内部令牌，前缀非 `sk-`/`ark-`，不是模型 API Key）；另有 OSS AK/SK |
| `api.openai.com` 是否可达 | 否 | 此前 curl 返回 000（连接未建立） |
| DeepSeek 端点是否可达 | **是** | `GET https://api.deepseek.com/v1/models` 用无效 key → HTTP 401 |
| 通义 DashScope 兼容端点 | **是** | `https://dashscope.aliyuncs.com/compatible-mode/v1/models` → HTTP 401 |
| 豆包方舟端点 | **是** | `https://ark.cn-beijing.volces.com/api/v3/models` → HTTP 401 |

401 的含义是**请求真的到了服务端**，只是钥匙不对。这三家在本机网络下都通，OpenAI 不通。

### 已做的真实验证（不是 mock）

通过 NEXUS 自己的配置接口加入 DeepSeek（假 key `sk-REPLACE_ME`），再调 `/api/providers/{id}/test`：

```
created: mp_d90fc51fa6ab47
key 掩码: sk-R********E_ME        ← Fernet 加密入库，明文不落盘、不回传
测试结果: {"ok": false, "error": "HTTP 401: ...Your api key: ****E_ME is invalid
          (request_id: e34f0e08-e20c-43ff-97b6-eff46225d2ac)...", "model": "deepseek-chat"}
```

这说明三件事：请求由网关真实构造并发出；服务端错误原文被如实回传；**失败时系统返回 `ok:false`，没有伪造一次成功调用**。

但**它没有产生任何模型输出**，所以"多厂商混编"仍然只能算"通道已验证、内容未验证"。这一条不能含糊。

## 2. 解锁需要什么（三种，任选其一）

### A. 两家 API Key（推荐，最接近产品真实形态）

- DeepSeek：platform.deepseek.com → API Keys → 新建。充 ¥10 足够跑几十次验收。
- 通义：阿里云百炼控制台 → API-KEY（新用户有免费额度）。
- 可选第三家：豆包方舟（`ARK_API_KEY`）。

拿到后本机执行（PowerShell，把 `sk-xxx` 换成真 key）：

```powershell
$h = @{ "Content-Type" = "application/json; charset=utf-8" }

# DeepSeek
Invoke-RestMethod http://127.0.0.1:8899/api/providers -Method Post -Headers $h -Body (@{
  name="DeepSeek"; kind="openai"; base_url="https://api.deepseek.com/v1"
  api_key="sk-xxx"; models=@{ "deepseek-chat"=@{ in=0.5; out=1.0 } }; enabled=$true
} | ConvertTo-Json -Depth 5)

# 通义（OpenAI 兼容模式）
Invoke-RestMethod http://127.0.0.1:8899/api/providers -Method Post -Headers $h -Body (@{
  name="Qwen"; kind="openai"; base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"
  api_key="sk-yyy"; models=@{ "qwen-plus"=@{ in=0.4; out=1.2 } }; enabled=$true
} | ConvertTo-Json -Depth 5)
```

价格单位是 **USD / 1M tokens**，上面是量级估值，按官网实际价改，否则预算闸门算不准（成本累加用的是这张表）。

### B. 本地 Ollama（0 成本，但只能验流程不能验能力）

装 Ollama 后 `ollama pull qwen2.5:7b`，再加一个 provider：`kind="openai"`、`base_url="http://127.0.0.1:11434/v1"`、`api_key="ollama"`。7B 模型在 16G 内存的本子上能做"能不能按 schema 输出"的验证，做不了"能不能互相审查出 P1 缺陷"的验证。

### C. 只给一家 Key + 保留 mock

半真半假，只能证明"单通道可跑"，证明不了混编。不建议，因为用户质疑的正是这一点。

## 3. 接上之后，什么才算"证明了多厂商"

只跑通一次不算。必须同时满足：

1. `audit` / `toolcalls` 里同一项目的调用，`model_provider_id` 至少出现 2 个不同值；
2. `usage` 里两条记录的单价不同，且 `spent_usd` 按各自单价累加（不是按同一个价）；
3. 返工判定由**不是写代码的那个角色**做出（dev 用 A 家，reviewer 用 B 家），且 FAIL 的 issues 能落到具体文件/命令证据；
4. 任一 provider 返回 401/超时时，项目进 `blocked` 并生成审批单，而不是"跳过后继续装作完成"；
5. 同一需求分别用"单 provider"与"混编"各跑一次，对比返工次数与最终测试退出码。

第 5 条是关键：**如果混编没有比单模型更少返工，那这个卖点就是假的**，得如实认。

## 4. 成本量级（按上面估值）

一次三任务的小项目（约 20 次调用、总计 ~1.2 万 tokens 输入 / 0.6 万输出）：

- 全 DeepSeek：约 $0.011
- 全 Qwen-plus：约 $0.012
- 混编：约 $0.012

也就是说**真实跑一次约 ¥0.08**。预算闸门的 0.002 上限会立刻触发中止——这是设计如此，不是 bug。

## 5. 明确未做的事

- 没有做过任何一次真实模型的项目级运行（缺 key）。
- 没有 provider 管理页面，只能走 API。
- 已知缺陷：`POST /api/providers` 的响应体字段不全（`GET /api/providers` 正常），前端若据此刷新会显示空名。列为 P1。
