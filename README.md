# CATCHPLAY Subtitle Downloader

从 CATCHPLAY 页面批量下载字幕，自动转换为 `srt`。

当前支持：

1. 剧集季页
2. 电影页

当前实现基于：

1. 网页里的 `__NEXT_DATA__`
2. `oauth -> play -> mediaInfo` 接口链路
3. MPD 里的 `wvtt` 字幕轨

## 功能

1. 默认下载当前页面对应的内容。
2. 剧集支持 `-s` 跨季下载。
3. 支持 `-e` 选集下载。
4. 支持 `-l` 指定字幕语言。
5. 自动把 `wvtt/mp4` 字幕分片解析并转换成 `srt`。
6. 对坏字幕 markup 做了容错，不会因为单条脏字幕整集失败。
7. 对分片下载加了重试；代理失败时会尝试直连 CDN fallback。

## 依赖

```bash
pip install -r requirements.txt
```

## Cookie

`play` 接口需要有效登录态。脚本按下面顺序找 `connect.sid`：

1. `--cookie`
2. 环境变量 `CATCHPLAY_CONNECT_SID`
3. `--cookie-file`
4. 默认文件 `./cookies/www.catchplay.com_cookies.txt`

也就是把 cookie 文件放在项目目录下的 `cookies` 文件夹里：

```text
CATCHPLAY-Subtitle-Downloader/
  cookies/
    www.catchplay.com_cookies.txt
```

如果你已经把可用的 `cookies.txt` 放在默认路径，通常不需要额外传参。

不要把真实的 `www.catchplay.com_cookies.txt` 提交到 GitHub。

## 快速开始

下载当前页全部字幕：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f"
```

只下载繁中：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -l zh-TW
```

电影页示例：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/68e8209e-52a0-4d2f-b08e-5c335a81515e" -l zh-TW
```

## 用法

```bash
python catchplay_subtitle_downloader.py URL [options]
```

常用参数：

```bash
-o, --output           输出目录，默认 ./output
--cookie               直接传 connect.sid
--cookie-file          cookies.txt 路径
-s, --season           指定季数，支持 1,2,1-3；默认当前页面这一季
-l, --languages        字幕语言，默认 all，例如 zh-TW,en
-e, --episodes         指定集数，例如 1,3,5-8
-j, --segment-workers  字幕分片下载并发数，默认 32
--debug                打印调试信息
```

## 剧集季数规则

`-s` 的语义是“按系列内的 season 编号下载”，不是“相对当前页面偏移”。

例如下面这个 URL 本身是第 2 季页面：

```text
https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f
```

对应规则：

1. 不写 `-s`：下载第 2 季
2. `-s 1`：下载第 1 季
3. `-s 2`：下载第 2 季
4. `-s 1-2`：同时下载第 1 季和第 2 季

跨季下载的工作方式是：

1. 先从当前季页解析同系列的 season 列表
2. 再逐个打开目标 season 页抓对应 episode

所以 `-s 1`、`-s 1-2` 这种写法是真正按 season 编号工作。

示例：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -s 1 -e 1-6
```

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -s 1-2
```

## 语言规则

### 语言筛选

`-l` 支持逗号分隔，例如：

```bash
-l zh-TW
-l en,zh-TW
```

筛选时做了兼容别名处理，所以这两种通常都能筛到繁中：

```bash
-l zh-TW
-l zh-Hant
```

### 文件名后缀

文件名后缀默认保留 MPD 里的原始语言值，不再强制改写。

也就是说：

1. MPD 里是 `zh-TW`，文件名就是 `*.zh-TW.srt`
2. MPD 里是 `en`，文件名就是 `*.en.srt`

## 并发和代理建议

默认字幕分片并发数是 `32`。如果你本机代理不稳，再手动降到 `16`、`12` 或 `8`。

如果你本机网络和代理比较稳，可以手动提速：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -e 1 -j 24
```

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -e 1 -j 32
```

如果你使用代理，而且出现 `ProxyError` / `ConnectionResetError(10054)`，优先这样处理：

1. 先把并发降到 `8` 或 `12`
2. 再重试同一集

例如：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -e 7 -l zh-TW -j 8
```

## 更多示例

下载整季全部字幕：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f"
```

只下第 1 到 3 集，只要繁中和英文：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" -e 1-3 -l zh-TW,en
```

指定 cookies 文件：

```bash
python catchplay_subtitle_downloader.py "https://www.catchplay.com/tw/video/bfc975bf-6a77-4867-8cef-5fac9a39272f" --cookie-file "./cookies/www.catchplay.com_cookies.txt"
```

## 输出命名

剧集输出目录结构类似：

```text
output/
  Landman.S02/
    Landman.S02E01.zh-TW.srt
    Landman.S02E01.en.srt
    ...
```

电影输出目录结构类似：

```text
output/
  Never.a.Thief.2025/
    Never.a.Thief.2025.zh-TW.srt
```

## 常见报错

### `account null is not found`

含义：登录态无效、过期，或者当前 cookie 没带到正确账号。

处理：

1. 重新抓 `www.catchplay.com` 的 cookies
2. 确认里面有 `connect.sid`

### `Other device is playing`

含义：CATCHPLAY 返回“其他设备正在播放”，当前账号播放名额满了。

处理：

1. 停掉别的网页/设备播放
2. 稍等再重试

### `ProxyError` / `ConnectionResetError(10054)`

含义：代理在高并发下载字幕分片时把连接断掉了。

处理：

1. 降低 `-j`
2. 重试

### `not well-formed (invalid token)`

这个问题已经在工具里做过容错；如果你还遇到新的类似解析报错，通常说明该站点字幕内容又出现了新的脏数据格式，需要继续补解析容错。

## 当前限制

1. 当前仅支持剧集季页和电影页。
2. 当前仅支持 MPD 中 `codecs=wvtt` 的字幕轨；若站点改用 `stpp/ttml` 等其他字幕格式，需要额外适配。
3. 如果 CATCHPLAY 后续改页面结构、接口鉴权或字幕轨格式，需要再调整。
