# 正式站点 Nginx + 4 Web 部署

## 已部署服务器：从 GitHub 更新应用

已有正式集群时使用本节，不要再次执行下文的初次 `prepare/deploy`。
这次更新将历史/答题数据入口关闭、答错不展示答案、批次成绩简表和作弊标记合入应用代码。
它会重建 grader 及4个Web，不是只重载Nginx，必须在没有考试进行时执行。
MySQL、Redis及Nginx容器不重启，数据库、图片、头像、SEB和签名密钥保留。

之前通过ZIP上传过未跟踪的部署脚本，直接拉取可能发生同名文件冲突。
下面的同步脚本先把即将被更新的源文件和Git差异备份至项目外的 `physics_source_backups`，
再快进到远端main；不会移动、删除运行配置目录或.env。请用原ncst用户执行Git步骤。

```bash
cd /home/ncst/physics_project &&
git fetch origin main &&
sync_script="$(mktemp /tmp/physics-sync.XXXXXX.py)" &&
git show origin/main:deploy/production/sync_from_github.py > "$sync_script" &&
python3 "$sync_script" --repo "$PWD" &&
sudo python3 deploy/production/update_exam_exports.py apply &&
sudo python3 deploy/production/update_exam_exports.py verify &&
sudo python3 deploy/production/manage.py status
```

如果管理员已确认可以立即更新，而历史测试批次等仍处于开放时间窗，可显式执行：

```bash
sudo python3 deploy/production/update_exam_exports.py apply --allow-active-exams
```

该参数仅跳过考试时间窗拦截，不会修改考试时间、名单或学生交卷状态；
SQL备份、配置备份、验证和失败回退仍然执行。
应用节点仍会重建，正在答题或提交的请求可能短暂失败，不能视为无中断热更新。
若数据库检查本身失败，即使带此参数也不会继续。

应用更新脚本会备份SQL和配置，从现有本地镜像离线构建新镜像；
先启动管理节点建立新增标记表，再更新4个Web，最后重载Nginx解析新节点地址。
不覆盖nginx.conf，因此已应用的热补丁也保留；新镜像代码本身也包含隐藏功能。
若切换失败会尝试恢复之前的应用镜像，不自动导入旧SQL覆盖新数据。

手动回退这次应用更新（同时保留既有Nginx热补丁和标记记录）：

```bash
cd /home/ncst/physics_project &&
sudo python3 deploy/production/update_exam_exports.py rollback
```

该回退只恢复服务版本，不还原Git工作目录中的源代码。
若此前已经安装过仅更新grader的ZIP版本，也可用上述步骤升级，脚本会备份其部署状态。

## 初次安装集群

仅在原 Linux 服务器 `/home/ncst/physics_project` 运行。无需重新拉取镜像或更新 Git。
前提：隔离环境已经完成 800 人测试，并保留 `physics_exam_loadtest-lt-web-1` 容器；
原 `physics_web`、`physics_mysql`、`physics_redis` 容器保留。

准备阶段读取原正式 Web 的环境和卷，复用原 SECRET_KEY、数据库、Redis、上传图片、头像和 SEB 设置。
仅修改容器内 MySQL/Redis 主机名以连接原容器，保留 Redis 认证和库编号。
从已测试 Web 的不可变镜像 ID 离线构建正式镜像，移除压测控制程序。

```bash
cd /home/ncst/physics_project &&
python3 -m zipfile -e physics-production-nginx4.zip . &&
sudo python3 deploy/production/manage.py prepare &&
sudo python3 deploy/production/manage.py deploy &&
sudo python3 deploy/production/manage.py status
```

`prepare` 会停止原正式 Web（若仍在运行），启动原 MySQL/Redis，备份业务库、上传图片和头像。
备份在 `deploy/production/runtime/backup-日期时间`，目录权限 700，含凭据的文件权限 600。
`deploy` 先在回环端口 18081 验证健康、Redis、公式脚本压缩及核心表行数，再切换到原端口 80。
成功后停止隔离测试容器，保留测试容器和卷。旧正式 Web 保留为停止状态。
所有正式节点均设置自动重启。原 MySQL/Redis 保持原配置及持久卷，不做重建。

正式学生访问原地址，SEB 文件入口无需因此更换。SEB 启用和校验密钥使用原正式设置。
4 个 Web 共享原 SECRET_KEY、Redis、图片和头像；各 16 线程、16 数据库连接。
判分与后台管理固定在同一节点（2 请求线程、4 数据库连接），后台修改考试后能唤醒判分线程。
这沿用现有进程内通知机制，未引入跨节点轮询。计算题判分逻辑不变。

切换失败会停止新集群并尝试启动原 Web；不会自动恢复 SQL 备份覆盖数据。
手动回退：

```bash
cd /home/ncst/physics_project &&
sudo python3 deploy/production/manage.py rollback
```

切换成功后也可执行该回退，恢复原单 Web 服务并保留切换以来的业务数据。
该回退适用于本次兼容性部署，不应当用于未来任意数据库结构升级。

日常查看：

```bash
sudo python3 deploy/production/manage.py status
sudo python3 deploy/production/manage.py logs
curl -sS --max-time 10 http://127.0.0.1/health
```

不要再用旧的双 Compose 命令启动 `physics_web`，否则会争抢 80 端口。
不要执行 `down -v` 或 Docker 清理卷。不要把本目录 runtime 文件上传 Git 或发给他人。
备份完成前不会启动新应用；脚本不会把虚拟学生、压测试卷或测试密码导入正式库。
如有 nginx.conf 配置测试错误、卷结构/数据库名检查不通过，保留输出并排查，不要绕过检查。

验收：管理员登录检查原学生/题库/批次和图片；用测试学生通过原 SEB 入口答题保存、交卷；
创建一个短时测试批次验证到时自动交卷判分，再开始正式考试。
本地自动测试不能代替 Linux 实际 Docker、机房网络、SEB 及截止判分验收。
