# Windows校园网远程压测

Windows生成请求；Linux保留独立MySQL、Redis、虚拟账号与测试试卷。正式80端口不作为测试目标。
默认Windows IPv4为10.128.201.85。校园网可能限制终端互访，必须先用`--check`验证，不能仅凭同属校园网判断能连接。

## Linux：停止正式站点并放开测试资源

将服务器ZIP解压到 `/home/ncst/physics_project`。ZIP只包含 `deploy/loadtest/` 源文件，不包含数据库、运行凭据或应用代码。保留现有 `deploy/loadtest/runtime/env`。
请先确认已经更新到应用版本 f20e8fe 并构建过隔离镜像。

```bash
cd /home/ncst/physics_project
sudo docker stop -t 60 physics_web
sudo docker stop -t 60 physics_mysql physics_redis
sudo python3 deploy/loadtest/remote_control.py open --client-ip 10.128.201.85 --full-resources
```

`open`自动选择到Windows的路由所用Linux IPv4；需要时可显式加`--server-ip 地址`。它生成独立的 `runtime/remote-compose.json`，取消测试Web/MySQL/Redis的Docker CPU和内存限额，并移除Linux端Locust服务。保留进程数和日志上限、Redis缓存上限、测试MySQL tmpfs大小；没有增加Web进程、线程或连接池大小，以便对比。数据库/Redis仍只有内部网络，只有Web额外连接入口网络并发布Linux指定IP的18080端口。没有修改正式Compose、正式`.env`或数据卷。

取消限额可能重建测试数据库并清空旧测试数据，旧报告保留。正式站点停止期间无法访问，后台判分也暂停。Docker服务必须保持运行。

## Linux：每轮准备虚拟学生

```bash
sudo python3 deploy/loadtest/remote_control.py seed --users 100 --seconds 600
```

导出 `/home/ncst/physics_project/loadtest-windows-run.json`，传回Windows客户端脚本目录。该文件只包含测试入口、测试密钥与虚拟学生密码，**不包含MySQL或正式账号密码**。每轮新建试卷与账号，须重新传输配置；Windows点击开始前考试不计时。同一份配置仅运行一次。测试文件仍需妥善保管。

800人测试时改成`seed --users 800 --seconds 900`。不要同时使用旧版 `loadtest.sh run/up`；远程模式的查询/停止都使用本脚本。

## Windows：无需WSL或Docker

推荐64位Python 3.12或3.13。解压客户端ZIP，在该目录打开PowerShell：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Setup-Windows.ps1
.\.venv\Scripts\python.exe -X utf8 remote_client.py --check
.\.venv\Scripts\python.exe -X utf8 remote_client.py
```

第一行仅首次执行，在客户端目录创建独立虚拟环境并安装固定版Locust 2.42.5；脚本只影响当前PowerShell进程的执行策略。后两行先验证路由、指定源IP、密钥、独立实例和数据库健康，再启动测试。主机只允许IPv4的18080端口，HTTP校验禁止重定向，并关闭代理继承。任一步失败都不发送虚拟账号。

Windows启动时通过受限控制接口激活指定的合成试卷，使用Linux服务器时间计算截止时间，并校正两机时钟差。每秒加入10人，完成原来的4道选择题和6道计算题。报告在Windows客户端的`reports/`目录。按Ctrl+C可中止客户端；服务端考试仍在原截止时间后台判分。

如网络不通，可在Windows执行 `Test-NetConnection Linux显示的IPv4 -Port 18080`。检查机房/校园网ACL、Linux防火墙；**不要关闭整机防火墙或改测正式80端口**。需要网管放行时仅允许Windows地址到Linux TCP18080。应用也会检查来源IPv4和随机测试密钥。更换WiFi/IP后重新open并seed。

## 监控、判分和恢复

Linux另开一个终端：

```bash
sudo docker stats physics_exam_loadtest-lt-web-1 physics_exam_loadtest-lt-db-1 physics_exam_loadtest-lt-redis-1
```

Ctrl+C只退出资源监控。CPU占用、网络吞吐和Windows Locust CPU告警都应保留；800个虚拟用户不等于800台真实学生机，仍需SEB实机验收。

```bash
sudo python3 deploy/loadtest/remote_control.py report
```

100人预期400条草稿、1100条答案记录；800人预期3200条草稿、8800条答案记录。人数各项最终相等、错误0；还须检查失败数和响应延迟。后台判分未完成时稍后再查。

结束测试并恢复正式网站：

```bash
sudo python3 deploy/loadtest/remote_control.py stop
sudo docker start physics_mysql physics_redis
sudo docker start physics_web
sudo docker ps --format 'table {{.Names}}\t{{.Status}}'
# 等待正式Web完成启动后检查：
curl -sS --max-time 10 http://127.0.0.1/health
```

`stop`只删除固定测试项目的容器/网络，临时测试库释放，报告保留。正式容器仅启动原容器，不升级镜像。不要删除正式数据卷或停止Docker服务。

该远程配置已做本地逻辑和安全边界测试；当前开发环境无Docker，尚未验证校园网连通和Linux Compose运行。先执行100人验证，再测试800人。
