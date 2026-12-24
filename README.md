# ISO Packer

把 `BDMV` / `VIDEO_TS` 原盘目录封装成 ISO，再经 CloudDrive2（下文简称 CD2）的挂载目录传到网盘。面向个人或小型 VPS 部署。

源码、Dockerfile、Compose 配置和本地启动脚本都在 `v2.0/`（沿用的目录名）。版本号以 [`v2.0/iso-packer/VERSION`](v2.0/iso-packer/VERSION) 为准。

## 上传规则（防止网盘风控）

重新封装出来的 ISO 在网盘上都是新文件，没法秒传，每次都是完整上传。为了不被网盘风控：

- **一次只传一个。** 上一个 ISO 由 CD2 确认传完之后，才开始封装、写入下一个；自动拉取也会等。
- **避开 NAS 的秒传时段。** 系统设置 → 上传暂停，有两个设置：
  - 网盘秒传间隔：默认 6 小时，从 0 点算起（对应 NAS 上的 `0 */6 * * *`）。
  - 安全间隔：默认 2 小时。每次秒传开始后的这段时间里，本软件的上传暂停。默认每天暂停 00–02、06–08、12–14、18–20 点。
- **只暂停本软件自己的上传**，也就是写在 CD2 成品目录里的 ISO。同一个 CD2 里 NAS 等其他程序的上传不受影响。
- **不从网盘读回文件。** 写进挂载目录后只核对大小；CD2 报告上传完成后，刷新一次成品目录，比对文件名和大小。看不到文件就 5 分钟后再核对。
- **确认不了的上传不会一直占着位置。** CD2 连接正常，但连续 30 分钟在上传列表里找不到这个 ISO（例如 CD2 重启、列表被清空），或者显示传完却核对不到文件时，这个任务转为等人工核对，本机 ISO 和源目录都保留，后面的任务继续。核对后点“重新检测”或“确认已上传”。
- 写入一旦开始就写完，不会中途停下，避免 CD2 先传半截文件再删掉。
- 只有本软件关心的网盘目录（远程监控目录、拉取目标目录）发生变化时才会去刷新，并且 60 秒内的多次变化合并成一次。

所有对 CD2 的请求都有时限（普通请求 20 秒，列目录 60 秒），CD2 卡住时不会拖住扫描和页面；连不上时按读取间隔重试。用户名密码登录过期后会自动重新登录，CD2 重启后推送连接也会自动重连。

暂停时间都按北京时间算，跟服务器和浏览器所在时区无关。也可以在封装中心或设置页手动暂停，或者暂停到指定时间。

## 功能

- 自动识别 `/watch` 里的原盘目录，用 `genisoimage` 原样封装成 ISO（不改动原盘内容）。校验通过后才改成正式文件名：ISO 不能比原盘目录小，`xorriso` 要能读出目录结构。
- 封装中心：查看当前的拉取、封装、校验、转存、上传进度，以及远程候选队列。
- 从网盘远程目录发现原盘，经 CD2 网盘内复制拉到监控目录（手动或自动）。网盘上一季多碟的文件夹（碟目录在往下两层以内）整个拉下来，到本地后再每张碟单独封装。上传暂停期间不创建自动拉取，暂停结束后接着拉。
- CD2 不再列出某个复制任务时（CD2 重启或清掉了已完成任务），等 2 分钟后按大小核对复制结果：一致就当作完成；目标位置没有内容就重新拉取；只复制了一部分就停下，等人工检查后清除记录。
- 文件浏览：监控目录、输出目录、网盘挂载目录，支持复制、移动、删除、重命名。
- 首页：已交付原盘资产、发行日历；可用 TMDB 补中文名和海报。
- 日志中心、媒体检测（找同片的不同版本）、Web 登录保护、健康检查。

### 目录与文件

- `/watch`：待封装原盘的临时输入目录。
- `/output`：本机生成 ISO 的临时目录。封装中使用 `.iso.partial`，完成并校验后才改名为 `.iso`。
- CD2 成品目录：最终成品在这里看。等待云端上传完成期间，`/output` 里的 ISO 会保留，CD2 明确报告完成后才清理。
- 成品目录已有同名、同大小的 ISO 时，当作同一个文件，不再重复上传；要在网盘上核对过文件名和大小，才清理本机 ISO 和源目录。大小不同、核对不了，或者 CD2 里还有它的失败记录则停下，等人工处理。
- 同一站点、同一影片标了 `V1`/`V2`/`V3` 的版本，高版本上传完成后才清理低版本；不同站点、没有版本标记的都保留。剧集还要季号、碟号都相同才算同一个，`S02.V2` 不会清理 `S01.V1`。
- 一个文件夹里有多张碟时（电视剧一季，例如 `Show.S01/Disc1/BDMV`、`Show.S01/Disc2/BDMV`，最多往下找三层），每张碟单独封成一个 ISO，名字是 `文件夹名 - 碟目录名.iso`（碟目录名本身已经带剧名和季号时，直接用碟目录名），一张一张地封装、上传。整个文件夹还在从 CD2 拉取时，每张碟都等拉取完成。每张碟上传完成后删掉这张碟，最后一张处理完再删整个文件夹。多碟的 ISO 不做 V1/V2 自动清理。
- 原盘结构不完整（缺 `index.bdmv` 等文件、`STREAM` 里还没有视频文件、缺 `VIDEO_TS.IFO`）时先等待，不会封装。

## 部署

```yaml
services:
  iso-packer:
    image: ebichu/iso-packer:latest
    container_name: iso-packer
    restart: unless-stopped
    ports:
      - "15865:15865"
    environment:
      - TZ=Asia/Shanghai
      - PYTHONUNBUFFERED=1
    volumes:
      - ./data:/data
      - /path/to/watch:/watch
      - /path/to/output:/output
      - /CloudNAS:/CloudNAS:rslave
    network_mode: bridge
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

```bash
docker compose pull iso-packer
docker compose up -d --no-deps --no-build iso-packer
curl http://127.0.0.1:15865/healthz
```

第一次启动时会随机生成登录密码，写在容器日志（`docker logs iso-packer`）和数据目录的 `initial_password.txt` 里。登录后在系统设置里改成自己的密码，`initial_password.txt` 会自动删除。同一个地址连续输错 5 次密码，要等 15 分钟才能再试。

`config.json` 或 `state.json` 读不出来时，原文件改名为 `*.broken-时间` 保留，程序用默认设置或空白任务记录启动；这时登录密码也会重新随机生成。

镜像：`ebichu/iso-packer:latest` 是正式版，`test` 是测试版，每次构建另有 `sha-<12 位提交号>` 用于固定版本和回滚。镜像只由 GitHub Actions 构建：正式发布要手动选择与 `VERSION` 一致、并且指向当前提交的 `v<版本号>` 标签。

## 本地预览（Windows）

```powershell
cd v2.0
.\start-local.bat
```

脚本默认打开这些保护开关，只监听本机，不做真实的自动封装、拉取和 CD2 队列读取：

```text
ISO_PACKER_DISABLE_AUTH=1            免登录
ISO_PACKER_DISABLE_CD2_PULL=1        不创建真实拉取任务
ISO_PACKER_DISABLE_CD2_STATUS_POLL=1 不持续读取 CD2 队列
ISO_PACKER_DISABLE_WORKER=1          不自动扫描、不做启动恢复
ISO_PACKER_BIND_HOST=127.0.0.1
```

手动文件操作仍会真的执行，请用测试数据。

## 页面样式

页面样式是本地文件 `v2.0/iso-packer/static/css/app.css`，不从外网加载。改了模板或 `static/js` 里的样式类后，在 `v2.0/iso-packer` 目录运行 `sh scripts/build_css.sh`（需要 Node.js）重新生成并一起提交；GitHub Actions 会检查它和模板是否一致。

## 检查

```powershell
cd v2.0\iso-packer
python -B -m unittest discover -p "test_*.py"
python -B scripts\smoke_v2.py
node --test scripts\test_upload_controls.cjs scripts\test_frontend_races.cjs scripts\test_logic_audit_frontend.cjs
```

在 Windows 上跑测试时，如果临时目录是 `C:\Users\ADMINI~1\...` 这种短路径，要先把 `TEMP`、`TMP` 设成完整路径，否则有几项路径比对会失败。

## 不要提交

`data/`、运行日志、Web 密码、CD2 Token、TMDB Token、VPS 地址。配置和密钥放在运行时数据目录、环境变量或 Web 设置页里。
