# 工作流审批与验证

Cirven 在宿主核对当前工作流、阶段、上游审批版本和执行回执。测试阶段逐项核查已审用例和对应动作。缺失、过期或尚未确认的回执阻断审批。人工实测必须记录实际观察。补测可以沿用当前阶段和仍有效的独立检查。

交付沿实际采用的审批链核对需求、通过标准、用例和结果。已测试的程序与交付文件的路径及摘要对应。程序在嵌套 ZIP 里时，宿主也检查通往该程序的显式目录和内层 ZIP 的权限。旧交付无法通过复核时，完整凭证和整包暂停生成，原件仍可按字节取回。

![Cirven 的测试审核待办，显示两项需处理的检查](screenshots/workflow-review-tasks.png)

图片来自 Windows 桌面上的隔离测试项目，使用合成数据。

## 本地回归

按 [开发说明](DEVELOPMENT.md) 安装 Python 3.10 开发依赖，从仓库根目录运行：

```bash
python -m pytest -q tests/test_review_invariants.py tests/test_review_tasks.py \
  tests/test_container_workflow_rerun.py tests/test_nested_delivery_access.py \
  tests/test_delivery_executable.py tests/test_delivery_coverage.py
```

测试通过本地流程 API 走审批、重复引用、补测和交付路径。容器采集使用受控夹具。在有 bsdtar 的非特权 POSIX 环境中，附带用例还会以保留权限的方式实际解包并启动示例程序。
