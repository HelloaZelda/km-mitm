from __future__ import annotations

import argparse
import json

from .socket_api import get_status_http, send_command, send_command_http


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="kmctl", description="Control km-mitm daemon")
    parser.add_argument("--url", default="http://127.0.0.1:8787", help="HTTP control endpoint base URL")
    parser.add_argument("--socket", default="", help="optional Unix socket path (legacy)")
    parser.add_argument("--api-key", default="", help="X-API-Key for HTTP API auth")

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mode = sub.add_parser("mode")
    p_mode.add_argument("value", choices=["passthrough", "auto"])
    p_profile = sub.add_parser("profile")
    p_profile.add_argument("value", choices=["raw", "normal", "game"])

    p_sel = sub.add_parser("select", help="Manually bind an input device (prefer /dev/input/by-id basename)")
    p_sel.add_argument("kind", choices=["keyboard", "mouse"])
    p_sel.add_argument("value", help="by-id basename or /dev/input/eventX or /dev/input/by-id/...")

    p_clr = sub.add_parser("clear-select", help="Clear manual binding for keyboard/mouse")
    p_clr.add_argument("kind", choices=["keyboard", "mouse"])

    p_type = sub.add_parser("type")
    p_type.add_argument("text")

    p_key = sub.add_parser("key")
    p_key.add_argument("--mods", default="", help="comma-separated, e.g. CTRL,SHIFT")
    p_key.add_argument("--keys", required=True, help="comma-separated, e.g. A,ENTER")
    p_key.add_argument("--hold-ms", type=int, default=40)

    p_move = sub.add_parser("move")
    p_move.add_argument("dx", type=int)
    p_move.add_argument("dy", type=int)
    p_move.add_argument("--wheel", type=int, default=0)

    p_glide = sub.add_parser("glide")
    p_glide.add_argument("dx", type=int, help="target relative X")
    p_glide.add_argument("dy", type=int, help="target relative Y")
    p_glide.add_argument("--speed-x", type=float, default=1200.0, help="X speed (counts/s)")
    p_glide.add_argument("--speed-y", type=float, default=1200.0, help="Y speed (counts/s)")
    p_glide.add_argument("--interval-ms", type=int, default=8, help="packet interval in ms")

    p_human = sub.add_parser("human")
    p_human.add_argument("dx", type=int, help="target relative X")
    p_human.add_argument("dy", type=int, help="target relative Y")
    p_human.add_argument("--duration", type=float, default=1.2, help="total duration in seconds")
    p_human.add_argument("--interval-ms", type=int, default=8, help="packet interval in ms")
    p_human.add_argument("--jitter", type=float, default=0.12, help="human jitter 0.0..0.5")

    p_click = sub.add_parser("click")
    p_click.add_argument("button", choices=["left", "right", "middle"])
    p_click.add_argument("--count", type=int, default=1)

    sub.add_parser("status")
    sub.add_parser("stop")

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    payload: dict

    if args.cmd == "status":
        if args.socket:
            raise RuntimeError("status command is HTTP only; omit --socket and use --url")
        resp = get_status_http(args.url, api_key=(args.api_key or None))
        print(json.dumps(resp, ensure_ascii=True))
        return
    elif args.cmd == "mode":
        payload = {"cmd": "set_mode", "mode": args.value}
    elif args.cmd == "profile":
        payload = {"cmd": "set_mouse_profile", "profile": args.value}
    elif args.cmd == "select":
        payload = {"cmd": "set_input_device", "kind": args.kind, "value": args.value}
    elif args.cmd == "clear-select":
        payload = {"cmd": "clear_input_device", "kind": args.kind}
    elif args.cmd == "type":
        payload = {"cmd": "inject_text", "text": args.text}
    elif args.cmd == "key":
        mods = [m.strip().upper() for m in args.mods.split(",") if m.strip()]
        keys = [k.strip().upper() for k in args.keys.split(",") if k.strip()]
        payload = {"cmd": "inject_key", "mods": mods, "keys": keys, "hold_ms": args.hold_ms}
    elif args.cmd == "move":
        payload = {"cmd": "mouse_move", "dx": args.dx, "dy": args.dy, "wheel": args.wheel}
    elif args.cmd == "glide":
        payload = {
            "cmd": "mouse_move_smooth",
            "dx": args.dx,
            "dy": args.dy,
            "speed_x": args.speed_x,
            "speed_y": args.speed_y,
            "interval_ms": args.interval_ms,
        }
    elif args.cmd == "human":
        payload = {
            "cmd": "mouse_move_human",
            "dx": args.dx,
            "dy": args.dy,
            "duration_s": args.duration,
            "interval_ms": args.interval_ms,
            "jitter": args.jitter,
        }
    elif args.cmd == "click":
        payload = {"cmd": "mouse_click", "button": args.button, "count": args.count}
    elif args.cmd == "stop":
        payload = {"cmd": "stop"}
    else:
        raise RuntimeError(f"Unknown command: {args.cmd}")

    if args.socket:
        resp = send_command(args.socket, payload)
    else:
        resp = send_command_http(args.url, payload, api_key=(args.api_key or None))
    print(json.dumps(resp, ensure_ascii=True))


if __name__ == "__main__":
    main()
