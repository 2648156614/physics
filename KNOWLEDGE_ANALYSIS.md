# 考后薄弱点分析首版

## 使用
1. 管理员打开题库 → 知识点分类。
2. 填写“章节 / 知识点”，例如“电磁学 / 动生电动势”。已有完整分类可下拉复用；旧粗类需人工确认。当前复用现有知识点字段，不增加目录表或改变数据库结构。
3. 历史版本也可单独保存分类，不生成新版本、不改答案。分类保存前建议导出题库备份；分类修改会重新归类历史报告。
4. 从考试批次进入学生详情，查看“知识点首次表现与巩固建议”。不更改已关闭的学生数据入口。

## 口径
- 限定学生、考试、批次；非考试详情仅使用无 exam_id 的历史提交。
- 首次记录必须编号为1，且应答小问数、不同 answer_index 数、索引范围全部匹配题目 answer_count；历史缺失不猜测。
- 反复换数后答对不覆盖首次失败。未提交的刷新不算提交。
- 当前按实际题目版本分别统计，不宣称已经验证跨题型迁移。
- 少于2题可确认的首次记录显示“证据有限”；首次率低于60%或存在已尝试未通过题时提示优先巩固。这是可解释的初步筛查规则，不是能力测定。
- 平均答对次数仅针对已答对题目，旁边同时显示未完成数；历史缺记录时次数只是已保存提交数。
- 主分类写入题库 JSON 备份；旧备份缺字段仍可导入，新分类可跨服务器保留，不依赖本地目录 ID。

## 发布边界
独立分支 codex/knowledge-analysis，基于 origin/main 开发；不包含工作目录中未提交的 AI 生题代码。未合入 main 前，正式服务器不能通过 bash deploy.sh 取得本功能。
合并并推送 main 后，在云服务器 Linux Shell：

```sh
cd /root/physics_project
bash deploy.sh
curl -fsS http://127.0.0.1/health
```

核对 health.version 与合并后提交号。校园服务器先核实项目目录。发布前保留数据库备份和旧版本回退点。本次没有改表，不重写旧答题记录。

## 校园现有集群（已部署 frontend-5abb3d9）
2026-12-16已将origin/main 5abb3d9合入学情分支，保留新版前端。使用独立的 update_knowledge.py 发布器，从当前运行镜像离线构建，完整包含 routes/services/templates/static，使用独立 knowledge-release.json 回退记录。沿用现有前端发布器的SQL备份、考试时间窗拦截、健康检查和失败回退；额外核对所有应用节点的6个学情文件哈希。会重建应用节点及Nginx，不在考试期间执行；MySQL/Redis不重启。

在校园 Linux 终端执行（不切换源码工作目录的分支，不处理未跟踪备份）：

```sh
cd /home/ncst/physics_project &&
git fetch origin codex/knowledge-analysis &&
git show origin/codex/knowledge-analysis:deploy/production/update_knowledge.py > deploy/production/update_knowledge.py &&
sudo python3 deploy/production/update_knowledge.py apply origin/codex/knowledge-analysis &&
sudo python3 deploy/production/manage.py status
```

失败会自动回退应用配置；如需手动回退本次发布：

```sh
cd /home/ncst/physics_project
sudo python3 deploy/production/update_knowledge.py rollback
```

本次会从Git归档构建指定版本，因此宿主机git log仍可保持5abb3d9。以发布成功输出、集群镜像及health.version为准。
