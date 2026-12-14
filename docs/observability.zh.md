# Observability(v1.1)

> English:[`observability.md`](observability.md).
>
> **這份文件是什麼**:v1.1 Prometheus metrics、OpenTelemetry tracing、
> 結構化 log 的**操作者面 enable + 參考手冊**。
>
> **這份文件不是**:架構深度解說(見
> [`tracing-architecture.md`](tracing-architecture.md));OTel vs
> Langfuse 選型 rational(見
> [`observability-tool-choice.md`](observability-tool-choice.md));
> 正式 contract spec(見 `openspec/specs/observability/spec.md`)。

## v1.1 提供什麼

三種訊號,全部**operator 端 opt-in**:

| Signal | Endpoint / 機制 | 預設 |
|---|---|---|
| **Prometheus metrics** | `GET /metrics`(永遠 on)| On,但沒 scraper 就沒人收 |
| **OpenTelemetry traces** | OTLP/gRPC 送到指定 collector | Off(`OTEL_ENABLED=0`)|
| **結構化 log** | `LOG_FORMAT=json` → NDJSON 到 stdout | Off(`text` = v1.0 一行格式)|

以下告訴你怎麼開起來、怎麼看。

---

## 路徑 A:Docker Compose 啟用

Compose 內建一整套 observability stack,在 `--profile observability`
guard 底下 —— 一個指令帶起 OTel Collector + Prometheus + Tempo +
Grafana,跟 app 同網路。

### 1. 起 stack

```
cd deploy/compose
docker compose --profile observability up -d
```

5 個 container 跑起來:`zashiki-warasi` + `otel-collector` +
`prometheus` + `tempo` + `grafana`。

### 2. 開 app 的 tracing

編輯 `.env`:

```
OTEL_ENABLED=1
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4317
```

重啟 app container:

```
docker compose up -d zashiki-warasi
```

之後每次 `POST /poll` 都會在 Tempo 產生完整 span tree。

### 3. 開 Grafana

- URL:<http://127.0.0.1:3000>(預設 loopback-only,想要對外請看
  compose README)
- Login:`admin` / `.env` 內的 `GRAFANA_ADMIN_PASSWORD`(對外前**先
  換掉 placeholder**)
- Dashboard:`Zashiki-warasi > Zashiki-warasi overview` 自動 import

### 4. 開 log aggregation(v1.2)

`.env` 設:

```
LOG_FORMAT=json
```

重啟 `zashiki-warasi`。Observability profile 的 `loki` + `alloy`
兩個 container(v1.2 起 bundle 進去)會把 app log 收進 Loki,Grafana
的 Loki datasource 預埋了 **derived field** —— 每行 log 的
`trace_id` 都變成可點的 **View trace in Tempo** 連結,一鍵從 log 跳
到對應的 span tree。

Retention 調整:`.env` 設 `LOKI_RETENTION_PERIOD`(預設 `7d`,接受
`h` / `d` / `w`)。

完整細節:[`deploy/compose/README.md`](../deploy/compose/README.md)
的 `Observability profile` 章節。

---

## 路徑 B:Kubernetes(kube-prometheus-stack)啟用

假設 cluster 已有 kube-prometheus-stack(或任何 Prometheus
Operator 部署)。**這個 chart 不部署** Prometheus / Grafana /
Alertmanager 本體 —— 只提供整合 manifest 塞進你既有的 stack。

### 1. 開 ServiceMonitor(metrics scrape)

```
helm upgrade zashiki ./deploy/helm/zashiki-warasi \
    --reuse-values \
    --set observability.serviceMonitor.enabled=true
```

若你的 Prometheus CR `serviceMonitorSelector` 要 label
(通常是 `release: kube-prometheus-stack`):

```
    --set observability.serviceMonitor.additionalLabels.release=kube-prometheus-stack
```

### 2. 開 dashboards

```
    --set observability.dashboards.enabled=true
```

kube-prom-stack 的 Grafana sidecar 抓貼 `grafana_dashboard: "1"`
label 的 ConfigMap,自動 import dashboard。

### 3. 開 alerts(建議收 24h metric 資料再開)

```
    --set observability.prometheusRule.enabled=true
```

單獨調某條 alert 不用碰 PromQL:

```
    --set observability.prometheusRule.alerts.tickErrorRateHigh.ratePerMinute=0.1 \
    --set observability.prometheusRule.alerts.tickConflictRateHigh.enabled=false
```

### 4. 開 tracing

Chart 不 ship trace backend。開 tracing = **裝 backend + app 上設兩個
env key**。

**推薦路徑 —— Tempo single-binary,不用 collector。** 單用戶 homelab
規模你幾乎不需要中間放 OTel Collector。Tempo 內建 OTLP receiver on
`:4317`,app 直接 push 過去。少一個 pod、少一份 config、少一個爆點。

在 kube-prom-stack 旁邊裝 Tempo:

```
helm upgrade --install tempo grafana/tempo \
    --namespace kube-prometheus-stack \
    --set tempo.storage.trace.backend=local \
    --set persistence.enabled=true \
    --set persistence.size=10Gi
```

在 kube-prom-stack Grafana 加一個 Tempo datasource。`grafana/tempo`
chart 的 query API 走 `3200`(不是 `3100`);最簡單:丟一個帶
`grafana_datasource=1` label 的 ConfigMap,讓 kube-prom-stack Grafana
sidecar 自動 import:

```
apiVersion: v1
kind: ConfigMap
metadata:
  name: tempo-datasource
  namespace: kube-prometheus-stack
  labels:
    grafana_datasource: "1"
data:
  tempo-datasource.yaml: |
    apiVersion: 1
    datasources:
      - name: Tempo
        type: tempo
        uid: tempo
        url: http://tempo.kube-prometheus-stack.svc:3200
        access: proxy
```

打開 app 端:

```
helm upgrade zashiki ./deploy/helm/zashiki-warasi \
    --reset-then-reuse-values \
    --set env.OTEL_ENABLED=1 \
    --set env.OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo.kube-prometheus-stack.svc:4317
```

(用 `--reset-then-reuse-values` 不是 `--reuse-values` —— 原因見
[v1.1 implementation notes](v1.1-implementation-notes.zh.md)。)

**什麼時候加 Collector 或更重的方案。** 這是**條件觸發**,不是同等重
量的菜單 —— 只有下列情境符合才用:

- **Standalone OTel Collector**(`open-telemetry/opentelemetry-collector`
  chart)—— 需要 fan-out span 到第二個 backend(例如同時 Tempo +
  Grafana Cloud);或需要 tail-based sampling;或需要 attribute
  redaction 而 app 不做。以上都沒有就不用裝。
- **Grafana Alloy**(DaemonSet)—— 你打算之後加 Loki 做 log
  aggregation。Alloy 一個 agent 同時處理 log + metric + trace,那時
  一次整合有意義。現在裝(還沒東西可整合)是早了 —— 留到 Loki 那個
  follow-up 再看。
- **Tempo Operator** —— 跑 multi-tenant Tempo,或後端 storage 是
  S3/GCS/Azure Blob 需要 operator 管 `TempoStack` CR。單用戶 homelab
  用這個過度殺。

**為何 compose 有 collector 但 k3s 不建議。** Compose 的觀察性 profile
(`--profile observability`)綁 `otel-collector → tempo → grafana` 是
**參考架構** —— 示範 prod-shape 流程(app → collector → backend)。那
是 demo,不是規範。**別**因為 compose 這樣所以在 k3s 也複製一份 collector。

完整細節:
[`deploy/helm/zashiki-warasi/README.md`](../deploy/helm/zashiki-warasi/README.md)
的 `Observability` 章節。

### 5. 開 log aggregation(v1.2)

跟 tracing(§4)同樣精神:chart 不 ship Loki/Alloy —— 你自己把它們
裝到 kube-prometheus-stack 旁邊,再把 app 的 `LOG_FORMAT` env 打開。

**推薦路徑 —— Loki single-binary + Alloy DaemonSet。**

```
helm upgrade --install loki grafana/loki \
    --namespace kube-prometheus-stack \
    --set deploymentMode=SingleBinary \
    --set loki.commonConfig.replication_factor=1 \
    --set loki.storage.type=filesystem \
    --set singleBinary.persistence.enabled=true \
    --set singleBinary.persistence.size=20Gi

helm upgrade --install alloy grafana/alloy \
    --namespace kube-prometheus-stack \
    --set alloy.configMap.content='...'   # 見下面 River snippet
```

Alloy DaemonSet 收 `/var/log/pods/*/*/*.log`(k8s CRI log 路徑),抽
pod / namespace / container label 出來,push 到
`http://loki:3100/loki/api/v1/push`。River 設定 snippet(貼進 values
override 或 ConfigMap):

```
discovery.kubernetes "pods" {
  role = "pod"
}

discovery.relabel "pods" {
  targets = discovery.kubernetes.pods.targets

  // v1.2 預設:只收 zashiki namespace。長期跑的 cluster-infra pod
  //(longhorn / cert-manager / kube-state-metrics 等)首次 import 時
  // 會送出幾週前的歷史 log,Loki 預設會拒 > 7d
  //(reject_old_samples_max_age=7d)。要全 cluster 收 log 就改 regex,
  // 例:"zashiki|kube-prometheus-stack"。
  rule {
    source_labels = ["__meta_kubernetes_namespace"]
    regex         = "zashiki"
    action        = "keep"
  }

  rule {
    source_labels = ["__meta_kubernetes_namespace"]
    target_label  = "namespace"
  }
  rule {
    source_labels = ["__meta_kubernetes_pod_name"]
    target_label  = "pod"
  }
  rule {
    source_labels = ["__meta_kubernetes_pod_container_name"]
    target_label  = "container"
  }
}

loki.source.kubernetes "pods" {
  targets    = discovery.relabel.pods.output
  forward_to = [loki.write.local.receiver]
}

loki.write "local" {
  endpoint {
    url = "http://loki.kube-prometheus-stack.svc:3100/loki/api/v1/push"
  }
}
```

**在 kube-prom-stack Grafana 用 UI 加 Loki datasource。** Sidecar 的
`provisioning/reload` API 在你這集群認證被 rate-limit 鎖住(見
`MEMORY.md` `kube-prom-stack-sidecar-auth-locked` —— provisioning
ConfigMap 不會自動生效)。UI 手動加是可靠路徑:

- Grafana → Connections → Data sources → Add data source → Loki
- URL:`http://loki.kube-prometheus-stack.svc:3100`
- **Derived fields**(拉到那節):
  - Name:`trace_id`
  - Regex:`"trace_id":\s*"([a-f0-9]{32})"`
  - Query URL:`${__value.raw}` *(字面上單 `$`,UI 不用像 provisioning YAML 那樣 escape)*
  - Internal link:**Tempo** datasource
  - URL Label:`View trace in Tempo`

**打開 app 的 JSON log。**

```
helm upgrade zashiki ./deploy/helm/zashiki-warasi \
    --reset-then-reuse-values \
    --set env.LOG_FORMAT=json
```

到 Grafana → Explore → Loki 查 `{namespace="zashiki"}`。log 行應該有
`trace_id` 連結,一點就跳對應的 Tempo trace。

**什麼時候要更重的方案。** 同 tracing 段(§4)的理由:推薦路徑就是最
貼合 homelab 規模的 —— 一份 Loki、一個 Alloy DaemonSet、非 multi-tenant、
非 S3。之後想合併 metric/trace shipping 也可,Grafana Alloy 本來就吃
得下三種訊號。

---

## Metric 契約

13 個 `zashiki_*` metric families + 標準 `process_*` / `python_gc_*`
(來自 `prometheus-client`)。名字 + label 就是**契約** —— 改名
或改 labelset 會破壞 dashboard + alert。權威表在
`openspec/specs/observability/spec.md`。

| Name | Type | Labels | 意義 |
|---|---|---|---|
| `zashiki_tick_duration_seconds` | Histogram | `outcome` (success\|error) | 一次 `/poll` handler 執行的 wall-clock |
| `zashiki_tick_messages_processed_total` | Counter | — | 累計處理的 Gmail messages |
| `zashiki_tick_conflicts_total` | Counter | — | 累計 409 `tick_in_flight` |
| `zashiki_tick_messages_skipped_total` | Counter | — | 累計因同一封信重複失敗（確定性錯誤）而跳過的 messages |
| `zashiki_tick_rebaseline_total` | Counter | — | 累計 Gmail history rebaseline |
| `zashiki_gmail_api_calls_total` | Counter | `operation` (history\|message_get\|attachment_get\|profile), `outcome` | Gmail API 呼叫數 |
| `zashiki_gmail_api_latency_seconds` | Histogram | `operation` | Gmail API 延遲 |
| `zashiki_gmail_body_decode_total` | Counter | `step` (utf8\|declared\|best_effort) | 信件內文解碼數,依成功的解碼步驟分。`best_effort` 代表有位元組被換成 `�`(同時有一筆 WARNING log 記錄字集);若持續出現就值得查 |
| `zashiki_llm_calls_total` | Counter | `node` (analyze\|expense_extract), `outcome` | LLM 呼叫數 |
| `zashiki_llm_latency_seconds` | Histogram | `node` | LLM 延遲 |
| `zashiki_telegram_send_total` | Counter | `outcome` | Telegram 送信次數 |
| `zashiki_oauth_refresh_total` | Counter | `outcome` | OAuth token refresh 次數 |
| `zashiki_oauth_token_expires_in_seconds` | Gauge | — | 快取的 OAuth token 距離 expiry 幾秒(負值 = 已過期)|
| `zashiki_healthz_status` | Gauge | — | 最近一次 `/healthz` 結果:1 = healthy、0 = unhealthy |
| `zashiki_traces_dropped_total` | Counter | `reason` (queue_full\|export_failed\|shutdown) | OTel BSP 送不出去的 span |

**沒有** generic `zashiki_http_requests_total` —— 設計決策 D16。
每個有診斷價值的 concern 都有專屬 metric;通用 HTTP counter 對這個
app 窄 HTTP 表面沒獨特資訊。

**Cardinality 護欄**:`message_id` / `email` / `user_id` /
`email_address` **禁止**當 metric label —— `_assert_no_forbidden_labels`
在宣告時就擋(見 `src/zashiki_warasi/observability/metrics.py`)。
這些 identifier 屬於 span attribute 或 log context field,不是
metric label。

---

## Span 結構

`POST /poll` 產生大約 **15-30 spans / tick**。契約 shape:

```
POST /poll                          [SERVER, 自動 — FastAPIInstrumentor]
└── zashiki.tick_once               [INTERNAL, 屬性從 TickResult 抽]
    ├── HTTP GET /gmail/.../profile [CLIENT, 自動 — httpx instrumentation]
    ├── HTTP GET /gmail/.../history [CLIENT, 自動]
    ├── HTTP GET /gmail/.../messages/... [CLIENT, 自動]
    ├── zashiki.node.analyze        [INTERNAL, zashiki.message_id 屬性]
    │   ├── zashiki.llm.chat        [INTERNAL, GenAI semconv 屬性]
    │   │   └── HTTP POST /v1/chat/completions [CLIENT, 自動]
    │   └── ... (psycopg 若 instrument 就有 DB span)
    ├── zashiki.node.expense_extract [INTERNAL]
    │   ├── zashiki.llm.chat
    │   │   └── HTTP POST /v1/chat/completions
    │   └── ...
    └── zashiki.notify.telegram     [INTERNAL, messaging.system=telegram]
        └── HTTP POST /bot.../sendMessage [CLIENT, 自動]
```

**409 conflict 短路**:advisory-lock 沒拿到時,`zashiki.tick_once`
**不會 open** —— 只有 SERVER span 存在,`http.status_code=409`。

**LangChain / LangGraph 內建 span 已關**(D23),`configure_tracing`
啟動時設 `LANGCHAIN_TRACING_V2=false` + `LANGSMITH_TRACING=false`,
避免 `langchain.chat_model` / `langgraph.node.*` 跟我們手埋的 span
重複。

**Cron 打的 `/poll` 沒 upstream traceparent**:每個 tick 是 root
trace。若未來 cron / scheduler 開始送 `traceparent` header,我們的
OTel instrumentation 會 honor 並自動掛到那條 trace 底下 —— 不用改
code。

完整屬性契約:
[`tracing-architecture.md`](tracing-architecture.md) `§3 Span 契約`。

---

## Telegram「Copy trace ID」按鈕(v1.3+)

每則 Telegram 通知只要是從有 active trace context 的地方發出來的,
都會附一個 inline **📋 Copy trace ID** 按鈕。點下去 → 32-hex 的
`trace_id` 就被複製到剪貼簿 → 貼到 Grafana → Tempo → **Search by
Trace ID** → 一次看到那個 alert 對應的完整 `POST /poll → tick_once
→ …` span tree。

沒有 active trace 就不顯示按鈕(訊息文字照發)—— bootstrap 通知、
`OTEL_ENABLED=0`、或沒裝 OTel SDK 都算。舊版 Telegram client(11.0
以下)會把按鈕標成「不支援」,但 alert 內文照送,bot 端不需要 fallback。

## JSON log 格式

用 `LOG_FORMAT=json` 開啟。每行一個 JSON object(NDJSON)。契約:

```json
{
  "timestamp": "2026-08-16T09:12:34.567Z",
  "level": "INFO",
  "logger": "zashiki_warasi.agents.email_agent",
  "message": "classified msg-42 as 消費支出",
  "request_id": "cron-2026-08-16-0912",
  "trace_id": "abc123...def",
  "span_id": "abc123...",
  "message_id": "msg-42"
}
```

欄位:
- `timestamp`(必有)—— ISO-8601 UTC、millisecond 精度、`Z` 後綴
- `level`(必有)—— 大寫(`DEBUG` / `INFO` / ...)
- `logger`(必有)—— 點分 Python logger 名
- `message`(必有)—— `%`-substitution 後的字串
- `request_id`(在 HTTP request context 內有)—— 從 `X-Request-ID`
  header 或自動 12-hex UUID
- `trace_id` / `span_id`(有 OTel span 時有)—— 32-hex / 16-hex
  小寫,對齊 W3C traceparent
- `message_id` / `thread_id` / `expense_id`(在 per-message 處理
  scope 內有)
- 有 exception(`exc_info`)時多 `traceback` 字串 + `exception` 物件
  (含 `type` + `message`)

**缺席欄位 OMIT**,不會給 `null`。Loki / Vector grep-by-key 不用處理
null 過濾。

**中文字元原樣保留** —— `ensure_ascii=False` 是硬需求。`消費支出`
就是 `消費支出`,不會變 `消費支出`。

**非 JSON-serializable 的 extra 不會 crash log call** —— `json.dumps`
用 `default=str` fallback。塞 `Decimal(42.50)` 或 `datetime` 在
`extra=` 進去,會以 `str()` 值 render;emit log 的 code path 照常
繼續。

---

## Tuning 旋鈕

### Sampling ratio

預設 `OTEL_TRACES_SAMPLER_ARG=1.0`(100% sample)。homelab 量級
綽綽有餘(~1500 traces/day × 20 spans ≈ 15 MB/day)。

流量爆大時降到 `0.1`:

```
OTEL_TRACES_SAMPLER_ARG=0.1
```

`parentbased_traceidratio`(預設 sampler)意思:進來的 request 若
帶 `traceparent`,繼承上游決定;否則用 ratio。Compose(只有 cron)
永遠走 ratio branch,因為 cron 不送 `traceparent`。

### Prometheus retention(compose only)

預設 7d,`.env` 改:

```
PROMETHEUS_RETENTION_TIME=30d
```

現有 metric 形狀下的 disk 用量:

| Retention | 大約 disk |
|---|---|
| 7d(預設)| < 100 MB |
| 30d | < 500 MB |
| 90d | < 2 GB |

Kubernetes 部署不 ship Prometheus —— retention 由你 kube-prometheus-
stack values(`prometheus.prometheusSpec.retention`)控,不是這個
chart。

### Per-alert 門檻調整(Kubernetes)

5 條 starter alert 可個別開關 + 調門檻,不用改 PromQL:

```
helm upgrade zashiki ./deploy/helm/zashiki-warasi --reuse-values \
    --set observability.prometheusRule.alerts.tickErrorRateHigh.ratePerMinute=0.1 \
    --set observability.prometheusRule.alerts.tickConflictRateHigh.for=30m \
    --set observability.prometheusRule.alerts.tickNoSuccessfulTick.severity=critical
```

在 starter 旁邊加自訂 alert(不覆蓋 starter):

```yaml
observability:
  prometheusRule:
    additionalRules:
      - alert: MyExtraCheck
        expr: <PromQL>
        for: 5m
        labels: { severity: warning }
        annotations: { summary: "..." }
```

### Per-dashboard toggle(Kubernetes)

每張內建 dashboard 有獨立 `enabled` flag 在
`observability.dashboards.<name>` 底下。關掉 → ConfigMap 不 render
→ kube-prom-stack Grafana sidecar 下次 reconcile 自動移除 Grafana
面板。不用進 UI 手動刪。

---

## Troubleshooting

### 「我開了 OTel 但 Tempo 沒 trace」

按這順序查:

1. **上游有送 `traceparent` header 嗎?** cron 情境不相關,但若你
   從 script 測且該 script 帶 traceparent,值得排除
2. **Sampler 是不是 `AlwaysOff` 或 `0`?** 檢查
   `OTEL_TRACES_SAMPLER_ARG`
3. **Collector 通嗎?** 看 `zashiki_traces_dropped_total` metric —
   `reason=export_failed` 非零就代表 app 試過送但失敗。看 app log
   有沒有 rate-limited WARNING 提 endpoint
4. **Collector 有 forward 到 Tempo 嗎?** 看 collector log
   (compose:`docker logs zashiki-otel-collector`)是否有給 Tempo
   的 export 錯誤
5. **Trace sample 到了但 Tempo 還沒 index?** Tempo indexing 落後
   幾秒 —— 在 Grafana Explore retry

### 「Scrape 有動但 dashboard 沒資料」

- ServiceMonitor 的 `job` label 有沒有跟 alert 查詢一致?
  `helm template ...` 然後 grep `relabelings:` 底下的 `replacement:`
- 若 Prometheus 依 label filter ServiceMonitor
  (`release: kube-prometheus-stack`),記得
  `observability.serviceMonitor.additionalLabels.release=kube-prometheus-stack`

### 「App log `WEB_CONCURRENCY=N is unsupported`」

設計 D18 fail-fast。`prometheus_client` registry 是 process-local,
多 worker 讓 counter 分裂到各 worker,scrape 契約破功。unset
`WEB_CONCURRENCY` 或設 `1`。真需要多 worker 吞吐是另一個 change
(要加 `PROMETHEUS_MULTIPROC_DIR` mode 支援,目前沒 ship)。

### 「App 因 `OTEL_RESOURCE_ATTRIBUTES` secret guard 拒絕啟動」

設計 D22 fail-fast。`OTEL_RESOURCE_ATTRIBUTES` 內某個值撞到已知
secret 前綴(`sk-`、`ghp_`、`AIza`、`xoxb-`、`AKIA`)或看起來像
base64(≥ 32 char)。Resource attribute 掛在**每一個** exported
span 上 —— secret 在裡面會永久 leak 到 Tempo。移除 offending
key/value。Log line **只印 key、不印 value**(避免 diagnostic 訊息
自己變 leak 通道)。

### 「Log 缺 trace_id 即使 OTel 開了」

Trace context factory 只在**當下有 active OTel span** 時才設
`trace_id` / `span_id`。Bootstrap log(`configure_logging` 完成前)
和背景 thread 內 log(無 tracing context)正確地不會有這些欄位。

---

## 延伸閱讀

- [`tracing-architecture.md`](tracing-architecture.md) —— tracing
  子系統完整架構、設計決策、testing 策略、實作期間三個踩雷
- [`observability-tool-choice.md`](observability-tool-choice.md) ——
  OTel/Tempo vs Langfuse 選型 rationale、什麼時候該重評估
- [`../deploy/compose/README.md`](../deploy/compose/README.md) ——
  compose 部署 quickstart + observability profile 細節
- [`../deploy/helm/zashiki-warasi/README.md`](../deploy/helm/zashiki-warasi/README.md)
  —— chart 級 knob 參考 + alert severity → routing plan
- `openspec/specs/observability/spec.md` —— 正式契約
- `docs/lessons/2026-08-11-basehttp-middleware-vs-otel-tracing.md`
  —— 為何要 pure ASGI middleware(D17)
- `docs/lessons/2026-08-12-prometheus-multi-worker.md` —— 為何
  `WEB_CONCURRENCY>1` 要 fail-fast(D18)
