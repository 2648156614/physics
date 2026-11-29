# 隔离考试压测（Linux，与正式站点同机）

本目录只创建固定 Compose 项目 `physics_exam_loadtest`。不修改正式 Compose、`.env`、容器、数据库或上传卷；唯一读取的正式信息是 `physics_web` 的镜像名称。数据库使用独立 tmpfs，停止/重建数据库后测试数据丢失。报告保存在 `deploy/loadtest/runtime/`，不要提交该目录。

网络为独立 `internal` 网络，数据库和 Redis 无宿主机端口，Web 只绑定 `127.0.0.1:18080`。压测程序只允许访问 `http://lt-web:5000`，并核验独立站点标识；SEB 仅在这个副本中禁用。

**同机不等于零影响。** 默认 CPU 上限合计 8.5 个逻辑核、内存 5.25 GiB，禁止容器使用交换空间，CPU 竞争权重低于默认正式容器，日志限额。MySQL 测试数据使用内存，减少数据库磁盘竞争；构建、拉镜像和报告输出仍占用共享 CPU/内存/磁盘。仅在正式考试和大批导入均未运行时使用，先 50 人；不能承诺完全不影响正式站点。

## 前提

- 在 Linux 项目根目录运行；需要 Bash、Python 3、flock、Docker Compose v2（支持 `--wait`）。保守配置要求至少32个逻辑CPU、16GiB可用内存；你的80线程、251GiB服务器满足硬件门槛。
- `physics_web` 已存在，镜像名为 `physics-web:版本号`。不需要提供正式数据库密码。
- 首次准备需要联网下载固定版本 Locust 镜像；已有的 MySQL、Redis 镜像不会更新。镜像下载失败时测试不会启动，不要改用正式环境作为目标。
- 当前开发电脑没有 Docker，已做离线测试与配置检查，完整容器流程须先在 Linux 以 1～5 人冒烟验证，不能把离线测试当作已经达到 800 人容量。

## 操作

如果服务器无法连接 Docker Hub，可先把官方 Linux amd64 离线镜像包传到项目目录：

```bash
sudo docker load -i locust-2.42.5-linux-amd64.tar.gz
```

然后再执行 `prepare`、`up`。脚本检测到本地已有 Locust、MySQL、Redis 镜像时会跳过下载。离线镜像文件不是本压测脚本 ZIP 的一部分，需要分别传输。

```bash
cd /home/ncst/physics_project
sudo bash deploy/loadtest/loadtest.sh prepare
sudo bash deploy/loadtest/loadtest.sh up
# 第一轮：5人，5分钟；观察登录/选题/保存/提交是否有失败。
sudo bash deploy/loadtest/loadtest.sh run 5 300 normal
sudo bash deploy/loadtest/loadtest.sh report
```

每次 `run` 自动创建新的模拟账号、题库、考试和批次。账号采用同一个高强度测试密码（仅测试环境），使用实际密码哈希验证。不会导入任何真实学生。每场10题：4道选择题、6道计算题（含1道双空题），每题有一张约170KB的独立测试图片。必考1题+随机9题，顺序由实际考试逻辑确定。每个虚拟学生独立登录并保持自己的 Cookie；正常模式包含阅读/计算等待，保存选择题、提交计算题、手动交卷，然后等待。答案由已知的合成题模板确定，不使用真实试卷内容。

冒烟无错误后分档执行（一次一档，不能同时运行普通档）：

```bash
sudo bash deploy/loadtest/loadtest.sh run 50 600 normal
sudo bash deploy/loadtest/loadtest.sh run 200 600 normal
sudo bash deploy/loadtest/loadtest.sh run 400 600 normal
sudo bash deploy/loadtest/loadtest.sh run 600 600 normal
sudo bash deploy/loadtest/loadtest.sh run 800 900 normal
```

一档完成并检查结果后再手动运行下一档，不要把上述五行一次性全部执行。人数上限1000；实际虚拟用户以每秒10人逐步加入。

高峰测试：

```bash
# 缩短思考时间，提高集中保存/提交压力；先从50人开始。
sudo bash deploy/loadtest/loadtest.sh run 50 300 burst
# 上一场判分 + 下一场入场，先小规模验证，再改为800人。
sudo bash deploy/loadtest/loadtest.sh run 50 600 overlap
```

`overlap` 创建两个互不相同的账号组，第一场约4～6分钟后截止（含逐步入场和答题时间），第二场在截止时开始登录。两个压测进程同时运行时资源总上限约10.5核、6.25GiB。`seconds` 为第二组的运行时间，总耗时额外增加第一场的时间。默认模拟题均答对，以便发现漏存、串题、提交失败等问题；答错、少选、多选的功能正确性由项目单元/浏览器测试覆盖。

普通场次在运行结束前约1分钟截止；判分限速每人至少250ms，所以800人判分通常还需要数分钟。**HTTP压测结束不代表判分已经完成**，稍后重复 `report`，不要修改正式系统的判分限速来追求测试数字。

## 监控与停止

另开终端，持续观察正式容器是否异常（只读）：

```bash
sudo docker stats physics_web physics_mysql physics_redis
```

查看测试环境：

```bash
sudo bash deploy/loadtest/loadtest.sh status
sudo bash deploy/loadtest/loadtest.sh logs
sudo bash deploy/loadtest/loadtest.sh report
```

随时停止所有测试容器并释放其临时数据库（正式站点不会被停止）：

```bash
sudo bash deploy/loadtest/loadtest.sh stop
```

不要使用 `docker system prune`、`docker volume prune`、正式目录的 `docker compose down`。本脚本不执行这些命令。

## 如何判定

- HTML/CSV 报告在 `deploy/loadtest/runtime/`；分别看登录、进入题目、保存、计算题提交、交卷的失败率和 P95，而不是只看所有请求平均值。建议保存/提交 P95<2秒作为初步目标，最终由实际业务确认。
- `report` 输出每场 assigned（分配）、entered（进入）、choice_drafts（保存的选择题数）、submitted（锁卷）、graded（后台判分完成人数）、answer_records（答案行数）、incorrect_records。
- 所有模拟学生完整完成后，应 entered=assigned，choice_drafts=人数×4；最终 graded=submitted=人数，answer_records=人数×11（双空题2行），incorrect_records=0。只返回HTTP 200但JSON失败的提交也会算失败。
- 如果人数尚未全部进入、脚本中途退出、保存失败或判分队列尚未完成，不能标记通过。脚本失败退出码为非零；检查相应请求和测试日志。
- HTTP压测不运行浏览器JS，不包含所有字体/MathJax运行时资源，也不能评估SEB渲染、学生机硬件和机房交换机。正式使用前仍需要真实SEB客户端验收。
- 测试副本 Web 被限制为4个逻辑CPU，与正式站点的可用资源不完全相同；结果用于发现瓶颈，不能直接换算正式站点人数。
