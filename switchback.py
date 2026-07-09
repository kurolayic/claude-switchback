#!/usr/bin/env python3
"""switchback.py — 清除 Claude Code 会话中被路由回退（fallback）模型代答的消息，并恢复会话。

原理（锚点截断法）：
  1. 定位最新的会话 transcript（JSONL），找到最后一条由主力模型生成的
     主链 assistant 消息作为锚点。
  2. 锚点之后若存在非主力模型生成的 assistant 消息（回退尾巴）→ 截断：
     保留锚点及之前的全部行；其后仅保留非对话类元数据行，
     user/assistant 对话行全部丢弃（其中用户的真实消息文本会在结果中列出，提醒重发）。
     截断不删除中间行，不会产生 parentUuid 孤儿，resume 安全。
  3. 执行顺序：respawn 占位 shell（终止 claude 进程，防止手术期间并发写入）
     → 备份原文件 → 写入手术后文件 → `claude --resume <sessionId>`。
  4. 幂等：无回退尾巴时不做任何修改；整个会话找不到主力模型锚点时拒绝执行。

安全：检测到自身运行在目标 tmux pane 内时拒绝执行（respawn 会终止执行者自身）。
本脚本应由外部触发（另一 shell / 定时任务 / HTTP listener，见 listener.py）。

用法：switchback.py [--config PATH] [--dry-run] [--execute] [--json] [--transcript PATH]
"""
import argparse
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys

CONVO_TYPES = {"user", "assistant", "system"}


def load_config(path: pathlib.Path) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for key in ("projects_dir", "primary_model_substring"):
        if not cfg.get(key):
            sys.exit(f"config missing required key: {key}")
    cfg.setdefault("tmux_target", "cc:0")
    cfg.setdefault("claude_bin", "claude")
    cfg.setdefault("workdir", str(pathlib.Path.home()))
    cfg.setdefault("backup_dir", str(pathlib.Path.home() / ".switchback_backups"))
    return cfg


def newest_transcript(projects_dir: pathlib.Path) -> pathlib.Path | None:
    files = sorted(projects_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def parse_rows(path: pathlib.Path):
    rows = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append((raw, json.loads(raw)))
        except json.JSONDecodeError:
            rows.append((raw, {}))
    return rows


def main_chain_assistant(d: dict) -> bool:
    return d.get("type") == "assistant" and not d.get("isSidechain")


def row_model(d: dict) -> str:
    return str((d.get("message") or {}).get("model") or "")


def extract_user_texts(rows_slice) -> list[str]:
    """回退尾巴中用户的真实消息文本（排除 tool_result / meta 注入），供提醒重发。"""
    texts = []
    for _, d in rows_slice:
        if d.get("type") != "user" or d.get("isSidechain") or d.get("isMeta"):
            continue
        content = (d.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            texts.append(content.strip()[:120])
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text", "").strip():
                    texts.append(part["text"].strip()[:120])
    return texts


def plan(path: pathlib.Path, primary: str) -> dict:
    rows = parse_rows(path)
    anchor_idx = -1
    for i, (_, d) in enumerate(rows):
        if main_chain_assistant(d) and primary in row_model(d):
            anchor_idx = i
    imposters = [
        (i, row_model(d)) for i, (_, d) in enumerate(rows)
        if i > anchor_idx and main_chain_assistant(d)
        and row_model(d) and primary not in row_model(d)
    ]
    if anchor_idx < 0:
        all_models = [row_model(d) for _, d in rows if main_chain_assistant(d) and row_model(d)]
        return {"status": "no_anchor", "transcript": str(path),
                "detail": f"no primary-model reply found in session (models present: {sorted(set(all_models))}); refusing automatic surgery"}
    if not imposters:
        return {"status": "clean", "transcript": str(path), "anchor_line": anchor_idx + 1}

    tail = rows[anchor_idx + 1:]
    kept_meta = [(raw, d) for raw, d in tail if d.get("type") not in CONVO_TYPES]
    return {
        "status": "dirty",
        "transcript": str(path),
        "session_id": path.stem,
        "anchor_line": anchor_idx + 1,
        "imposter_models": sorted({m for _, m in imposters}),
        "imposter_count": len(imposters),
        "lines_dropped": len(tail) - len(kept_meta),
        "user_texts_recycled": extract_user_texts(tail),
        "_rows": rows, "_anchor_idx": anchor_idx, "_kept_meta": kept_meta,
    }


def refuse_if_inside_target_pane(tmux_target: str):
    try:
        pane_pid = subprocess.run(
            ["tmux", "display-message", "-p", "-t", tmux_target, "#{pane_pid}"],
            capture_output=True, text=True, timeout=5).stdout.strip()
        if not pane_pid:
            return
        pid = os.getpid()
        for _ in range(30):
            if str(pid) == pane_pid:
                sys.exit("refuse: running inside the target tmux pane; respawn would kill this process. Trigger externally.")
            try:
                with open(f"/proc/{pid}/stat") as f:
                    pid = int(f.read().split()[3])
            except (OSError, ValueError, IndexError):
                return
            if pid <= 1:
                return
    except (subprocess.SubprocessError, FileNotFoundError):
        return


def execute(p: dict, cfg: dict) -> dict:
    refuse_if_inside_target_pane(cfg["tmux_target"])
    path = pathlib.Path(p["transcript"])
    rows, anchor_idx, kept_meta = p["_rows"], p["_anchor_idx"], p["_kept_meta"]

    def tmux(*args):
        subprocess.run(["tmux", *args], check=True, timeout=10)

    # 1) kill claude, hold the pane with a placeholder shell (no concurrent writes during surgery)
    tmux("respawn-pane", "-k", "-t", cfg["tmux_target"], "bash")

    # 2) backup
    backup_dir = pathlib.Path(cfg["backup_dir"])
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"{ts}_{path.name}"
    shutil.copy2(path, backup)

    # 3) surgery: keep everything up to the anchor + trailing non-conversation metadata rows
    new_lines = [raw for raw, _ in rows[: anchor_idx + 1]] + [raw for raw, _ in kept_meta]
    tmp = path.with_suffix(".jsonl.switchback_tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp.replace(path)

    # 4) resume the session
    tmux("respawn-pane", "-k", "-t", cfg["tmux_target"],
         f"cd {cfg['workdir']} && {cfg['claude_bin']} --resume {p['session_id']}")

    return {k: v for k, v in p.items() if not k.startswith("_")} | {
        "status": "switched", "backup": str(backup)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=pathlib.Path,
                    default=pathlib.Path(__file__).parent / "config.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--transcript", type=pathlib.Path)
    args = ap.parse_args()

    cfg = load_config(args.config)
    path = args.transcript or newest_transcript(pathlib.Path(cfg["projects_dir"]).expanduser())
    if not path or not path.exists():
        result = {"status": "error", "detail": "no transcript found"}
    else:
        result = plan(path, cfg["primary_model_substring"])
        if result["status"] == "dirty" and args.execute and not args.dry_run:
            result = execute(result, cfg)
        else:
            result = {k: v for k, v in result.items() if not k.startswith("_")}

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(result["status"], "|", result.get("detail") or
              f"anchor@{result.get('anchor_line')} imposters={result.get('imposter_models', [])} dropped={result.get('lines_dropped', 0)}")
    sys.exit(1 if result["status"] in ("no_anchor", "error") else 0)


if __name__ == "__main__":
    main()
