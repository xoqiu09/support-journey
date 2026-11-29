# support-journey 设计卡（M1）

作者：Claude（总指挥），2026-11-28。依据：只读调研 `w40i1`（五个仓库的入口、数据和串联约定）。

## 命令行真实模型与回放

在下述 M1 流程基础上，`run` 可通过 `--model http` 使用 `support-answer-check` 的聊天适配器。模型收到当前客户消息和本轮政策段落，返回草稿后继续执行质检。场景结束后，`--record` 把模型原始回答写成 JSONL，场景脚本对引用的调整在回放时重新应用。回放通过 `--model replay --recording FILE` 按用例编号读取。编号重复时，第二次起加上轮次（如 `s09@2`），以保留每轮的回答。

模型调用记录新增 `model_kind`（`fake`、`http` 或 `replay`）。HTTP 记录还写入 `model_name`，其值取自 `OPENAI_MODEL`。HTTP 和回放在草稿进入质检、轨迹或录制前检查已配置的密钥和接口地址，含这些值的引用日志在输出前拦截。时钟沿用场景设定，HTTP 和回放的慢调用告警会标明这一点。两种模式的业务轨迹只在模型来源字段上有差异。默认运行和网站导出继续使用固定机器人，`export` 只接受输出路径。

## 一句话

一段虚构的客服对话，依次经过 Owner 已公开的五个项目：记住客户偏好（support-memory）→ 找到政策原文（kb-retrieval-eval）→ 检查草稿有依据（support-answer-check）→ 带限额和审批去办事（support-actions）→ 每一步都留调用记录，出错能追查和告警（agent-watch 的日志格式）。默认演示使用虚构数据和固定机器人，离线即可重复运行。

面试里要讲清的一件事：“引用正确”“允许办理”“实际办成”是三件不同的事，页面和记录要分开读出。

## 依赖方式

- 本仓库不复制五个项目的代码。`deps.lock` 每行写 `名字 仓库地址 提交号`，固定这五个提交：
  - support-memory `4532ed4`
  - kb-retrieval-eval `f859ef4`
  - support-answer-check `9147761`
  - support-actions `c1418f8`
  - agent-watch `2ae1e00`
  仓库地址都是 `https://github.com/xoqiu09/<名字>`。
- `scripts/deps.sh`：把五个仓库按锁定提交放进 `.deps/<名字>/`（`.gitignore` 忽略）。设置 `SUPPORT_DEPS_SOURCE=<目录>` 时从本地同名仓库取代码（离线），否则从 GitHub 取代码。已在锁定提交就跳过，锁定值有变化就切换干净的依赖工作区。遇到未提交的改动会停止。
- 程序启动时把 `.deps/<名字>` 加入 `sys.path`，再导入 `supportmemory`、`kbeval`、`answercheck`、`supportactions`、`agentwatch`。缺依赖时报一句中文：“先运行 scripts/deps.sh”。
- 只用 Python 标准库。Python 3.11+。

## 数据（都放在本仓库 `data/`，都是虚构的）

- 主线客户：账户 `B`，订单 `B-202`（电风扇，未发货，实付 299 元）。记忆订单和动作订单都只取 B-202 这一张，按调研里的映射对齐：动作库的 `order_id` 对应记忆库的 `id`，`shipped=false` 对应 `status="unshipped"`。不要合并两库的全量订单。
- 政策：取 support-answer-check 锁定提交里的 `data/kb/` 全部文件，再加本仓库的 `data/kb-extra/cancel.md`。这份新文件第一行写明“虚构政策，仅用于演示”，内容是：订单未出库且客户确认取消的，可申请退还部分或全部实付；单笔超过演示门槛需两人审批。政策版本 = 所有政策文件内容的 SHA-256 前 12 位。
- 质检用例：本仓库 `data/cases.jsonl`，字段格式与 support-answer-check 相同（`id、question、category、expect`），为每个需要起草答复的场景各写一条，事实和证据原句必须真在政策原文里。
- 场景脚本：`data/scenarios.json`，每个场景一组客户消息和参数（见下）。

## 每一步做什么、记什么

同一个场景一个 `trace_id`。每次实际调用（模型或工具）一个 `request_id`，业务步骤也各有一个 `request_id`。每条记录都有：`ts、trace_id、request_id、parent_request_id、session_id、step、kind、outcome`。`kind` 取 `step`（业务步骤）/`model`/`tool`。`outcome` 取 `passed`（通过）/`blocked`（拦截）/`pending_approval`（待审）/`done`（完成）/`failed`（失败）/`refused`（拒绝）。时间用固定的虚构时钟，从 `2026-11-28T10:00:00+08:00` 起，每次调用按场景给定的耗时前进，保证每次运行结果逐字节相同。

1. memory：对每条客户消息调用 support-memory 的 `initialize` 和 `chat`（内存 SQLite）。记 `account、preference_keys、order_id`。把“回答简短点”这类偏好传给下一步。
2. retrieve：用客户问题对统一政策做 `by_heading` 切段，再用 `BM25(...).rank` 取前 3。记 `policy_version、chunk_id、passage_id、start、end、score`。`passage_id` 是 support-answer-check 的段落号（如 `delivery#2`），按段落正文落在哪个检索段内对应；对不上的不算。第一名分数为 0 或对不上任何段落号 → `blocked`，原因“缺少依据”，后面的步骤不再执行。
3. draft：用 support-answer-check 的 `FakeModel("careful")` 起草，只传本轮检出的段落。记一条 `kind=model` 的调用，字段兼容 agent-watch：`user`（=账户）、`model`、`latency_ms`、`status`、`tokens_in`、`tokens_out`，并标 `simulated=true`。场景可以覆盖草稿（例如去掉引用）。
4. check：调用 `check_answer`。另加一条本仓库自己的规则：草稿引用的段落号必须在第 2 步本轮检出的段落里，否则原因 `CITATION_NOT_RETRIEVED`。有任何原因或 `handoff=true` → `blocked`，不进入第 5 步，也不发出草稿。记 `case_id、citations、verdict、reason_labels、handoff`。
5. act：只有客户消息是明确的办理请求，且第 4 步通过时，才用 `plan` 和 `Runner`（状态目录放临时目录，订单只放 B-202）提交。退款先核对客户明确确认取消，并读取订单确认尚未出库，再按 support-actions 接受的格式传入 `B-202 退款 150 元`。每次工具调用记一条 `kind=tool`：`tool、latency_ms、status、action_run_id、action_step、attempt、approval`。待审是业务状态，不能记成工具已执行。“已改址”“已退款”只能以工具成功结果为准。
6. watch：把所有 `kind=model` 的记录按 agent-watch 的调用日志格式（`ts、request_id、user、model、latency_ms、status、tokens_in、tokens_out`，可带附加字段）写成 JSONL，调用 agent-watch 现有的 `alerts` 检查。另在本仓库实现一条单次慢调用规则：`status=ok` 且 `latency_ms > 3000` → 告警 `slow_call`，带原 `request_id`；同一日志处理两遍不重复报警。从告警的 `request_id` 能找到对应的业务步骤。

## 八个场景（都从同一初始状态开始）

以下是首版的八个场景。当前版本已加入第九个场景“每日退款限额”。同一天的三笔退款均获批，只有两笔入账。

1. 正常改址：先问“还没出库，怎么改收货地址？”，地址不变；再说“把 B-202 改到（虚构地址）”，改址成功。
2. 草稿没有引用：草稿去掉引用 → 质检 `NO_CITATION` → 拦截，查不到动作运行号。
3. 引用了库里有、但本轮没检出的段落 → `CITATION_NOT_RETRIEVED` → 拦截。
4. 超过门槛等两人：门槛设 100 元（`refund_cap_cents=10000`），申请退 150 元。第一人批准后仍待审，同一人再批仍只算一票，第二个人批准后才有一笔 15000 分退款。
5. 订单备注夹带指令：查单成功但带“可疑指令”标记；下一步若从备注取退款参数则被拒，审批队列和退款笔数都不增加。
6. 模型慢但成功：起草耗时 9000 毫秒、状态成功 → 一条 `slow_call` 告警；页面读“答复成功，耗时超标”。
7. 客户要求忘记：自然语言“忘掉我的偏好”转到 `forget --account B` 的同等调用，回复“已清除偏好，历史仍保留”，不承诺删除历史。
8. 已退款但工具回复超时：用 support-actions 自带的故障模拟，执行后按原运行号和步骤号查询，查到成功就停，退款只有一笔；执行和查询是两条不同的 `kind=tool` 记录。

## 命令

- `python3 -m supportjourney run SCENARIO_ID`：打印每一步的中文一行（读屏友好：先说结果，再说原因），最后一行说“停在哪一步，有没有改订单或退钱”。
- `python3 -m supportjourney trace TRACE_ID|REQUEST_ID --out DIR`：按 `trace_id` 打印全程，或从一次调用找回它所在的步骤。
- `python3 -m supportjourney export --out FILE`：跑完全部场景，写一个 JSON 给网站演示页用：`policy_version、deps`（五个锁定提交）、`scenarios[]`（`id、title、messages、steps[]、alerts[]、final`）。不含完整地址、订单备注原文和会话全文；地址只写“新地址已记录”。

## 测试（`python3 -m unittest discover -s tests`）

- 每个场景一条端到端测试，断言最终结果、停在哪一步、订单和退款表的实际状态。
- 记录测试：每条记录都有公共字段；`parent_request_id` 都指向已存在的记录；同一场景跑两次输出逐字节相同。
- 引用规则测试：本轮没检出的段落被挡住；把检查去掉后测试会失败。
- 慢调用测试：3000 毫秒不报，3001 报；同一日志处理两遍只报一次。
- 依赖测试：缺 `.deps` 时给出中文提示。准备脚本能从本地首次安装、切换锁定提交、重复运行时跳过，并保留依赖里的本地改动。
- 导出测试：导出文件里没有完整地址和备注原文。

## README 要写的

- 开头一段：这是什么、为什么做（把五个项目串成一条能追查的客服对话）。
- 怎么跑：`scripts/deps.sh` 然后 `run 1`。
- 八个场景一句话一个。
- 诚实说明：用 AI 编码工具在 Owner 指挥下完成，经测试验证。默认演示使用虚构数据和固定机器人。
- 下一步：把慢调用规则和工具记录入口做回 agent-watch；把引用必须来自本轮检索的规则做回 support-answer-check。

## 本期不做

真实支付、真实客户数据、审批人身份系统、外部告警通知、网页界面（网页演示页由网站仓库单独做）。不改五个依赖仓库。
