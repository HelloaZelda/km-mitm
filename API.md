# KM MITM HTTP API 手册

默认监听：`http://0.0.0.0:8787`

## 1. 鉴权

如果配置了 `control.api_key`：
- `GET /api/status` / `POST /api/command`：加请求头 `X-API-Key: <key>`
- `GET /api/stream`（SSE）/ `/dashboard`：使用 query 参数 `?key=<key>`（浏览器的 `EventSource` 不方便自定义 header）

未配置 `api_key` 时，不做鉴权。

## 2. 状态接口

### `GET /api/status`

返回当前运行状态快照（JSON）。

示例：

```bash
curl -s http://192.168.1.189:8787/api/status
```

响应结构（核心字段）：
- `mode`: 当前构建为单模式，固定为 `fusion`
- `mouse_profile`: 当前构建固定为 `game`
- `passthrough.keyboard_forward` / `passthrough.mouse_forward`: 是否允许真实键鼠透传
- `policy.auto_block_keyboard` / `policy.auto_block_mouse`: 自动模式下是否屏蔽真实输入
- `udc.available` / `udc.bound` / `udc.state`: OTG UDC 状态
- `hid.keyboard_path` / `hid.mouse_path` + `*_ready`: `/dev/hidg0`/`/dev/hidg1` 是否可写
- `inject_ready`: 注入能力是否 ready（UDC 已 configured/addressed 且 HID 节点可用）
- `devices.keyboard` / `devices.mouse`: 当前选择的 evdev 设备路径（`/dev/input/eventX`）
- `devices.keyboard_info` / `devices.mouse_info`: 当前绑定设备的详细信息（name/phys/vendor/product/by-id 等）
- `connected_devices.keyboards` / `connected_devices.mice` / `connected_devices.others`: 扫描到的所有输入设备列表
- `errors`: 最近错误（列表）
- `events`: 最近事件（列表）
- `rtt.last_command_ms`: 最近一次命令处理耗时（毫秒）
- `queue_len`: 原始队列长度（离散注入命令）
- `queue_depth`: 同 `queue_len`（历史兼容字段）
- `last_error`: 最近一次错误的简要信息（用于快速定位）
- `last_inject_ts`: 最近一次成功注入（写 HID report）的 UTC 时间戳
- `last_update`: UTC 时间戳

## 3. SSE 实时流

### `GET /api/stream`

Server-Sent Events：定时推送 `status` 事件（默认 1000ms，可在配置中调整）。

示例（只看前几条）：

```bash
curl -N http://192.168.1.189:8787/api/stream | head
```

事件格式：
- `event: status`
- `data: {"ok": true, "status": {...同 /api/status...}}`

## 4. 命令接口

### `POST /api/command`

请求体为 JSON，最少包含 `cmd`。

示例：

```bash
curl -s -X POST http://192.168.1.189:8787/api/command \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"set_mode","mode":"auto"}'
```

成功返回一般为：
- `{ "ok": true, ... }`

失败返回：
- `{ "ok": false, "error": "<message>" }`

### 4.1 模式/策略

#### `set_mode`（已禁用）

当前构建为单模式：仅 `fusion`，不支持切换。发送 `set_mode` 仅用于兼容旧客户端：
- 如果 `mode` 为空或为 `fusion`：返回 ok
- 其他值：返回 error

#### `set_auto_block`（已禁用）

单模式构建下不支持屏蔽真实键鼠直通。

#### `stop`

急停：
- 终止注入
- 清空注入队列
- 释放所有按键/修饰键
- 清空鼠标按键状态

请求：
- `cmd`: `"stop"`

### 4.2 鼠标手感档位

#### `set_mouse_profile`（锁定为 game）

单 profile 构建下鼠标手感固定为 `game`。

### 4.3 注入（Injection）

这些命令会进入注入队列，由守护进程顺序执行。

#### `inject_text`

输入字符串（按键逐字产生，带基础延时）。

请求：
- `cmd`: `"inject_text"`
- `text`: `"hello"`

#### `inject_key`

按下/释放一个组合键。

请求：
- `cmd`: `"inject_key"`
- `mods`: `"CTRL,SHIFT"` 或数组（具体见实现，建议用 CLI/前端调用）
- `keys`: `"A"` 或数组（如 `["A","B"]`，最多受 Boot 协议 6-key rollover 限制）
- `hold_ms`: 按下保持时间（可选）

#### `mouse_move`

相对移动（dx/dy/wheel，内部会做 `-127..127` 分包）。

请求：
- `cmd`: `"mouse_move"`
- `dx`: int
- `dy`: int
- `wheel`: int（可选，默认 0）

#### `mouse_move_smooth`

“通用接口”：输入相对目标（dx/dy），按速度/间隔平滑移动到目标点。

请求：
- `cmd`: `"mouse_move_smooth"`
- `dx`: int
- `dy`: int
- `speed_x`: float（可选，默认取配置）
- `speed_y`: float（可选，默认取配置）
- `interval_ms`: int（可选，默认取配置）

#### `mouse_move_human`

“模拟人手”秒级模式：输入相对目标（dx/dy），在指定时长内使用非线性加减速曲线并加少量 jitter。

请求：
- `cmd`: `"mouse_move_human"`
- `dx`: int
- `dy`: int
- `duration_s`: float（可选，默认取配置）
- `interval_ms`: int（可选，默认取配置）
- `jitter`: float（可选，默认取配置）

#### `mouse_click`

点击鼠标按键。

请求：
- `cmd`: `"mouse_click"`
- `button`: `"left"` / `"right"` / `"middle"`
- `hold_ms`: int（可选，默认取配置）

### 4.4 设备选择（解决拔插识别错误）

#### `set_input_device`

手动固定选择某个输入设备作为“键盘”或“鼠标”。

请求：
- `cmd`: `"set_input_device"`
- `kind`: `"keyboard"` / `"mouse"`
- `value`: 以下任一形式
  - `/dev/input/eventX`
  - `/dev/input/by-id/<name>`
  - `by-id basename`（例如 `usb-XXX-event-mouse`）

响应包含解析后的真实路径：
- `resolved`: `/dev/input/eventX`

#### `clear_input_device`

清除手动选择，恢复自动选择。

请求：
- `cmd`: `"clear_input_device"`
- `kind`: `"keyboard"` / `"mouse"`

### 4.5 USB Gadget 配置（面板可编辑）

说明：
- 仅允许修改字符串字段：`USB_MANUFACTURER` / `USB_PRODUCT` / `USB_SERIAL`
- **不支持**通过 API 修改 VID/PID（避免设备身份冒充）
- 若系统将 `/etc` 挂载为只读，会自动保存到 `/var/lib/km-mitm/km-mitm-usb-gadget.env`

#### `get_usb_gadget_env`

读取当前 env 文件（可能为空）+ 当前 configfs 生效值。

请求：
- `cmd`: `"get_usb_gadget_env"`

响应：
- `path`: 实际读取的 env 路径
- `env`: `{USB_MANUFACTURER, USB_PRODUCT, USB_SERIAL}`
- `effective`: `{idVendor,idProduct,serialnumber,manufacturer,product}`

#### `set_usb_gadget_env`

写入 env 文件，并可选立即应用（重跑 gadget 脚本，重绑 UDC）。

请求：
- `cmd`: `"set_usb_gadget_env"`
- `manufacturer`: string（可选）
- `product`: string（可选）
- `serial`: string（可选；允许空字符串清空）
- `apply`: boolean（可选，默认 false）

响应：
- `path`: 实际写入路径（`/etc/...` 或 `/var/lib/...`）
- `applied`:（当 `apply=true`）脚本返回码/输出
- `effective`: 应用后读取到的 configfs 生效值

## 5. Web 页面

- `GET /`：简易控制页（`index.html`）
- `GET /dashboard`：Dashboard（SSE 订阅 + 设备/告警/OTG/HID/USB Gadget 配置）

## 6. 便捷接口（相对坐标）

如果你不想走 `POST /api/command` 的 `cmd` 模式，可以用这个更直接的接口。

### `POST /api/mouse/rel`

功能：相对移动鼠标到目标点（`dx/dy`），支持三种模式：
- `raw`: 直接发送相对移动（适合最低延迟）
- `smooth`: 按速度/间隔平滑移动到目标（通用接口）
- `human`: 秒级“模拟人手”非线性曲线 + jitter

坐标约定（很重要）：
- HID 相对鼠标：`+X` 向右，`+Y` 向下
- 所以“向上移动”需要 `dy` 为负数
- 如果你的调用侧用的是数学坐标（`+Y` 向上），可传 `y_up: true` 自动翻转 `dy`

请求体（JSON）：
- `dx`: int（必填）
- `dy`: int（必填）
- `mode`: `"raw" | "smooth" | "human"`（可选，默认 `"smooth"`）
- `y_up`: boolean（可选，默认 false）

`raw` 可选：
- `wheel`: int（可选，默认 0）
说明：
- `mode=raw` 默认走服务端 `raw_policy=overwrite`（最新覆盖，不排队，适合超低延迟跟枪）
- 如需排队行为，可在服务端配置 `inject.raw_policy: queue`

`smooth` 可选：
- `speed_x`: float（可选，默认取配置）
- `speed_y`: float（可选，默认取配置）
- `interval_ms`: int（可选，默认取配置）

`human` 可选：
- `duration_s`: float（可选，默认取配置）
- `interval_ms`: int（可选，默认取配置）
- `jitter`: float（可选，默认取配置）

示例：

```bash
# raw 相对移动（最低延迟）
curl -s -X POST http://192.168.1.189:8787/api/mouse/rel \
  -H "Content-Type: application/json" \
  -d '{"dx":3,"dy":0,"mode":"raw"}'

# 秒级人手模式
curl -s -X POST http://192.168.1.189:8787/api/mouse/rel \
  -H 'Content-Type: application/json' \
  -d '{"dx":600,"dy":-300,"mode":"human","duration_s":1.8,"interval_ms":8,"jitter":0.12}'
```

## 7. 探活 / 初始化风格

kmNet 风格通常是 `ping -> init -> move test`。本项目是“启动即初始化”：
- 服务启动时会绑定端口、初始化 HID/UDC 状态检查并启动后台 worker。
- 所有注入都入队或由后台 smooth worker 执行，HTTP handler 不做注入。

### `GET /api/ping`

返回 `ready`（等价于 `status.inject_ready`）以及 `status`。

```bash
curl -s http://192.168.1.189:8787/api/ping | jq .
```
