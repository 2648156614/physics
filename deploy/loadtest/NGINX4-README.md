# 同机 Nginx + 4 Web 隔离压测

本包只更新 `deploy/loadtest/` 工具。使用同一台Linux的4个Web容器、单独的判分/控制容器、Nginx、共享的隔离MySQL和Redis。Windows仍是原压测客户端，无需重新安装依赖。入口仍为 `http://10.59.63.128:18080`（沿用已有配置）。

## 已验证和待验证

已离线验证配置、隔离边界、角色分工、会话跨节点、访问校验和回滚。Nginx镜像来自Docker官方library/nginx的stable-alpine，并锁定本次下载的Linux amd64清单，逐层验证SHA256和解压校验。归档使用本地标签 `nginx:loadtest-20261127`，不在服务器拉取镜像。

当前Windows开发环境没有Docker，尚未运行完整Linux容器集群，不能声称已通过800人压测。脚本会在Linux等待全部容器健康，并执行 `nginx -t`；先测100人。

## 结构

- `lt-nginx`：唯一发布校园网18080的节点；最少连接分配；直接提供测试图片、CSS、JS；检查Windows源IPv4和测试密钥。后端请求的转发IP由Nginx覆盖，不能使用客户端伪造的转发IP。
- `lt-web`、`lt-web2`、`lt-web3`、`lt-web4`：各16个线程、16个连接池名额；共享签名密钥、Redis和持久化的学生试题分配；没有宿主机端口。
- `lt-grader`：2个HTTP控制线程、4个连接池名额；只有它初始化数据库和启动原有的截止时间判分任务。测试启动接口和健康接口固定转给它，确保通知唤醒正确的判分节点。判分仍按原来的250ms间隔限速，不随Web数翻倍。
- 总应用池名额68，保留测试MySQL原有150连接上限。没有改正式数据库或正式部署。
- 全部应用节点共享独立测试静态卷 `physics_exam_loadtest_remote_static`；不使用生产图片卷。测试图片由seed写入并由Nginx直接读取。
- Nginx不会自动重放提交POST。访问日志记录状态、总耗时、上游耗时及地址，不记录测试密钥或请求正文。

## 1. 文件传到Linux

将这三个文件传入 `/home/ncst/physics_project`：

1. `physics-nginx4-loadtest.zip`
2. `nginx-loadtest-20261127-linux-amd64.tar.gz`
3. `nginx-loadtest-20261127-linux-amd64.tar.gz.sha256`

正式三个容器应继续停止。上一场测试必须已结束且判分完成；脚本会检查 `graded=entered`，未完成时不会切换。此前的测试数据库和报告保留。

```bash
cd /home/ncst/physics_project &&
sha256sum -c nginx-loadtest-20261127-linux-amd64.tar.gz.sha256 &&
sudo docker load -i nginx-loadtest-20261127-linux-amd64.tar.gz &&
python3 -m zipfile -e physics-nginx4-loadtest.zip . &&
sudo python3 deploy/loadtest/remote_control.py nginx4
```

这是Docker镜像归档，用 `docker load` 导入，不要当普通安装压缩包解压。校验文件使用LF，无需先运行sed。

`nginx4`读取已有的隔离配置，保存 `runtime/remote-compose.single.json` 和 `runtime/remote-state.single.json` 备份；先用无网络、无端口的临时Nginx容器检查语法，再把18080转给Nginx，仅重建受影响的测试Web并新建副本/控制节点；保留数据库、Redis原配置。它不执行镜像下载或构建。成功应看到8个测试容器健康/运行，且真实节点上的 `nginx -t` 成功。

## 2. 先准备100人

```bash
sudo python3 deploy/loadtest/remote_control.py seed --users 100 --seconds 600
```

把新生成的 `/home/ncst/physics_project/loadtest-windows-run.json` 传回Windows原客户端目录，覆盖旧文件。在Windows原窗口：

```cmd
.\.venv\Scripts\python.exe -X utf8 remote_client.py --check
.\.venv\Scripts\python.exe -X utf8 remote_client.py
```

考试仅从Windows启动时计时。查看Linux最终数据：

```bash
sudo python3 deploy/loadtest/remote_control.py report
```

100人完整完成应有400条草稿、1100条记录、错误0；同时检查HTTP失败数和各接口P95。后台判分尚未完成时稍后再查。

## 3. 再测试800人

100人无失败且答题完整后：

```bash
sudo python3 deploy/loadtest/remote_control.py seed --users 800 --seconds 900
```

重新传输JSON到Windows并运行相同两条命令。预期3200条草稿、8800条答案记录，最终800人均进入、交卷、判分，错误0。判分限速意味着仍需等待，不应将未完成判分当作漏记录。Windows仍以每秒10人逐步加入，原思考时间不变。

## 监控、日志、回滚、恢复正式网站

Linux另开终端，以下只监控固定测试项目，Ctrl+C只退出监控：

```bash
sudo python3 deploy/loadtest/remote_control.py monitor
```

多Web场景不要只看 `lt-web-1` 一行。Nginx、四个Web、判分节点、MySQL、Redis应一起观察。

导出最近30分钟的网关、四Web和判分节点日志：

```bash
sudo python3 deploy/loadtest/remote_control.py logs
```

输出到项目根目录 `loadtest-remote-latest.log`。通过Nginx日志的 `upstream=` 可核对请求确实分到多个Web，`rt` 与 `urt` 用于分析排队和后端耗时。

若启动失败，或者需要恢复单Web对照，先中止Windows压测，再执行：

```bash
sudo python3 deploy/loadtest/remote_control.py single-web
```

只恢复测试项目的单Web配置，清理新增测试容器；测试数据库保留，当前答题可能中断，重新seed后再测。测试静态卷保留，不删除任何生产数据卷。

最终停止测试并恢复原正式容器：

```bash
sudo python3 deploy/loadtest/remote_control.py stop &&
sudo docker start physics_mysql physics_redis &&
sudo docker start physics_web
```

等待正式Web启动完再执行 `curl -sS --max-time 10 http://127.0.0.1/health`。该过程不会升级正式镜像；本包只验证新的测试部署。独立测试数据库在stop后释放，报告和测试静态卷保留。
