# Computer 运行时回收

网关为每一代运行时创建独立进程组。空闲回收时先让 Driver 释放输入、保存会话并发送 `Browser.close`。Driver 最多等待 20 秒。脚本保留浏览器退出码，依次收回推流、窗口管理器和显示进程。进入清理后再收到 TERM 或 INT 不会打断等待。

正常关闭给浏览器 5 秒，随后向脚本发 TERM，累计 15 秒仍未退出就向该组发 KILL。组长先退出时，网关立即清理该组残留，最多等待 5 秒确认整组消失。关闭失败、浏览器异常退出或强制结束都会报告错误，无法保证最近的 profile 变更已落盘。

下一次唤醒可以恢复已退出的运行时。旧进程组仍在时不能重用 profile。Driver 报错且运行时仍活着时，仍需显式调用 `POST /restart`。启动时遇到已占用的 RFB 端口或活 X socket 会报错。脚本不删除 X11 socket 和锁，失效文件由 Xvnc 自己处理。

在本目录用 Node 和 Python 3 运行隔离回归。先把 `TMPDIR` 指向可写的独立目录。测试用真实子进程模拟四个组件，只使用临时 socket 和随机本地端口。

```sh
node --test test/computer_lifecycle.test.mjs test/runtime_shutdown.test.mjs
```

`test/lifecycle.test.mjs` 需要一次性 Computer 容器，不能在个人桌面上跑。
