# 知识点报告展示改进

- 顶部先显示需要复盘的已尝试未通过题、已确认的重试后答对情况，以及未分类题数量。
- 桌面端固定为知识点、完成情况、首次表现、建议四列；手机端同一份内容按卡片排列。
- 单题直接描述首次答对、首次答错后第几次答对、尚未答对或未作答。历史首次记录缺失时不猜测。
- 多题同时显示首次答对题数和百分比，以及实际题目数量，避免将比例理解成能力评分。
- 待分类题独立折叠，不计算混合知识点百分比；已尝试未通过题优先展示，随后已答对题和未作答题。
- 展开知识点或待分类题可定位下方题目记录；教师可直接跳转到对应历史版本的分类输入框。学生视角不显示分类管理入口或操作提示，已有学生访问限制保持关闭。
- 去掉第三屏编号角标，将详细统计口径放入折叠说明。答题次数为0的明细显示未作答。

## 校园集群发布
无学生考试时，在校园Linux终端执行：

```sh
cd /home/ncst/physics_project &&
git fetch origin codex/knowledge-analysis &&
git show origin/codex/knowledge-analysis:deploy/production/update_knowledge_view.py > deploy/production/update_knowledge_view.py &&
sudo python3 deploy/production/update_knowledge_view.py apply origin/codex/knowledge-analysis &&
sudo python3 deploy/production/manage.py status
```

使用独立knowledge-view-release.json，不覆盖此前发布回退记录。沿用数据库备份、考试时间窗口拦截、失败回退及全部应用节点源码哈希校验。会重建应用节点及Nginx；MySQL和Redis不重启。包含此前大批次详情查询和分页优化，无需分别发布。

回退本次发布：

```sh
cd /home/ncst/physics_project
sudo python3 deploy/production/update_knowledge_view.py rollback
```

304项Python测试通过，覆盖单题、多题、历史记录不足、待分类排序、教师与学生显示及转义；完成Jinja模板渲染测试。未进行真实浏览器视觉检查或生产数据库联调。
