"""Chengdu Water for Home Assistant."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import TypedDict

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import (
    CdWaterAuthError,
    CdWaterClient,
    CdWaterError,
    Snapshot,
    snapshot_from_dict,
    snapshot_to_dict,
)

DOMAIN = "cdwater"
PLATFORMS = (Platform.SENSOR,)
DEFAULT_SCAN_HOURS = 24
DEFAULT_DEVICE_NAME = "成都自来水"
_LOGGER = logging.getLogger(__name__)


class AccountData(TypedDict, total=False):
    """一条账户配置."""

    kh: str
    name: str
    scan_interval: int


ACCOUNT_SCHEMA = vol.Schema(
    {
        vol.Required("kh"): cv.string,
        vol.Optional("name", default=""): cv.string,
        vol.Optional("scan_interval", default=DEFAULT_SCAN_HOURS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=24)
        ),
    }
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                # Accepted so old YAML still loads; no longer used.
                vol.Optional("ocr_url"): cv.string,
                vol.Optional("accounts", default=[]): vol.All(
                    cv.ensure_list, [ACCOUNT_SCHEMA]
                ),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

type CdWaterConfigEntry = ConfigEntry[CdWaterCoordinator]


class CdWaterCoordinator(DataUpdateCoordinator[Snapshot]):
    """轮询一个户号的水费/余额/账单明细."""

    def __init__(self, hass: HomeAssistant, entry: CdWaterConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"cdwater {entry.data['kh']}",
            config_entry=entry,
            update_interval=timedelta(
                hours=entry.options.get(
                    "scan_interval", entry.data.get("scan_interval", DEFAULT_SCAN_HOURS)
                )
            ),
            always_update=False,
        )
        self.kh = entry.data["kh"]
        self.display_name = entry.data.get("name") or DEFAULT_DEVICE_NAME
        self.client = CdWaterClient(
            async_get_clientsession(hass),
            entry.data.get("openid", ""),
            entry.data.get("token", ""),
        )
        self.entry = entry
        self.store: Store[dict] = Store(hass, 1, f"{DOMAIN}.snapshot.{self.kh}", private=True)
        self.cached: Snapshot | None = None

    async def _async_setup(self) -> None:
        """Load the last successful read so a lapsed login does not blank it."""
        if data := await self.store.async_load():
            try:
                self.cached = snapshot_from_dict(data)
            except (KeyError, TypeError, ValueError):
                _LOGGER.warning("Ignoring unreadable saved water data")

    async def _async_update_data(self) -> Snapshot:
        try:
            snapshot = await self.client.async_query(self.kh)
        except CdWaterAuthError as err:
            if self.cached is None:
                raise ConfigEntryAuthFailed(str(err)) from err
            # Keep showing the last read and still ask for a new QR scan.
            self.entry.async_start_reauth(self.hass)
            return replace(self.cached, stale=True, login_expired=True)
        except CdWaterError as err:
            if self.cached is None:
                raise UpdateFailed(str(err)) from err
            _LOGGER.warning("Keeping last water data: %s", err)
            return replace(self.cached, stale=True)
        self.cached = snapshot
        await self.store.async_save(snapshot_to_dict(snapshot))
        return snapshot


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """YAML 配置入口：cdwater: accounts: [...] → 转成 config entry."""
    domain_conf = config.get(DOMAIN, {})
    for account in domain_conf.get("accounts", []):
        data = dict(account)
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "import"}, data=data
            )
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: CdWaterConfigEntry) -> bool:
    """首次成功刷新后创建传感器."""
    coordinator = CdWaterCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # 注册图标静态路径，供设备图片与集成页展示（/cdwater/icon.png）
    icon_path = Path(__file__).parent / "icon.png"
    if icon_path.is_file():
        seen = hass.data.setdefault(DOMAIN, {})
        if not seen.get("_icon_registered"):
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths(
                [
                    StaticPathConfig(
                        f"/{DOMAIN}/icon.png", str(icon_path), cache_headers=False
                    )
                ]
            )
            seen["_icon_registered"] = True

    # 预创建设备：默认名"成都自来水"（不覆盖用户在 UI 的手动改名）。
    # 注：新版 HA 设备图片已从设备注册表移除，图标请在设备页用铅笔按钮上传一次，
    # 图片文件可通过集成提供的 /cdwater/icon.png 获取。
    device_registry = dr.async_get(hass)
    device_entry = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, coordinator.kh)},
        manufacturer="成都市自来水有限责任公司",
        model="居民水表户",
    )
    if not device_entry.name_by_user:
        device_registry.async_update_device(
            device_entry.id, name=coordinator.display_name
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CdWaterConfigEntry) -> bool:
    """卸载平台并关闭会话."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
