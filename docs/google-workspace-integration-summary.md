# google-workspace-pack 整合摘要（2026-07-11）

來源：`/Users/mary/Downloads/google-workspace-pack`（Calendar / Gmail / Drive MCP + Flask OAuth server + oauth_gate Hermes plugin，原為單機 host 安裝設計）。

## 架構決策（與 pack 原設計的差異）

| pack 原設計 | 本 repo 整合後 | 原因 |
|---|---|---|
| `oauth_gate` Hermes plugin（`pre_gateway_dispatch` hook） | Router 端 gate（`google_oauth.check_google_authorization`，在 `_process_and_reply` 進 agent 前攔截） | router→agent 走 `api_server` platform（`/v1/chat/completions`），實測完全不經過 `pre_gateway_dispatch` hook，plugin 形式永遠不會觸發 |
| 獨立 Flask oauth server（port 5000） | FastAPI routes `/oauth/start`、`/oauth/callback`（併入 router app） | router 本來就是公開 HTTPS 端點，不需多養一個服務 |
| `git clone nousresearch/google-calendar-mcp` + build | npm `@cocal/google-calendar-mcp@2.6.2` 烤進 image `/opt/node_modules`，template 只做薄註冊 | pack 指的 GitHub repo 不存在（404）；`@cocal` 是實際上游 |
| token key = LINE user id（大寫 U 開頭） | `account_key = room_id.lower()`（tokens.json / oauth / manifest 一致） | `@cocal` 驗證 GOOGLE_ACCOUNT_MODE 只接受 `^[a-z0-9_-]{1,64}$` |
| 路徑全靠 `~`（`~/.config/google-calendar-mcp` 等） | 每個房間自己的 `data/<room_id>/google/` 掛載到該房間容器的 `/opt/google-workspace`，所有路徑用 manifest env 明確指定 | 容器內 gateway 與 MCP 子進程以 uid 10000（`hermes`）執行，`/root`（700）不可達；且 gateway 設 `XDG_CONFIG_HOME=/opt/data/.config`，「預設路徑」會被悄悄改到 per-room 目錄 |

> **2026-07-11 更新**：Google 憑證/token 最初實作成部署層共用的 `data/_google/`（見下方
> 各節與架構圖，保留原始記錄）；後改為逐房隔離——每個房間的 `data/<room_id>/google/`
> 各自一份 `tokens.json` 跟 GCP 憑證副本，容器只掛自己的目錄。`data/_google/` 現在
> 只是部署層的一次性種子來源（`container_manager.ensure_google_seed` 在房間第一次
> 接觸 Google OAuth 時 write-once 複製過去），不再是任何房間的 container 直接掛載的
> 對象。改動原因：舊設計下任何房間的 agent 都能讀到其他房間的 refresh token，逐房隔離
> 後房間之間互不可見，砍掉一個房間資料夾也會連帶清空該房間的 Google 授權。詳見
> `alice_office_router.google_oauth`、`container_manager.py` 的 docstring，以及 README
> 「Google Workspace 整合」一節。

## 驗證依據：為何 `pre_gateway_dispatch` 不會觸發

**1. 官方文件**（`nousresearch/hermes-agent` main branch，`website/docs/user-guide/features/hooks.md`）：

> Fires once per incoming `MessageEvent` **in the gateway**, after the internal-event guard but before auth/pairing and agent dispatch. This is the interception point for **gateway-level message-flow policies**... that don't fit cleanly into any single platform adapter.

明確定位為「gateway 訊息分派流程」的攔截點，只有走 gateway dispatch 的訊息會經過。

**2. 上游 source code**（`gateway/run.py`，同一份 main branch）：

- 唯一觸發點在 `_handle_message()` 內（`gateway/run.py:8905` 附近）
- `_handle_message` 的唯一入口，是各訊息平台 adapter 接線時掛上的 handler：
  ```python
  adapter.set_message_handler(self._handle_message)   # telegram/discord/line 等走這條
  ```
- `gateway/platforms/api_server.py`（`/v1/chat/completions` 的實作）**整份檔案 grep `message_handler`／`invoke_hook`／`pre_gateway_dispatch` 皆為零命中**。其處理鏈是：
  ```
  _handle_chat_completions() → self._run_agent() → self._create_agent() → AIAgent 直接執行
  ```
  自建 `AIAgent` 跑完直接回 HTTP response，全程不進 `_handle_message`。

**3. 實跑 image 比對**：對 `alice-hermes-agent:v3`（本專案實際建置的 image）執行同樣的 grep，`pre_gateway_dispatch` 只出現在 `gateway/run.py:8095` 附近（`_handle_message` 內）與 plugin 框架定義處；`platforms/api_server.py` 同樣零引用。行號雖與上游 main 略有差異（版本快照不同），但呼叫鏈與上游一致，證實這不是上游即將修的臨時缺陷，而是 `api_server` platform 從設計上就不掛 gateway 的訊息分派 hook。

## 架構圖

> 下圖是原始（共用 `data/_google/`）設計，保留作歷史記錄——見上方 2026-07-11 更新，
> 現況是逐房隔離的 `data/<room_id>/google/`，見 `docs/google-workspace-setup.md`
> 「訊息授權判斷流程」。

```mermaid
graph TD
    User["LINE 使用者"]
    LINE["LINE 平台"]

    subgraph Router["alice-office-router"]
        Webhook["/webhook"]
        Gate["google_oauth.check_google_authorization"]
        OauthRoutes["/oauth/start · /oauth/callback"]
    end

    Google["Google OAuth /<br/>Calendar · Gmail · Drive API"]
    SharedDir[("data/_google/<br/>tokens.json · gcp-oauth.keys*.json<br/>（部署共用，非逐房）")]

    subgraph RoomA["hermes_{room_id} container"]
        AgentA["Hermes gateway（uid 10000 hermes）"]
        MountA["/opt/google-workspace（bind mount）"]
        McpA["gmail / drive / google-calendar MCP"]
    end

    User -- "傳訊息" --> LINE --> Webhook --> Gate
    Gate -- "blocked / notice" --> LINE
    Gate -- "ok" --> AgentA --> McpA
    User -- "點授權連結" --> OauthRoutes <--> Google
    OauthRoutes -- "寫入" --> SharedDir -- "bind mount (rw)" --> MountA
    McpA -- "讀/寫 token" --> MountA
    McpA -- "呼叫 API" --> Google
```

## 訊息授權判斷流程

> **下圖是 2026-09-18 改版前的原始（blocking gate）設計，保留作歷史記錄。** 現況是
> 「不擋訊息、事後才發連結」的延遲授權＋逐人授權，見下一節與
> [`google-auth-per-member-plan.md`](google-auth-per-member-plan.md)。

```mermaid
flowchart TD
    Start(["收到訊息，準備呼叫 agent 前"]) --> Enabled{"Google 整合已啟用？"}
    Enabled -- "否" --> Ok1["ok：直接放行"]
    Enabled -- "是" --> HasToken{"有 token？"}
    HasToken -- "沒有" --> Blocked["blocked：回授權連結<br/>不呼叫 agent、背景暖機容器"]
    HasToken -- "有" --> Expired{"過期且無 refresh_token？"}
    Expired -- "是" --> Blocked
    Expired -- "否" --> Scopes{"scope 齊全？<br/>(calendar/gmail.modify/drive)"}
    Scopes -- "缺 Drive" --> Notice["notice：推播重新授權提示<br/>仍呼叫 agent"]
    Scopes -- "齊全" --> Ok2["ok：正常呼叫 agent"]
```

## 訊息授權判斷流程（現況：2026-09-18 起，延遲授權＋逐人授權）

`blocked` 狀態與 `GOOGLE_OAUTH_GATE` 開關已移除。`check_google_authorization` 只剩
「token 有效但缺 Drive scope」這一種要主動提醒的情況；真正「沒 token」的判斷交給
Google 工具自己在呼叫當下報錯，再由 router 把錯誤裡的固定 marker
（`google-auth://request`）換成連結。每一輪開始前，router 先把這個房間的
`tokens.json` 換成**這一輪發話者自己的** token 檔（1:1＝房間本身，群組＝
`sender_id`），MCP 完全不用改：

```mermaid
flowchart TD
    Start(["收到訊息，準備呼叫 agent 前<br/>（已過 observe／reset 短路）"]) --> Swap["select_member_tokens(room, member_key)<br/>把 tokens.json 換指向 members/&lt;member_key&gt;.json"]
    Swap --> Enabled{"Google 整合已啟用<br/>且認得出發話者？"}
    Enabled -- "否" --> Ok1["ok：直接放行"]
    Enabled -- "是" --> Scopes{"這位成員的 token<br/>scope 齊全？"}
    Scopes -- "缺 Drive" --> Notice["notice：推播重新授權提示<br/>仍照常呼叫 agent"]
    Scopes -- "齊全或沒有 token" --> Ask["照常呼叫 agent"]
    Notice --> Ask
    Ask --> ToolFail{"Google 工具回報<br/>沒有可用 token？"}
    ToolFail -- "是" --> Marker["回覆含 google-auth://request<br/>router 換成這位發話者的連結，<br/>gate_status=auth_link，暫存待重跑訊息"]
    ToolFail -- "否" --> Ok2["ok：照常回覆"]
```

`agent 真的碰到 Google 工具沒 token` 跟 `notice` 的差別：notice 是 router 自己主動
檢查 scope、在呼叫 agent **之前**先知道要提醒；marker／連結則是 agent 呼叫工具
**當下**才知道沒 token，router 事後在回覆裡替換——兩者可能同一輪都出現（先 notice，
再因為 Drive 工具真的沒 scope 而多一次 marker）。完整時序圖見
`docs/sequence-diagrams.md` §5。

## 檔案落點

- `src/alice_office_router/google_oauth.py` — OAuth routes（member 化的 `/oauth/start`／
  `/oauth/callback`）＋ `check_google_authorization`（現在只剩 notice／ok）
- `src/alice_office_router/google_tokens.py` — 成員 token 檔讀寫、`select_member_tokens`
  換檔、既有房間的 legacy 遷移（2026-09-18 新增，見上方「現況」一節）
- `src/alice_office_router/auth_links.py` — `google-auth://request` marker 替換、
  pending 訊息暫存與讀取（鏡射 `file_links.py`，2026-09-18 新增）
- `src/hermes/mcp/gmail/`、`src/hermes/mcp/drive/` — pack 的 server.py 原樣 + token_manager.py 改為 env 指定路徑（`get_access_token` 沒 token 時丟出含 marker 的錯誤訊息）；manifest `requires_google_oauth: true`（未設定 Google 時不 seed）
- `src/hermes/mcp/google-calendar/` — 薄註冊 manifest（`command: google-calendar-mcp`），第三方套件的錯誤文字不可控，靠 system prompt／SKILL.md 教 agent 認出並貼 marker
- `src/hermes/runtime/pyproject.toml` — 加 `mcp`/`httpx`/`requests`（`/opt/tools/.venv`）
- `scripts/google_reauth.py` — 本機瀏覽器一次性授權腳本，`--member` 指定要寫哪個成員檔
- Settings：`PUBLIC_BASE_URL`；憑證種子放 `data/_google/`（gitignored，部署層放一次），逐房副本在 `data/<room_id>/google/`（見上方 2026-07-11 更新）

## 驗證結果（全部通過）

- `ruff` / `mypy --strict` / `pytest`
- image `alice-hermes-agent:v3` build + smoke test
- Docker E2E（2026-09-15，blocking gate 時代）：無 token → gate 擋下（agent 不呼叫），容器在背景暖機建立；`/oauth/start` 302 帶正確參數、錯誤路徑 400；寫入 token 後 → 容器建立、`/opt/google-workspace` 掛載正確、四個 MCP（gmail/drive/google-calendar/secretary）全部 `✓ enabled`、以 uid 10000 實測 calendar 讀到 token、gmail stdio tools/list 回 8 個工具、agent 回覆 200
- 2026-09-18 改版後的 e2e 驗證（不擋訊息、marker→連結、授權後自動重跑）見
  [`google-auth-per-member-plan.md`](google-auth-per-member-plan.md) §6／§6b

## Agent 如何透過 MCP 操作 Calendar / Gmail / Drive

前面談的是「怎麼拿到 token」；這節談 token 拿到之後，agent 實際上怎麼呼叫這些工具。

### 1. 從 manifest 到可被 agent 呼叫的工具，中間隔了幾層

```
mcp.manifest.yaml（repo template）
  └─ _ensure_mcp_seed：房間第一次建立時，複製一份到 data/<room_id>/mcp/<name>/（write-once）
       └─ _load_mcp_manifest：讀該份 seed，把 {room_id}／{account_key} 替換掉
            └─ _format_mcp_section：寫進 data/<room_id>/config.yaml 的 mcp_servers.<name> 區塊
                 └─ Hermes gateway 開機讀 config.yaml，把每個 mcp_servers entry 當一個
                    子行程（stdio transport）spawn 起來，並註冊進 toolsets（mcp-gmail、
                    mcp-drive、mcp-google-calendar）
                      └─ agent 的 LLM 在對話中決定呼叫某個 tool → gateway 透過 stdio
                         MCP protocol（JSON-RPC over stdin/stdout）呼叫該子行程
```

`config.yaml` 裡實際長出來的 `mcp_servers.gmail` 大致是（`_format_mcp_section`，
`container_manager.py:331-375`）：

```yaml
mcp_servers:
  gmail:
    command: /opt/tools/.venv/bin/python3
    args:
      - /opt/data/mcp/gmail/server.py
    env:
      GOOGLE_ACCOUNT_MODE: "<lowercase room id>"
      GOOGLE_TOKENS_PATH: /opt/google-workspace/tokens.json
      GOOGLE_WEB_CREDS_PATH: /opt/google-workspace/gcp-oauth.keys.json
      GOOGLE_INSTALLED_CREDS_PATH: /opt/google-workspace/gcp-oauth.keys.installed.json
toolsets: [mcp-gmail, mcp-drive, mcp-google-calendar, ...]
```

這份檔案只在房間第一次建立時寫一次，之後房間可以自己改（例如關掉某個 MCP），
repo 樣板更新不會回頭覆蓋既有房間。

### 2. 三個 MCP 的實作方式不一樣

| MCP | 型態 | 執行方式 | 工具數 |
|---|---|---|---|
| `gmail/` | pack 附的 Python 原始碼，`mcp` SDK 手寫 stdio server | `/opt/tools/.venv/bin/python3 server.py` | 8 |
| `drive/` | 同上 | 同上 | 9 |
| `google-calendar/` | 上游 npm 套件 `@cocal/google-calendar-mcp@2.6.2`，thin registration（這個 repo 裡沒有原始碼，只有 manifest） | image 內建執行檔 `google-calendar-mcp`（`/opt/node_modules/.bin`，已在 PATH） | 由套件自己定義，未在本 repo 列舉 |

`gmail/server.py`、`drive/server.py` 都是同一套骨架（`mcp.server.Server` + `stdio_server`）：

```python
app = Server("gmail-mcp")

@app.list_tools()
async def list_tools() -> list[Tool]: ...

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        result = await _dispatch(name, arguments)
        return [TextContent(type="text", text=json.dumps(result, ...))]
    except Exception as e:
        return [TextContent(type="text", text=f"Error: {e}")]
```

`list_tools()` 回傳的 schema 就是 agent 看到的工具介面；`call_tool()` 收到 agent 的呼叫後
分派到 `_dispatch()`，執行完把結果序列化成 JSON 字串包進 `TextContent` 回給 agent——
注意例外是被 **捕捉後包成文字訊息回傳**，不是往上丟，所以工具呼叫失敗不會讓 MCP 子行程掛掉，
agent 會看到一段 `Error: ...` 的文字，可以自己決定要不要重試或告知使用者。

### 3. Gmail 提供的 8 個工具（`gmail/server.py:65-156`）

| 工具 | 功能 | 底層 Gmail API |
|---|---|---|
| `gmail_list_messages` | 列出最近郵件（可指定 label，預設 INBOX） | `GET /users/me/messages` + 逐封 `GET .../messages/{id}` 補 metadata |
| `gmail_search_messages` | 用 Gmail 搜尋語法查詢（如 `from:bob subject:meeting`） | 同上，帶 `q` 參數 |
| `gmail_read_message` | 讀單封信全文（含 body） | `GET .../messages/{id}?format=full`，遞迴解析 multipart 取 `text/plain` |
| `gmail_send_message` | 寄新信 | 組 MIME → base64url → `POST .../messages/send` |
| `gmail_reply_message` | 回覆現有討論串 | 先 `GET` 原信取 `Message-ID`/`References`，補上 `In-Reply-To` 後送出，帶 `threadId` |
| `gmail_trash_message` | 移到垃圾桶 | `POST .../messages/{id}/trash` |
| `gmail_mark_read` | 標記已讀/未讀 | `POST .../messages/{id}/modify`（增減 `UNREAD` label） |
| `gmail_get_profile` | 取得帳號 email、信件總數等 | `GET /users/me/profile` |

### 4. Drive 提供的 9 個工具（`drive/server.py`）

| 工具 | 功能 |
|---|---|
| `drive_list_files` | 列出檔案 |
| `drive_search_files` | 搜尋檔案 |
| `drive_get_file_content` | 取檔案內容（含 Google Docs/Sheets 匯出） |
| `drive_get_file_info` | 取檔案 metadata |
| `drive_create_document` | 建立 Google Docs 文件 |
| `drive_create_folder` | 建立資料夾 |
| `drive_share_file` | 分享權限設定 |
| `drive_move_file` | 移動檔案 |
| `drive_delete_file` | 刪除檔案 |
| `drive_get_storage_quota` | 查詢空間用量 |

分別打 Drive v3（`/drive/v3`）、Docs v1（`/docs/v1`）、Sheets v4（`/sheets/v4`）、
Drive upload（`/upload/drive/v3`）四個 Google API base URL。

### 5. 每次呼叫背後怎麼拿 access token（gmail/drive 共用同一份 `token_manager.py` 原始碼；2026-09-18 起 `tokens.json` 是逐成員 symlink）

```python
def gmail_request(method, path, **kwargs) -> dict:
    token = get_access_token()          # 每次呼叫都會檢查，非快取整個 process 生命週期
    headers = {"Authorization": f"Bearer {token}", ...}
    ...
```

MCP 這一側完全不知道有「成員」這回事——`token_manager.py` 讀寫的仍然只有
`/opt/google-workspace/tokens.json` 這一個路徑，逐人授權完全是 router 側靠
symlink 換檔做出來的：

```
data/<room_id>/google/
  tokens.json -> members/<member_key>.json     ← router 在每輪開始前換指向
  members/
    <member_key>.json                          ← { "<account_key(room_id)>": {...} }
```

`get_access_token()`（`token_manager.py`）：

1. 用 `GOOGLE_ACCOUNT_MODE`（＝`account_key(room_id)`，房間層級的值，不是
   member_key）從 `tokens.json`**當前指到的那個成員檔**撈出 token——同一把 key，
   不同輪可能讀到不同人的檔案，MCP 自己感覺不到差異。
2. 若 5 分鐘內會過期，就用 `refresh_token` 換新的 `access_token`，先試 Web 憑證
   （`gcp-oauth.keys.json`），失敗再試 Installed 憑證（`gcp-oauth.keys.installed.json`）
   ——這兩份都是該房間自己 `data/<room_id>/google/` 底下的副本。
3. 換到新 token 後**直接改寫 `/opt/google-workspace/tokens.json`**（`save_all_tokens`）
   ——透過 symlink 寫，實際落地的是當前指向的那個成員檔，跟 router 的
   `google_tokens.save_member_tokens` 寫的是同一份檔案、同一個 key，所以 MCP 換的
   新 token 下次這個成員被換回來時也看得到，不需要額外同步。
4. 若沒有 `refresh_token`，或帳號根本不在檔案裡（symlink 目標是這位成員從沒授權過、
   不存在的檔），丟出的例外文字含固定 marker `google-auth://request`——router 的
   `auth_links.publish_auth_links` 會把它換成**這位發話者自己**的授權連結
   （`docs/google-auth-per-member-plan.md` §3.3）。

上面第 2、3 步現在是備援：router 每一輪進 agent 前會先跑
`google_oauth.refresh_member_token`，把剩不到 30 分鐘的 token 換新（原因見
`docs/troubleshooting.md`「calendar 用一陣子後突然 `401 unauthorized_client`」），
MCP 正常情況下拿到的都是還有效的 token。

`google-calendar` MCP（npm 套件）走自己的 refresh 邏輯，但透過
`GOOGLE_CALENDAR_MCP_TOKEN_PATH` 指到同一份 `tokens.json`、用同一個 `account_key`，
所以同一個房間內的三個 MCP 及 router 讀寫的是同一份路徑，靠檔案系統本身序列化，
沒有額外的鎖或協調機制；不同房間之間則完全是各自獨立的檔案，互不影響。router 只
在房間的 turn lock 內換 symlink（`google_tokens.select_member_tokens`），確保換檔
永遠發生在兩輪之間，不會有 MCP 正在讀一半就被換掉的情況。

### 6. 每個房間各自一份 MCP 子行程，資料也逐房隔離

每個 `hermes_<room_id>` container 都會各自 spawn 一份 `gmail`/`drive`/`google-calendar`
子行程（stdio，房間之間不共用行程），也都各自掛載**自己的** `data/<room_id>/google/`
到 `/opt/google-workspace`——行程隔離、資料也隔離，不同房間的 container 讀不到彼此的
`tokens.json`。`GOOGLE_ACCOUNT_MODE` 這個 env 仍然保留（給 `@cocal/google-calendar-mcp`
的 lowercase 驗證用，也是每個成員檔字典內部的 key），但已經不是「從共用檔案裡挑出
自己那筆」的用途了——房間內部現在還有一層更細的隔離：同一個房間裡的不同成員，看到的
是 `tokens.json` symlink 在不同輪換指到的不同檔案（見上一節）。

## 尚未驗證／上線前待辦

1. **真實 Google 授權流程**（需要瀏覽器＋真實 LINE 使用者）：`.env` 的 `PUBLIC_BASE_URL` 目前是 E2E 用的 `http://localhost:8000`，要換成公開網域，並把 `{url}/oauth/callback` 加進 GCP Web client 的 Authorized redirect URIs
2. `.env` 已改 `HERMES_IMAGE=alice-hermes-agent:v3`
3. Linux 部署時每個房間的 `data/<room_id>/google/` 都需可被 uid 10000 讀寫，新房間建立時
   要記得補（macOS Docker Desktop 不用管）
4. 已存在的房間不會回溯取得 Google MCP（write-once seeding）。
   ~~gate 一開啟，所有訊息都會被授權檢查擋下直到完成授權（pack 原語意）~~
   ——**2026-09-18 起不再成立**：gate 改成不擋訊息，只有 agent 真的用到 Google
   工具卻沒 token 時才在回覆裡夾一個連結（見上方「現況」一節）。既有房間仍要注意
   的是另一件事：`src/hermes/mcp/{gmail,drive}/token_manager.py` 是 write-once
   seed，2026-09-18 之前建立的房間手上還是舊版（沒有 marker 錯誤文字），要嘛靠
   system prompt 那條規則（立即生效）撐著，要嘛照 `docs/troubleshooting.md`
   「Google 授權相關」節手動把新版複製過去並重建容器。
5. 風險觀察點：calendar MCP 用 installed client 去 refresh web client 發的 token（pack 原設計即如此），這個 refresh 實際上一定失敗（`unauthorized_client`），所以 token 由 router 在每輪開始前更新
