# CloudDisc-Android

CloudDisc-Android（云碟音乐）是一个**原生安卓播放器框架**。本包基于二期工程 2.6.2 整理为阶段性公开脱敏副本，保留应用源码、内嵌 Web UI、默认背景、构建脚本及必要原生库，供学习、审计和二次开发使用。

## 项目定位与边界

- 目标体验平台：**Android 15 及以上**。
- 当前构建配置为 `compileSdk = 37`、`targetSdk = 37`；源码仍保留 `minSdk = 31`，这只是安装层面的下限，不代表对旧系统做了完整适配或长期兼容承诺。
- 本包**不提供任何音频资源、歌曲文件、具体外部音源地址、分享码或私有上游音源脚本**。
- 网盘功能需要使用者自行准备并输入合法凭证。凭证只在运行后保存于应用私有目录，发布包不包含任何账号数据。
- 外部音源只保留通用模块注册、搜索、播放和下载框架，**出厂注册表为空**。模块、上游服务及其使用合规性由使用者自行负责。
- 纯鸿蒙 NEXT 兼容容器不在适配范围内，不保证安装、后台服务、媒体通知或网盘功能兼容。
- 本项目属于**阶段性归档开源**：不承诺持续维护，不主动处理 issue，不承诺适配新系统或修复上游接口变化。

## 已保留的主要能力

- 原生 Android 壳、前台服务、媒体播放通知与 MediaSession 对接。
- 内嵌播放器、曲库、最近入库、下载任务和系统媒体库发布。
- 网盘个人文件与群文件搜索、索引和下载框架；账号由使用者自行配置。
- 搜索页、下载队列、曲库、设置四入口与液态胶囊底栏。
- 仅当前选中胶囊本体可拖动；按压时胶囊透明舒展，松手回收。
- 森林小精灵默认背景，以及相册自定义背景、重启保持和恢复默认功能。
- 通用外部模块注册表；默认不包含任何具体外部模块。

## 不包含的内容

- 网盘账号、BDUSS、STOKEN、API Key、令牌、密钥、签名私钥和个人配置。
- 具体外部音源地址、分享码、专用上游实现或恢复内置音源的逻辑。
- 私人测试记录、真机截图、调试日志、历史 APK、历史源码压缩包和构建缓存。
- 音频文件、私人曲库、下载目录和运行时数据库。
- 个人电脑绝对路径、个人签名路径和本地 SDK 配置。

## 目录结构

```text
CloudDisc-Android/
├── app/
│   ├── build.gradle.kts
│   └── src/main/
│       ├── java/                 # Android 原生代码与媒体能力
│       ├── python/               # 本地服务、UI、网盘与通用模块框架
│       ├── res/                  # 布局、图标、样式和默认背景
│       └── jniLibs/              # 按 ABI 放置的必要原生库
├── build.gradle.kts
├── settings.gradle.kts
├── gradle.properties
├── gradlew / gradlew.bat
├── gradle/wrapper/
└── SELF_CHECK.json               # 发布前自检结果
```

## 编译环境

| 组件 | 版本或要求 |
|---|---|
| JDK | 17 |
| Android SDK | Platform 37，配套 Build Tools |
| Gradle | 8.13，使用仓库内 Wrapper |
| Android Gradle Plugin | 8.13.0 |
| Chaquopy | 17.2.0 |
| 构建机 Python | 3.13；Windows 使用 `python`，其他系统使用 `python3` |
| 默认 ABI | `arm64-v8a` |

工程已包含 Gradle Wrapper、两套 ABI 所需的 `libBaiduPCS-Go.so`，不要求从私人目录复制文件。首次构建需要联网下载公开 Gradle/Maven 依赖；仓库配置包含公开镜像及 Google/Maven Central。

## 编译方式

在工程根目录执行：

```bash
# Windows
./gradlew.bat assembleDebug

# macOS / Linux
./gradlew assembleDebug
```

构建未签名 release 包：

```bash
./gradlew assembleRelease
```

默认只构建 `arm64-v8a`。如需同时构建已附带原生库的两种 ABI：

```bash
./gradlew assembleRelease -Pabis=arm64-v8a,x86_64
```

输出位于 Gradle 标准目录 `app/build/outputs/apk/`。该目录及所有构建缓存均不纳入发布 ZIP。

### 可选签名

发布签名只从构建进程环境变量读取，不在工程中写死：

- `CLOUDDISC_KEYSTORE`
- `CLOUDDISC_STORE_PASSWORD`
- `CLOUDDISC_KEY_ALIAS`
- `CLOUDDISC_KEY_PASSWORD`

不设置这些变量时，`assembleRelease` 生成未签名 APK。请勿把真实密码或私钥提交到仓库。

## 网盘凭证

安装后由使用者在设置页自行输入并验证网盘凭证。发布包没有默认账号，也不会自动登录。退出网盘时可清除本机保存的个人及群文件凭证；该操作不等同于删除曲库音频。

网盘服务及公开接口由对应服务方提供，其可用性、账号权限、服务条款和接口变化不受本项目控制。

## 外部模块接口

发布版没有具体外部音源。二次开发者可以自行实现合规模块，并放在构建时的 Python 模块路径中，再导入注册配置。

模块至少实现：

```python
def search(keyword, platform="", page=1, size=20):
    return {"list": [], "platform": platform, "count": 0}
```

需要播放或下载时，还需实现：

```python
def get_url(songid, fmt, bitrate, name="", artist="", platform=""):
    return {"url": "", "format": fmt, "bitrate": bitrate}
```

通用框架还会识别可选的 `pick_quality`。模块返回的数据由框架归一化，具体上游地址不属于本项目的交付内容。

注册配置示例仅演示字段，不对应任何真实服务：

```json
{
  "id": "my_module",
  "name": "我的合规模块",
  "type": "module",
  "module": "my_module",
  "platforms": ["default"],
  "urlPlatforms": ["default"],
  "options": {"platform": "default", "limit": 20}
}
```

动态导入会执行模块代码。只加载来源可信且已审查的模块，不要把凭证、令牌或私人上游地址写入公开配置。

## 已知问题与验证边界

1. 默认外部模块列表为空；未自行提供模块时，外部搜索不会有结果，这是发布版的预期行为。
2. 网盘能力依赖使用者账号、网络和服务方接口，公开包不带账号，未做账号态全量业务回归。
3. 默认构建 ABI 为 `arm64-v8a`；`x86_64` 原生库随包保留，但未承诺在所有模拟器或 x86 设备上完成真机验证。
4. 超长结果列表、大型曲库、大文件下载和 MediaStore 大样本场景没有完整的规模化性能保证。
5. 公开脱敏副本进行了源码完整性、敏感信息和构建检查；这不等同于对每个机型重新执行完整真机回归。
6. 纯鸿蒙 NEXT 兼容容器不在支持范围。
7. 当前 AGP 8.13.0 会对 compile SDK 37.0 提示“尚未充分测试”的构建警告；本次 release 构建成功，后续升级 AGP 或 SDK 仍需重新验证。
8. 本包未替发布者选择统一开源许可证；正式公开分发前，请补充合适的 `LICENSE`，并确认默认背景素材及第三方组件的再分发授权。

## 自检

`SELF_CHECK.json` 记录了文件清单、重复哈希、敏感字符串、个人路径、音频文件、Python 语法、ZIP 回读及构建结果。检查只针对本公开副本，不代表内部历史归档也已脱敏。
