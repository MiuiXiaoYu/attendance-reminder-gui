# 飞书考勤打卡提醒（GUI + 本地脚本）

本地常驻程序：读取飞书考勤里每个班次的上班/下班打卡时间，在打卡前后查询打卡状态，
未打卡时通过**飞书应用机器人**给自己发交互卡片提醒；提供图形界面，最小化后驻留**系统托盘**。

![概览](docs/gui-overview.png)

![提醒日期（星期勾选实时高亮）](docs/gui-weekdays.png)

![应用与提醒人（App Secret 掩码显示）](docs/gui-app.png)

## Windows 可执行文件

已打包为单文件 `FeishuAttendanceReminder.exe`（发布目录 `release\attendance-reminder-exe\`，含 `config.example.json` 和说明文档）。

- 双击 exe 启动 GUI；首次运行会在 exe 所在目录自动从内嵌模板创建 `config.json`。
- 配置、日志、`state.json` 都放在 **exe 所在目录**，不会写入临时解压目录。
- GUI 点击「启动提醒」时，exe 会以自身的 `--service` 模式启动无控制台后台提醒进程；`--service --once --dry-run` 可用于命令行干跑。
- 使用前该电脑仍需安装并登录 `lark-cli`（考勤查询使用用户登录态）；发送消息走配置的 App ID / App Secret 或旧版默认 profile。
- 重新构建：`pip install -r requirements-build.txt` 后运行 `.\build_exe.ps1`。

## 快速开始

```powershell
cd <项目目录>\attendance-reminder-gui

# 图形界面（推荐）
python attendance_gui.py
# 或者直接双击 run.bat（用 pythonw 启动，不留黑窗）
```

打开 GUI 后，在「概览」页点击 **▶ 启动提醒**；关闭窗口（X）或点最小化会隐藏到系统托盘继续运行，
真正退出请用托盘右键菜单 →「退出」。托盘左键单击可恢复主窗口。

首次运行如果目录中没有 `config.json`，程序会自动从模板 `config.example.json` 复制一份。模板中的个人字段为空，
请先在「应用与提醒人」页填写你的 **App ID / App Secret** 和提醒人。**考勤用户 ID（`employee_id`）**也在该页：
点击「填入当前登录用户」会自动用 `lark-cli contact +get-user --as user` 获取当前登录用户的 `user_id` 并保存；
首次启动时若该字段为空，程序也会自动尝试一次。也可以手动填写，或在终端执行 `lark-cli contact +get-user --as user` 查看 `user_id`。
`config.json` 含密钥，已在 `.gitignore` 中排除。

**重复启动检测**：程序是单实例的。已经运行时再次双击 `run.bat` 或执行 `attendance_gui.py`，
不会打开第二个窗口/托盘图标，而是自动把已有窗口显示出来；如果已有窗口无法唤起则提示“已在运行，请查看系统托盘”。
提醒服务进程也带单实例锁，同一状态文件不会被重复启动，避免重复发卡。

首次使用如果换了一台电脑且缺少依赖：

```powershell
pip install -r requirements.txt
```

（Tkinter 是 Python 标准库；本机 bundled Python 已安装 pystray 和 Pillow。）

只想要命令行版：

```powershell
python attendance_reminder.py --dry-run   # 干跑：只写日志，不发消息
python attendance_reminder.py             # 正式常驻
# 或双击 run-cli.bat
```

## GUI 功能

| 页签 | 内容 |
|---|---|
| **概览** | 服务启停、下一次提醒时间、当前生效设置摘要、今日打卡安排表（打卡时间/类型/状态/考勤结果/已发卡片/下次动作）、最近 150 行运行日志 |
| **提醒日期** | **左键点击日历不执行任何操作**；**右键点击日期**打开菜单，可「开启提醒」（**淡绿色底色**，覆盖星期勾选、即使该星期未勾选也照样开启）、「设为不进行提醒」（**淡红色底色**）或「恢复默认」；手动输入指定日期同样加入开启列表；「按星期重复」勾选周一~周日（可选），勾选后左侧日历对应星期日期立即实时变淡绿色；同时指定日期与星期时取**并集**；不提醒日期始终显示淡红色且优先级最高；「清空全部标记」同时清空开启与不提醒日期。**日期与星期的任何修改都会立即自动保存到 config.json（无需点击保存设置），如果提醒服务正在运行会自动重启使其生效** |
| **时间规则** | 默认时间规则：打卡前 N 分钟发绿卡、打卡后 N 分钟发红卡、之后每 5 分钟重复红卡、**延迟提醒时间上限**（默认 180 分钟，只在该时长内重复提醒；0=不限制）、迟到启动宽限、监控上班/下班、跨夜持续提醒；高级项：轮询间隔、考勤安排刷新间隔、失败重试间隔 |
| **应用与提醒人** | 配置**考勤用户 ID（`employee_id`，可通过「填入当前登录用户」自动获取）**和发送应用的 **App ID** 和 **App Secret**（Secret 输入框以圆点掩码显示、禁止复制/剪切，界面不显示明文）；提醒人支持直接填写 `open_id`，或**输入姓名自动搜索并填入 open_id**（见下方说明）；可用当前 App 凭证点「验证」查询姓名（需应用通讯录权限），或直接「发送测试卡片」确认；两项都留空时兼容旧 `lark-cli` 默认 profile |

底部 **保存设置**：校验后原子写入 `config.json`；如果提醒服务正在运行，会自动重启以应用新配置。提醒日期页的日期/星期修改，以及「应用与提醒人」页的考勤用户 `employee_id`、App ID、App Secret、提醒人 open_id / 姓名修改都会**自动保存**，不需要点这个按钮；「时间规则」页修改后仍需点「保存设置」。`employee_id` 为空时无法保存或启动提醒，界面会提示先获取/填写。
修改了表单但没点保存时，直接点「启动提醒」会先自动保存。

## 系统托盘

- 点击窗口最小化按钮或关闭（X）：窗口隐藏到系统托盘，提醒服务继续运行（如果已启动）。
- 左键单击/双击托盘图标或右键菜单「显示主界面」：恢复窗口。
- 右键菜单：显示主界面 / 启动或停止提醒 / 退出。
- 选择「退出」会先停止提醒服务再退出。

## 提醒开关记忆

- 点击「启动提醒」/「停止提醒」时，程序会把提醒服务的开关状态写入 `config.json` 的 `service_last_running`；托盘菜单切换同样记录。
- 正常退出程序时，会按退出前的实际运行状态再保存一次。注意：关闭窗口（X）只是最小化到托盘，程序并没有退出，提醒会继续运行。
- 下次启动时，如果上次退出前提醒在运行，程序会自动启动提醒；如果上次退出前是停止状态，则保持停止。可通过 `config.json` 的 `remember_service_state` 设为 `false` 关闭自动恢复。
- 若启动时缺少 `employee_id`，会先等待自动获取完成后再自动恢复；自动获取失败时不会强行启动，避免出现无效的配置错误。

## 提醒规则（每个打卡时刻 T）

对 `attendance user_tasks query` 返回的每个班次的上班/下班打卡时间（`NoNeedCheck` 的跳过，可在 GUI 关闭监控下班打卡）：

| 时刻 | 行为 |
|---|---|
| `T - 提前分钟数`（默认 1 分钟） | 查询考勤；未打卡 → 发**绿色卡片**（即将打卡提醒）；已打卡 → 本打卡点不再提醒 |
| `T + 超时分钟数`（默认 1 分钟） | 查询考勤；未打卡 → 发**红色卡片**（第 1 次） |
| `T + 5、10、15 … 分钟` | 到点查询；仍未打卡 → 每次发**红色卡片**（第 2、3… 次），直到到达上限/下一打卡点 |
| 到达 `T + 延迟提醒时间上限`（默认 180 分钟，0=不限） | 停止该打卡点的重复红卡提醒；`T+超时` 的首次红卡仍会正常发送 |
| 任意一次查询发现已打卡 | 立即停止本打卡点后续提醒（`Normal` / `Early` / `Late` / `SystemCheck` 都算已打卡） |
| 查询中发现 `NoNeedCheck` | 无需打卡，立即停止该打卡点提醒，不发红卡 |
| 到达下一个打卡时刻 | 停止上一个打卡点提醒；下一个打卡点按自己的节奏独立判断 |
| 当天最后一个打卡点 | 默认到当天 24:00 停止；GUI 可勾选「跨夜持续提醒」改为持续到次日首次打卡（仍受延迟提醒时间上限限制，慎用） |

其它：

- 脚本启动较晚时，已超过 `T+1分钟 + 补查宽限（默认10分钟）` 的旧打卡点会记 `skipped`，不补发历史红卡；
  正在追踪中的状态在重启后会继续，不会重复发送（消息带 idempotency-key）。
- 查询或发送失败会记录日志并等待 `失败重试间隔`（默认 20 秒）后重试。
- 默认同时监控上班和下班打卡，可在 GUI「时间规则」页关闭任一项。
- 具体打卡时间来自飞书考勤安排（会定时刷新应对临时调班），GUI 的日期/星期只决定哪些日子执行提醒。
- 淡红色日期（不提醒）优先级最高：即使它落在星期规则内、或被手动加入开启日期，也不会发送提醒。

## 目录结构

```
attendance-reminder-gui/
├─ attendance_gui.py           GUI 主程序（Tkinter + pystray）
├─ attendance_reminder.py      考勤提醒核心/命令行守护进程（GUI 通过子进程启动它）
├─ config.json                 配置（GUI 读写同一个文件）
├─ run.bat                     双击启动 GUI（无黑窗）
├─ run-cli.bat                 双击启动命令行版
├─ requirements.txt            GUI 依赖
├─ test_attendance_gui.py      GUI 配置逻辑测试
├─ test_attendance_reminder.py 提醒引擎测试（模拟时钟）
├─ logs/attendance_reminder.log 运行日志（按天轮转，保留 14 天）
├─ logs/service_console.log    服务子进程的标准输出（启动失败时用）
├─ state.json                  各打卡点提醒状态（自动生成，用于重启续跑及 GUI 今日安排表）
└─ state.dryrun.json           干跑状态（--dry-run 使用）
```

## 配置说明（config.json，GUI 会维护以下字段）

| 字段 | 默认 | 说明 |
|---|---|---|
| `employee_type` / `employee_id` | `employee_id` / `your_employee_id` | 考勤查询工号类型与本人用户 ID（在「应用与提醒人」页填写，可点击「填入当前登录用户」自动获取，或手动填写自己的飞书 `user_id`） |
| `receive_open_id` | 当前用户 open_id | 提醒人 open_id（在「应用与提醒人」页修改） |
| `receive_name` | `""` | 提醒人姓名（按姓名查找或「验证」成功后自动记录，与 open_id 一起保存） |
| `send_app_id` | `""` | 发送应用 App ID（飞书开放平台应用凭证；界面「应用与提醒人」页配置） |
| `send_app_secret` | `""` | 发送应用 App Secret（界面以圆点掩码显示、禁止复制；修改后自动保存到本机 config.json，请妥善保护该文件） |
| `send_profile` | `""` | 旧版兼容字段：仅当 App ID 与 App Secret 都为空时回退使用该 lark-cli profile（空 = 当前默认 profile） |
| `attendance_profile` | `""` | 考勤查询使用的 profile；一般不用改 |
| `reminder_dates` | `[]` | 始终提醒的指定日期列表 `YYYY-MM-DD`（GUI 右键“开启提醒”/手动输入，淡绿色）；优先级高于星期勾选，即使对应星期未勾选也提醒 |
| `excluded_dates` | `[]` | 明确不提醒的日期列表 `YYYY-MM-DD`（GUI 右键“设为不进行提醒”，淡红色）；优先级最高 |
| `reminder_weekdays` | `[]` | 指定星期列表（1=周一 … 7=周日）；非空时对应星期的日期也提醒；与 `reminder_dates` 取并集；空且 `reminder_dates` 也为空 = 不限制日期/星期；空但 `reminder_dates` 非空 = 只提醒指定日期 |
| `remember_service_state` | `true` | 是否在下次程序启动时恢复上一次的提醒开关状态 |
| `service_last_running` | `false` | 上一次提醒服务是否运行（由 GUI 在启动/停止/退出时自动维护，用于启动恢复） |
| `lead_seconds` | `60` | 打卡前多少秒发绿卡（GUI 以分钟展示） |
| `overdue_seconds` | `60` | 打卡后多少秒发红卡（GUI 以分钟展示） |
| `repeat_every_minutes` | `5` | 超时后重复查询/提醒间隔（即 5*N 分钟） |
| `max_overdue_minutes` | `180` | 延迟提醒最长时间上限：只在 `T + N` 分钟内重复提醒（0 或负数 = 不限制）；与下一打卡时刻/日终停止取更早者 |
| `catchup_grace_seconds` | `600` | 迟到启动脚本的补查宽限（超过则跳过） |
| `stop_last_event_at_day_end` | `true` | 当天最后一个打卡点是否在 24:00 停止；`false` = 跨夜到次日首次打卡 |
| `monitor_check_in` / `monitor_check_out` | `true` | 是否监控上班/下班打卡 |
| `tick_seconds` | `10` | 主循环轮询间隔 |
| `schedule_refresh_seconds` | `1800` | 重新拉取考勤安排的间隔 |
| `query_cache_seconds` | `15` | 考勤结果短缓存 |
| `retry_backoff_seconds` | `20` | CLI 失败后的重试间隔 |
| `timezone` | `Asia/Shanghai` | 时区 |

## 发送应用与提醒人的注意事项

- **发送应用**现在直接在「应用与提醒人」页填写飞书开放平台应用的 **App ID** 和 **App Secret**。发送时程序用它们调用
  `POST /open-apis/auth/v3/tenant_access_token/internal` 获取 `tenant_access_token`，再调用
  `POST /open-apis/im/v1/messages?receive_id_type=open_id` 发送交互卡片。
- **密钥保护**：App Secret 输入框使用圆点掩码（不显示明文），并拦截 `Ctrl+C` / `Ctrl+X` / `Ctrl+Insert` / 复制剪切虚拟事件与右键菜单；
  页面上只在摘要里显示“App Secret 已配置”，不显示密钥内容。密钥保存在本机 `config.json` 中，请妥善保护该文件，不要发给不可信的人或提交到公开仓库。
- **自动保存**：考勤用户 `employee_id`、App ID、App Secret、提醒人 open_id 在输入框失去焦点或按回车时自动写入 `config.json`；模拟「填入当前登录用户」、按姓名查找自动填入或「验证」成功时也会立即保存（含 `receive_name`）；最小化到托盘/退出/点击「保存设置」前也会兜底保存。如果提醒服务正在运行且配置完整，会自动重启使其生效。
- **考勤用户 ID**：在「应用与提醒人」页点击「填入当前登录用户」，程序调用 `lark-cli contact +get-user --as user` 取当前登录用户（`onBehalfOf` 对应的飞书用户）的 `user_id`。它决定查询谁的考勤，与发送应用凭证无关；如果更换了 `lark-cli` 登录账号，需要重新点击获取或手动修改。
- **兼容旧配置**：App ID 与 App Secret 两项都留空时，仍回退使用旧版 `lark-cli` 当前默认 profile；只要填写其中一项，就必须同时填写另一项。
- 考勤打卡查询仍使用 `lark-cli` 中登录用户的身份（`attendance:task:readonly`），与发送应用的 App ID/App Secret 相互独立。
- **open_id 是应用维度的**：同一个人的 open_id 在不同应用下不同。填写某个应用的 App ID/App Secret 后，需要填写该应用下提醒人的 open_id。
  「验证」按钮用当前 App 的 `tenant_access_token` 调用 `GET /open-apis/contact/v3/users/{open_id}?user_id_type=open_id` 查询姓名，
  需要应用具备通讯录读取权限；若没有该权限可跳过验证，直接点「发送测试卡片」确认（能收到卡片即配置正确）。
- **按姓名自动获取 open_id**：在「按姓名查找」输入框输入姓名后点「查找并填入」（或按回车）。
  1. 先用本机 `lark-cli` 登录用户身份调用 `GET /open-apis/search/v1/user`（`user_access_token`，需 `search:user` 类用户授权）搜索用户，拿到 `user_id` 和该登录应用下的 `open_id`。
  2. 如果发送 App 与 `lark-cli` 登录应用相同（或使用旧版默认 profile 兼容模式），直接填入搜索结果的 `open_id`。
  3. 如果发送 App 不同，则用当前 App 的 `tenant_access_token` 调用 `GET /open-apis/contact/v3/users/{user_id}?user_id_type=user_id`，按 `user_id` 换取当前 App 下的 `open_id`；这一步需要该 App 同时具备通讯录基础读取权限和 `contact:user.employee_id:readonly`，若失败界面会给出具体缺少的权限与申请链接，也可手动填写 open_id。
  4. 同名用户有多位时会在列表中列出，双击或选中后点「使用选中」即可。
- 目标应用需要开启机器人能力、具备 `im:message:send_as_bot` 权限，且提醒人在该应用可用范围内。

## 需要给飞书应用开通的能力

1. **应用能力 → 机器人**：开启（发送消息必需）。
2. **应用身份权限（tenant scope）**：`im:message:send_as_bot`（以应用机器人身份发消息；发送交互卡片复用该权限）。
3. **可选权限（应用身份）**：
   - 通讯录基础读取（开通任意一个即可）：`contact:contact.base:readonly` / `contact:contact.access_as_app` / `contact:contact.readonly` / `contact:contact.readonly_as_app`。用于「验证」按钮查询提醒人姓名，以及跨应用转换 open_id 时的用户查询。
   - `contact:user.employee_id:readonly`：仅当发送 App 与 `lark-cli` 登录应用不同、需要按姓名搜索后的 `user_id` 转换为当前 App 的 `open_id` 时必需。
   - 不开启也能正常发送卡片；缺少权限时飞书会返回 `99991672`，界面会弹窗列出本次具体缺少的权限和申请链接。
   - 若「验证」返回 `99992361 open_id cross app`，说明当前 open_id 属于其他应用，需要重新按姓名查找获取当前 App 下的 open_id。
4. **用户身份授权（user_access_token）**：`attendance:task:readonly`（查询本人打卡结果）+ `offline_access`（自动刷新 token）。
5. **应用可用范围**：接收人必须在应用可用范围内，机器人才能私聊发消息。

不需要事件订阅、回调 URL、卡片回调或管理后台考勤权限（只查本人）。
注意用户 token 刷新有有效期（以 `lark-cli auth status` 显示的时间为准），长期运行到期前需重新 `lark-cli auth login`。

## 测试

```powershell
python -m unittest -v test_attendance_reminder
python -m unittest -v test_attendance_gui
```

- 提醒引擎测试用假时钟覆盖：整段时间从未打卡（绿→红→每5分钟红→到下一打卡点停止）、提前打卡不发卡、
  迟到/补卡后停止、`NoNeedCheck` 误发修复、重启续跑不重复、迟到启动跳过旧窗口、日终停止、
  延迟提醒最长时间上限（如 180 分钟）到点停止重复提醒与 0=不限制、
  发送/查询失败重试、日期与星期过滤、旧 CLI profile 回退、App ID/App Secret 直连飞书 API（换取 tenant_access_token、发送消息、验证提醒人）等。
- GUI 测试覆盖日期右键开启/不提醒状态、左键点击无操作、日期设置自动保存并在重启后恢复、右键日期覆盖星期规则、日历淡绿/淡红渲染、星期勾选实时刷新、时间规则换算、考勤用户 `employee_id` 收集/自动保存/空值校验/自动获取、App ID/App Secret/提醒人信息配置收集与自动保存、重启后恢复、提醒开关状态的记录/退出保存/下次启动恢复、App Secret 掩码显示及复制拦截、按姓名查找界面与 open_id 自动填入、非法输入校验以及单实例互斥体/唤起信号。
