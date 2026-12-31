"""Chengdu Water online business hall (weixin.cdwater.com.cn) client.

Login is a WeChat QR scan that yields an openid + token pair. Request bodies
are AES-ECB encrypted and string responses are AES encrypted with their middle
slice moved to the end; both use the key shipped in the portal's page script.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

GATEWAY = "https://weixin.cdwater.com.cn/gw/ww/system/0/"
_KEY = b"CD3AA0970EE44260A3157FABCE92AD77"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Content-Type": "application/json;charset=UTF-8",
    "Referer": "https://weixin.cdwater.com.cn/cloud-pc/index.html",
    "Channel": "wwt",
}
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=40)
# Yearly tier ceilings in m³; the portal hard-codes the same numbers in its page.
TIER_LIMITS = (216.0, 300.0)

_LOGGER = logging.getLogger(__name__)


class CdWaterError(Exception):
    """The query failed."""


class CdWaterAuthError(CdWaterError):
    """The login is missing or no longer accepted; scan the QR code again."""


@dataclass(frozen=True)
class Bill:
    """One monthly bill."""

    month: str
    meter_date: str
    prev_reading: float
    reading: float
    usage_m3: float
    price: float
    charge_cny: float
    paid_cny: float
    prev_odd: float
    odd: float
    penalty: float
    pay_time: str
    status: str


@dataclass(frozen=True)
class GarbageBill:
    """One monthly household garbage fee."""

    month: str
    amount_cny: float
    status: str
    pay_time: str


@dataclass(frozen=True)
class Tiers:
    """Tiered water usage of the current year."""

    used: tuple[float, float, float]
    prices: tuple[float, float, float]

    @property
    def total(self) -> float:
        return sum(self.used)

    @property
    def level(self) -> int:
        """Tier (1-3) that the next cubic metre is billed in."""
        return 1 + sum(self.total >= limit for limit in TIER_LIMITS)

    @property
    def price(self) -> float | None:
        return self.prices[self.level - 1] or None

    @property
    def remaining(self) -> float | None:
        """m³ left in the current tier; None in the open-ended top tier."""
        if self.level > len(TIER_LIMITS):
            return None
        return TIER_LIMITS[self.level - 1] - self.total


@dataclass
class Snapshot:
    """Everything one refresh returns."""

    kh: str
    arrears_water_cny: float
    penalty_cny: float
    arrears_trash_cny: float
    arrears_total_cny: float
    odd_cny: float
    balance_cny: float | None
    bills: list[Bill]
    updated_at: str | None = None
    garbage_due_cny: float = 0.0
    garbage: list[GarbageBill] | None = None
    tiers: Tiers | None = None
    stale: bool = False
    login_expired: bool = False

    def garbage_for(self, month: str) -> float | None:
        return next((g.amount_cny for g in self.garbage or [] if g.month == month), None)

    @property
    def last_bill(self) -> Bill | None:
        return self.bills[0] if self.bills else None


def snapshot_to_dict(snapshot: Snapshot) -> dict:
    data = asdict(snapshot)
    del data["stale"], data["login_expired"]
    return data


def snapshot_from_dict(data: dict) -> Snapshot:
    tiers = data.get("tiers")
    return Snapshot(
        **{
            **data,
            "bills": [Bill(**bill) for bill in data["bills"]],
            "garbage": [GarbageBill(**item) for item in data.get("garbage") or []],
            "tiers": Tiers(tuple(tiers["used"]), tuple(tiers["prices"])) if tiers else None,
        }
    )


def _num(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _encrypt(body: dict) -> bytes:
    padder = padding.PKCS7(128).padder()
    plain = padder.update(json.dumps(body, separators=(",", ":")).encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(_KEY), modes.ECB()).encryptor()
    return base64.b64encode(encryptor.update(plain) + encryptor.finalize())


def _decrypt(text: str) -> object:
    mixed = text[:7] + text[20:] + text[7:20]
    decryptor = Cipher(algorithms.AES(_KEY), modes.ECB()).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    plain = decryptor.update(base64.b64decode(mixed)) + decryptor.finalize()
    return json.loads(unpadder.update(plain) + unpadder.finalize())


def parse_bills(rows: list[dict], arrears_total: float) -> list[Bill]:
    """Convert portal bill rows to Bill objects, newest first."""
    ordered = sorted(
        (row for row in rows if len(str(row.get("dlChaoBiaoRQ") or "")) == 8),
        key=lambda row: str(row["dlChaoBiaoRQ"]),
        reverse=True,
    )
    bills: list[Bill] = []
    for index, row in enumerate(ordered):
        date = str(row["dlChaoBiaoRQ"])
        usage = _num(row.get("iChaoJianSL"))
        charge = _num(row.get("nYingShouJE"))
        paid = bool(row.get("dJiaofeirq")) and not (index == 0 and arrears_total > 0)
        bills.append(
            Bill(
                month=f"{date[:4]}-{date[4:6]}",
                meter_date=date,
                prev_reading=_num(row.get("iShangCiCM")),
                reading=_num(row.get("iBenCiCM")),
                usage_m3=usage,
                price=round(charge / usage, 2) if usage else 0.0,
                charge_cny=charge,
                paid_cny=charge if paid else 0.0,
                prev_odd=_num(row.get("nShangcilingtou")),
                odd=_num(row.get("nBencilingtou")),
                penalty=_num(row.get("nYingShouZNJ")),
                pay_time=str(row.get("dJiaofeirq") or "")[:10],
                status="已缴" if paid else "未缴",
            )
        )
    return bills


def _month(row: dict) -> str | None:
    """Bill month of a garbage row as YYYY-MM."""
    digits = "".join(c for c in str(row.get("month") or "") if c.isdigit())
    if len(digits) != 6:
        year = row.get("lY") or row.get("iLJFY")
        month = row.get("iM") or row.get("iLJFM")
        if not (year and month):
            return None
        digits = f"{int(year):04d}{int(month):02d}"
    return f"{digits[:4]}-{digits[4:]}"


def parse_garbage(rows: list[dict]) -> list[GarbageBill]:
    """Convert portal garbage fee rows, newest first; one entry per month."""
    months: dict[str, dict] = {}
    for row in rows:
        month = _month(row)
        if month is None:
            continue
        item = months.setdefault(month, {"amount": 0.0, "owed": 0.0, "paid_at": ""})
        owed = _num(row.get("arrearMoney"))
        item["amount"] += _num(row.get("totalMoney")) or owed
        item["owed"] += max(owed, 0.0)
        item["paid_at"] = item["paid_at"] or str(row.get("paymentTime") or row.get("dlJiaoFeiRQ") or "")[:10]
    return [
        GarbageBill(
            month=month,
            amount_cny=round(item["amount"], 2),
            status="未缴" if item["owed"] > 0 else "已缴",
            pay_time=item["paid_at"],
        )
        for month, item in sorted(months.items(), reverse=True)
    ]


def parse_tiers(data: dict) -> Tiers:
    return Tiers(
        used=tuple(_num(data.get(f"tier{n}")) for n in (1, 2, 3)),
        prices=tuple(_num(data.get(f"tiernoprice{n}")) for n in (1, 2, 3)),
    )


class CdWaterClient:
    """Stateless client; the caller supplies the aiohttp session."""

    def __init__(self, session: aiohttp.ClientSession, openid: str = "", token: str = "") -> None:
        self._session = session
        self.openid = openid
        self.token = token

    async def _request(self, method: str, path: str, *, body=None, headers=None, params=None):
        merged = {**_HEADERS, "TraceId": str(uuid.uuid4()), **(headers or {})}
        if self.token:
            merged["Utoken"] = self.token
            merged["OpenId"] = self.openid
        try:
            async with self._session.request(
                method, GATEWAY + path, data=body, headers=merged, params=params, timeout=REQUEST_TIMEOUT
            ) as response:
                if response.status in (401, 403):
                    raise CdWaterAuthError("登录已失效，请重新扫码")
                if response.status != 200:
                    raise CdWaterError(f"HTTP {response.status}")
                payload = json.loads(await response.text())
            if isinstance(payload, str):
                payload = _decrypt(payload)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CdWaterError(f"网络请求失败: {type(err).__name__}") from err
        except ValueError as err:
            raise CdWaterError("返回内容无法解析") from err
        if not isinstance(payload, dict) or str(payload.get("status")) != "0":
            message = payload.get("message") if isinstance(payload, dict) else None
            raise CdWaterError(f"查询失败: {message}")
        return payload.get("data")

    async def async_create_qr(self) -> dict:
        """Return session_id, polling_secret and qr_code_url (a PNG data URI)."""
        data = await self._request("POST", "wxInfo/qrcode/create", body=b"{}")
        if not isinstance(data, dict) or not all(
            data.get(key) for key in ("session_id", "polling_secret", "qr_code_url")
        ):
            raise CdWaterError("二维码创建失败")
        return data

    async def async_qr_status(self, session_id: str, secret: str) -> dict:
        data = await self._request(
            "GET",
            "wxInfo/qrcode/status",
            params={"session_id": session_id, "_t": str(int(time.time() * 1000))},
            headers={"X-Polling-Secret": secret, "Cache-Control": "no-cache"},
        )
        return data if isinstance(data, dict) else {}

    async def async_bound_numbers(self) -> list[str]:
        rows = await self._request(
            "POST", "wxCustomer/selectBindCusByOpenid", body=_encrypt({"id": self.openid})
        )
        return [str(row.get("cusNo") or row.get("sCid")) for row in rows or []]

    async def _optional(self, path: str, body: bytes):
        """A secondary query whose failure must not hide the water bills."""
        try:
            return await self._request("POST", "kgShuifeiCxlingtouTest/" + path, body=body)
        except CdWaterAuthError:
            raise
        except CdWaterError as err:
            _LOGGER.warning("%s failed: %s", path, err)
            return None

    async def async_query(self, kh: str) -> Snapshot:
        if not (self.openid and self.token):
            raise CdWaterAuthError("还没有扫码登录")
        body = _encrypt({"id": kh, "sCid": kh})
        summary = await self._request("POST", "kgShuifeiCxlingtouTest/getShouldPaymenSummary", body=body)
        rows = await self._request("POST", "kgShuifeiCxlingtouTest/listByNearlyYearV2", body=body)
        if not isinstance(summary, dict) or not isinstance(rows, list):
            raise CdWaterError("返回内容缺少账单")
        total = _num(summary.get("totalarrearmoney"))
        bills = parse_bills(rows, total)
        if not bills:
            raise CdWaterError("没有查到账单")
        garbage = await self._optional("listByNearlyYearGarbage", body)
        tiers = await self._optional("getLatestTierWater", _encrypt({"id": kh}))
        return Snapshot(
            garbage_due_cny=_num(summary.get("garbagefee")),
            garbage=parse_garbage(garbage) if isinstance(garbage, list) else [],
            tiers=parse_tiers(tiers) if isinstance(tiers, dict) else None,
            kh=kh,
            arrears_water_cny=_num(summary.get("arrearmoney")),
            penalty_cny=_num(summary.get("penalty")),
            arrears_trash_cny=_num(summary.get("garbagefee")),
            arrears_total_cny=total,
            odd_cny=0.0,
            balance_cny=_num(summary.get("balance")),
            bills=bills,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
