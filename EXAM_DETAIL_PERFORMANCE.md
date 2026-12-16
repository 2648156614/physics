# 大批次考试详情优化

## 变化
- 批次名单人数和进入人数分别在各自表内聚合，再关联到批次，不再将名单与每位学生的题单相乘。
- 当前考试/批次的已分配题目答题记录只进入一个聚合流水线：先按一次尝试，再按题目，最后按学生汇总。其他考试、其他批次和未分配题目均排除。
- 完成题目要求所有预期小问记录完整且全对；重试答对仍只算一个题目。
- 全范围轻量摘要用于状态总数、班级/专业/课程选项及筛选。完整表格每页50人；选择题草稿和实际作答的逐人检查只查当页ID，不再为4000人逐一执行。
- 分页保留考试、批次和搜索筛选；标记作弊后返回原页。导出仍按原范围输出完整名单。
- 当前不引入Redis快照：先修查询并保持时间、名单、判分和标记实时更新。避免未经现场测量就引入缓存失效机制；若生产仍慢，再以具体查询耗时评估缓存。

## 验证边界
隔离SQLite数据为4003名学生、约4万份题单、16万条答题记录；单次详情约0.44至0.63秒，只输出50行。该结果不能等同于校园MySQL运行时间。验证覆盖小问缺失、其他考试/批次隔离、筛选/全局汇总、分页越界、数值零答案与选择题草稿、名单时间及标记更新。
没有查询生产数据库或修改生产数据，不新增索引或表。生产效果请结合现有慢请求日志及实际打开时间核对。

## 校园生产集群发布
在没有学生考试时，从校园Linux终端执行：

```sh
cd /home/ncst/physics_project &&
git fetch origin codex/knowledge-analysis &&
git show origin/codex/knowledge-analysis:deploy/production/update_exam_detail.py > deploy/production/update_exam_detail.py &&
sudo python3 deploy/production/update_exam_detail.py apply origin/codex/knowledge-analysis &&
sudo python3 deploy/production/manage.py status
```

使用独立exam-detail-release.json，不覆盖frontend-release或knowledge-release回退点；自动SQL备份，考试窗口拦截，失败回退及五个节点源码哈希检查。管理节点、4个Web及Nginx会重建；MySQL和Redis不重启。源码从指定Git提交归档构建，不要求服务器切换main，不删除未跟踪备份。

需要撤回本次发布时：

```sh
cd /home/ncst/physics_project
sudo python3 deploy/production/update_exam_detail.py rollback
```

