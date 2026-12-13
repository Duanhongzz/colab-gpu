[English](SETUP.en.md) | 中文

# 一次性设置：让 Claude 云端会话能开 Colab 显卡

做一次，大约 15 分钟。做完后得到 4 个值，填进 Claude 云端环境的环境变量。随时可以在云端会话里运行下面这条命令，它会一项项检查，并告诉你卡在哪一步（不会显示任何凭据）：

```bash
python3 /opt/colab-gpu/colab_gpu.py doctor --setup
```

**整个过程不要截图，也不要把任何值发进聊天。**客户端密钥和 refresh token 等于你 Colab 账号的钥匙。

## 开始前

- 一个 Google 账号，订阅了 Colab 付费档（Colab Pro、Pro+，或 Google AI Pro 等附带 Colab 计算单元的会员）。免费档基本开不到显卡。
- 一个 Claude Code 云端环境，你能改它的环境变量和开机脚本。

**做对了的样子：**`doctor --setup` 的「Colab 订阅档位」一项显示 `SUBSCRIPTION_TIER_PRO` 或 `SUBSCRIPTION_TIER_PRO_PLUS`，并列出 L4、T4 等显卡。

**常见坑：**用来授权（第 6 步）的 Google 账号要和订阅 Colab 的是同一个，不然开不到卡。

## 第 1 步：新建 Google Cloud 项目

1. 打开 [Google Cloud 控制台](https://console.cloud.google.com/)，用订阅了 Colab 的账号登录。
2. 点左上角的项目选择器 →「新建项目」。
3. 「项目名称」随便填，比如 `colab-gpu`。名称下面会显示 **Project ID**（小写字母、数字和连字符），点「修改」可以改。
4. 点「创建」，等右上角通知显示创建完成，再在项目选择器里切到这个项目。

记下 **Project ID**，它就是 `COLAB_QUOTA_PROJECT`。

**做对了的样子：**控制台顶部的项目选择器显示这个新项目；首页「项目信息」卡片里能看到同一个 Project ID。

**常见坑：**项目名称（可以有空格和大写）和 Project ID 不是一回事，要填 Project ID。`doctor --setup` 报「不像 Project ID」就是填成了名称。

## 第 2 步：启用 Colab API

1. 确认顶部选的是第 1 步的项目。
2. 打开 [Colab API](https://console.cloud.google.com/apis/library/colaboratory.googleapis.com) 页面，点「启用」。
3. 再打开 [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com)，同样点「启用」。建议开：大文件先传 Drive 再由实例拉取（比直传实例快几十倍），Blender、驱动文件和字体也缓存在 Drive 里，`run --drive` 也要用它。不开也能跑，只是慢。工具只能看到它自己建的文件。

**做对了的样子：**按钮变成「管理」，页面显示「API 已启用」。

**常见坑：**在别的项目里启用了。API 是按项目启用的，必须是 `COLAB_QUOTA_PROJECT` 指的那个项目。刚启用要等几分钟才生效，`doctor --setup` 报 `SERVICE_DISABLED` 时先等一会儿再试。

## 第 3 步：设置 OAuth 应用的基本信息

1. 打开 [Google Auth Platform](https://console.cloud.google.com/auth/overview)。第一次来会看到「开始」按钮，点它：
   - 应用信息：应用名称随便填（比如 `colab-gpu`），用户支持邮箱选你自己。
   - 受众群体：选「外部」。
   - 联系信息：填你自己的邮箱。
   - 勾选同意政策，点「创建」。
2. 左侧点「品牌」，在「应用网域」里填：
   - 应用首页、应用隐私权政策链接：填你能控制的网页，比如你自己的网站，或 `<你的用户名>.github.io` 上的一个简单页面。
   - 已获授权的网域：填上面两个链接所在的域名。
3. 点「保存」。

**做对了的样子：**保存后「品牌」页没有红色报错。

**常见坑：**这些链接不填，下一步的「发布应用」按钮是灰的。只给自己用的话，不用申请品牌验证。

## 第 4 步：把应用发布为正式版

1. 左侧点「目标对象」（受众群体）。
2. 「发布状态」下点「发布应用」，确认。

**做对了的样子：**发布状态显示「正式版」（In production）。

**常见坑：**留在「测试」状态的话，第 6 步拿到的 refresh token **7 天就失效**，到时 `doctor --setup` 报 `invalid_grant`。在测试状态下拿的令牌，发布后也会照样过期，要回到第 6 步重拿一个。

## 第 5 步：新建 OAuth 客户端

1. 左侧点「客户端」→「创建客户端」。
2. 应用类型选「Web 应用」，名称随便填。
3. 「已获授权的重定向 URI」点「添加 URI」，填：

   ```
   https://developers.google.com/oauthplayground
   ```

4. 点「创建」。弹出的窗口里有**客户端 ID**（以 `.apps.googleusercontent.com` 结尾）和**客户端密钥**（以 `GOCSPX-` 开头）。

客户端 ID 就是 `COLAB_CLIENT_ID`，客户端密钥就是 `COLAB_CLIENT_SECRET`。先存进密码管理器，或者直接进行第 6、7 步。

**做对了的样子：**「客户端」列表里出现这个 Web 应用客户端。

**常见坑：**客户端密钥**只在创建时显示一次**，关掉弹窗后控制台只显示最后几位。没存下来就在客户端详情里新增一个密钥，旧的停用。重定向 URI 要一字不差，末尾不加斜杠，不然下一步会报 `redirect_uri_mismatch`。

## 第 6 步：在 OAuth Playground 换出 refresh token

1. 打开 [OAuth Playground](https://developers.google.com/oauthplayground)。
2. 点右上角的齿轮，勾选「Use your own OAuth credentials」，填第 5 步的客户端 ID 和密钥，关掉齿轮面板。
3. 左侧 Step 1 最下面的输入框里填（两个范围之间用空格隔开）：

   ```
   https://www.googleapis.com/auth/colaboratory https://www.googleapis.com/auth/drive.file
   ```

   建议两个都填。不想让工具碰 Drive 的话只填第一个，这时大文件只能直传实例，会很慢。
4. 点「Authorize APIs」，用订阅 Colab 的账号登录。看到「Google 尚未验证此应用」时，点「高级」→「转至 …（不安全）」。这是你自己的应用，可以放心。
5. 权限页上**勾选所有复选框**（尤其是 Colab 那一项），点「继续」。
6. 回到 Playground 后，在 Step 2 点「Exchange authorization code for tokens」。
7. 页面上出现「Refresh token」一栏，值以 `1//` 开头。它就是 `COLAB_REFRESH_TOKEN`。只复制这一栏的值。

**做对了的样子：**Step 2 里同时有 Refresh token 和 Access token 两栏。

**常见坑：**
- **这一页不要截图，也不要贴进聊天**，上面有明文的客户端密钥和令牌。
- 没勾「Use your own OAuth credentials」：令牌是发给 Playground 自己的客户端的，24 小时内被自动撤销，`doctor --setup` 报 `unauthorized_client`。
- 复制成了 Access token（`ya29.` 开头，1 小时就过期）或授权码（`4/` 开头，只能用一次）。
- 权限页上没勾 Colab 那一项，令牌里就没有 `colaboratory` 范围。

## 第 7 步：填进 Claude 云端环境

1. 打开 Claude Code 云端环境的设置（在环境选择菜单里，点当前环境旁边的齿轮。Claude 项目里是「Project settings → 云端环境」）。
2. 在环境变量里加 4 行（变量名照抄，等号后面换成你的值，不加引号）：

   ```
   COLAB_CLIENT_ID=第 5 步的客户端 ID
   COLAB_CLIENT_SECRET=第 5 步的客户端密钥
   COLAB_REFRESH_TOKEN=第 6 步的 refresh token
   COLAB_QUOTA_PROJECT=第 1 步的 Project ID
   ```

   另外两个可选的变量不是机密，按需加：`COLAB_MAX_CU`（一个任务最多花多少计算单元，默认 50，上限以内代理不用问你就跑）和 `COLAB_CU_RATES`（改内置的扣费估算）。详见 [README](README.md#环境变量人在云端环境里填代理只读不打印)。

3. 在开机脚本（Setup script）里加一行，每个会话启动时把代码装到 `/opt/colab-gpu`：

   ```bash
   git clone --depth 1 https://github.com/Duanhongzz/colab-gpu /opt/colab-gpu 2>/dev/null || git -C /opt/colab-gpu pull --ff-only || true
   ```

4. 保存，然后**新开一个会话**（已经开着的会话读不到新变量），让 Claude 运行 `python3 /opt/colab-gpu/colab_gpu.py doctor --setup`。

**做对了的样子：**最后一行是「一次性设置都做好了」。再跑一次体检任务：

```bash
python3 /opt/colab-gpu/colab_gpu.py run --name probe --gpu L4,T4 --script /opt/colab-gpu/jobs/probe.sh
```

**常见坑：**值前后多了空格、引号，或者从 Playground 请求行里复制密钥时带上了 `&scope=…`。工具会自动纠正并提醒，但最好回到环境设置里改干净。开机脚本读不到环境变量，所以凭据不会进入安装过程。

## 撤销

到 [Google 账号 → 第三方应用和服务](https://myaccount.google.com/connections) 删掉这个应用的连接，所有令牌立即失效。之后想再用，从第 6 步重新开始。
