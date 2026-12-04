## 4. 调度与状态机

任务状态（文档 12 态 + 补充 `Paused`）：

```
Draft → Planning → Ready ⇄ Assigned → Running → Reviewing → Completed
                     ↓                   ↓          ↓
                Waiting Approval ←───────┘      Retrying → Ready
                     ↓                             ↓
                  Blocked                       Failed
```

关键行为：

- **依赖解锁**：`Blocked` 任务在所有前置 `Completed` 后自动转 `Ready`（`Decomposer.refresh_blocked`）。
- **并发控制**：`orchestrator.max_workers` 决定全局执行槽位，
  `orchestrator.project_max_parallel` 限制单个项目同时跑几个，防止一个项目吃满全部槽位。
- **审查门禁**：Reviewer 只拦「真的没交付」（空产出 / 占位句 / 执行器失败）；
  形态问题（缺原生字段、只交文件路径、没写 findings、高危没附证据）降级为**提示**，
  不阻断、不重试（详见 §5.2）。
- **失败处理**：`Replanner` 判断 retry（同 Agent，放回候选池）/ reassign（排除已失败 Agent）/ fail（超上限或不可恢复）。
- **无 Agent 可用**：任务保持 `Ready` 并退避 1.5s 重试，600s 仍无解才判失败（`orchestrator.no_agent_wait`），避免项目永久悬挂。
- **死局收敛**：上游失败后下游会永久 `Blocked`，一旦没有任何"可能推进"的任务，
  调度器会把阻塞任务记为失败并正常收尾——否则项目会永远挂在 `Running`。
- **预算熔断**：`quota.project_token_budget` 用尽后项目转 `Paused`，不再继续烧模型调用。
- **重启恢复**：进程重启会把残留 `Running` 执行标记 `Interrupted`，任务退回 `Ready`。
- **人工重排队**：`POST /api/tasks/{id}/retry` 把任务改回 `Ready`；如果项目已经收尾
  （`Completed / Failed / Partially Completed / Cancelled`），会同时把项目拉回 `Running`
  并记一条 `project.resumed` —— 否则 `tick()` 只看 `Planning/Running/Reviewing`，
  点了重排队会永远停在 `Ready`，界面表现为"什么都没发生"。
- **单任务超时**：`orchestrator.task_timeout` 默认 **3600s**，只作兜底，不再限制正常作业。

---

