# autopcr-dist

给 [autopcr 手机版 App](https://github.com/) 用的**代码包自动构建仓库**：定时拉上游
[cc004/autopcr](https://github.com/cc004/autopcr) 的 `main`，裁剪掉手机端用不到的部分，
注入手机端必需的补丁，打成 `autopcr_code.zip` 挂到 Release 上。

App 里「代码更新」的地址填

```
https://github.com/ykxbd825/autopcr-dist/releases/latest/download
```

就能做到「上游一更新、手机点一下就能跟上」，不需要自己搭服务器。

## 怎么用（一次性设置）

1. 在 GitHub 上新建一个仓库（名字随便，下面按 `autopcr-dist` 举例），**公开**（Release 才能匿名下载）。
2. 把本目录的文件推上去（保持目录结构，`.github/workflows/dist.yml` 要在根目录下）：

   ```bash
   git init
   git add .
   git commit -m "init"
   git branch -M main
   git remote add origin https://github.com/ykxbd825/autopcr-dist.git
   git push -u origin main
   ```

3. 打开仓库的 **Actions** 页，启用 workflow（第一次点一下 `build-dist` → `Run workflow`）。
4. 跑完会生成一个 Release（tag 形如 `autopcr-da44af7`），里面有两个文件：
   `autopcr_code.zip` 和 `autopcr_update.json`。
5. 手机 App 右上角 ↻ → 地址填上面那行 `.../releases/latest/download` → 检查更新。

之后每 6 小时自动检查一次上游；上游代码没变就不发新 Release（用内容指纹比对）。

## 为什么不能直接吃上游仓库

上游源码不能直接在手机上跑，构建时要做三件事（`build_dist.py`）：

1. **裁剪**：去掉网页前端 `autopcr/http_server/ClientApp`、`autopcr/jjc_server`、
   onnx 模型和字体（手机端用不到，还会让包大 3 倍）。
2. **铺我们自己的文件**（`overlay/`）：纯 Python 的 `autopcr/util/ilp_solver_pure.py`
   —— 上游用 PuLP + CBC，Android 上没有 CBC 可执行文件。
3. **注入源码补丁**（`patch_source.py`，锚点找不到会直接失败而不是出坏包）：
   - `autopcr/module/accountmgr.py`：werkzeug 兜底（Android 上没有 werkzeug，否则账号功能整体 ImportError）；
   - `autopcr/module/modulemgr.py`：`progress_hook`（App 的进度条靠它）；
   - `autopcr/util/ilp_solver.py`：换成纯 Python 求解器。

另外 `bridge/mobile_main.py` 是手机端入口（不在上游仓库里），由 App 侧维护，构建时一起打进包里。

## 本地构建

```bash
curl -L -o up.tar.gz https://codeload.github.com/cc004/autopcr/tar.gz/refs/heads/main
mkdir up && tar -xzf up.tar.gz -C up --strip-components=1
python build_dist.py --src up --out dist
```

产物在 `dist/`，用任意静态服务器都能测（例如 `python -m http.server 8099 --directory dist`）。

需要注意：`python -m http.server` 是 HTTP/1.0，大文件传到末尾可能被截断；
本地测试建议用 `python ../../../autopcr-android/tools/serve_dist.py dist 8099`（HTTP/1.1）。

## 版本判断

`autopcr_update.json` 里带 `content_sha256`（按「文件名 + 文件内容」算的代码指纹）。
App 用它判断本地代码是不是同一份 —— 同一个 commit 上打了不同补丁也能认出来。
`sha256` 是 zip 自身的哈希，用于下载完整性校验。
