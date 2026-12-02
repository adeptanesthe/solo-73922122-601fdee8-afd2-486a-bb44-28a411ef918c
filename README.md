# 离线 UTXO 钱包：可加费、可归集的提币 API

FastAPI + SQLite 实现的离线合成 UTXO 钱包。核心场景一：**给待确认的提币加费后，
旧版本仍可能先上链**——API 用“提币单（root）+ 多版本”的单链模型保证旧版先确认时
只花旧版输入、释放新版补进来的币，且其他版本此后不能再结算。核心场景二：
**碎币归集到自家地址后**，`POST /api/consolidation-arrivals` 按链上实际输出把
收款记为可用 UTXO、把找零改记到真实编号（保留原币号、占用和花费记录）。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据保存在命名卷 `wallet-data` 里的 SQLite 文件（WAL 模式），`docker compose restart`
或重建容器后账本仍在；旧版本创建的卷可直接续用（启动时自动补迁移）。

启动配置（compose 已给出合成示例值）：

| 环境变量 | 作用 |
| --- | --- |
| `WALLET_DB_PATH` | SQLite 文件路径（默认 `data/wallet.db`） |
| `WALLET_CONSOLIDATION_ADDRESS` | 归集地址；只有发往该地址的已确认提币才受理归集到账。不设置则归集接口一律 409 |

本地不用 Docker：

```bash
python3 -m pip install -r requirements.txt
WALLET_DB_PATH=data/wallet.db WALLET_CONSOLIDATION_ADDRESS=bcrt1qconsolidation \
  uvicorn main:app --port 8000
```

测试：

```bash
python3 -m pytest -q                  # 67 项接口/业务规则测试
python3 -I scripts/run_smoke.py       # 真实 uvicorn 进程 + 两次重启 + 旧版先确认 + 归集重报
```

## 数据模型

| 表 | 作用 |
| --- | --- |
| `utxos` | 合成 UTXO；确认产生的找零、归集到账的收款也写入这里 |
| `withdrawals` | 每次提币版本一行；`root_id` 相同视为同一提币单，`version` 递增；`receipt_json` 冻结首次确认回执 |
| `withdrawal_inputs` | 每个版本用了哪些输入，以及 `base` / `topup` 角色 |
| `withdrawal_reservations` | **按 root 占用**：确认前，任一本版用过的输入都归该单占用 |
| `spends` | 已确认花掉的输入（每个 UTXO 只能花一次） |
| `change_outputs` | 确认产生的找零及其（归账后的实际）输出编号 |
| `consolidation_arrivals` | 归集到账登记：收款币号、找零币号与实际编号、首报明细（幂等比对用） |
| `ledger` | 追加式操作流水，`seq` 即入账顺序 |

状态机：`pending → confirmed`，或被新版本/其他版本确认时 `pending → superseded`。

## 业务规则

### 金额

- 所有金额为**严格整数聪**（`StrictInt`）；`1.5`、`"100"` 均 422 拒绝。
- 找零 = 输入总额 − 收款额 − 手续费，必须 **为 0 或 ≥ 3 聪**。
- 找零为 1–2 聪时：默认 400 `dust_change`；请求带 `fold_dust=true`
  则把零碎找零并入手续费（响应里的 `merged_dust_sats` 记录并入额）。
- 找零 > 0 必须提供 `change_address`（可沿用上一版）。

### 加费（bump）

`POST /api/withdrawals/{id}/bump`

- 只能对**同一提币单的最新待定版本**加费；旧版本 409 `version_superseded`。
- 收款地址、收款额**固定**，请求里回传不同值会 400 `recipient_locked`（回传相同值仅作校验）。
- 手续费必须 **> 上一版**（`fee_not_above_previous`）且 **≥ `fee_floor_sats`**
  （`fee_below_floor`，下限由本次请求给出）。
- 沿用上一版全部输入；可通过 `topup_utxo_id` **补一枚**当时可用的 UTXO，
  不能重复使用已有输入（`topup_already_used`），也不能占用其他提币单预留的币
  （`utxo_unavailable`）。
- 新版本生成后，上一版标记 `superseded`，但**它用过的输入仍由本单占用**。

### 确认

`POST /api/withdrawals/{id}/confirm`，body `{"txid": "..."}`。

- 登记**任一版本**的确认：
  - 只把**该版本**的输入记入 `spends`；
  - 只按**该版本**的 `change_sats` / `change_address` 生成找零 UTXO（编号为暂记值，
    归集到账时按链上实际编号改记）；
  - 释放本单内**其他版本**占用的、且未被花掉的输入；
  - 同单其余待定版本标记 `superseded`，不能再结算（409 `root_already_confirmed`）。
- **同版本重复上报幂等**：返回**首次回执原文**（回执在确认时冻结，
  之后归集改写找零编号也不影响它）；若上报的 txid 与首次不一致，
  409 `confirmation_txid_mismatch`。
- 确认 txid 全局唯一，且不能与已有 UTXO 的 txid 冲突。

### 归集到账

`POST /api/consolidation-arrivals`

```json
{
  "txid": "<已确认提币的确认 txid>",
  "recipient": {"vout": 1, "address": "<归集地址>", "amount_sats": 7000},
  "change":    {"vout": 0, "address": "<找零地址>", "amount_sats": 2000}
}
```

- 只受理**发往启动配置归集地址**的已确认提币：txid 无对应确认 → 404
  `confirmation_not_found`；收款方不是归集地址 → 409 `not_consolidation_withdrawal`；
  未配置归集地址 → 409 `consolidation_not_configured`。
- **按实际确认的版本核对**每项的地址与整数聪金额：收款不符 400 `recipient_mismatch`，
  找零不符 400 `change_mismatch`，该有找零却没报 400 `change_required`，
  没有找零却多报 400 `unexpected_change`。
- 同一笔报告内收款、找零的**输出编号不得重复**（400 `duplicate_vout`）；
  编号与其他已入账的币冲突 → 409 `vout_conflict`。
- 以上任何不符都**整笔退回**：不产生新币、不改编号、不留流水。
- 入账结果：
  - 收款记为**新的可用 UTXO**，响应返回其币号（`recipient.utxo_id`）；
  - 有找零时**按实际输出编号归账**——找零币**保留原币号**及其全部占用/花费记录，
    仅把编号改记为实际值；因此收款可以复用找零腾出的暂记编号（先改记找零、再记收款）。
- **幂等**：相同明细重报返回原收款币号（201，内容一致）；改报任何一项 →
  409 `arrival_mismatch`。重启后重报行为不变。

### 顺序、回滚、持久化

- 每个写操作都在 `BEGIN IMMEDIATE` 事务中完成，进程内串行化；失败整体 `ROLLBACK`，
  不会留下“占了一半币”的中间状态。
- 加费、确认、归集、录入/发起提币都按请求入账顺序生效；`/api/ledger?after_seq=N`
  可按顺序增量拉取流水。
- SQLite WAL + `synchronous=FULL`；进程重启后待定版本、占款、流水、
  确认回执与归集登记全部可继续操作。旧版本创建的 SQLite 卷启动时自动迁移续用。
- 生产请保持 **单 worker**（compose 已固定 `--workers 1`），因为顺序语义依赖进程内锁。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/utxos` | 录入合成 UTXO |
| GET | `/api/utxos?status=` | 列出 UTXO（available/reserved/spent） |
| GET | `/api/utxos/{id}` | UTXO 详情与占用方 |
| POST | `/api/withdrawals` | 用指定输入发起提币（v1） |
| GET | `/api/withdrawals?root_id=&status=` | 列出提币版本 |
| GET | `/api/withdrawals/{id}` | 版本详情（传 root_id 返回最新版） |
| POST | `/api/withdrawals/{id}/bump` | 加费生成新版本 |
| POST | `/api/withdrawals/{id}/confirm` | 登记确认（幂等，按首次回执返回） |
| POST | `/api/consolidation-arrivals` | 登记归集到账（幂等；收款入账、找零按实际编号归账） |
| GET | `/api/roots/{root_id}` | 提币单全部版本 + 当前占款 |
| GET | `/api/ledger?after_seq=&limit=` | 入账顺序流水 |

所有错误统一为 `{"error": {"code": "...", "message": "..."}}`。

## /docs 合成示例

OpenAPI 里每个请求体都内嵌了可直接 “Try it out” 的示例，完整走查（录入两枚 UTXO →
发起 v1 → 加费 v2 补币 → **旧版 v1 先确认** → 重报幂等 → 用释放的币再发一笔 →
**向归集地址提币并确认** → **登记归集到账：收款复用找零暂记编号**）
见 `/docs` 页面顶部的接口描述。

## 目录

```
wallet/
  app.py       FastAPI 路由、错误处理、/docs 文案
  service.py   业务规则（提币、加费、确认、归集到账）
  db.py        SQLite 连接、schema 与旧卷迁移
  schemas.py   Pydantic 请求/响应模型（含示例）
tests/test_wallet.py
scripts/run_smoke.py + scripts/smoke_uvicorn.py
Dockerfile, docker-compose.yml
```
