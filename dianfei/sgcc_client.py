"""真实「网上国网」App 通道客户端（逆向协议）。

协议移植自开源项目 hass-state-grid (MIT, stevenjoezhang) 与 login/crypto 逻辑，
对应网上国网 Android App 3.2.3 的 SM2/SM3/SM4 加密信封。

⚠️ 使用前必须实测确认（逆向接口，随时可能变化）：
  1. base_url / 各 path 是否仍有效（各省网关可能不同）；
  2. deviceTokenTX 设备令牌：参考项目在 turing/device_token.py 本地生成设备指纹，
     此处留作可配置项——若网关强校验，需要移植 turing 逻辑或抓包获取；
  3. 新设备首次登录会触发短信验证（StateGridDeviceVerificationRequired），
     本客户端会抛 AuthError 提示人工介入；token 缓存约 15 天，避免频繁登录；
  4. 国网有「每日登录次数限制」，超限会失败——务必复用缓存 token；
  5. 余额 / thisAmt 字段因省份(山东)与账户类型而异，取不到属正常，会降级。

依赖：pip install requests gmssl cryptography
（缺依赖时本模块仍可被 import，只有实例化 SgccAppClient 才会报错；Mock 不受影响。）
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional
from urllib.parse import urljoin

from .datasource import StateGridDataSource, PowerAccount
from .models import DailyReading, AccountBalance, MonthlyBill
from .errors import (
    StateGridError, AuthError, RateLimitError, DataUnavailableError, ApiChangedError,
)

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None
try:
    from gmssl import func, sm2, sm3, sm4
except ImportError:  # pragma: no cover
    func = sm2 = sm3 = sm4 = None
try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7
except ImportError:  # pragma: no cover
    Cipher = algorithms = modes = PKCS7 = None

CHINA_TZ = timezone(timedelta(hours=8))
HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")

# ---------------------------------------------------------------------------
# constants (verbatim from hass-state-grid const.py / login.py / api.py)
# ---------------------------------------------------------------------------
DEFAULT_BASE_URL = "https://csc-service.sgcc.com.cn:28630"
LOGIN_PATH = "emss-uia-center-front/member/c2/f01"
DEVICE_SMS_PATH = "emss-uia-center-front/member/c1/f01"
SMS_LOGIN_PATH = "emss-uia-center-front/member/c2/f02"
DAILY_USAGE_PATH = "emss-bia-bill-front/member/c11/f01"
MONTHLY_BILLS_PATH = "emss-bia-bill-front/member/c51/f04"
ACCOUNT_BALANCE_PATH = "emss-bia-balance-front/member/c16/f01"

SERVER_PUBLIC_KEY_HEX = (
    "0409C10D38CF7B4E28097EAAA519E3157C9B4E72194CD13BD11932CE40ED5624A"
    "FEFF27F78893E4C4FC2029DA147AB6CEAE0CDC8E3A547EFCDC5AB91757FE1CA60"
)
CLIENT_PRIVATE_KEY_HEX = "50C4AF48DF75808050729977AA6BC127DC21A404755C660B94222F9D50FA4A75"
CHECK_CODE_AES_KEY = b"LNPO+ISJ+QeqNemFK+3OMUdexSn2i6pB"


def _require_deps() -> None:
    if requests is None or sm4 is None or Cipher is None:
        raise StateGridError(
            "真实国网客户端需要依赖：pip install requests gmssl cryptography"
        )


# ---------------------------------------------------------------------------
# crypto envelope (ported from crypto.py)
# ---------------------------------------------------------------------------
def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def generate_sm4_key_text() -> str:
    return uuid.uuid4().hex


def sm4_key_bytes(key_text: str) -> bytes:
    if not HEX32.fullmatch(key_text):
        raise ValueError("SM4 key text must be 32 hex chars")
    return key_text[:16].encode("ascii")


def sm4_encrypt_hex(plaintext, key_text: str) -> str:
    raw = plaintext.encode("utf-8") if isinstance(plaintext, str) else plaintext
    c = sm4.CryptSM4()
    c.set_key(sm4_key_bytes(key_text), sm4.SM4_ENCRYPT)
    return c.crypt_ecb(raw).hex().upper()


def sm4_decrypt_hex(ciphertext_hex: str, key_text: str) -> bytes:
    c = sm4.CryptSM4()
    c.set_key(sm4_key_bytes(key_text), sm4.SM4_DECRYPT)
    return c.crypt_ecb(bytes.fromhex(ciphertext_hex))


def normalize_public_key(public_key_hex: str) -> str:
    if re.fullmatch(r"04[0-9a-fA-F]{128}", public_key_hex):
        return public_key_hex[2:]
    if re.fullmatch(r"[0-9a-fA-F]{128}", public_key_hex):
        return public_key_hex
    raise ValueError("SM2 public key must be 128 hex chars (optional 04 prefix)")


def sm2_encrypt_key(key_text: str, server_public_key_hex: str) -> str:
    crypt = sm2.CryptSM2(private_key="", public_key=normalize_public_key(server_public_key_hex), mode=1)
    return "04" + crypt.encrypt(key_text.encode("ascii")).hex().lower()


def derive_public_key(private_key_hex: str) -> str:
    if not HEX64.fullmatch(private_key_hex):
        raise ValueError("SM2 private key must be 64 hex chars")
    probe = sm2.CryptSM2(private_key=private_key_hex, public_key="", mode=1)
    return probe._kg(int(private_key_hex, 16), probe.ecc_table["g"])


def sm2_decrypt_key(wrapped_key_hex: str, client_private_key_hex: str) -> str:
    wire = wrapped_key_hex[2:] if wrapped_key_hex.lower().startswith("04") else wrapped_key_hex
    crypt = sm2.CryptSM2(private_key=client_private_key_hex,
                         public_key=derive_public_key(client_private_key_hex), mode=1)
    key_text = crypt.decrypt(bytes.fromhex(wire)).decode("ascii")
    if not HEX32.fullmatch(key_text):
        raise ValueError("decrypted response key is not 32 hex chars")
    return key_text


def sm3_hex(text: str) -> str:
    return sm3.sm3_hash(func.bytes_to_list(text.encode("utf-8"))).lower()


def envelope_sign(skey: str, data: str, timestamp: str) -> str:
    return sm3_hex(skey + data + timestamp)


def build_request_envelope(payload: Mapping, server_public_key_hex: str,
                           timestamp: Optional[str] = None, key_text: Optional[str] = None) -> dict:
    key_text = key_text or generate_sm4_key_text()
    timestamp = timestamp or str(int(time.time() * 1000))
    data = sm4_encrypt_hex(compact_json(payload), key_text)
    skey = sm2_encrypt_key(key_text, server_public_key_hex)
    return {"data": data, "sign": envelope_sign(skey, data, timestamp), "skey": skey, "timestamp": timestamp}


def decrypt_response_envelope(envelope: Mapping, client_private_key_hex: str) -> Any:
    key_text = sm2_decrypt_key(str(envelope["respKey"]), client_private_key_hex)
    plaintext = sm4_decrypt_hex(str(envelope["encryptData"]), key_text)
    return json.loads(plaintext.decode("utf-8"))


# ---------------------------------------------------------------------------
# login helpers (ported from login.py)
# ---------------------------------------------------------------------------
def password_md5(raw: str) -> str:
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def generate_check_code(account: str, timestamp_ms: Optional[int] = None,
                        random_24: Optional[str] = None) -> str:
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)
    if random_24 is None:
        random_24 = f"{secrets.randbits(63):024d}"
    if len(random_24) != 24 or not random_24.isdigit():
        raise ValueError("random_24 must be 24 digits")
    padder = PKCS7(128).padder()
    padded = padder.update(f"{account}{timestamp_ms}".encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(CHECK_CODE_AES_KEY), modes.ECB()).encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    return random_24 + encrypted.hex()


def _java_string_hash(value: str) -> int:
    result = 0
    for ch in value:
        result = (31 * result + ord(ch)) & 0xFFFFFFFF
    return result


def _java_hashmap_order(value: Any) -> Any:
    if isinstance(value, Mapping):
        buckets: dict = {}
        for key in value:
            h = _java_string_hash(str(key))
            h ^= h >> 16
            buckets.setdefault(h & 15, []).append(str(key))
        return {key: _java_hashmap_order(value[key])
                for bucket in sorted(buckets) for key in buckets[bucket]}
    if isinstance(value, list):
        return [_java_hashmap_order(v) for v in value]
    return value


def login_header_md5(params: Mapping) -> str:
    material = "".join(
        key + json.dumps(_java_hashmap_order(params[key]), ensure_ascii=False, separators=(",", ":"))
        for key in sorted(params)
    )
    return hashlib.md5(material.encode("utf-8")).hexdigest()


def build_password_login_map(account: str, password: str, *,
                             city_id: str = "", province_id: str = "", district_id: str = "",
                             device_ip: str = "127.0.0.1", device_id: str = "000000",
                             android_release: str = "13", operator_type: str = "",
                             device_model: str = "sdk_gphone64_arm64",
                             code: str = "", code_key: str = "",
                             timestamp_ms: Optional[int] = None,
                             random_24: Optional[str] = None) -> dict:
    combined_push = "000000,000000"
    return {
        "quInfo": {
            "code": code, "codeKey": code_key, "account": account,
            "password": password_md5(password), "optSys": "Android", "pushId": combined_push,
            "addressCity": city_id, "addressProvince": province_id, "addressRegion": district_id,
        },
        "uscInfo": {
            "isEncrypt": "false", "devciceIp": device_ip, "devciceId": device_id,
            "tenant": "state_grid", "member": "2202", "optSys": f"Android {android_release}",
            "operatorType": operator_type, "devciceName": device_model, "pushId": combined_push,
        },
        "checkCode": generate_check_code(account, timestamp_ms=timestamp_ms, random_24=random_24),
        "avalonValidCode": "",
    }


# ---------------------------------------------------------------------------
# payload builders (ported from api.py)
# ---------------------------------------------------------------------------
def build_daily_usage_payload(account: PowerAccount, start: date, end: date) -> dict:
    return {
        "serviceCode": "BCP_000026", "source": "app", "target": account.pro_no,
        "data": {
            "acctId": "acctid01", "channelCode": "SGAPP",
            "consNo": account.cons_no_src, "consNosrc": account.cons_no_src,
            "endTime": end.isoformat(), "consType": account.cons_type,
            "funcCode": "ALIPAY_01", "orgNo": account.org_no, "proCode": account.pro_no,
            "promotCode": "1", "promotType": "1", "serialNo": "", "srvCode": "",
            "startTime": start.isoformat(), "userName": "acctid01",
        },
    }


def build_account_balance_payload(account: PowerAccount, user_id: str) -> dict:
    return {
        "serviceCode": "0101143", "source": "app", "target": account.pro_no,
        "data": {
            "srvCode": "", "serialNo": "", "channelCode": "0902", "funcCode": "A1007200",
            "acctId": user_id, "userName": "acctid01", "promotType": "1", "promotCode": "1",
            "userAccountId": user_id,
            "list": [{
                "consNoSrc": account.cons_no_src, "proCode": account.pro_no,
                "sceneType": account.cons_type, "consNo": account.cons_no, "orgNo": account.org_no,
            }],
        },
    }


def build_monthly_bills_payload(account: PowerAccount, year: int) -> dict:
    return {
        "serviceCode": "BCP_000026", "source": "app", "target": account.pro_no,
        "data": {
            "year": year, "consNo": account.cons_no_src, "provinceCode": account.pro_no,
            "startYm": f"{year}01", "endYm": f"{year}12", "funcCode": "ALIPAY_01",
        },
    }


# ---------------------------------------------------------------------------
# session
# ---------------------------------------------------------------------------
@dataclass
class _Session:
    token: str = ""
    user_id: str = "0"
    expires_at: float = 0.0
    user_info: dict = field(default_factory=dict)

    def valid(self) -> bool:
        return bool(self.token) and time.time() < self.expires_at


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------
class SgccAppClient(StateGridDataSource):
    """网上国网 App 通道客户端。同步(requests)实现，便于独立脚本/合并。"""

    def __init__(
        self,
        phone: str,
        password: str,
        *,
        cons_no: Optional[str] = None,
        province_code: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        session_path: Optional[str] = None,
        device_token_tx: str = "",       # 见模块头注释：若网关强校验需移植 turing 逻辑
        device_id: str = "000000",
        timeout: int = 30,
    ):
        _require_deps()
        if not phone or not password:
            raise AuthError("phone/password required")
        self.phone = phone
        self.password = password
        self.cons_no = cons_no
        self.province_code = province_code
        self.base_url = base_url.rstrip("/")
        self.session_path = Path(session_path) if session_path else None
        self.device_token_tx = device_token_tx
        self.device_id = device_id
        self.timeout = timeout
        self._session: Optional[_Session] = None
        self._accounts: List[PowerAccount] = []

    # -- session cache -------------------------------------------------------
    def _load_session(self) -> Optional[_Session]:
        if self._session is not None and self._session.valid():
            return self._session
        if self.session_path and self.session_path.exists():
            try:
                d = json.loads(self.session_path.read_text(encoding="utf-8"))
                s = _Session(token=d.get("token", ""), user_id=d.get("user_id", "0"),
                             expires_at=float(d.get("expires_at", 0)), user_info=d.get("user_info", {}))
                if s.valid():
                    self._session = s
                    return s
            except (OSError, ValueError, TypeError):
                pass
        return None

    def _save_session(self, s: _Session) -> None:
        self._session = s
        if self.session_path:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            self.session_path.write_text(json.dumps({
                "token": s.token, "user_id": s.user_id,
                "expires_at": s.expires_at, "user_info": s.user_info,
            }), encoding="utf-8")

    # -- headers / post ------------------------------------------------------
    def _headers(self, *, login_params: Optional[Mapping] = None,
                 authenticated: bool, session: Optional[_Session] = None) -> dict:
        cur = session if authenticated else None
        h = {
            "Content-Type": "application/json; charset=UTF-8",
            "timeStamp": (datetime.now(CHINA_TZ).strftime("%Y%m%d%H%M%S")
                          if login_params is not None else str(int(time.time() * 1000))),
            "t": cur.token if cur else "",
            "userid": cur.user_id if cur else "0",
            "AppGuid": "", "AppGuidNew": uuid.uuid4().hex,
            "security": "android", "appcode": "WSGW-SG1001-APP",
            "datacenter": "99", "AccessMethod": "App",
            "deviceTokenTX": self.device_token_tx,
            "deviceTokenTXTime": str(int(time.time() * 1000)),
            "province": (self.province_code or "") if authenticated else "",
            "version": "3.2.3", "wsgwType": "android",
            "ip": "127.0.0.1", "os": "android",
            "User-Agent": "okhttp/3.14.9",
        }
        if login_params is not None:
            h["md5"] = login_header_md5(login_params)
        return h

    def _post(self, path: str, payload: Mapping, *, authenticated: bool,
              login_params: Optional[Mapping] = None) -> dict:
        session = self._load_session() if authenticated else None
        if authenticated and session is None:
            raise AuthError("not logged in / session expired")
        envelope = build_request_envelope(payload, SERVER_PUBLIC_KEY_HEX)
        url = urljoin(self.base_url + "/", path)
        try:
            resp = requests.post(
                url, data=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
                headers=self._headers(login_params=login_params, authenticated=authenticated, session=session),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise StateGridError(f"network error reaching SGCC gateway: {e}") from e
        if resp.status_code >= 500:
            raise StateGridError(f"SGCC gateway HTTP {resp.status_code}")
        try:
            outer = resp.json()
        except ValueError as e:
            raise ApiChangedError("gateway returned non-JSON (endpoint changed?)") from e
        if not isinstance(outer, dict) or "respKey" not in outer or "encryptData" not in outer:
            raise ApiChangedError(f"unexpected envelope keys: {list(outer)[:8] if isinstance(outer, dict) else type(outer)}")
        try:
            return decrypt_response_envelope(outer, CLIENT_PRIVATE_KEY_HEX)
        except Exception as e:  # decryption failure => protocol changed
            raise ApiChangedError(f"failed to decrypt response: {e}") from e

    @staticmethod
    def _srvrt(data: Mapping) -> tuple:
        d = data.get("data")
        if not isinstance(d, Mapping):
            return "", str(data.get("message", "")), {}
        srv = d.get("srvrt")
        if not isinstance(srv, Mapping):
            return "", str(data.get("message", "")), d
        return str(srv.get("resultCode", "")), str(srv.get("resultMessage", "")), d

    def _raise_for_business(self, data: Mapping, what: str) -> Mapping:
        code, msg, payload = self._srvrt(data)
        # resultCode conventions vary; treat common failure signatures as errors
        low = (code + msg).lower()
        if any(k in low for k in ("登录次数", "limit", "too many", "频繁")):
            raise RateLimitError(f"{what}: rate-limited ({code} {msg})")
        if any(k in low for k in ("token", "登录失效", "未登录", "expire")):
            raise AuthError(f"{what}: auth issue ({code} {msg})")
        return payload

    # -- StateGridDataSource impl -------------------------------------------
    def login(self) -> None:
        cached = self._load_session()
        if cached is not None:
            self._accounts = self._parse_accounts(cached.user_info)
            return
        params = build_password_login_map(self.phone, self.password)
        resp = self._post(LOGIN_PATH, params, authenticated=False, login_params=params)
        code, msg, payload = self._srvrt(resp)
        # device verification / interactive challenge required
        if any(k in (code + msg) for k in ("设备验证", "验证码", "device", "verification")):
            raise AuthError(
                "新设备需要短信验证：请改用 App 通道交互登录，或移植 device-verification 流程后重试"
            )
        biz = payload.get("bizrt")
        if not isinstance(biz, Mapping) or not biz.get("token"):
            raise AuthError(f"login failed: {code} {msg}")
        user_info = biz.get("userInfo")
        if isinstance(user_info, list):
            user_info = next((dict(x) for x in user_info if isinstance(x, Mapping)), {})
        elif not isinstance(user_info, Mapping):
            user_info = {}
        lifetime = 1296000
        try:
            lifetime = int(biz.get("tokenExpireTime") or 1296000)
        except (TypeError, ValueError):
            pass
        session = _Session(token=str(biz["token"]),
                           user_id=str(user_info.get("userId") or biz.get("userId") or "0"),
                           expires_at=time.time() + max(300, lifetime),
                           user_info=dict(user_info))
        self._save_session(session)
        self._accounts = self._parse_accounts(session.user_info)

    @staticmethod
    def _parse_accounts(user_info: Mapping) -> List[PowerAccount]:
        raw = user_info.get("powerUserList") or []
        out = []
        for item in raw:
            if isinstance(item, Mapping):
                acc = PowerAccount.from_api(dict(item))
                acc.account_id = str(user_info.get("userId", ""))
                if acc.cons_no:
                    out.append(acc)
        return out

    def list_accounts(self) -> List[PowerAccount]:
        if self._load_session() is None:
            self.login()
        if not self._accounts:
            self._accounts = self._parse_accounts((self._session.user_info if self._session else {}))
        if not self._accounts:
            raise DataUnavailableError("login returned no bound 户号 (powerUserList empty)")
        return list(self._accounts)

    def _pick_account(self) -> PowerAccount:
        accounts = self.list_accounts()
        if self.cons_no:
            for a in accounts:
                if a.cons_no == self.cons_no:
                    return a
        return accounts[0]

    def _authenticated_data(self, path: str, payload: Mapping) -> Mapping:
        session = self._load_session()
        if session is None:
            self.login()
            session = self._session
        data = self._post(path, payload, authenticated=True)
        return self._raise_for_business(data, path)

    def query_daily_usage(self, account: PowerAccount, start: date, end: date) -> List[DailyReading]:
        data = self._authenticated_data(DAILY_USAGE_PATH, build_daily_usage_payload(account, start, end))
        raw = data.get("sevenEleList")
        out: List[DailyReading] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, Mapping):
                    try:
                        out.append(DailyReading.from_api(dict(item)))
                    except (ValueError, TypeError):
                        continue
        return out

    def query_balance(self, account: PowerAccount) -> Optional[AccountBalance]:
        session = self._load_session() or self._session
        user_id = session.user_id if session else "0"
        data = self._authenticated_data(ACCOUNT_BALANCE_PATH, build_account_balance_payload(account, user_id))
        raw = data.get("list")
        if not isinstance(raw, list):
            return None
        item = next((v for v in raw if isinstance(v, Mapping)), None)
        return AccountBalance.from_api(dict(item)) if item is not None else None

    def query_monthly_bills(self, account: PowerAccount, year: int) -> List[MonthlyBill]:
        data = self._authenticated_data(MONTHLY_BILLS_PATH, build_monthly_bills_payload(account, year))
        raw = data.get("list")
        if not isinstance(raw, list):
            raw = data.get("mothEleList")
        out: List[MonthlyBill] = []
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, Mapping):
                    try:
                        out.append(MonthlyBill.from_api(dict(item)))
                    except (ValueError, TypeError):
                        continue
        return out