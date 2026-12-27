# 网站部署说明

用 `scripts/deploy.py` 把网站文件上传到公司服务器，代替手动使用 FileZilla。只需要 macOS 自带工具和 Python 3.7+。

## 第一次使用（由网站负责人操作一次）

在**自己的终端**运行，照着 FileZilla 站点管理器里的内容填写：

```
python3 scripts/deploy.py setup
```

密码由 macOS 直接提示输入，屏幕上不会显示字符，只存入 Keychain。不要把密码发给 AI。

然后由 Agent 运行只读检查，确认线上与当前提交是否一致，并记录部署起点：

```
python3 scripts/deploy.py check --compare
```

## 日常部署

1. 把改动提交到本地 Git。根目录下新的 `images/*.png` 被忽略，需要 `git add -f`。
2. 预览，不会上传：`python3 scripts/deploy.py plan`
   - 只部署指定文件：`plan about.html images/logo.png`
   - 改用某个提交作为起点：`plan --since 提交号`
3. 把文件清单和注意事项给网站负责人看，同时列出将推送到 GitHub `master` 的所有提交（包括之前尚未推送的提交），说明推送会触发 GitHub Pages 发布，**得到明确同意**。
4. 先推送到 GitHub：`git push origin master`。如果改动在其他分支，需先经用户同意合并到 `master`。用 `git fetch origin master` 和 `git merge-base --is-ancestor HEAD origin/master` 确认 GitHub 上已包含要部署的提交。推送失败或确认失败时停止，不要上传到公司网站，也不要强制推送。
5. 上传到公司网站：`python3 scripts/deploy.py apply 计划编号`。会自动备份、上传、回读比对，并检查线上网页和图片。
6. 用浏览器打开输出中的网址，截取桌面和手机尺寸的图检查，并确认 GitHub 与公司网站的内容一致。

## 出错时恢复

```
python3 scripts/deploy.py rollback 备份编号   # 只生成恢复预览
python3 scripts/deploy.py apply 计划编号      # 同意后执行
```

被覆盖的文件会恢复；那次新增的文件会留在服务器上。脚本不会删除任何远程文件。

回滚时也要保持 GitHub 与公司网站一致：经用户同意回滚计划后，先把回滚后的内容提交并推送到 GitHub `master`，确认成功后再执行回滚。

`verify` 可以随时重新检查最近一次部署，也可以加备份编号。

## 其他

- 服务器配置、备份和记录在 `~/.xddz-deploy/`，不在 Git 中。
- `deploy/`、`website/` 是以前手动上传用的副本，脚本不使用。
- Agent 运行 `check`、`plan`、`apply`、`verify`、`rollback` 时需要在沙箱外执行，因为要访问网络、Keychain 和 `~/.xddz-deploy/`。
- 优先使用 Explicit FTPS（TLS 1.2），登录和文件传输都加密。加密失败就停止，不会自动改用普通 FTP。
- 目前的服务器拒绝加密，网站负责人已同意（2026-12-27）对这一台使用普通 FTP，密码和文件在网络上不加密。服务器一旦支持加密，脚本会停止并提示重新运行 `setup`。
- 证书先按系统受信任根证书和主机名验证；通不过时，`setup` 会显示指纹，由网站负责人与 FileZilla 核对后才信任这一个证书。以后证书变了会停止，需核实后重新运行 `setup`。
- 修改脚本后运行 `python3 scripts/test_deploy.py`，只在本机测试。
