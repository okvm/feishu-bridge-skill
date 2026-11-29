# 飞书桥踩坑记录

这里的每一条都是 2026 年 11 月真实踩过的坑，带日期和证据。搭桥前通读，排错时先查这里。

## SDK 版本陷阱，2026-11-29 核实

- `lark-oapi==1.6.1` 的 `register_app` 只接受基础参数，没有 `addons`、`app_preset`、`create_only`、`app_id`。扫码建应用能跑，但权限和事件不能预填，建完必须去控制台核对。
- `lark-oapi` 1.8.0 和 1.9.0 的 `register_app` 接受全部四个参数，官方文档就是按这个版本写的。不要把文档参数直接套在 1.6.1 上，会报 `unexpected keyword argument`。
- 1.8.0 和 1.9.0 的 WebSocket 客户端会显式传 `proxy=None`。在 `websockets` 里 `proxy=None` 的意思是禁用代理，直连。放在走认证代理出网的沙箱里，长连接根本连不上。
- 1.6.1 的 WebSocket 客户端不传 `proxy` 参数，`websockets` 默认从环境变量发现代理，正好走通。所以桥的守护进程必须钉在 1.6.1，不要升级。
- `websockets` 要钉在 17.4。13.1 没有代理支持。1.6.1 声明的 `websockets<14` 会和 17.4 冲突，装的时候会出现 pip 冲突警告，忽略它。
- 1.9.0 声明 `websockets<16,>=11`。不要为了装新版 SDK 把 `websockets` 降到 15，降了以后 1.9.0 的客户端还是会传 `proxy=None`，一样直连失败。
- `bin/register_app.py` 会用 `inspect.signature` 探测当前 SDK 支不支持新参数，支持才传，不支持就跑基础流程。注册走的是普通 HTTPS 请求，不受 WebSocket 代理问题影响，所以拿一个装了新版 SDK 的临时 venv 跑注册也可以，守护进程继续用 1.6.1。

## 代理与证书，2026-11-12 踩过

- systemd 服务继承不到 shell 的代理环境变量。桥必须通过 `EnvironmentFile` 读 `proxy.env`，否则连不上飞书。
- `proxy.env` 由 `ensure-running.sh` 在每次运行时从当前 shell 环境重新生成，权限 0600。它含代理凭据，绝不打印，绝不手改，绝不提交进仓库。
- 代理凭据随沙箱替换轮换，所以 `proxy.env` 必须每次重新生成，不能写死。脚本发现它变了会重启桥。
- TLS 拦截要求 `SSL_CERT_FILE` 和 `REQUESTS_CA_BUNDLE` 指向 `/run/hatch/egress-tls/ca-bundle.pem`。这个路径也要进 `proxy.env`，否则 SDK 报证书错。
- `ensure-running.sh` 会先检查环境里有没有 `https_proxy` 或 `http_proxy`。没有就拒绝启动，先解决代理环境再跑它。

## 单元文件与沙箱替换，2026-11-12 到 2026-11-26

- 沙箱或虚拟机替换会清空 `/etc`，`feishu-bridge.service` 的单元文件和启用链接随之消失，桥进程也随旧虚拟机一起死。这是每次停机的原因，不是配置错误。
- 到 2026-11-26 16:48 为止累计恢复 185 次，几乎每天 9 到 18 次。恢复永远是同一件事，重装单元文件再启动服务。
- `StartLimit` 相关指令要放在 `[Unit]` 段，不要放在 `[Service]` 段，否则 systemd 报错。
- `systemctl` 和 `systemd-run` 要通过 `/run/systemd/private` 才能用。`shutdown` 在沙箱里失败，是因为没有 `/run/dbus`。
- 判断沙箱什么时候重启，不要看 `uptime`。`uptime` 是宿主机内核的时间。看 `ps -o lstart= -p 1`，PID 1 的启动时间才是沙箱启动时间。

## 消息不重发，2026-11-14 丢过两条

- 飞书不重发 WebSocket 事件。桥停机期间发来的消息，长连接恢复后也不会再推一次。
- 2026-11-14 丢过两条用户私聊。一条是 2026-11-13 16:30 的你在干什么呢，一条是 2026-11-14 20:52:19 的怎么不回话。第二条发来 9 秒后虚拟机就重启了，桥 20:53:23 才重连上。两条都是后来手动补答的。
- 补救办法是 `bridge.py` 里的轮询线程。每 60 秒按有历史文件的会话重新拉最近 50 条消息，把 24 小时内、没有后续机器人回复的用户文本消息重新排进 inbox。走同一套去重和过滤，不会重复答。
- 轮询只能救有历史文件的会话。新会话在桥停机期间的第一条消息没有历史文件可查，仍然会丢。
- inbox hook 会跳过超过 2 小时的 inbox 文件。所以一条消息错过 2 小时以上就永远丢了，轮询也救不回来。
- 轮询用的 list 接口有两处要小心。`create_time` 有时是字符串，要先转 `int`。发送方字段是 `sender.id` 加 `sender.id_type`，open_id 可能为 None，要容忍。

## 机器人显示名不是 Muse，2026-11-18

- 机器人显示名是 MAC-muse，不是 Muse。用 `bot/v3/info` 查过，open_id 是 `ou_c76c6565eb1b4b49d26f23a5f3dff7b2`。
- 2026-11-18 用户说飞书不回话，查下来桥是健康的，用户消息发到了另一个名字相似的会话。找到 MAC-muse 那个会话后，测试消息 19 秒就回了。
- 用户报飞书不回话时，先确认用户在和哪个会话说话，再去查桥的状态。不要一上来就重启桥。
- 改名只能在飞书开放平台控制台改应用名称并重新发布，没有 API 可以改。

## 会话枚举不到

- 飞书 chats-list API 返回 code 0 但 items 为空，2026-11-14 和 2026-11-18 两次核实过。不要指望从 API 侧枚举出用户的其他会话。
- 桥只知道有历史文件的会话。`state/chat_meta.json` 记 chat_id 到 chat_type 的映射，靠收到的事件慢慢学。

## 群聊规则

- `config.json` 里 `bot_open_id` 为空时，所有群消息都会被跳过，因为 @ 判定永远为假。想回群消息必须先填 `bot_open_id`，再让用户在群里 @ 机器人。
- 群聊的 @ 判定要看 `msg.mentions` 里有没有和 `bot_open_id` 相等的 open_id。光在群里说话不 @，桥不会理。

## 凭据，2026-11-12 定下的规矩

- 飞书要两个密钥，App ID 加 App Secret。Secure Vault 的 API 接入流程一次只能存一个密钥，所以飞书走不了保险库，请求被官方拒绝过。
- App Secret 存在 `credentials.json` 里，权限 0600，内容只有 `app_secret` 一个键。这个存法要先和用户说清楚并得到明确同意，再让他提供 Secret。
- App Secret 绝不出现在聊天、记忆、文件、日志、仓库和命令行参数里。怀疑泄露就让用户在飞书控制台轮换，再更新文件并重启服务。
- 桥和 `send.py` 启动时都会检查 `credentials.json` 的权限。太松就拒绝启动，先 `chmod 600`。
- 凭据文件不存在或 App ID 为空时，桥会报 `app_id / app_secret must both be set`。先补文件再重启。

## 扫码建应用的坑，2026-11-29 核实

- 官方文档在 `Create an app in one click (Python)`。SDK 用 OAuth 2.0 Device Authorization Grant，`lark.register_app` 给出验证链接，用户扫码后在确认页点确认，SDK 返回 App ID 和 App Secret。
- 回调 `on_qr_code` 收到的是 `{"url": ..., "expire_in": ...}`。实测有效期 3600 秒。过期会报 `AppExpiredError`，重跑脚本生成新的。
- 扫码只能新建应用。确认页可以改名字和说明，但改不了已有应用的回调配置。想动已有应用就用 `--app-id`，只在新版 SDK 上支持。
- `addons` 只能带 5 类公开配置。租户和用户的权限、租户和用户的事件订阅、回调。事件回调地址、`security.*`、加密密钥都不能走 `addons`。
- 事件接收方式，也就是长连接还是 Webhook，不在 `addons` 的 5 类配置里。扫码建完应用必须去控制台确认接收方式是长连接，否则桥收不到消息。
- `addons` 只做加法，会合并到平台基础模板上，基础权限去不掉。`addons.preset` 设为 False 可以换成最小模板，只保留 `addons` 里声明的配置。
- SDK 只校验 `addons` 的形状，不校验名字。名字写错了确认页会直接忽略，不会报错。
- 扫码返回的 `user_info` 里有扫码用户的 open_id 和租户品牌。open_id 可以直接写进 `allowed_sender_open_ids`。品牌是 `feishu` 还是 `lark` 决定了用 `open.feishu.cn` 还是 `open.larksuite.com`。
- 二维码和验证链接一次有效。只在和用户的一对一聊天里展示二维码图片，绝不发到群里或公开处。

## 附件收发，2026-11-29

- 附件不走 SDK，走 REST + tenant token。token 取自 POST `/open-apis/auth/v3/tenant_access_token/internal`，进程内缓存，到过期前 300 秒刷新。
- 收：image 取 `image_key`，file/media/audio 取 `file_key` + `file_name`，post 取正文加里面的图片；下载走 GET `/open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=image|file`，落盘到 `state/incoming_attachments/<message_id>/`，inbox 记录里加 `attachments` 和 `attachment_errors`。下载失败只记错误，不拦消息本身。
- 发：outbox 文件里加 `attachments: [{"type": "file"|"image"|"video", "path": ...}]`，桥先发文字再逐个发附件。图片 POST `/open-apis/im/v1/images`（`image_type=message`）取 `image_key`；文件 POST `/open-apis/im/v1/files`，`file_type` 按后缀映射（mp4/pdf/doc/xls/ppt，其他用 `stream`）取 `file_key`；发消息 POST `/open-apis/im/v1/messages?receive_id_type=chat_id`。
- mp4 必须用 `msg_type: media` 发，用 `file` 发飞书报 230055。
- 60 秒轮询补漏也要走同样逻辑。下载之前先按 `inbox/`/`done/` 去重，不然每 60 秒重复下载一次已处理的附件。
- `proxy.env` 会过期。代理凭据会轮换：2026-11-29 实测 14:58 生成的 `proxy.env`，稍后拿它建连接就报 407，而当时 shell 环境里的凭据是好的。重启桥之前先跑 `ensure-running.sh` 刷新 `proxy.env`，不要直接 `systemctl restart`，也不要打印 `proxy.env`。

## 发送细节

- 回复超过 3500 字要分片。分片点优先选换行，找不到换行就硬切。每片的 UUID 用 `uuid5` 按消息 ID 和分片号生成，确定性去重。
- 发送失败的回复会进 `state/failed/`，附上错误。先读当前状态再重试，同一份 outbox 文件重试不会重复发。
- `send.py` 一次只发一条文本，输出 JSON，含 `ok`、`code`、`msg`，成功时还有 `message_id`。`--receive-id-type` 接受 `chat_id` 或 `open_id`，默认 `chat_id`。

## 日志里的敏感信息

- 绝不引用日志里的飞书 WebSocket 地址。它带会话 token，引用等于泄露。
- 绝不打印 `proxy.env`。它含代理凭据。
- 恢复计数的教训。2026-11-23 的日志把 07:08 记成第 144 次，跳过了第 143 次，全量检索后确认没有第 143 次恢复，纠正为 145 次。2026-11-26 的 01:28 被记成第 175 次，但 175 号已是 11 月 25 日 21:28 的恢复，原因是 worker 读了滞后的 MEMORY.md，漏了 21:28 和 23:28 两次，纠正为 177 次。每次恢复先读当日日志全文再编号，不要只信记忆文件里的总数。
