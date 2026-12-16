# Fork 上的社区预设联调

推送 `codex/community-presets-integration` 可以触发 fork 上的同步工作流。工作流校验预设并将索引与清单提交到同一分支。

- 在 fork 的 Actions secrets 中配置 `COMMUNITY_INBOX_READ_TOKEN`。该令牌只需 `pangyuworld/redotter-community-inbox-test` 的 Contents 读权限。工作流从该测试仓的 `main` 分支读取 `submissions/`，通过上游的校验、去重与屏蔽规则后发布到公开索引。请在测试收件仓中使用可公开的联调数据。
- 未配置 secret 时，工作流使用仓库中的合成 `TestGame` 样本。运行摘要显示本次使用的数据来源。
- 添加 secret 后，可以重新运行之前的工作流，或向测试分支再推送一次。
- 桌面投稿使用联调分支配置的腾讯云 HTTPS 中继。中继健康检查通过后，工作流才将投稿地址发布到清单。

桌面预览从测试分支读取清单、预设索引和标签目录。[测试分支更新清单](https://raw.githubusercontent.com/pangyuworld/dlss-5-amd-project/codex/community-presets-integration/assets/updates/manifest.json)
