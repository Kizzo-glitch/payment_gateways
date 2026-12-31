"""
C-Pay (Chaperone) adapter — corrected against REAL UAT behaviour captured by
tools/cpay_probe.py (see tools/cpay_probe_log_2026-12-22_lesotho.jsonl).

Endpoints (BASE_URL + path):
  POST /api/cpaypayments/payment   initiate; OTP sent to customer
  POST /api/cpaypayments/confirm   confirm with OTP; synchronous result

Request shape (PROVEN): a {"transactionRequest": {...}} wrapper with camelCase
fields. No MerchantCode is sent — the merchant is implied by the client creds.
  transactionRequest = {
    extTransactionId, clientCode, msisdn, amount ("1.00"), shortDescription
    (<=20), currency ("LSL"), otpMedium ("sms"), checksum, [otp on confirm]
  }

Checksum (PROVEN against C-Pay's /getchecksum):
  HMAC-SHA256(client_secret, salt), hex-encoded
    initiate salt: extTransactionId + clientCode + amount + msisdn
    confirm  salt: ...the same... + otp

Response shape (PROVEN): everything under a "return" object:
  return = {StatusCode, ReasonCode, Description, ExtTransactionId,
            CPayTransactionId, PaymentRequestStatus, additionalData}
  initiate OK -> StatusCode "200", ReasonCode "otpSent"
  confirm  OK -> StatusCode "200", ReasonCode "paymentSuccessful", CPayTransactionId set
  wrong OTP  -> HTTP 422, ReasonCode "invalidPassword"

C-Pay offers no disbursement/webhooks here; sub-merchant/split are off until
Chaperone confirms them.
"""
import hashlib
import hmac
import base64
from decimal import Decimal

import requests
from django.conf import settings

from ..exceptions import ProviderTimeout
from ..models import SettlementMode
from .base import (Capability, CollectionRequest, Outcome, ProviderAdapter,
                   ProviderResponse)

# ReasonCode values C-Pay returns (lower-cased for matching).
# C-Pay ReasonCode values, confirmed from the UAT probe logs. Lower-cased.
REASON_OTP_SENT = {"otpsent"}
REASON_SUCCESS = {"paymentsuccessful", "paymentcomplete"}
# Definite failures. "otpfailed"/"validationfailure" mean the wallet/account
# doesn't exist or couldn't be reached; "authenticationfailure"/"invalidchecksum"
# are credential/signature problems; the rest are OTP problems. All carry a
# human-readable Description that we surface so the cause is never a mystery.
REASON_FAILED = {
    "invalidpassword", "otpexpired", "otpinvalidated", "otpfailed",
    "validationfailure", "authenticationfailure", "invalidchecksum",
    "paymentfailed", "insufficientfunds", "declined", "rejected", "failed",
    "transactionnotfound",
}
# Still-in-flight (not success, not a hard failure): treat as pending/unknown so
# a later status check or review resolves it, rather than a false failure.
REASON_PENDING = {"paymentincomplete"}


def _cfg():
    defaults = {
        "BASE_URL": "https://cpay-uat-env.chaperone.co.ls/chaperone-apihub",
        "PAYMENT_PATH": "/api/cpaypayments/payment",
        "CONFIRM_PATH": "/api/cpaypayments/confirm",
        "TIMEOUT_SECONDS": 20,
        "CHECKSUM_ENCODING": "hex",      # PROVEN: hex
        "OTP_MEDIUM": "sms",
        "SUPPORTS_SUB_MERCHANTS": False,
        "SUPPORTS_SPLIT_SETTLEMENT": False,
        "SUB_MERCHANT_FIELD": "subMerchantCode",
    }
    return {**defaults, **getattr(settings, "CPAY", {})}


def format_amount(amount: Decimal) -> str:
    # PROVEN: "1.00" style (two decimals).
    return f"{Decimal(amount):.2f}"


def checksum(secret: str, *parts: str, encoding: str = "hex") -> str:
    digest = hmac.new(secret.encode(), "".join(parts).encode(), hashlib.sha256)
    return base64.b64encode(digest.digest()).decode() if encoding == "base64" else digest.hexdigest()


class CpayAdapter(ProviderAdapter):
    code = "cpay"
    display_name = "C-Pay (Chaperone)"

    def __init__(self, session=None):
        self.cfg = _cfg()
        self.session = session or requests.Session()
        caps = {Capability.COLLECT, Capability.NEEDS_MERCHANT, Capability.DIRECT_MERCHANT}
        if self.cfg["SUPPORTS_SUB_MERCHANTS"]:
            caps.add(Capability.SUB_MERCHANTS)
        if self.cfg["SUPPORTS_SPLIT_SETTLEMENT"]:
            caps.add(Capability.SPLIT_SETTLEMENT)
        self.capabilities = frozenset(caps)

    # --- helpers -------------------------------------------------------
    def _body(self, req: CollectionRequest, otp: str = "") -> dict:
        ctx = req.merchant
        creds = ctx.credentials
        client_code = creds["client_code"]
        amount = format_amount(req.amount)
        # Salt order PROVEN against C-Pay's /getchecksum.
        salt = [req.ext_transaction_id, client_code, amount, req.payer_account]
        if otp:
            salt.append(otp)
        tr = {
            "extTransactionId": req.ext_transaction_id,
            "clientCode": client_code,
            "msisdn": req.payer_account,
            "amount": amount,
            "shortDescription": (req.narration or req.reference or "")[:20],
            "currency": req.currency,            # PROVEN: "LSL" accepted
            "otpMedium": self.cfg["OTP_MEDIUM"],
            "checksum": checksum(creds["client_secret"], *salt,
                                 encoding=self.cfg["CHECKSUM_ENCODING"]),
        }
        if otp:
            tr["otp"] = otp
        if ctx.settlement_mode in (SettlementMode.SUB_MERCHANT, SettlementMode.PLATFORM_SPLIT):
            tr[self.cfg["SUB_MERCHANT_FIELD"]] = ctx.settles_to
        return {"transactionRequest": tr}

    def _headers(self, req: CollectionRequest) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        api_key = req.merchant.credentials.get("api_key")
        if api_key:
            headers["Authorization"] = api_key
        return headers

    def _post(self, path, req, body):
        try:
            resp = self.session.post(self.cfg["BASE_URL"] + path, json=body,
                                     headers=self._headers(req),
                                     timeout=self.cfg["TIMEOUT_SECONDS"])
        except (requests.Timeout, requests.ConnectionError) as exc:
            # We sent it; we don't know if C-Pay processed it.
            raise ProviderTimeout(str(exc)) from exc
        try:
            data = resp.json()
        except ValueError:
            data = {"_http_status": resp.status_code, "_text": resp.text[:500]}
        data.setdefault("_http_status", resp.status_code)
        return data

    @staticmethod
    def _ret(data):
        """C-Pay wraps its payload in a 'return' object; be defensive if absent."""
        r = data.get("return")
        return r if isinstance(r, dict) else data

    @classmethod
    def _reason(cls, data):
        return str(cls._ret(data).get("ReasonCode") or "").strip().lower()

    @classmethod
    def _status_code(cls, data):
        return str(cls._ret(data).get("StatusCode") or "").strip()

    @classmethod
    def _message(cls, data):
        return str(cls._ret(data).get("Description") or "")

    @classmethod
    def _txn_id(cls, data):
        r = cls._ret(data)
        return str(r.get("CPayTransactionId") or r.get("ExtTransactionId") or "")

    # --- contract ------------------------------------------------------
    def initiate_collection(self, req: CollectionRequest) -> ProviderResponse:
        data = self._post(self.cfg["PAYMENT_PATH"], req, self._body(req))
        reason = self._reason(data)
        http = data["_http_status"]
        if reason in REASON_OTP_SENT:
            return ProviderResponse(Outcome.ACTION_REQUIRED, self._txn_id(data),
                                    action="otp", message=self._message(data), raw=data)
        if reason in REASON_SUCCESS and http < 400:
            # Rare: some flows may confirm immediately.
            return ProviderResponse(Outcome.SUCCEEDED, self._txn_id(data),
                                    message=self._message(data), raw=data)
        if reason in REASON_FAILED or http >= 400:
            return ProviderResponse(Outcome.FAILED, self._txn_id(data),
                                    error_code=reason or self._status_code(data),
                                    message=self._message(data), raw=data)
        return ProviderResponse(Outcome.UNKNOWN, self._txn_id(data),
                                message=f"Unrecognised C-Pay reason {reason!r}", raw=data)

    def submit_otp(self, req, provider_transaction_id, otp) -> ProviderResponse:
        data = self._post(self.cfg["CONFIRM_PATH"], req, self._body(req, otp=otp))
        reason = self._reason(data)
        http = data["_http_status"]
        txn_id = self._txn_id(data) or provider_transaction_id
        if reason in REASON_SUCCESS and http < 400:
            return ProviderResponse(Outcome.SUCCEEDED, txn_id,
                                    message=self._message(data), raw=data)
        if reason in REASON_FAILED or http >= 400:
            return ProviderResponse(Outcome.FAILED, txn_id,
                                    error_code=reason or self._status_code(data),
                                    message=self._message(data), raw=data)
        # Unrecognised -> UNKNOWN; the reconciler raises it for manual review.
        return ProviderResponse(Outcome.UNKNOWN, txn_id,
                                message=f"Unrecognised C-Pay reason {reason!r}", raw=data)
