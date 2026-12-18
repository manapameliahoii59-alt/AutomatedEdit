# coding:utf-8
import datetime
import os
import sys

from qfluentwidgets import (qconfig, QConfig, ConfigItem, BoolValidator, ColorConfigItem, RangeValidator)


def _get_config_path() -> str:
    """定位全局 config.json 绝对路径，防止编辑器不同工作目录启动导致配置错位。"""
    if getattr(sys, "frozen", False):
        base_dir = os.path.dirname(sys.executable)
    else:
        # app/common/config.py -> 项目根目录
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base_dir, "config.json")


CONFIG_FILE_PATH = _get_config_path()


class MyQConfig(QConfig):
    # 自定义fluent默认主题颜色
    themeColor = ColorConfigItem("QFluentWidgets", "ThemeColor", '#70d5f3')


class Config(MyQConfig):
    user = ConfigItem("User", "user", '')
    password = ConfigItem("User", "password", '')
    enabled_tabs = ConfigItem("User", "enabled_tabs", "video_download,clip_edit")

    """ Config of application """

    auto_login = ConfigItem("MainWindow", "auto_login", False, BoolValidator())
    save_password = ConfigItem("MainWindow", "save_password", True, BoolValidator())

    dashscope_api_key = ConfigItem("LLM", "dashscope_api_key", "")

    deepseek_api_keys = ConfigItem("Tools", "deepseek_api_keys", "")
    ffmpeg_path = ConfigItem("Tools", "ffmpeg_path", "")
    ffprobe_path = ConfigItem("Tools", "ffprobe_path", "")
    clip_export_dir = ConfigItem("Tools", "clip_export_dir", "")
    clip_export_name_tag = ConfigItem("Tools", "clip_export_name_tag", "")
    # 成片文件名日期：md / ymd / ymd_dash / none
    clip_export_date_format = ConfigItem("Tools", "clip_export_date_format", "md")
    # 成片文件名序号：pad2 / plain / paren_pad2 / paren_plain / pad3
    clip_export_seq_format = ConfigItem("Tools", "clip_export_seq_format", "pad2")
    # 自动化剪辑「导入剧目」对话框上次打开的目录
    clip_last_import_dir = ConfigItem("Tools", "clip_last_import_dir", "")
    # 画面叠字（剧名 / 提示）JSON —— 旧单套，仍作兼容读写
    overlay_title_json = ConfigItem("Tools", "overlay_title_json", "")
    overlay_disclaimer_json = ConfigItem("Tools", "overlay_disclaimer_json", "")
    # 画面文字组库：{selected_id, no_text, groups:[{id,name,title,disclaimer}]}
    overlay_text_library_json = ConfigItem("Tools", "overlay_text_library_json", "")
    # 渲染编码档位（默认：NVENC p3 / x264 superfast）
    encode_nvenc_preset = ConfigItem("Tools", "encode_nvenc_preset", "p3")
    encode_x264_preset = ConfigItem("Tools", "encode_x264_preset", "superfast")
    # AMD AMF 编码档位：speed / balanced / quality（默认 speed）
    encode_amf_preset = ConfigItem("Tools", "encode_amf_preset", "speed")
    # Intel QSV 编码档位：veryfast / faster / fast / medium（默认 veryfast）
    encode_qsv_preset = ConfigItem("Tools", "encode_qsv_preset", "veryfast")
    # 显卡加速检测（开启后自动检测并使用 NVIDIA / AMD / Intel 硬件加速；关闭后使用 CPU 软编码）
    encode_enable_gpu = ConfigItem(
        "Tools", "encode_enable_gpu", False, BoolValidator()
    )
    # 成片分辨率：720p / 1080p / source（跟随原片）；默认 720p
    encode_output_resolution = ConfigItem(
        "Tools", "encode_output_resolution", "720p"
    )
    # 渲染时检测并裁掉第一集片尾「未完待续」（仅命中才裁）
    clip_trim_ep1_continued = ConfigItem(
        "Tools", "clip_trim_ep1_continued", True, BoolValidator()
    )
    # 片尾异常检测：定格/闪光转场/结尾字样/黑屏，画面+语音双证据，自适应剪点
    clip_trim_tail_anomaly = ConfigItem(
        "Tools", "clip_trim_tail_anomaly", True, BoolValidator()
    )
    # 片尾检测使用语音识别：关闭后仅用画面判定，遇到「定格+对白」会误剪台词
    clip_trim_tail_asr = ConfigItem(
        "Tools", "clip_trim_tail_asr", True, BoolValidator()
    )
    # 叠字预渲染提速：整串 drawtext（含辉光）预渲成一张 PNG，渲染只用一次 overlay
    clip_overlay_bake_png = ConfigItem(
        "Tools", "clip_overlay_bake_png", True, BoolValidator()
    )
    # 渲染引擎：v3=三段式分块流复用(极速推荐)；current/v2=前缀复用+叠字预渲；legacy=兼容旧逻辑全量重编
    clip_render_engine = ConfigItem("Tools", "clip_render_engine", "v3")
    # 自动化剪辑：导入剧目后自动全选导入数据
    clip_auto_select_after_import = ConfigItem(
        "Tools", "clip_auto_select_after_import", True, BoolValidator()
    )
    # 自动化剪辑：一键执行全部跑完后，自动重试失败项（识别/策划/渲染）
    clip_auto_retry_failed = ConfigItem(
        "Tools", "clip_auto_retry_failed", True, BoolValidator()
    )
    # 自动化剪辑：最大识别集数上限（默认 15，超出自动跳过识别）
    clip_max_transcribe_episodes = ConfigItem(
        "Tools", "clip_max_transcribe_episodes", 15, RangeValidator(1, 200)
    )
    # 策划：短片/长片/混合模式；长片条数与最长时长（最短固定 150s）
    plan_mode = ConfigItem("Tools", "plan_mode", "mixed")
    plan_clip_count = ConfigItem("Tools", "plan_clip_count", 15)
    plan_max_duration_sec = ConfigItem("Tools", "plan_max_duration_sec", 720)
    # 短片：条数 5~15；最长时长秒（最短固定 120s，最长 120~360）
    plan_short_clip_count = ConfigItem("Tools", "plan_short_clip_count", 15)
    plan_short_max_duration_sec = ConfigItem(
        "Tools", "plan_short_max_duration_sec", 300
    )
    # 混合：条数 5~20；最长时长秒（最短固定 120s，最长可选 360~900）；分 A/B
    plan_mixed_clip_count = ConfigItem("Tools", "plan_mixed_clip_count", 15)
    plan_mixed_max_duration_sec = ConfigItem(
        "Tools", "plan_mixed_max_duration_sec", 720
    )
    # 混合模式策略版本：v1=经典稳定（旧逻辑）；v2=实验增强（新逻辑）；
    # v3=广度铺开（片头 2 条 + 每开头最多 2 条，凑不满再逐级放开上限）
    plan_mixed_strategy = ConfigItem("Tools", "plan_mixed_strategy", "v3")
    # 成片全局倍速（默认 1.15）
    plan_global_speed = ConfigItem("Tools", "plan_global_speed", 1.15)
    video_download_dir = ConfigItem("Tools", "video_download_dir", "")
    video_download_auto_unzip = ConfigItem(
        "Tools", "video_download_auto_unzip", True, BoolValidator()
    )
    # 下载完成后自动导入自动化剪辑并启动一键执行全流程
    video_download_auto_batch_all = ConfigItem(
        "Tools", "video_download_auto_batch_all", False, BoolValidator()
    )
    video_download_auto_transcribe = ConfigItem(
        "Tools", "video_download_auto_transcribe", True, BoolValidator()
    )
    video_download_auto_plan = ConfigItem(
        "Tools", "video_download_auto_plan", True, BoolValidator()
    )
    video_download_auto_import_clip = ConfigItem(
        "Tools", "video_download_auto_import_clip", True, BoolValidator()
    )
    video_download_auto_start_after_add = ConfigItem(
        "Tools", "video_download_auto_start_after_add", True, BoolValidator()
    )

    changdu_email = ConfigItem("Tools", "changdu_email", "")
    changdu_password = ConfigItem("Tools", "changdu_password", "")

    api_base_url = ConfigItem("API", "base_url", "")
    access_token = ConfigItem("API", "access_token", "")
    plan_decrypt_key = ConfigItem("API", "plan_decrypt_key", "")

    update_dismissed_version = ConfigItem("Update", "dismissed_version", "")
    # 机器信息上次上报日期（YYYY-MM-DD），每天最多上报一次
    machine_info_reported_date = ConfigItem("Update", "machine_info_reported_date", "")

    # ---- 违规检测（WorkBuddy + deepseek-v4.1-flash 强绑定，异常直接不可用） ----
    audit_l1_interval_sec = ConfigItem("ContentAudit", "audit_l1_interval_sec", 3.0)
    # 自动推荐（竖2×3 / 横2×2）| 2x2 | 1x3 | 1x1
    audit_l1_grid_mode = ConfigItem("ContentAudit", "audit_l1_grid_mode", "auto")
    audit_l2_interval_sec = ConfigItem("ContentAudit", "audit_l2_interval_sec", 1.5)
    audit_l3_window_interval_sec = ConfigItem(
        "ContentAudit", "audit_l3_window_interval_sec", 0.5
    )
    audit_l3_base_interval_sec = ConfigItem(
        "ContentAudit", "audit_l3_base_interval_sec", 1.0
    )
    audit_l3_window_sec = ConfigItem("ContentAudit", "audit_l3_window_sec", 6.0)
    audit_confidence_threshold = ConfigItem(
        "ContentAudit", "audit_confidence_threshold", 0.65
    )
    audit_max_concurrency = ConfigItem("ContentAudit", "audit_max_concurrency", 2)
    # none | manual_review | auto
    audit_mask_mode = ConfigItem(
        "ContentAudit", "audit_mask_mode", "manual_review"
    )
    audit_mask_type = ConfigItem("ContentAudit", "audit_mask_type", "gaussian")
    audit_mask_intensity = ConfigItem("ContentAudit", "audit_mask_intensity", 50)
    audit_mask_bbox_expand_pct = ConfigItem(
        "ContentAudit", "audit_mask_bbox_expand_pct", 12
    )
    audit_mask_time_pad_ms = ConfigItem("ContentAudit", "audit_mask_time_pad_ms", 350)
    audit_mask_export_dir = ConfigItem("ContentAudit", "audit_mask_export_dir", "")
    # hit_only | all_episodes
    audit_mask_export_scope = ConfigItem(
        "ContentAudit", "audit_mask_export_scope", "hit_only"
    )


# 客户端 config.json 未配置 base_url 时的默认服务端地址
# 打包（正式）环境默认连正式服；源码开发环境默认连本地服务
DEFAULT_API_BASE_URL = "https://dragon.vin"
DEV_API_BASE_URL = "http://127.0.0.1:8000"


YEAR = datetime.datetime.now().year
AUTHOR = "dragon"
AUTHOR_EMAIL = "857134647@qq.com"
VERSION = '0.0.26'
APP_NAME = "剪辑助手"
FEEDBACK_URL = f"mailto:{AUTHOR_EMAIL}"

cfg = Config()
# qconfig.themeColor = ColorConfigItem("QFluentWidgets", "ThemeColor", '#70d5f3')
qconfig.load(CONFIG_FILE_PATH, cfg)
# 历史版本错误把 p5 认作更快，现修正默认档位为 p3；若现有配置仍为旧默认值 p5，自动平滑升级为 p3
if getattr(cfg.encode_nvenc_preset, "value", None) == "p5":
    qconfig.set(cfg.encode_nvenc_preset, "p3")
# 旧默认引擎 current/v2 自动平滑升级为推荐的 v3
if getattr(cfg.clip_render_engine, "value", None) in ("current", "v2"):
    qconfig.set(cfg.clip_render_engine, "v3")
# 若历史版本开启了 auto_import_clip，平滑迁移至 video_download_auto_batch_all
if getattr(cfg.video_download_auto_import_clip, "value", False) and not getattr(cfg.video_download_auto_batch_all, "value", False):
    qconfig.set(cfg.video_download_auto_batch_all, True)
