"""Unified runtime configuration for PaperPipe-V2 (zero plaintext secret storage, read-only proxy awareness)."""

from __future__ import annotations

import json
import os
import platform
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CN_NO_PROXY = (
    "cnki.net,.cnki.net,cnki.com.cn,.cnki.com.cn,"
    "wanfangdata.com.cn,.wanfangdata.com.cn,"
    "cqvip.com,.cqvip.com,chndoi.org,.chndoi.org,"
    "ncpssd.cn,.ncpssd.cn,scichina.com,.scichina.com,"
    "sciengine.com,.sciengine.com,zhizhen.com,.zhizhen.com,"
    "blyun.com,.blyun.com,duxiu.com,.duxiu.com,"
    "airitilibrary.cn,.airitilibrary.cn,rdfybk.com,.rdfybk.com,"
    "pishu.com.cn,.pishu.com.cn,cei.cn,.cei.cn,patyee.com,.patyee.com,"
    "sslibrary.com,.sslibrary.com,cadal.edu.cn,.cadal.edu.cn,"
    "apabi.com,.apabi.com,bookan.com.cn,.bookan.com.cn,"
    "dachengdata.com,.dachengdata.com,se.zhangyue.com,ersjk.com,.ersjk.com,"
    "carsi.edu.cn,.carsi.edu.cn,gxu.edu.cn,.gxu.edu.cn,"
    "rdzwxb.com,.rdzwxb.com,tcsae.org,.tcsae.org,smartag.net.cn,.smartag.net.cn,"
    "localhost,127.0.0.1"
)


@dataclass
class CarsiWindowConfig:
    """Institutional CARSI service window guard (default 07:00-23:00 Asia/Shanghai)."""

    enabled: bool = True
    start_hour: int = 7
    start_minute: int = 0
    end_hour: int = 23
    end_minute: int = 0
    timezone_name: str = "Asia/Shanghai"

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start": f"{self.start_hour:02d}:{self.start_minute:02d}",
            "end": f"{self.end_hour:02d}:{self.end_minute:02d}",
            "timezone": self.timezone_name,
        }


@dataclass
class InstitutionConfig:
    """Institutional federation & WebVPN settings (default GXU CARSI + WebVPN preset)."""

    code: str = "gxu"
    name: str = "广西大学"
    english_name: str = "Guangxi University"
    federation: str = "carsi"
    idp_entity_id: str = "https://idp.gxu.edu.cn/idp/shibboleth"
    carsi_ds_url: str = "https://ds.carsi.edu.cn/ds/index.html"
    webvpn_host: str = "vpn.gxu.edu.cn"
    webvpn_enabled: bool = True
    ezproxy_prefix: str = ""
    cnki_roaming_enabled: bool = True
    carsi_window: CarsiWindowConfig = field(default_factory=CarsiWindowConfig)


@dataclass
class LLMConfig:
    """OpenAI-compatible LLM screening config (API key loaded exclusively from env or OS Keychain)."""

    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    keychain_service: str = "paperpipe-llm-api-key"
    api_key_env: str = "AI_API_KEY"
    timeout_sec: int = 60
    batch_size: int = 8

    def resolve_api_key(self) -> str:
        for env_name in (self.api_key_env, "PAPERPIPE_API_KEY", "AI_API_KEY", "OPENAI_API_KEY"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val
        if platform.system() == "Darwin":
            user = os.environ.get("USER", "").strip()
            if user and self.keychain_service:
                for svc_name in (self.keychain_service, "paper-download-llm-api-key"):
                    try:
                        proc = subprocess.run(
                            [
                                "security",
                                "find-generic-password",
                                "-a",
                                user,
                                "-s",
                                svc_name,
                                "-w",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=5,
                            check=False,
                        )
                        if proc.returncode == 0 and proc.stdout.strip():
                            return proc.stdout.strip()
                    except Exception:
                        continue
        return ""


@dataclass
class RemoteParserConfig:
    """Optional remote GPU parsing endpoint (Docling / DeepDoc) with graceful local fallback."""

    enabled: bool = False
    provider: str = "docling"  # docling | deepdoc | auto
    endpoint_url: str = ""
    api_key_env: str = "PAPERPIPE_PARSER_API_KEY"
    timeout_sec: int = 120
    route_policy: str = "complexity"  # local_only | complexity | remote_first
    complexity_min_pages: int = 15
    complexity_min_bytes: int = 3 * 1024 * 1024
    route_scanned_pdfs: bool = True

    def resolve_api_key(self) -> str:
        return os.environ.get(self.api_key_env, "").strip()


@dataclass
class SinkConfig:
    """Downstream knowledge base sync configuration (RAGFlow / CropCanon / Webhook)."""

    ragflow_base_url: str = ""
    ragflow_dataset_id: str = ""
    ragflow_api_key_env: str = "RAGFLOW_API_KEY"
    cropcanon_base_url: str = ""
    cropcanon_api_key_env: str = "CROPCANON_API_KEY"
    webhook_url: str = ""
    alert_webhook_url: str = ""
    cropcanon_kb_id: str = ""
    cropcanon_topic: str = ""
    cropcanon_allow_institutional: bool = False


@dataclass
class PaperPipeConfig:
    root_dir: Path
    db_path: Path
    library_dir: Path
    staging_dir: Path
    logs_dir: Path
    cookies_dir: Path
    carsi_profile_dir: Path
    webvpn_profile_dir: Path
    auth_channel_lock_path: Path
    llm: LLMConfig = field(default_factory=LLMConfig)
    institution: InstitutionConfig = field(default_factory=InstitutionConfig)
    remote_parser: RemoteParserConfig = field(default_factory=RemoteParserConfig)
    sinks: SinkConfig = field(default_factory=SinkConfig)
    cn_no_proxy: str = DEFAULT_CN_NO_PROXY
    unpaywall_email: str = ""
    easyscholar_key_env: str = "EASYSCHOLAR_SECRET_KEY"
    legal_only: bool = True
    api_host: str = "127.0.0.1"
    api_port: int = 8765
    download_timeout_sec: int = 75
    browser_timeout_sec: int = 90
    browser_headless: bool = True

    def ensure_dirs(self) -> None:
        for d in (
            self.root_dir,
            self.db_path.parent,
            self.library_dir,
            self.staging_dir,
            self.logs_dir,
            self.cookies_dir,
            self.carsi_profile_dir,
            self.webvpn_profile_dir,
            self.auth_channel_lock_path.parent,
        ):
            d.mkdir(parents=True, exist_ok=True)

    def cn_direct_env(self) -> dict[str, str]:
        """Process-scoped env enabling direct domestic access without modifying OS proxy config."""
        env = dict(os.environ)
        existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
        merged = f"{existing},{self.cn_no_proxy}" if existing else self.cn_no_proxy
        env["NO_PROXY"] = merged
        env["no_proxy"] = merged
        return env

    def resolve_easyscholar_key(self) -> str:
        return os.environ.get(self.easyscholar_key_env, "").strip()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "version": "2.0.0",
            "mode": "pure_python_v2",
            "legal_only": self.legal_only,
            "institution": {
                "code": self.institution.code,
                "name": self.institution.name,
                "federation": self.institution.federation,
                "idp_entity_id": self.institution.idp_entity_id,
                "webvpn_host": self.institution.webvpn_host,
                "carsi_window": self.institution.carsi_window.to_dict(),
            },
            "auth_isolation": {
                "carsi_profile_distinct_from_webvpn": (
                    self.carsi_profile_dir.resolve() != self.webvpn_profile_dir.resolve()
                ),
            },
            "llm": {
                "base_url": self.llm.base_url,
                "model": self.llm.model,
                "api_key_configured": bool(self.llm.resolve_api_key()),
            },
            "remote_parser": {
                "enabled": self.remote_parser.enabled,
                "provider": self.remote_parser.provider,
                "route_policy": self.remote_parser.route_policy,
            },
            "api": {"host": self.api_host, "port": self.api_port},
        }


def default_browser_headless() -> bool:
    """Default to headed Patchright+Chrome on GUI desktops (matches V1 stealth), headless in pytest/CI."""
    raw = os.environ.get("PAPERPIPE_BROWSER_HEADLESS", "").strip().lower()
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if platform.system() in ("Darwin", "Windows"):
        return False
    return not bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def load_config(root_override: str | Path | None = None) -> PaperPipeConfig:
    if root_override is not None:
        root_dir = Path(root_override).expanduser().resolve()
    else:
        env_root = os.environ.get("PAPERPIPE_HOME", "").strip()
        root_dir = (
            Path(env_root).expanduser().resolve()
            if env_root
            else (Path.home() / ".paperpipe-v2")
        )

    llm_cfg = LLMConfig()
    llm_json = root_dir / "config" / "llm.json"
    if llm_json.is_file():
        try:
            raw = json.loads(llm_json.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                llm_cfg.base_url = str(raw.get("base_url") or llm_cfg.base_url).strip()
                llm_cfg.model = str(raw.get("model") or llm_cfg.model).strip()
                llm_cfg.keychain_service = str(
                    raw.get("keychain_service") or llm_cfg.keychain_service
                ).strip()
                llm_cfg.api_key_env = str(
                    raw.get("api_key_env") or llm_cfg.api_key_env
                ).strip()
        except Exception:
            pass

    if os.environ.get("AI_BASE_URL", "").strip():
        llm_cfg.base_url = os.environ["AI_BASE_URL"].strip()
    if os.environ.get("AI_MODEL", "").strip():
        llm_cfg.model = os.environ["AI_MODEL"].strip()

    inst = InstitutionConfig()
    if os.environ.get("PAPERPIPE_INSTITUTION_NAME", "").strip():
        inst.name = os.environ["PAPERPIPE_INSTITUTION_NAME"].strip()
    if os.environ.get("PAPERPIPE_IDP_ENTITY_ID", "").strip():
        inst.idp_entity_id = os.environ["PAPERPIPE_IDP_ENTITY_ID"].strip()
    if os.environ.get("PAPERPIPE_WEBVPN_HOST", "").strip():
        inst.webvpn_host = os.environ["PAPERPIPE_WEBVPN_HOST"].strip()
    if os.environ.get("PAPERPIPE_CARSI_WINDOW_START", "").strip():
        try:
            hh, mm = os.environ["PAPERPIPE_CARSI_WINDOW_START"].split(":")
            inst.carsi_window.start_hour = int(hh)
            inst.carsi_window.start_minute = int(mm)
        except Exception:
            pass
    if os.environ.get("PAPERPIPE_CARSI_WINDOW_END", "").strip():
        try:
            hh, mm = os.environ["PAPERPIPE_CARSI_WINDOW_END"].split(":")
            inst.carsi_window.end_hour = int(hh)
            inst.carsi_window.end_minute = int(mm)
        except Exception:
            pass
    if os.environ.get("PAPERPIPE_CARSI_WINDOW_ENABLED", "").strip().lower() in ("0", "false", "no"):
        inst.carsi_window.enabled = False

    remote_parser = RemoteParserConfig(
        enabled=os.environ.get("PAPERPIPE_REMOTE_PARSER_ENABLED", "").strip().lower()
        in ("1", "true", "yes"),
        provider=os.environ.get("PAPERPIPE_REMOTE_PARSER_PROVIDER", "docling").strip(),
        endpoint_url=os.environ.get("PAPERPIPE_REMOTE_PARSER_URL", "").strip(),
        route_policy=os.environ.get("PAPERPIPE_PARSER_POLICY", "complexity").strip(),
    )

    sinks = SinkConfig(
        ragflow_base_url=os.environ.get("RAGFLOW_BASE_URL", "").strip(),
        ragflow_dataset_id=os.environ.get("RAGFLOW_DATASET_ID", "").strip(),
        cropcanon_base_url=os.environ.get("CROPCANON_BASE_URL", "").strip(),
        cropcanon_kb_id=os.environ.get("CROPCANON_KB_ID", "").strip(),
        cropcanon_topic=os.environ.get("CROPCANON_TOPIC", "").strip(),
        cropcanon_allow_institutional=os.environ.get("CROPCANON_ALLOW_INSTITUTIONAL") == "1",
        webhook_url=os.environ.get("PAPERPIPE_WEBHOOK_URL", "").strip(),
        alert_webhook_url=os.environ.get("PAPERPIPE_ALERT_WEBHOOK_URL", "").strip(),
    )

    data_dir = root_dir / "data"
    profiles_dir = data_dir / "browser_profiles"
    carsi_profile = Path(
        os.environ.get("PAPERPIPE_CARSI_PROFILE_DIR", str(profiles_dir / "carsi"))
    ).expanduser()
    webvpn_profile = Path(
        os.environ.get("PAPERPIPE_WEBVPN_PROFILE_DIR", str(profiles_dir / "webvpn"))
    ).expanduser()

    return PaperPipeConfig(
        root_dir=root_dir,
        db_path=Path(os.environ.get("PAPERPIPE_DB", str(data_dir / "paperpipe.db"))).expanduser(),
        library_dir=Path(
            os.environ.get("PAPERPIPE_LIBRARY_DIR", str(data_dir / "library"))
        ).expanduser(),
        staging_dir=data_dir / "staging",
        logs_dir=data_dir / "logs",
        cookies_dir=data_dir / "cookies",
        carsi_profile_dir=carsi_profile,
        webvpn_profile_dir=webvpn_profile,
        auth_channel_lock_path=data_dir / ".auth_channel.lock",
        llm=llm_cfg,
        institution=inst,
        remote_parser=remote_parser,
        sinks=sinks,
        unpaywall_email=os.environ.get("PAPERPIPE_EMAIL", "").strip(),
        api_host=os.environ.get("PAPERPIPE_HOST", "127.0.0.1").strip(),
        api_port=int(os.environ.get("PAPERPIPE_PORT", "8765")),
        browser_headless=default_browser_headless(),
    )
