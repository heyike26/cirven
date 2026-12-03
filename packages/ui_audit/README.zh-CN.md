# Cirven 多窗口 UI 自测

同一套清单可登记软件的窗口、弹窗、带输入与预期输出的场景，以及不同窗口尺寸和语言。结果逐场景、逐配置记录。产品代码和测试数据可分别迭代。

## 运行

在源码根目录运行，或者用 Windows 安装包内的 Python 运行同一个脚本。输出目录应为新目录。

```sh
python scripts/ui_audit.py path/to/manifest.json --origin http://127.0.0.1:8000 --output ui-run-01
python scripts/ui_audit.py path/to/manifest.json --origin http://127.0.0.1:8000 --surface workflow.station.join --profile compact --output ui-run-02
```

可用入口：

| 驱动 | 环境 | 输入 |
| --- | --- | --- |
| `web` | Web 或共享 Chromium 渲染器。需要测试环境已安装 Playwright 与 Chromium | `--origin` |
| `cdp` | 已打开的隔离 Electron 或 Chromium 窗口。通过指定标题、页面路径或唯一 CSS 标记匹配 | `--cdp http://127.0.0.1:调试端口` |
| `native` | Windows UI Automation。要求目标进程可由当前桌面会话访问，并提供可访问名称或 AutomationId | `--native-process PID` |
| `hmi` | 已登记的 Qt 或 LVGL 探针。真实输入、实际前后状态和帧摘要 | `--hmi-registry path/to/registry.json` |

`--snapshots` 保存 Web/CDP 检查点与末态附图，默认仅保存失败画面。HMI 输出真实帧摘要。Windows UI Automation 输出窗口句柄、进程出生时间、位置、控件矩形和操作结果。浏览器尺寸使用 CSS 像素，Windows 原生尺寸使用 UI Automation 窗口边界读数。两者各自绑定所测环境。

`audit.json` 保留 PASS、FAIL、BLOCKED、NOT_RUN 和实际耗时。未执行场景不会因其它场景通过而计为通过。`--require-complete` 要求整份清单通过，部分执行仍保留全清单的未测状态。

## 用于其他项目的覆盖清单

每款软件先单独确认应该验收的窗口、弹层、内页和关键状态。将窗口或状态的稳定编号、所需驱动和配置放在独立文件，测试脚本另存。下面的清单要求同一个校准子窗在宽窄两种配置下都经过实际验证。

```json
{
  "schema": "cirven.ui-inventory.v1",
  "app": "Device console",
  "strict_windows": true,
  "required": {
    "calibration.window": {"driver": "web", "profiles": ["desktop", "compact"]}
  }
}
```

```sh
python scripts/ui_audit.py ui-tests.json --inventory ui-inventory.json \
  --inventory-only --output ui-plan-check
python scripts/ui_audit.py ui-tests.json --inventory ui-inventory.json \
  --origin http://127.0.0.1:8000 --web-workers 3 --require-complete --output ui-full-01
```

预检在启动任何驱动前给出缺失组合、错误驱动、只有占位的场景和未登记新增组合。退出码为 0 表示用例已齐备，报告的 `complete` 仍为 false。实际执行通过后，`--require-complete` 才放行全部窗口。修复后的定向复测须沿用原执行清单和原覆盖清单，报告会验证两份文件摘要。每份项目清单按实际产品入口核对，运行中出现的未登记子窗仍由执行器拦住。Cirven 的基线见 [产品覆盖清单](../../fixtures/ui-audit/cirven.inventory.json)。

独立覆盖清单中的 `strict_windows: true` 统一开启 Web/CDP 的顶层文档、HTML 弹层、浏览器原生提示和可见嵌入文档检查，并开启 Windows UIA 的同进程子窗检查。执行清单中的单项开关无法放宽这项审核策略。使用 `frames` 和 `windows` 给实际子窗登记定位，在相应文档或窗口核对真实读数、操作后的状态或必要布局。`audit.json` 的 `inventory.strict_windows` 记录这次的策略。Qt/LVGL 继续使用探针、可核查的业务结果与帧证据。

检查覆盖清单指定的路径、尺寸和状态，以及这些路径在观察点打开的窗口。隐藏入口、未经过的业务分支或其他进程的系统窗口需要相应场景与驱动。独立数据可用不同浏览器上下文合批；只对确认互不影响的 Web 用例设 `parallel_safe: true`，共享设备和原生桌面仍按顺序执行。

### 固定已审执行场景

审核关键用例后，把预检报告该组合的 `results[].scenario_sha256` 写入独立清单相应窗口的 `scenario_sha256` 对象。键名为配置名。窗口选择固定摘要时，需为该窗口列出的每种配置分别登记。例如先审核桌面和窄窗场景，再分别登记 `"scenario_sha256": {"desktop": "已审桌面场景摘要", "compact": "已审窄窗场景摘要"}`。两个值都使用报告中的完整 64 位小写十六进制摘要。

摘要覆盖步骤顺序、预期输出、驱动入口、执行选项、当前配置以及清单共享设置。其它窗口的步骤、缩进和窗口用途文案可以独立修改。对象键按输入顺序保留，因为测试程序可能观察到配置写入顺序。登记后，少一步、改期待值、改配置或为该窗口添加未审核的组合，都会使对应选中用例在启动驱动前报告 `BLOCKED`。报告的 `inventory.scenario_bindings` 可核对预期与实际摘要。预检仍只确认登记，实际通过仍需执行用例。

变更执行方式时，先审核新步骤和配置，再更新独立摘要。使用工作流 MCP 时，同时固定执行和独立覆盖清单的文件摘要。本机目标、外部探针和实际被测版本继续通过已登记预设及运行回执核对。

## 清单最小示例

```json
{
  "schema": "cirven.ui-audit.v1",
  "app": "Control panel",
  "profiles": { "compact": { "viewport": [390, 740], "locale": "zh-CN" } },
  "surfaces": [{
    "id": "alarm.ack",
    "driver": "web",
    "profiles": ["compact"],
    "path": "/control",
    "steps": [
      { "op": "click", "target": { "role": "button", "name": "确认告警" } },
      { "op": "text", "target": { "role": "status" }, "value": "已确认" }
    ]
  }]
}
```

Web 定位支持角色与名称、标签、`test_id` 和 CSS。弹窗可作为 `within` 限定范围。`click` 可声明 `popup`，后续步骤用 `page` 指定真正打开的窗口。`layout` 为当前区域指定首屏必达控件。`mark` 与 `stable` 核对几何及滚动位置。Windows UIA 的定位使用 `{"id":"automation-id"}` 或 `{"name":"控件名称"}`，调用按钮使用 `invoke`，补齐独立状态断言。实际 Cirven 清单见 [cirven.json](../../fixtures/ui-audit/cirven.json)。

测试上传时可以用 `attach` 点击实际文件选择按钮，由浏览器接收只含测试数据的内存文件。每次可提供 1–8 个 UTF-8 文件，内容合计最多 2 MiB。为结果单独登记断言，并从应用回读保存的字节或摘要。

```json
{
  "op": "attach",
  "target": {"role": "button", "name": "选择文件"},
  "value": [{"name": "reading.txt", "mime": "text/plain", "text": "48.5 Hz"}]
}
```

## 从工作流调用

通过「管理工具与 MCP」登记本机连接器，在所需阶段授权，命令为项目采用的 Python 加绝对路径 `scripts/ui_audit_mcp.py` 和预设登记文件。固定启动脚本、实际导入的源文件、预设登记及其引用摘要。预设中的示例项目文件路径请替换为实际绝对路径，`sha256` 为对应文件字节的摘要。

```json
{
  "alarm-smoke": {
    "manifest": { "path": "/project/ui-tests.json", "sha256": "填入文件的 SHA-256" },
    "origin": "http://127.0.0.1:8000",
    "surfaces": ["alarm.ack"],
    "profiles": ["compact"]
  }
}
```

按驱动可登记本机 `origin`、`cdp` 或带文件摘要的 `hmi_registry`。登记 `evidence_root` 后可保留每次执行的报告和失败图。`cirven_ui_audit` 只接收已登记场景名，例如 `{"scenario":"alarm-smoke"}`。验收动作使用 `mcp_response`，JSON Pointer 填 `/suite`，预期包含固定预设、清单摘要、`verdict: "pass"` 及非空的逐窗口和配置 `PASS` 列表。工作流回执保存实际报告的 SHA-256。包内和外部原生 Windows 进程当前通过命令行显式选定 PID。要将整个清单作为阶段验收时，给预设设置 `"require_complete": true`。清单中存在任一失败、受阻或未测组合时，该预设只会返回 `incomplete`。

使用独立覆盖清单时，在预设中增加形如 `"inventory":{"path":"/project/ui-inventory.json","sha256":"…"}` 的文件绑定。审批的 `/suite` 预期一并加入 `inventory_sha256`。即使仅选择部分用例，任何登记差项都会令该预设返回 `incomplete`，响应中按窗口列出差项。

## Cirven 工程阶段自测

在源码开发环境中，可用 [工程链自测入口](../../reports/ui-audit-engineering-chain-601/README.zh-CN.md) 启动隔离 API，生成当前合同的完整审批链，并在同一批次让用例进入各自的阶段子会话。其它应用仍用自己的清单和运行目标。

## 核对新窗口与定向复测

### Web 和 Electron 的只读盘点

为新项目起草验收清单，可用一次命令读几个显式入口，或者盘点隔离 Chromium/Electron 实例中已经打开的窗口。

```sh
python scripts/ui_audit.py --discover-browser --origin http://127.0.0.1:8000 \
  --entry /dashboard --entry /calibration --ready-css "[data-testid=ready]" --output ui-discovery
python scripts/ui_audit.py --discover-browser --origin http://127.0.0.1:8000 \
  --cdp http://127.0.0.1:9222 --output ui-open-windows
```

结果 `discovery.json` 逐窗记录 CSS 视口、文档树、当前弹层、交互控件、读数和画布的位置。有唯一的 HTML ID 或 `data-testid` 时，给出可复制到既有测试清单的定位。重复定位需要补稳定标记。嵌入窗口同时记录外壳与祖先的渲染状态，局部坐标供进一步检查点击遮挡。盘点只读配置源内的界面结构和标签，并保留附加窗口的当前状态。读数的实际值与画布内部画面由后续断言验证。

默认每个文档最多读取 128 个控件，`--control-limit 0` 只读文档与弹层。触及上限或有入口读取失败时返回 `PARTIAL`，无观察结果时返回 `BLOCKED`。独立浏览入口每次使用新会话，附加入口读取当前页面状态。懒加载控件、收起的弹层、原生系统对话框和后续导航仍需相应用例到达。Windows 原生应用继续使用下文的 PID 盘点，自绘或板卡 HMI 继续使用登记过的运行环境探针。三个观察状态均保持 `complete:false`。是否通过由独立覆盖清单和实际输入输出断言决定。

Web 和 CDP 中通过 `popup` 打开的窗口会记录实际观察到的顶层文档。观察到完整加载后会记录新实例，即使 URL 相同。需要给每个实例做一个直接位于该文档中的可见断言。主窗场景可设置 `"verify_documents": true` 启用同一检查。单页应用只切换 hash 或通过 `history.pushState` 更新地址时仍是同一文档，业务视图继续用独立场景或弹层断言覆盖。

报告中的 `window_documents` 逐条给出窗口编号、路径、首次观察步骤和有效断言步骤。`assertion_step: null` 表示该实例缺直接证据，场景会失败。外部来源的文档由 `window_document_issues` 报告。检查基于场景步骤及结束时的短观察窗口。

在浏览器场景中，用 `popup` 声明点击后打开的真实窗口。随后使用 `page` 在该窗口执行可见的正向断言，例如核对已加载的数据、输入值、键盘焦点或可点击布局。主窗口的断言与隐藏元素的文本不能代签新窗口。报告里的 `window_assertions` 记录新窗口及首个正向断言序号。

在场景对象上设置 `"verify_dialogs": true`，执行器会逐步骤核对页面 DOM 中观察到的 HTML `dialog`、ARIA `dialog` 和 `alertdialog`。报告里的 `dialog_coverage` 为每次观察到的打开分配 `instance`，并逐标题写入首次出现和正向断言步骤。同一弹窗内切到另一标题时，新视图须有自己的弹窗内正向断言。一次打开中返回已核对的同名视图，会继续使用同一视图记录。观察到关闭后重开，或两个同名弹窗同时打开，则分别核验。动作后留短暂的事件收集窗口，默认 200 毫秒，可在清单顶层通过 `window_observation_ms` 调到 50–2000 毫秒。更慢的异步路径应该以明确的业务状态等待，测试仍需登记进入窗口的动作。DOM 采集覆盖本次走到的顶层文档与观察点。原生 Windows、Qt 与 LVGL 继续使用各自的窗口及状态证据。

```sh
python scripts/ui_audit.py path/to/manifest.json --origin http://127.0.0.1:8000 \
  --rerun-from ui-run-01/audit.json --output ui-run-02
```

复测要求清单字节相同，限定上次实际选中且失败或受阻的窗口–配置组合。修复软件后可按同一清单复跑，亦可用 `--surface` 或 `--profile` 继续收窄。新报告记录旧报告摘要。上次通过的项在本次标为未测，全量验收仍用 `--require-complete`。

### 原生 Windows 跨窗

在原生场景中保留主窗口的 `window`，并以 `"windows": {"measure":{"name":"Measurement"}}` 登记同一测试进程里的其它窗口。动作默认在主窗口，使用 `"window":"measure"` 将单步指向测量窗口。一个场景可以让主界面打开子窗，在子窗核对读数并提交，再回主界面检查实际结果。每个登记窗口分别核对句柄和可见的正向断言。使用 `"windows":{}` 可要求观察点上只出现主窗口。报告的 `window_coverage` 提供观察与断言步骤。系统或其他进程代开的窗口需要单独的驱动和场景。

连续选中的原生用例会在同一个 Windows 驱动进程中按清单顺序执行。每个用例重新定位窗口，从零计算断言与覆盖，回执统一绑定测试进程的 PID、启动时间与程序路径。`execution.native_driver_launches` 记录实际启动次数，整套 `elapsed_ms` 包含驱动启动耗时，单项耗时从用例进入驱动后计。驱动中断时保留已经收到的完整回执，其余用例标为 `BLOCKED`。如果中断前可能已经触发业务操作，核对实际状态后再从独立测试数据复跑。

### 接入其他 Windows 软件

在 Windows 交互会话中启动专用的测试实例，取得其 PID。先打开想登记的窗口和弹窗，再运行一次发现。随后切换到只在特定操作后出现的状态，使用新的输出目录重复发现。

```powershell
python scripts/ui_audit.py --discover-native --native-process 12345 --output ui-discovery-01
python scripts/ui_audit.py --discover-native --native-process 12345 --control-limit 0 --output ui-windows-01
```

`discovery.json` 记录目标程序、PID、进程出生时间、窗口句柄、尺寸以及可直接复制到清单的 `selector`。默认每窗浏览最多 128 个 UI Automation 节点，可按窗数与控件复杂度调到 256。每次最多检查 48 个可见顶层窗口，驱动总时限为 25 秒。只盘点窗口时设置 `--control-limit 0`，该次控件范围标为 `SKIPPED`。

工具只读取所选 PID 的当前窗口，不点击、不带起其它进程、不采集图像或输入控件的值。报告会保留窗口标题和 UI Automation 可访问名称，请使用测试数据。最小化、不可访问、窗口集变化、枚举超限或存在跨进程子树时，逐窗给出差项。重复且无法用另一个属性区分的控件保留空定位。请在软件中补稳定的 AutomationId，或用适配该渲染技术的 CDP、Qt/LVGL 探针补测自绘内容。

该报告是覆盖清单的取材记录，`complete` 始终为 false。将实测窗口和状态登记到独立覆盖清单，为每个场景编写输入、动作和独立预期输出，再执行 `--require-complete`。让结果继续反映尚未走到的弹层、系统代开的窗口以及无可访问树的区域。

### 非模态浮层、重载与圈画

开启 `verify_dialogs` 后，可通过 `floating_regions` 登记自绘面板、悬浮对话等特定 CSS 区域。每次打开的实例都会独立检查。普通页面上的分组无需登记。

`reload` 重新加载当前页，并继续检查重新打开后的文字、草稿或其他已审结果。`stroke` 使用实际鼠标输入，可以在画布、板卡模拟界面或批注区域内操作。为步骤指定语言、角色、标签或 CSS 定位，并在 `value` 中列出 2 至 256 个相对位置，例如 `[[0.1,0.2],[0.6,0.2],[0.4,0.7]]`。用后续断言核对实际结果。

对于保持较大透明窗口来承载小控件的 Electron 工具，CDP 配置可写 `"viewport": "attached"`。执行器从唯一附加目标记录 `observed_viewport`，布局和控件命中仍可单独断言。固定像素合同继续登记数组，例如 `[800,600]`。

### 浏览器原生确认、输入和离开提示

在隔离 Web 或 CDP 场景设置 `"verify_browser_dialogs": true`。在触发动作的 `browser_dialogs` 数组中按顺序登记至多八条，使用准确的类型、文字和 `accept` 或 `dismiss`。以下片段实际点击仪表的应用按钮，确认后读取新的读数。

```json
[
  {"op": "click", "target": {"css": "#apply-calibration"}, "browser_dialogs": [
    {"type": "confirm", "message": "Apply calibration?", "action": "accept"}
  ]},
  {"op": "text", "target": {"css": "#reading"}, "value": "48.5 Hz"}
]
```

支持 `alert`、`confirm`、`prompt` 和 `beforeunload`。输入框要登记 `default`，接受时需要 `input`。浏览器自带离开提示按事件的实际文字登记，Chromium 可返回空串。触发动作后、下一次操作前需要在同一窗口或该动作登记打开的子窗核对可见文本或值。报告记录观察到的步骤、窗口、类型、文字摘要、是否匹配及实际操作。多出、缺少、文字不符或来源窗口不符都会使场景失败。意外事件按取消方向结束，避免处理掉错误提示后继续按通过计分。

浏览器给此驱动的原生提示事件只标记所属窗口。预期提示用于无嵌入文档的顶层页。子窗先按原场景打开，再在明确的子窗步骤触发提示。页面内的 HTML 弹窗继续用 `verify_dialogs`，桌面系统对话框使用相应原生驱动。

## 独立 Web 用例加速

适用于自有软件的隔离测试实例。确认某个 Web 场景及其不同配置可以同时执行，互不写入共享账号、文件、数据库状态或硬件后，在对应场景设置 `"parallel_safe": true`。本地命令可请求 2–4 个 worker，工作流的已登记预设可设置 `"web_workers": 3`。缺省为串行。

```sh
python scripts/ui_audit.py ui-tests.json --origin http://127.0.0.1:8000 \
  --web-workers 3 --require-complete --output ui-full-01
```

并行用例各使用独立浏览器上下文。共享用例及 CDP、Windows UI Automation、HMI 沿执行顺序运行。并行批次完成后再进入后续批次。报告按清单顺序保存窗口、配置、实际结果、耗时和证据。任何失败或未测项仍会阻止全量通过。继续使用 `--rerun-from` 可按原清单只复跑失败或受阻用例。

Python 测试夹具可给 `audit()` 提供 `runtime_session_storage` 字典或逐案例回调。该初值只在新建 Web 标签页注入一次。之后清除、重载和重开由应用自己的会话存储决定。带逐案例回调的执行保持顺序，便于独立准备和核对外部状态。

Web 和 CDP 的业务 `text`、`value` 检查要求对应控件实际可见。普通元素的文本取页面展示文字，隐藏和全透明控件不能满足正向断言。需要检查某控件确实收起时，明确登记 `hidden`。涉及裁切、覆盖和点击命中，请在相应窗口登记 `layout`。

## 检查嵌入式 Web 面板和文档预览

在 Web 或 CDP 场景声明 `frames`，执行器会在已走到的窗口中记录可见的 iframe。实际出现的每个内页文档都要有自己的正向断言，出现漏登记、重复实例未检查、目标路径不符或已登记内页没出现时，场景失败。父框架、外壳或其它同名窗口的断言不能覆盖内页。启用 `verify_dialogs` 时，内页弹窗逐实例、逐视图核验。

```json
{
  "frames": {
    "meter": {"css": "iframe#meter", "path": "/device/live"},
    "calibration": {"css": "iframe#calibration", "path": "/device/calibration", "parent": "meter"}
  },
  "steps": [
    {"op": "text", "frame": "meter", "target": {"css": "#actual-frequency"}, "value": "48.5 Hz"},
    {"op": "text", "frame": "calibration", "target": {"css": "#offset"}, "value": "+0.2 Hz"}
  ]
}
```

`path` 使用与宿主同源的精确路径，比对时忽略查询参数和片段。宿主通过 `srcdoc` 生成的文档登记为 `"path": "about:srcdoc"`。子框架若重新加载或替换为新文档，即使路径相同，也要重新取证。使用 `"frames": {}` 检查所走路径是否意外显示任何 iframe。旧清单省略 `frames` 时，沿用顶层文档检查。

报告的 `frame_coverage` 包含窗口、内页、文档实例、路径、首次出现和首次有效断言步骤，`frame_issues` 为未解决项。请用有预期结果的测试数据覆盖常用入口、错误与恢复。执行器在实际测试步骤和现有收尾观察点取证。需检查延迟出现的内页时，登记明确等待它的测试步骤。跨源面板应在获授权的目标上单独测试，原生 HMI 继续通过对应探针执行。
