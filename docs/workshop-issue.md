# 维修台的交付口径

## 输入与实际尺寸

针柄直径边界用百分之一毫米，伸出长度及脚宽用毫米。零件登记对针和压脚限制不同字段。型号贴纸有助于查捐赠单，能否匹配由已核接口说了算。换测厚度需带旧测量版，并生成新见证编号。库存由实物柜的站点、SKU、盒号、可用量与观察状态定义。

检索先用针柄形制、直径、伸出量、压脚接口和脚宽作门槛，逐试列出排除原因。再核对当站已审核的盒数，按文字、尺寸余量与同布况历史试缝三路融合。三路每条记录计 (1/(12+mathrm{rank}))，未入某一路得零贡献，响应同时显示路由位置。这些尺度用于便于复核的合成维修库。

## 领包与收件

推荐里保留使用的指南版、签名摘要、实测版本及排序证据。试装凭据要对应这份推荐和两件真实零件。管理员预留时再次核对全站同款部件是否足量，按确定的取盒顺序冻结实际物料。每次返盒保留审计，退盒不解除缺陷隔离。预留后如指南更新、盒隔离或实取盒件数不合，不能给到出借台。已核交接的记录始终保持原凭证。

```sh
python3 -m app call machine-history --body '{"machine":"MACHINE-17"}'
python3 -m app call inspect-guide --role operator --body '{"guide":"GUIDE-01"}'
python3 -m app call stock-report --body '{"station":"BANK-BENCH","sku":"N-FLAT-2"}'
```

## 同站多机整组配包

一个站点同时处理多台捐机时，逐台先取榜首会让通用压脚被前排机器占光。`plan-batch` 把同站的多份推荐放在同一份当前库存上整体求解：先让尽量多的机器配齐，配齐数量相同再按各机推荐名次取位次靠前的套件，名次仍并列时按机器编号确定。规划只写 `reservation_batches` 与 `batch_plan_rows` 两张凭证，不扣减任何料盒。

每台机器在规划结果里是三种状态之一：`fitted`（含指定套件与所需 SKU）、`unfit`（每个候选套件各自的缺货 SKU 与缺口）或 `skipped`（推荐随指南更新或重新测量而过期，或机器已不在 `ready`）。已签试装凭证把机器固定在签字的那套针与压脚上；测量与针、压脚都没变时沿用原签字，料盒被隔离或库存被占导致套件缺货就如实给出缺口，而不是替它改选。重新测量后用新测量版重发推荐再重新规划。

`reserve-batch` 把规划中全部 `fitted` 机器在一个写事务里转成各自的维修预留，复用单机 `reserve-kit` 的取盒顺序与库存复核。任何一台缺见证、缺货或已被占用，整组回滚，不留半份预留；写锁让并发提交的两组不可能冻结同一批料盒。领件超时后用同一请求体重试，已预留的批次直接回放原凭证，不新增预留、不重复占料。`batch-note` 汇总每台机器实取的盒号与数量、交接凭证，以及未配齐机器的具体原因。

```sh
python3 -m app call plan-batch --body '{"batch":"BATCH-01","station":"BANK-BENCH","machines":[{"machine":"MACHINE-17","recommendation":"LOOK-01"},{"machine":"MACHINE-18","recommendation":"LOOK-02"}]}'
python3 -m app call reserve-batch --request-key handoff-01 --body '{"batch":"BATCH-01","reservations":[{"machine":"MACHINE-17","reservation":"RES-17"},{"machine":"MACHINE-18","reservation":"RES-18"}]}'
python3 -m app call batch-note --body '{"batch":"BATCH-01"}'
```
