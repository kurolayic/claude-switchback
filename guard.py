#!/usr/bin/env python3
"""guard.py — 路由守卫：检测 Claude Code transcript 中出现的非主力模型回复，触发通知。

跑法：cron 每分钟（见 README）。状态文件记录已告警消息 uuid（去重）与节流时间戳。
通知通道可插拔（config.json 的 notify 段）：
  - webhook: POST {"text": "..."} 到指定 URL（适配 ntfy / Bark / 飞书 / 自建服务等）
  - command: shell 命令模板，{text} 占位符会被替换（适配 telegram-send / osascript / 任意 CLI）
"""
import json
import pathlib
import shlex
import subprocess
import sys
import time
import urllib.request


def load_config() -> dict:
    cfg = json.loads((pathlib.Path(__file__).parent / "config.json").read_text(encoding="utf-8"))
    for key in ("projects_dir", "primary_model_substring"):
        if not cfg.get(key):
            sys.exit(f"config missing required key: {key}")
    cfg.setdefault("guard", {})
    g = cfg["guard"]
    g.setdefault("state_file", str(pathlib.Path.home() / ".switchback_guard_state.json"))
    g.setdefault("scan_window_seconds", 900)
    g.setdefault("throttle_seconds", 600)
    g.setdefault("button_url", "")
    return cfg


def load_state(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"alerted": [], "last_alert_ts": 0}


def save_state(path: pathlib.Path, state: dict):
    state["alerted"] = state["alerted"][-500:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state))


def find_imposters(projects_dir: pathlib.Path, primary: str, window: int) -> list[dict]:
    now = time.time()
    hits = []
    for path in projects_dir.glob("*.jsonl"):
        if now - path.stat().st_mtime > window:
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if d.get("type") != "assistant" or d.get("isSidechain"):
                continue
            model = str((d.get("message") or {}).get("model") or "")
            if model and primary not in model:
                hits.append({"uuid": d.get("uuid", ""), "model": model})
    return hits


def build_text(models: set, count: int, button_url: str) -> str:
    lines = [
        f"[model-guard] 检测到 {count} 条回复由非主力模型生成（{', '.join(sorted(models))}）。",
        "可能原因：分类器误报触发模型回退；路由粘性通常约 1 小时后自动失效。",
    ]
    if button_url:
        lines.append(f"执行一键切回（清除回退消息并恢复会话）：\n{button_url}")
    return "\n\n".join(lines)


def notify(cfg: dict, text: str) -> bool:
    n = cfg.get("notify") or {}
    ok = False
    if n.get("webhook"):
        payload = json.dumps({"text": text}, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json"} | (n.get("webhook_headers") or {})
        req = urllib.request.Request(n["webhook"], data=payload, headers=headers, method="POST")
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=8)
            ok = True
        except Exception as e:
            print(f"webhook notify failed: {e}")
    if n.get("command"):
        cmd = n["command"].replace("{text}", shlex.quote(text))
        try:
            subprocess.run(cmd, shell=True, check=True, timeout=15)
            ok = True
        except Exception as e:
            print(f"command notify failed: {e}")
    if not n.get("webhook") and not n.get("command"):
        print(text)  # no channel configured: print to stdout/log
        ok = True
    return ok


def main():
    cfg = load_config()
    g = cfg["guard"]
    state_file = pathlib.Path(g["state_file"]).expanduser()
    state = load_state(state_file)
    hits = find_imposters(pathlib.Path(cfg["projects_dir"]).expanduser(),
                          cfg["primary_model_substring"], g["scan_window_seconds"])
    new = [h for h in hits if h["uuid"] and h["uuid"] not in state["alerted"]]
    if not new:
        return
    throttled = time.time() - state.get("last_alert_ts", 0) < g["throttle_seconds"]
    if throttled or notify(cfg, build_text({h["model"] for h in new}, len(new), g["button_url"])):
        state["alerted"] += [h["uuid"] for h in new]
        if not throttled:
            state["last_alert_ts"] = time.time()
        save_state(state_file, state)


if __name__ == "__main__":
    main()
