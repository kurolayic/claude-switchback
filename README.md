# claude-switchback

**当 Claude Code 会话被安全分类器误报路由到回退模型（如 Fable 5 → Opus）时：自动检测、通知到手机、一键清除代答消息并恢复会话。**

被路由后的体验通常是：你正常说话，某几条回复突然"不像它了"——那是分类器打了个喷嚏，把请求转给了回退模型，且路由粘性约一小时。本工具把整个处理流程压缩成一次点击：

```
guard.py（cron 每分钟）         你的手机                 switchback.py
检测 transcript 中的     →   收到通知+按钮链接   →点击→   清除回退消息
非主力模型回复                （listener.py 承接）        恢复会话（--resume）
```

三个组件独立可用：只要检测通知，装 guard 就够；不需要远程按钮，本机跑 switchback 即可。

## 原理：锚点截断法

Claude Code 的会话记录是链式 JSONL（每条消息带 `parentUuid`），每条 assistant 消息带生成它的 `model` 字段。**删除中间行会产生孤儿节点，截断不会**——所以：

1. 找到最后一条由主力模型生成的主链 assistant 消息（**锚点**）；
2. 锚点之后所有对话行（回退模型的代答 + 期间的用户消息）整段截掉，仅保留尾部非对话元数据行；被截掉的用户消息文本会列出提醒重发；
3. 顺序保证安全：先 respawn 占位 shell 终止 claude 进程（防手术期间并发写入）→ 备份原文件 → 写入手术结果 → `claude --resume <sessionId>`。

恢复后的会话上下文中不再存在代答内容。粘性路由若尚未失效，新请求仍可能被转发——此时 guard 会再次告警，重复执行是安全的（幂等）。

## 安装

```bash
git clone https://github.com/kurolayic/claude-switchback.git && cd claude-switchback
cp config.example.json config.json   # 按下文填写
```

`config.json` 必填两项：

| 键 | 说明 |
|---|---|
| `projects_dir` | transcript 目录，`~/.claude/projects/<工作目录转义名>`（如 `/home/you` → `-home-you`） |
| `primary_model_substring` | 主力模型子串，如 `"fable"`；assistant 消息 model 不含它即判为回退 |

其余项见 `config.example.json` 内注释性字段（tmux target、备份目录、通知通道、listener）。

### 1. guard（检测+通知）

```bash
crontab -e
# 追加：
* * * * * python3 /path/to/claude-switchback/guard.py >> ~/.switchback_guard.log 2>&1
```

通知通道二选一（或都配），在 `config.json` 的 `notify` 段：

```jsonc
// webhook：POST {"text": "..."}，适配 ntfy / Bark / 飞书机器人 / 自建服务
"notify": { "webhook": "https://ntfy.sh/your-topic" }

// 或任意 shell 命令，{text} 为占位符（telegram-send、macOS 弹窗等）
"notify": { "command": "telegram-send {text}" }
```

两者都不配时告警仅打印到日志（可先这样试运行）。

### 2. switchback（手术+恢复）

```bash
python3 switchback.py --dry-run --json   # 只检查，任何时候跑都安全
python3 switchback.py --execute --json   # 执行（需从目标 tmux pane 外部触发）
```

### 3. listener（可选：手机上的一键按钮）

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))" | sudo tee /etc/switchback/token
python3 listener.py   # 默认 127.0.0.1:8020，建议交给 systemd 托管
```

nginx 暴露 HTTPS：

```nginx
location /switchback/ {
    proxy_pass http://127.0.0.1:8020/;
    proxy_read_timeout 70s;
}
```

把 `https://your.domain/switchback/?t=<token>` 填进 `guard.button_url`，告警里就会带按钮链接。加 `&dry=1` 只检查不执行。

**跨机部署**（Claude Code 在 VPS-A，listener 在 VPS-B）：把 `listener.switchback_command` 改成 ssh 调用：

```json
"switchback_command": ["ssh", "-o", "BatchMode=yes", "user@vps-a",
                       "python3 /path/to/switchback.py --json"]
```

## 安全须知（务必读完再上线）

- **`--execute` 会终止并重启目标 tmux pane 里的 claude 进程**，未提交的输入会丢失。按钮场景下这是用户主动触发，可接受；不要挂成无人值守的自动执行。
- 脚本检测到自身运行在目标 pane 内会拒绝执行（respawn 会杀掉执行者自己），必须外部触发。
- 每次手术前原 transcript 自动备份到 `backup_dir`。
- 整个会话找不到主力模型锚点时（如从头就被路由），拒绝自动处理——截断会清空会话。
- listener 只做 token 校验（constant-time 比较），请只监听 localhost 并经反向代理走 HTTPS；token 泄露等于把重启按钮交给别人，请妥善保管、定期轮换。

## FAQ

**切回后马上又被路由了？** 粘性未散。可以再点一次（幂等），或等约一小时粘性自动失效后再切。

**dry-run 显示 clean 但我明明看到怪回复？** 回退可能发生在另一个会话文件（如你同时开了多个窗口），用 `--transcript` 指定；或该回复已被上次切回清除。

**会误伤 subagent 吗？** 不会。子代理消息带 `isSidechain` 标记，检测与手术都只看主链。

**通知会轰炸吗？** guard 按消息 uuid 去重，同一批回退只告警一次，另有节流窗口（默认 10 分钟）。

## License

MIT
