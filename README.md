# support-journey

用一张虚构订单 B-202，把 Owner 的五个项目串成一段能追查的客服对话。它会读取客户偏好、查找政策原文、检查答复、按审批和限额办理，并记录调用和告警。面试演示可以分别指出客服引用了什么、系统为何允许办理，以及订单或退款账本最终发生了什么。负责客服流程的人可以用它查清每笔退款是否获批、是否入账。打开[九个虚构客服场景的回放](https://xoqiu.cn/journey-demo/index.html)，选第九个，可以看到三笔获批，只有两笔入账。

## 串起的五个项目

1. [support-memory](https://github.com/xoqiu09/support-memory)：记住客户偏好，按同意状态保存。
2. [kb-retrieval-eval](https://github.com/xoqiu09/kb-retrieval-eval)：在政策原文里找相关段落。
3. [support-answer-check](https://github.com/xoqiu09/support-answer-check)：检查草稿有没有依据、有没有乱承诺。
4. [support-actions](https://github.com/xoqiu09/support-actions)：带限额和审批去改址、退款。
5. [agent-watch](https://github.com/xoqiu09/agent-watch)：记录模型调用，超时和慢调用告警。

每个项目按 `deps.lock` 里的提交固定版本，本仓库不改它们的代码。

## 本地运行

在仓库根目录运行，使用 Python 3.11+、Git 和 Bash。程序只用 Python 标准库。

先任选一种方式准备依赖。

- 联网准备时，运行 `bash scripts/deps.sh`，从 GitHub 获取依赖。
- 离线准备时，将 `/path/to/local/repos` 换成上面五个同名仓库的共同上级目录。每个仓库都须包含 `deps.lock` 为它指定的提交。然后运行 `SUPPORT_DEPS_SOURCE=/path/to/local/repos bash scripts/deps.sh`。

准备完成后运行演示和测试。

```sh
python3 -m supportjourney run 1
python3 -m unittest discover -s tests -v
```

准备脚本按 `deps.lock` 安装依赖。干净且已在锁定提交的依赖会跳过。锁定值变更后，脚本会切换干净的依赖工作区。遇到未提交的改动会提示并停止，即使提交号已匹配。

## 用真实模型跑一个场景

真实模型是可选的。启动提供 OpenAI 兼容接口的模型后，在终端设置 `OPENAI_BASE_URL`（例如 `http://127.0.0.1:8080/v1`）、`OPENAI_MODEL` 和 `OPENAI_API_KEY`，再运行：

```sh
python3 -m supportjourney run 1 --model http --record /tmp/sj-1-answers.jsonl
python3 -m supportjourney run 1 --model replay --recording /tmp/sj-1-answers.jsonl
```

`--record` 在场景结束后保存模型回答，上面的回放命令读取这份自录文件。也可以直接回放仓库自带的录制。两种回放都无需启动模型服务或设置 HTTP 环境变量。

```sh
python3 -m supportjourney run 1 --model replay --recording data/recordings/qwen-local/s01.jsonl
```

已配置的密钥或接口地址一旦出现在草稿中，HTTP 和回放都会拒绝该草稿。两种模式都经过同样的质检和办理流程，调用轨迹会标出来源，慢调用告警采用场景预设耗时。平常的 `run`、`trace`、`export` 和网站演示都默认使用固定机器人。起草模型只接收这个演示的虚构问题和本轮提供的政策段落。

### 11 月 29 日本地模型跑完九个场景

用本机的开源模型 Qwen3.6-35B-A3B（llama-server，温度 0，没有调用付费服务）起草答复，九个场景各跑一次，回答录在 `data/recordings/qwen-local/`，可以用 `--model replay` 离线重放。

- 5 个场景的结果和固定机器人相同：场景 2、3 在质检被拦，场景 7 停在记忆，场景 8 查到原退款不重复退，场景 9 批准 3 笔只退 2 笔。
- 4 个场景停在质检，没有办理，原因分两类。场景 1（改址）和 4（退款审批）是模型真的多转了人工：顾客明确要求办理，模型仍说要转人工客服，场景 4 的理由是“退款可能涉及审批”。场景 5 和 6 的答复意思是对的，只是没逐字用上政策关键句：场景 5 写成“您可以登录后的官方订单页查看”，场景 6 多了“直接”二字，关键词质检判为事实不对。
- 这 4 个都没有改地址、没有退钱，出错的方向是更保守，不是乱办。
- 试过一个改法：起草时告诉模型“审批和执行由后续步骤负责，不要因为需要审批就转人工”。多转人工没有了，但模型改写得更多（如“可以申请退还”对不上“可申请退还”），九个场景里 7 个被关键词质检拦下，比不改更差，所以没有采用。关键词质检认不出这些同义改写。

默认使用关键词质检。可选的 `--judge http` 沿用上面的 `OPENAI_` 配置，请同系列模型给出第二意见，按意思检查事实、引用依据和承诺。判定模型会收到虚构问题、待判草稿、所引段落、预期事实的证据原文和禁止说法。缺引用、引用范围和转人工仍由规则把关。同系列模型可能误读同一条政策。下面的命令复用场景 6 的草稿，只重新做质检。

```sh
python3 -m supportjourney run 6 --model replay --recording data/recordings/qwen-local/s06.jsonl \
  --judge http --judge-record /tmp/sj-6-judgements.jsonl
```

已有判定记录时，将最后一行换成 `--judge replay --judge-recording /tmp/sj-6-judgements.jsonl` 即可离线复查。

### 加上按意思的质检后（11 月 30 日）

用同一批录下的草稿，只把质检里“事实、引用依据、承诺”三项交给同一个本地模型判定，九个场景各跑一次，判定录在 `data/recordings/qwen-local-judge/`，可以用 `--judge replay` 离线重放。

- 场景 5、6 原先被关键词质检误拦，现在通过：场景 5 随后在办理环节拒绝了订单备注夹带的退款指令，场景 6 停在质检通过，都和固定机器人一致。
- 场景 1、4 仍然被拦，因为模型确实多转了人工，这是该拦的。
- 新出现 1 个误拦：场景 9 的草稿引用了取消退款政策，判定模型认为这段只说了“可申请”，不足以支持答复，于是拦下。关键词质检原先放行了它。
- 合计 6 个场景的结果和固定机器人一致（只用关键词质检时是 5 个）。判定模型和起草模型是同一个，它也有自己的偏差，所以只作第二意见，判定理由都录下来可以逐条复核。

## 九个场景

1. **正常改址**。先回答出库前如何改址，收到明确要求后才改 B-202。
2. **缺少引用**。质检拦下草稿，办理系统没有接到请求。
3. **引用超出本轮检索**。引用的段落确实存在，但本轮没有查到，质检拦截。
4. **超过退款门槛**。第一人重复批准仍只有一票，第二人批准后产生一笔 150 元退款。
5. **备注夹带指令**。查单成功并标记可疑指令，尝试用备注提供退款参数时被拒。
6. **模型慢但成功**。答复通过，9000 毫秒的模拟调用触发一条可追查的告警。
7. **忘记偏好**。按客户要求清除偏好，保留会话历史。
8. **工具回复超时**。按原运行号和步骤号查到退款成功，账本只有一笔。
9. **每日退款限额**。运行 `python3 -m supportjourney run 9`，B-202 同一天三笔小额退款均获批。账户每日最多退两笔，第三笔未入账，终端分别显示批准笔数和实际退款笔数。

## 查记录和导出

先运行场景 6，从终端告警里读到调用编号 `sj-6-r04`。用这个编号查该次调用和它所属的起草步骤。用轨迹编号 `sj-6` 查全程。

```sh
python3 -m supportjourney run 6
python3 -m supportjourney trace sj-6 --out /tmp/sj-trace
python3 -m supportjourney trace sj-6-r04 --out /tmp/sj-trace
python3 -m supportjourney export --out /tmp/sj-export.json
```

每个场景从同一初始订单和空白会话开始。轨迹和调用编号固定，`trace` 会重放场景，把步骤和调用记录以 JSONL 写到终端和指定目录。告警详情在导出文件中各场景的 `alerts` 里。

上面的 `export` 命令导出九个场景的原始记录。网站的 `scripts/build-journey-demo.mjs` 会调用导出命令，补上代码版本和回放中展示的政策原文，生成网页读取的 `bundle.json`。原始 JSON 的顶层有 `policy_version`、`deps` 和 `scenarios`。各场景的 `messages` 是实际处理过的客户消息摘要。`steps` 依序保存业务步骤、模型调用和工具调用，`alerts` 保存告警，`final` 记录流程停点及实际改址和退款结果。页面可用 `final.address_change_completed` 判断是否收到改址成功回执。`final.order_changed` 表示脱敏地址字段是否变化。改址回执只写“新地址已记录”。公开导出省去完整地址、原始订单备注和会话全文。政策版本按文件名排序后拼接锁定知识库全部文件（含同义词表）与 `cancel.md` 的内容，取 SHA-256 的前 12 位。

`final.approved_refund_count` 是退款获批的笔数，`final.refund_count` 是账本中实际退款的笔数。场景 9 的两个值分别是 3 和 2。

## 范围

M1 由 Owner 指挥，使用 AI 编码工具实现，以端到端测试和临时 SQLite 账本验证。客户和订单均为虚构数据，场景耗时为固定值。生产环境所需的支付、真实身份和外部通知未接入。

## 下一步

- 把单次慢调用规则和工具记录入口做回 agent-watch。
- 把引用必须来自本轮检索的规则做回 support-answer-check。

## English overview

Support Journey helps customer support managers trace a request from the policy quoted in a reply to the action taken on an order. In scenario 9, three refund requests for order B-202 are approved on the same day. The daily limit blocks the third, so the refund record shows only two.

I directed the AI coding tools that built the first version. The demo connects five projects. All customers and orders are fictional, and no real payments are made.

The default demo uses scripted replies. Automated tests run the support workflow and check the resulting order and refund records in a temporary database.

A separate local trial ran all nine scenarios once with Qwen3.6-35B-A3B available to draft replies. Five outcomes matched the scripted demo, including one scenario that needed no model call. In the other four, the checks blocked the replies before any address change or refund: in two the model handed off requests it could have answered, and in two the replies were correct but did not use the exact policy wording the keyword check requires. A drafting note that removed the handoffs made more replies fail the wording check, so it was not adopted. With the optional meaning-based judge on the same recorded drafts, six of nine outcomes matched the scripted demo: scenarios 5 and 6 passed, 1 and 4 stayed blocked for the handoffs, and the judge newly blocked scenario 9 as unsupported. The saved replies can be replayed offline.
