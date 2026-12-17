# 学生答题分析报告

重组为学生身份及考试范围、四项核心指标、复盘重点、知识点进度、答题结果环图、逐题提交柱图、知识点详细建议及完整题目记录。桌面和手机分别布局。保留原始答案偏差历史。

只使用实际数据：首次率以首答完整题数为分母，缺失首答记录独立显示；记录用时不等于在线学习时长；按题号展示提交次数，不伪装时间趋势。不生成综合等级或能力雷达评分。

HTML/CSS/SVG直接渲染，去除整屏滚动和数字动画，不增加查询。306项Python测试通过，包含整页Jinja渲染及原功能回归。未进行真实浏览器视觉检查或校园MySQL联调。

推送本次代码后，在校园Linux终端无学生考试时执行：

```sh
cd /home/ncst/physics_project &&
git fetch origin codex/knowledge-analysis &&
git show origin/codex/knowledge-analysis:deploy/production/update_student_report.py > deploy/production/update_student_report.py &&
sudo python3 deploy/production/update_student_report.py apply origin/codex/knowledge-analysis &&
sudo python3 deploy/production/manage.py status
```

独立student-report-release.json保留回退点。包含SQL备份、考试窗口拦截、失败回退、五节点源码校验。重建应用和Nginx，不重启MySQL/Redis。

回退命令：sudo python3 deploy/production/update_student_report.py rollback
