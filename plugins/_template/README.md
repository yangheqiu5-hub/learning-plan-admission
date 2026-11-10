# 新建一个功能官

1. 复制整个 `_template` 目录，改成新的 id（目录名就是 id）
2. 改 `manifest.json`：name / persona / keywords / slots，把 enabled 改成 true
3. 写 `prompt.md`：这个领域特有的判断标准
4. 重启服务，无需改任何代码

不生效时按顺序查：
- manifest.json 是否合法 JSON（逗号、引号最容易错）
- enabled 是否为 true
- keywords 是否和问题里的词能对上（调度先用词根命中）
- 日志 logs/日期/_server.log 里有 `[plugins]` 开头的报错
