from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "mysql+pymysql://root:password@127.0.0.1:3306/automated_edit?charset=utf8mb4"
    jwt_secret: str = "dev-secret-change-in-production"
    # 凭据加密主密钥（用于派生 WorkBuddy 凭据落库加密密钥；为空时回退 jwt_secret）
    secret_key: str = ""
    jwt_expire_minutes: int = 60 * 24 * 7
    admin_username: str = "admin"
    admin_password: str = "admin123"
    iocpx_base_url: str = "https://api.iocpx.com"

    deepseek_api_url: str = "https://api.deepseek.com/chat/completions"
    deepseek_model: str = "deepseek-flash"
    deepseek_api_keys: str = ""

    # OpenCode Go（Zen）策划通道默认端点
    opencode_go_api_url: str = "https://opencode.ai/zen/go/v1/chat/completions"
    opencode_go_model: str = "deepseek-v4-flash"

    # 小米 MiMo 策划通道
    xiaomi_mimo_api_url: str = "https://api.xiaomimimo.com/v1/chat/completions"
    xiaomi_mimo_model: str = "mimo-v2.5"

    # 智谱 GLM 策划通道
    zhipu_api_url: str = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    zhipu_model: str = "glm-5.3-flash"

    # 硅基流动 SiliconFlow 策划通道
    siliconflow_api_url: str = "https://api.siliconflow.cn/v1/chat/completions"
    siliconflow_model: str = "deepseek-ai/DeepSeek-V4-Flash"

    # 通义千问 Tongyi 策划通道
    tongyi_api_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    tongyi_model: str = "qwen3.7-flash"
    dashscope_api_key: str = ""

    # 对外访问根地址（反代后建议配置，用于拼安装包下载链接）
    # 例：https://api.example.com
    public_base_url: str = ""
    # 安装包目录（默认自动：仓库根 release/ 或 server/release/）
    client_releases_dir: str = ""

    # 桌面端更新回退配置（优先读 release/version.json）
    client_latest_version: str = "0.0.1"
    client_min_supported_version: str = "0.0.1"
    client_download_url: str = ""
    client_changelog: str = ""

    # 腾讯云 COS：安装包放私有桶，由服务端签发短时效预签名直链，
    # 避免裸链被公开转发后无限刷流量。三项都为空时自动回退为静态直链。
    cos_secret_id: str = ""
    cos_secret_key: str = ""
    cos_bucket: str = ""          # 例：dragoncos-1394428777
    cos_region: str = "ap-guangzhou"
    # 预签名有效期（秒），COS 上限 7200
    cos_signed_url_ttl_seconds: int = 1800
    # 对象键前缀，version.json 里只写文件名时自动补齐，例：release
    cos_object_prefix: str = ""

    # 手机端远程操控 / WebRTC P2P 配置
    remote_stun_urls: str = "stun:stun.miwifi.com:3478,stun:stun.qq.com:3478,stun:stun.l.google.com:19302"
    remote_turn_urls: str = ""
    remote_turn_username: str = ""
    remote_turn_credential: str = ""
    # 若部署了 coturn static-auth-secret，可配置此项自动签发临时凭证
    remote_turn_secret: str = ""
    remote_mobile_token_expire_minutes: int = 60 * 24 * 30


settings = Settings()
