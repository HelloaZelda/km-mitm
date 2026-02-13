# km-mitm

Orange Pi CM5 USB HID MITM bridge:
- Upstream (host side): read real keyboard/mouse from Linux evdev.
- Downstream (device side): expose USB HID Keyboard + Mouse to target PC over OTG.
- Supports passthrough, auto-injection, hotkey mode switch, and emergency stop.

API 文档：见 `API.md`。

## 1. Hardware Topology

Text wiring diagram:

1. Orange Pi CM5 OTG port -> one USB data cable -> Target Computer (victim/test PC).
2. Real Keyboard and Real Mouse -> CM5 USB Host ports (directly or via powered USB Hub).
3. Optional: GPIO button connected to CM5 for emergency stop (not mandatory in default code path).

Result on target computer:
- Detects 2 HID devices: `Boot Keyboard` and `Boot Mouse`.

## 2. Requirements

- Linux kernel with `libcomposite` and configfs enabled.
- `/sys/kernel/config` mounted.
- Python 3.10+ recommended.
- Root privileges for gadget setup and evdev grab.

Install Python dependencies:

```bash
cd /opt/km-mitm
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

## 3. OTG/UDC Quick Checks

Check UDC exists:

```bash
ls /sys/class/udc
```

If empty, OTG peripheral mode is not ready. Check board DT/overlay and USB role settings.

Check configfs mounted:

```bash
mount | grep configfs || sudo mount -t configfs none /sys/kernel/config
```

After gadget setup:

```bash
ls -l /dev/hidg0 /dev/hidg1
```

## 4. Deploy Steps

1. Copy project to target path (example `/opt/km-mitm`).
2. Install dependencies (`requirements.txt`).
3. Edit config file if needed:

```bash
cp config/default.yaml /etc/km-mitm.yaml
```

4. Manually create gadget once for validation:

```bash
sudo bash scripts/gadget_km.sh
```

5. Start bridge manually for first run:

```bash
sudo .venv/bin/python -m src.km_bridge --config /etc/km-mitm.yaml
```

6. Install systemd service:

```bash
sudo cp systemd/km-mitm.service /etc/systemd/system/km-mitm.service
sudo systemctl daemon-reload
sudo systemctl enable --now km-mitm.service
```

## 5. Runtime Control

Default control plane is IP-based HTTP API + Web UI:

```bash
# Open from another machine in LAN:
http://<cm5-ip>:8787/
```

API quick checks:

```bash
curl http://<cm5-ip>:8787/api/status
curl http://<cm5-ip>:8787/api/stream
curl -X POST http://<cm5-ip>:8787/api/command \
  -H 'Content-Type: application/json' \
  -d '{"cmd":"set_mode","mode":"auto"}'
```

Dashboard page (SSE realtime):

```bash
http://<cm5-ip>:8787/dashboard
```

Use CLI (`kmctl`) via HTTP (default):

```bash
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 status
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 mode auto
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 type "hello world"
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 key --mods CTRL,SHIFT --keys A
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 move 80 -40 --wheel 1
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 glide 600 -300 --speed-x 1400 --speed-y 900 --interval-ms 8
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 human 600 -300 --duration 1.8 --interval-ms 8 --jitter 0.12
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 click left
sudo .venv/bin/python -m src.control.cli --url http://<cm5-ip>:8787 stop
```

If `control.api_key` is set, add:

```bash
--api-key <your-key>
```

For browser SSE when API key is enabled, open:

```bash
http://<cm5-ip>:8787/dashboard?key=<your-key>
```

If no real keyboard/mouse is connected, the daemon can still run in API-only injection mode
when `devices.require_physical_devices: false` (default in `config/default.yaml`).

Smooth move interface (`mouse_move_smooth`):
- Input relative target (`dx`, `dy`) and bridge performs gradual movement to that point.
- Configurable per command: `speed_x`, `speed_y`, `interval_ms`.
- Defaults can be set in `config/default.yaml` under `inject.smooth_*`.

Human-hand mode (`mouse_move_human`, second-level):
- Input relative target (`dx`, `dy`) and total movement time (`duration_s`).
- Bridge uses non-linear acceleration/deceleration and optional small jitter.
- Tunables: `duration_s`, `interval_ms`, `jitter`.
- Defaults can be set in `inject.human_*`.

Default hotkeys:
- Toggle mode: `RightCtrl + RightShift`
- Emergency stop: double press `ESC` within configured interval

Emergency stop action:
- stop current injection
- release all keyboard keys/modifiers
- clear mouse button state

## 6. Status and Logs

Service status:

```bash
systemctl status km-mitm.service
```

Logs:

```bash
journalctl -u km-mitm.service -f
```

HTTP liveness:

```bash
ss -ltnp | grep 8787
```

Optional Unix socket liveness:

```bash
ss -xl | grep km-mitm.sock
```

## 7. Troubleshooting

### 7.1 `/sys/class/udc` is empty

- USB controller is not in peripheral role.
- Check board OTG role configuration and kernel device tree.
- Verify OTG cable and power.

### 7.2 `/dev/hidg0` or `/dev/hidg1` missing

- `gadget_km.sh` did not bind UDC.
- Run `sudo bash scripts/gadget_km.sh` and inspect output.
- Ensure `libcomposite` loaded: `lsmod | grep libcomposite`.

### 7.3 Permission denied opening `/dev/hidg*` or `/dev/input/event*`

- Start service as root or add udev/group rules.
- evdev grab needs sufficient permissions.

### 7.4 Real keyboard/mouse not selected

- Validate paths under `/dev/input/by-id`.
- Configure `devices.keyboard_by_id` / `devices.mouse_by_id` in YAML.
- Fallback scans `/dev/input/event*` by capabilities.

### 7.5 Input grabs fail, local desktop still receives keys

- Another process may hold grab.
- Run on headless target or stop desktop/login input consumers.
- Set `grab_devices: true` and verify logs.

### 7.6 Stuck key symptom

- Use emergency stop (`ESC` x2) or CLI `stop`.

### 7.7 USB gadget env file cannot be saved (`Read-only file system: /etc/...`)

Some OS images mount `/etc` as read-only. In this case the control panel/API will automatically save
`km-mitm-usb-gadget.env` to:

- `/var/lib/km-mitm/km-mitm-usb-gadget.env`

`scripts/gadget_km.sh` will source `/etc/km-mitm-usb-gadget.env` first, and fall back to the `/var/lib/...` path.
- Check logs for write errors and reconnect USB if host reset occurred.
- The bridge exits on HID write failure; systemd restart should recover.

### 7.7 Web/API cannot be reached

- Verify service and listener: `ss -ltnp | grep 8787`.
- Check `control.listen_host` and firewall rules.
- If remote access is needed, do not bind to `127.0.0.1`.

### 7.8 API returns 401 unauthorized

- `control.api_key` is enabled.
- Add HTTP header `X-API-Key: <key>` or use CLI `--api-key`.

## 8. Notes on Stability

- HID writes use unbuffered `os.write` with short-write handling.
- On fatal output errors bridge attempts `release_all()` before exit.
- `Restart=always` in systemd ensures long-term recovery.
- Keyboard state machine enforces Boot Keyboard 6-key rollover constraints.
