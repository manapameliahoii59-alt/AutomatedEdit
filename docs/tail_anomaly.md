# 片尾异常检测

渲染时裁掉片尾多余内容的判定模块，实现在 `app/common/tail_anomaly.py`。

## 为什么重做

原 `app/common/continued_card.py` 的做法是：只看最后 3 秒，2fps 抽 6 帧做 OCR，
命中「未完待续」就固定裁 3.1 秒，且只对第一集生效。实际素材上有三个问题：

1. 卡片最长见过 14.3 秒，3 秒窗口看不到；固定裁 3.1 秒与内容无关。
2. 关键词精确匹配，OCR 常把「未完待续」读成「未完**得**续」「未**范**待**线**」，全部漏掉。
3. 画面定格、黑屏完全不认；剪点不管台词，会把最后一句对白剪断。

另外，`RapidOCR` 在原实现里一直静默失效——**PySide6 先于 onnxruntime 加载会让
onnxruntime 报「DLL 初始化例程失败」**。已在 `app/common/__init__.py` 里提前
`import onnxruntime` 修正，顺序反过来两者共存正常。

## 判定方式

画面与语音两路证据，各自给一个时刻，再由裁决函数取最早者：

| 证据 | 方法 | 含义 |
|---|---|---|
| 画面定格 | 与末帧灰度均差 > 2.0 的最后一个帧 | 画面从此刻起不再变化 |
| 闪光转场 | 相邻帧亮度跳变 > 25 且之后稳定 | 卡片淡入/白场转场起点 |
| 结尾字样 | RapidOCR(text_score=0.05) 二分定位首现帧 | 「未完待续」类字样首次出现 |
| 黑屏 | 帧均值 < 12 的连续段起点 | 结尾黑屏 |
| 末句人声 | SenseVoice-Small 逐字时间戳 | 最后一个非标点字结束的时刻 |

裁决：

```
异常起点 t_v = 上述画面证据中最早的一个
末句结束  t_a = 语音证据

t_a >= 片长 - 0.35        -> review（台词说到片尾，判为定格对白，不裁，交人工）
t_a >  t_v                -> cut 到 t_a + 0.12（等台词说完）
否则                       -> cut 到 t_v + 0.02（定格/闪光/黑屏）
                            -> 字样证据则取 t_text - 0.14（切在字样出现之前）
```

`review` 是刻意保留的：画面定格、台词还在说，机器无法判断这是废卡片还是导演手法，
保留原样让人看一眼，比剪断剧情安全。

## 关键参数

| 常量 | 值 | 说明 |
|---|---|---|
| `WINDOW_SECONDS` | 20.0 | 尾部扫描窗口，覆盖最长 14.3 秒的卡片 |
| `FRAME_FPS` / `FRAME_W×H` | 4 / 96×170 | 灰度帧采样，前置 `gblur=0.8` 抑制编码噪声 |
| `STATIC_THRESHOLD` | 2.0 | 与末帧灰度均差阈值 |
| `TEXT_FPS` / `TEXT_WINDOW` | 8 / 4.0 | 字样扫描精度 0.125 秒 |
| `CUT_PAD` / `TEXT_LEAD` | 0.02 / 0.14 | 定格类与字样类剪点的方向性余量 |
| `VOICE_TO_END` | 0.35 | 判定「台词说到片尾」的容差 |

`gblur` 这一步是必要的：原片编码噪声会让「定格」判定偏晚，实测一屋灯火 12 集
修正前只裁 1.40 秒，修正后裁 2.98 秒才真正剪净。

## 性能

单集约 5~6 秒（CPU）：灰度抽帧 0.3 秒、OCR 6~9 次（二分定位）、SenseVoice 1.5 秒。
ASR 模型首次调用有一次性加载开销，之后复用同一实例，不受
`clip_max_transcribe_episodes` 限制，也不写工程识别文件。

## 开关

| 配置 | 默认 | 作用 |
|---|---|---|
| `clip_trim_ep1_continued` | 开 | 界面上的总开关（「去掉片尾异常」） |
| `clip_trim_tail_anomaly` | 开 | 用新逻辑；关闭则回退旧的「第一集固定裁 3 秒」 |
| `clip_trim_tail_asr` | 开 | 关闭后仅用画面判定，遇到「定格+对白」会误剪台词 |

## 命令行验收

```bash
.venv\Scripts\python.exe tools\check_tail.py "D:\某剧\1.mp4" "D:\某剧\2.mp4"
```

输出每条的定格/闪光/字样/黑屏/末人声时刻，以及决策与依据。

## 验收数据

对 44 条真实样本（24 条旧逻辑确认剪断台词 + 20 条随机正常）对比：

- 旧逻辑 24 条过剪，新逻辑**0 条再剪断台词**：5 条转 review、9 条转 none、
  10 条剪点后移到台词结束之后。
- 20 条随机正常样本仍全部判 cut，剪点与旧逻辑方向一致、普遍少裁 0.2~0.7 秒。
- 端到端（识别 → 实际裁剪 → 复检）4 条：3 条剪后复检为 `none`，1 条 review 未裁。

## 打包验证

打包后必须实测，**不能只看 `scripts/build.py` 的 `verify_bundled_dependencies`**：
那段检查是用 `.venv` 的解释器跑的（`sys.path` 里仍带 site-packages），
它验证的是「venv 里这些包能 import」，不代表 `entry.exe` 里 FunASR 组件真的注册上了。

实测方法（不需要重编 exe）：

```bash
# 1. 把最新 app/ 同步进 dist（等价于 build.py --app-only 的业务层装配）
python -c "import shutil,os; shutil.rmtree('out/entry.dist/app'); shutil.copytree('app','out/entry.dist/app',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))"
# 2. 注入探针（写到 dist 的 log_housekeeping，它是 entry.py 在导入器装好之后才首次加载的子模块）
python scripts/_inject_selftest.py
# 3. 用真实 entry.exe 跑
cd out/entry.dist
AE_TAIL_SELFTEST=%CD%/selftest.json AE_TAIL_VIDEO=D:\某剧\1.mp4 entry.exe
# 4. 看结果后撤销
python scripts/_inject_selftest.py --revert
```

探针挂载点必须选「`entry.py` 在 `install_dist_stdlib_importer()` 之后才首次 import 的
app 子模块」。`app.common` 包本身**不能**用：它是 Nuitka 编译版，
磁盘上的 `app/common/__init__.py` 不会被执行（`DistStdlibMetaPathFinder` 只对尚未
导入的子模块回落到磁盘）。

2026-11-26 实测结果（dist 为 `--follow-import-to=app` 编出的 entry.exe）：

| 项目 | 结果 |
|---|---|
| torch 加载 | OK，2.12.1+cpu，从 dist/torch 源码加载 |
| onnxruntime | OK，1.29.0；Qt 加载后新建 RapidOCR 仍可识别 |
| FunASR 注册表 | 完整，`missing=[]`（model 48 / encoder 22 / frontend 4 / tokenizer 5） |
| SenseVoice 初始化 | OK，CPU，约 3.8s |
| 尾部 ASR | OK，末句时间戳与源码环境一致 |
| `analyze_tail` 全流程 | OK，`cut` 106.39s、去 2.64s，依据「闪光转场 + 结尾字样」 |
| 磁盘 app 层覆盖 | 生效：新增配置项、新方法、新模块都能在运行时拿到 |
| 全流程耗时 | 约 20s（含模型初始化） |

踩到的两个坑，改打包脚本前需要知道：

1. **`app.common.__init__` 的改动不会随 `--app-only` 生效**，因为该包已被编译进
   exe。本次在里面加的「预加载 onnxruntime」只对源码运行有效；打包版实测
   「Qt 先加载」也不会触发 WinError 1114，所以不影响成品。
2. **探针不能跑得比 `entry.py` 的 `import torch` 更早**，否则 `torch/lib/c10.dll`
   会报 WinError 1114、OCR 也会初始化失败——那是初始化时机问题，不是打包缺件。

## 已知边界

- `review` 仍需人工确认，无法自动分辨「废卡片」与「定格收尾的表演」。
- **ASR 不可用时会自动转 `review`、不剪**：只要证据里没有「结尾字样 / 黑屏」这类
  强证据，仅凭「画面定格」不足以裁切，宁可少剪也不断戏（见 `analyze_tail` 末尾）。
  实测同一条「定格+对白」的片子，ASR 正常时判 review、ASR 失败时也判 review；
  只有显式关掉 `clip_trim_tail_asr` 才会按纯视觉剪，此时日志会打印降级提示。
- 模型不在 dist 内（在 `~/.cache/modelscope`）。客户机首次使用时需联网下载约 2GB，
  下载失败即落入上一条的保守分支。
- 字幕若只闪 1~2 帧，仍可能漏检；靠画面定格兜底。
