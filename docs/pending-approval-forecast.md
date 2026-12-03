# 待签批预测

甘特图读取数据库中的预测结果。请求处理不执行排程求解。
预测计算由现有 FastAPI 进程内的后台线程执行，不需要独立服务或新增依赖。

## 数据与触发

- `pending_approval_snapshot` 保存最近一次成功结果、输入版本、生成时间、有效期、错误和执行租约。
- `pending_approval_change` 保存待处理的业务变更事件。
- 后端对排程输入表的写入会在同一事务中追加事件。业务回滚时，事件一起回滚。
- 后台每 3 秒检查一次，合并最近 2 秒内的连续修改。
- 后台领取事件时，只删除本次读取到的事件，不按最大事件编号清理，避免漏掉延迟提交的事务。
- 输入表清单统一维护在 `repositories/pending_approval_invalidation.py`。认证会话及预测结果写入不会触发重算。
- 服务启动时先初始化存储和事务监听，再启动其他业务后台任务。

外部数据库连接直接执行的 SQL 不经过后端监听。外部数据修复后，需显式请求预测刷新。

## 执行与一致性

数据库租约保证同时只有一个预测任务。租约有效期为 90 秒，计算期间每 20 秒续期。
进程退出后，其他进程可在租约过期后重新领取未完成任务。

计算采用 MySQL `REPEATABLE READ` 一致性读。后台只读试算复用正式排程规则，
不创建正式时间槽，不修改任务状态。预测求解使用 2 个搜索线程；正式排程保留原有配置。
如果正式排程已经运行，后台预测推迟至下一轮检查。

正式排程使用 `approval_mode="formal"`，按签批依赖排除未签批下游。
项目计划顺序只约束本次可执行任务，未签批分支不能抢占正式位置或扩大资源让位范围。
明确选择仍依赖未签批方案的任务时，返回错误，不绕过依赖。

后台预测使用 `approval_mode="forecast"`，保留预计签批时间，并以已有正式排程为占用基础。
预测结果可以超过结题日期，用于评估交付风险。预测求解不会反向移动正式任务。
预测准入按有效前置依赖判断，复用排程引擎的签批节点穿透和汇总任务叶子展开规则。
前置任务须已有有效结束时间或属于同批预测。前置任务仍待处理且未排程时，
该任务的待签批下游暂不进入预测；同一项目其他计划的时间槽不能使该分支通过准入。
前置任务已完成却缺少实际结束时间，或已排程却缺少有效结束时间时，明确返回数据错误。
错误包含项目、计划和任务名称，不使用当前时间或估算时间替代缺失值。
独立交期校验使用 `approval_mode="immediate"`，忽略预计签批时间，检查全部相关工时能否按期完成。
正式保存和签批不以前述假设校验作为排程前提。

发布结果前同时检查执行租约、输入版本和未处理变更。
输入已经变化时，丢弃计算结果，继续处理最新输入。
独立分组分别计算。部分分组失败时，发布成功分组的新预测并移除失败分组的旧预测，
同时保存具体错误。接口仍返回 `status="error"`，不能把部分结果显示为全部成功。
全部分组失败时保留最近一次成功结果。出现上述错误后均在 1 分钟后重试，
包括部分结果尚未过期的情况；重试进程退出后，租约到期仍可重新领取。
新业务变更或手动重试可以提前结束失败等待。

预测在下一个排程时间单位边界失效。时间单位复用排程引擎的 `TIME_UNIT_MINUTES`，
目前为 30 分钟，包含跨日更新。无业务修改时也会重新检查。

## 接口与界面

- `GET /api/v1/approval-gates/pending-forecast/snapshot` 返回状态、输入版本、结果版本、生成时间、错误和预测段。
- 旧的 `GET /api/v1/approval-gates/pending-forecast` 保留列表格式，同样只读取保存结果。
- `POST /api/v1/approval-gates/pending-forecast/refresh` 返回 202，只提交更新事件，不等待求解。

翻页、切换视图和每 30 秒的页面刷新只读取结果。
正式甘特图不等待预测读取完成。预测读取超时时间为 5 秒。
更新期间保留旧预测，并显示“预测更新中”和生成时间。
后端读取旧结果时，立即排除已签批、已正式排入、已完成或已取消的任务。
错误显示具体原因与“重试”操作，不将失败结果当成空预测。

## 验证

在仓库的 `server` 目录执行：

```bash
../.venv/bin/python -m pytest tests/test_formal_approval_scheduling.py tests/test_pending_approval_snapshot.py tests/test_pending_approval_capacity.py tests/test_pending_approval_forecast.py tests/test_pending_approval_scope.py
```

在仓库的 `web` 目录执行：

```bash
npm test -- src/pages/useInstrumentGanttData.test.ts src/pages/usePendingApprovalForecast.test.ts
npm run build
E2E_BASE_URL=http://127.0.0.1:5889 npm exec playwright -- test e2e/instrument-gantt-forecast.spec.ts e2e/instrument-gantt-night-run.spec.ts --workers=1
```

浏览器测试使用模拟接口，不修改业务数据库。生产首次切换前应生成首份预测。
