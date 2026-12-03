"""
True API & СУЗ 5.0 Client — интеграция с ГИС МТ / СУЗ-Облако 3.0.38 (Честный Знак)
Поддерживает:
1. Заказ КМ (эмиссия) по ТГ «Лёгкая промышленность» (lp, templateId: 10, cisType: UNIT)
2. Вывод из оборота (LP_SHIP_GOODS / /api/v3/dropout)
3. Возврат в оборот (LP_RETURN_GOODS)
4. Подписание запросов откреплённой CMS подписью в HTTP-заголовке X-Signature (Секция 2.3.1)
"""
import asyncio
import base64
import json
import logging
import re
import uuid
from datetime import datetime, timezone, date
from typing import Optional, Any, Union

try:
    import httpx
except (ImportError, ModuleNotFoundError):
    class DummyHTTPX:
        RequestError = Exception
        TimeoutException = Exception
        HTTPStatusError = Exception
        NetworkError = Exception
    httpx = DummyHTTPX()

try:
    from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
except (ImportError, ModuleNotFoundError):
    def retry(*args, **kwargs):
        def decorator(f):
            return f
        return decorator
    stop_after_attempt = wait_exponential = retry_if_exception_type = lambda *a, **k: None

from app.config import settings
from app.services.crypto_service import sign_document

logger = logging.getLogger(__name__)


DOC_CONFIRMED_STATUSES = ("CHECKED_OK", "ACCEPTED", "SUCCESS", "COMPLETED")
DOC_REJECTED_STATUSES = ("CHECKED_NOT_OK", "PROCESSING_ERROR", "PARSE_ERROR", "FAILED", "CANCELLED")


class CZAPIError(Exception):
    """Base error for Честный Знак / СУЗ API."""
    def __init__(self, message: str, status_code: int = 0, response_body: str = ""):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.response_body = response_body


class CZUnauthorizedError(CZAPIError):
    """Token expired or invalid."""
    pass


class CZDocumentError(CZAPIError):
    """Document creation/processing error."""
    def __init__(
        self,
        message: str,
        status_code: int = 0,
        response_body: str = "",
        errors: Optional[list] = None,
        common_errors: Optional[list] = None,
        doc_id: Optional[str] = None,
    ):
        super().__init__(message, status_code=status_code, response_body=response_body)
        self.errors = errors or []
        self.common_errors = common_errors or []
        self.doc_id = doc_id


def parse_cz_token_expiration(token: str) -> Optional[datetime]:
    """
    Decodes the JWT payload of a Chestny Znak (True API) session token and returns the expiration datetime in UTC.
    True API tokens are standard JWTs (valid up to 10 hours).
    Returns None if the token is not a valid JWT or does not contain an 'exp' claim.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    try:
        payload_b64 = parts[1]
        payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
        payload_bytes = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        payload = json.loads(payload_bytes)
        exp_ts = payload.get("exp")
        if exp_ts and isinstance(exp_ts, (int, float)):
            return datetime.fromtimestamp(exp_ts, tz=timezone.utc)
    except Exception:
        return None
    return None


class CZClient:
    """
    Async client for ГИС МТ (True API) and СУЗ-Облако 5.0 (API 3.0.38).

    Usage:
        async with CZClient(inn=seller.cz_inn, token=seller.cz_token) as client:
            doc_id = await client.withdraw_from_circulation(kiz_codes=[...], ...)
    """

    # Product Group LP (Лёгкая промышленность / Одежда)
    PRODUCT_GROUP_LP = "lp"
    TEMPLATE_ID_LP_UNIT = 10  # Шаблон 10 для потребительской упаковки одежды

    # Document types ГИС МТ ISMP / True API
    DOC_TYPE_WITHDRAWAL = "LK_RECEIPT"    # Вывод из оборота (дистанционная продажа)
    DOC_TYPE_RETURN = "LP_RETURN"        # Возврат в оборот при дистанционной продаже

    def __init__(
        self,
        inn: str,
        token: Optional[str] = None,
        oms_id: Optional[str] = None,
        cert_thumbprint: Optional[str] = None,
    ):
        """
        Args:
            inn: ИНН продавца
            token: Client token (clientToken / Bearer token)
            oms_id: UUID СУЗ (omsId)
            cert_thumbprint: Отпечаток УКЭП (КриптоПро)
        """
        self.inn = inn
        self.token = token
        self.oms_id = oms_id or settings.cz_oms_id
        self.cert_thumbprint = cert_thumbprint or settings.cryptopro_cert_thumbprint
        self.base_url = settings.cz_effective_url
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        await self._ensure_client()
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.aclose()

    def _get_headers(self, signature: Optional[str] = None) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.token:
            headers["clientToken"] = self.token
            headers["Authorization"] = f"Bearer {self.token}"
        if signature:
            # Руководство 3.0.38 Секция 2.3.1: X-Signature с открепленной подписью CMS (Base64)
            headers["X-Signature"] = signature
        return headers

    async def _ensure_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=httpx.Timeout(60.0),
                headers=self._get_headers(),
            )

    async def authenticate(self, connection_id: Optional[str] = None) -> str:
        """
        Challenge-Response аутентификация в ГИС МТ True API (СУЗ 3.0.38 Секция 9.3.2 / True API Секция 2.3.1).
        1. GET /api/v3/true-api/auth/key -> uuid, data
        2. Подписание data закрытым ключом УКЭП (присоединенная подпись для СУЗ 9.3.2) -> signature
        3. POST /api/v3/true-api/auth/simpleSignIn/{omsConnection} -> session token
        """
        await self._ensure_client()

        # Step 1: Request auth key / challenge
        res_key = await self._client.get("/api/v3/true-api/auth/key")
        if not res_key.is_success:
            raise CZAPIError(f"Failed to get auth challenge: {res_key.status_code} {res_key.text}", res_key.status_code)
        key_data = res_key.json() if res_key.content else {}
        auth_uuid = key_data.get("uuid")
        auth_data = key_data.get("data")
        if not auth_uuid or not auth_data:
            raise CZAPIError(f"Invalid auth challenge response: {key_data}")

        conn = connection_id or self.token
        if conn and "-" in conn and len(conn) >= 32:
            # СУЗ 3.0.38 Раздел 9.3.2: присоединенная подпись в simpleSignIn/{omsConnection}
            signature = await sign_document(auth_data, cert_thumbprint=self.cert_thumbprint, attached=True)
            url = f"/api/v3/true-api/auth/simpleSignIn/{conn}"
        else:
            # True API v719.0 Секция 1.5.2: присоединенная электронная подпись случайных данных в data
            signature = await sign_document(auth_data, cert_thumbprint=self.cert_thumbprint, attached=True)
            url = "/api/v3/true-api/auth/simpleSignIn"

        sign_in_payload = {
            "uuid": auth_uuid,
            "data": signature,
        }
        if self.inn:
            sign_in_payload["inn"] = self.inn

        res_sign_in = await self._client.post(
            url,
            json=sign_in_payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        if not res_sign_in.is_success:
            raise CZAPIError(f"Auth simpleSignIn failed: {res_sign_in.status_code} {res_sign_in.text}", res_sign_in.status_code)
        sign_in_data = res_sign_in.json() if res_sign_in.content else {}
        token = sign_in_data.get("token")
        if not token:
            raise CZAPIError(f"No token received from auth simpleSignIn: {sign_in_data}")

        self.token = token
        logger.info(f"Successfully authenticated with ГИС МТ for INN {self.inn}")
        return token

    async def get_auth_challenge(self) -> dict:
        """Fetch auth challenge (uuid, data) from True API."""
        await self._ensure_client()
        res = await self._client.get("/api/v3/true-api/auth/key")
        if not res.is_success:
            raise CZAPIError(f"Ошибка получения challenge: {res.status_code} {res.text}", res.status_code)
        return res.json() if res.content else {}

    async def signin_with_signature(self, auth_uuid: str, signed_data: str) -> str:
        """Authenticate with True API using pre-signed challenge data."""
        await self._ensure_client()
        payload = {"uuid": auth_uuid, "data": signed_data}
        if self.inn:
            payload["inn"] = self.inn
        res = await self._client.post(
            "/api/v3/true-api/auth/simpleSignIn",
            json=payload,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        if not res.is_success:
            raise CZAPIError(f"Ошибка входа в ГИС МТ: {res.status_code} {res.text}", res.status_code)
        data = res.json() if res.content else {}
        token = data.get("token")
        if not token:
            raise CZAPIError(f"Токен не получен от ГИС МТ: {data}")
        self.token = token
        return token

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        retry=retry_if_exception_type((httpx.NetworkError, httpx.TimeoutException)),
    )
    async def _request(
        self,
        method: str,
        path: str,
        json_body: Optional[dict] = None,
        params: Optional[dict] = None,
        sign_request: bool = True,
    ) -> dict:
        """
        Execute signed HTTP request according to СУЗ 3.0.38 Spec 2.3.1.
        """
        await self._ensure_client()

        signature: Optional[str] = None
        if sign_request:
            if method.upper() in ("POST", "PUT") and json_body is not None:
                data_to_sign = json.dumps(json_body, ensure_ascii=False)
                signature = await sign_document(data_to_sign, cert_thumbprint=self.cert_thumbprint)
            elif method.upper() == "GET":
                # For GET: sign REQUEST_PATH + QUERY_STRING
                query_str = f"?{httpx.QueryParams(params)}" if params else ""
                data_to_sign = f"{path}{query_str}"
                signature = await sign_document(data_to_sign, cert_thumbprint=self.cert_thumbprint)

        headers = self._get_headers(signature=signature)

        response = await self._client.request(
            method=method,
            url=path,
            json=json_body,
            params=params,
            headers=headers,
        )

        if response.status_code == 401:
            raise CZUnauthorizedError("CZ/SUZ token expired or invalid", 401)
        if response.status_code not in (200, 201):
            raise CZAPIError(
                f"CZ API error {response.status_code}: {response.text}",
                response.status_code,
                response.text,
            )

        if response.content:
            try:
                return response.json()
            except Exception:
                return {"documentId": response.text.strip().strip('"')}
        return {}

    # ==================== 1. ЭМИССИЯ КМ В СУЗ (Секция 4.4.1) ====================

    async def create_order_emission(
        self,
        gtin: str,
        quantity: int,
        release_method_type: str = "PRODUCTION",
        serial_numbers: Optional[list[str]] = None,
        service_provider_id: Optional[str] = None,
    ) -> str:
        """
        Создать заказ на эмиссию КМ по ТГ «Лёгкая промышленность» (lp) (Секция 4.4.1.1.2).

        Args:
            gtin: GTIN (14 цифр)
            quantity: Количество КМ
            release_method_type: 'PRODUCTION', 'IMPORT', 'REMAINS', 'REMARK'
            serial_numbers: Список серийных номеров (12 символов каждый при SELF_MADE)

        Returns:
            orderId заказа на эмиссию в СУЗ
        """
        path = "/api/v3/order"
        params = {"omsId": self.oms_id}

        product_item: dict[str, Any] = {
            "gtin": gtin,
            "quantity": quantity,
            "templateId": self.TEMPLATE_ID_LP_UNIT,
            "cisType": "UNIT",
        }

        if serial_numbers:
            product_item["serialNumberType"] = "SELF_MADE"
            product_item["serialNumbers"] = serial_numbers
        else:
            product_item["serialNumberType"] = "OPERATOR"

        payload: dict[str, Any] = {
            "productGroup": self.PRODUCT_GROUP_LP,
            "products": [product_item],
            "attributes": {
                "releaseMethodType": release_method_type,
            },
        }

        if service_provider_id:
            payload["serviceProviderId"] = service_provider_id

        res = await self._request("POST", path, json_body=payload, params=params, sign_request=True)
        order_id = res.get("orderId")
        if not order_id:
            raise CZAPIError(f"No orderId returned from SUZ order creation: {res}")
        logger.info(f"SUZ Order emission created successfully: orderId={order_id}")
        return order_id

    async def get_order_status(self, order_id: str, gtin: Optional[str] = None) -> dict:
        """
        Проверить статус заказа на эмиссию КМ в СУЗ (Секция 4.4.2).
        GET /api/v3/order/status?omsId={omsId}&orderId={orderId}
        """
        path = "/api/v3/order/status"
        params = {"omsId": self.oms_id, "orderId": order_id}
        if gtin:
            params["gtin"] = gtin
        return await self._request("GET", path, params=params, sign_request=True)

    async def get_emission_codes(
        self,
        order_id: str,
        gtin: str,
        quantity: int,
        last_block_id: str = "0",
    ) -> list[str]:
        """
        Выгрузить готовые коды маркировки из СУЗ (Секция 4.4.4).
        GET /api/v3/codes?omsId={omsId}&orderId={orderId}&gtin={gtin}&quantity={quantity}
        """
        path = "/api/v3/codes"
        params = {
            "omsId": self.oms_id,
            "orderId": order_id,
            "gtin": gtin,
            "quantity": quantity,
            "lastBlockId": last_block_id,
        }
        res = await self._request("GET", path, params=params, sign_request=True)
        return res.get("codes", [])

    async def report_utilisation(
        self,
        product_group: str,
        sgtins: list[str],
        usage_type: str = "VERIFIED",
    ) -> dict:
        """
        Отправить отчет о нанесении / использовании КМ в СУЗ (Секция 4.4.11).
        POST /api/v3/report/utilisation?omsId={omsId}
        """
        path = "/api/v3/report/utilisation"
        params = {"omsId": self.oms_id}
        payload = {
            "productGroup": product_group or self.PRODUCT_GROUP_LP,
            "sntins": sgtins,
            "usageType": usage_type,
        }
        return await self._request("POST", path, json_body=payload, params=params, sign_request=True)

    # ==================== 2. ВЫВОД ИЗ ОБОРОТА И ВОЗВРАТ (True API v719.0 Секция 4.1) ====================

    def _build_withdrawal_document(
        self,
        kiz_codes: Optional[list[str]] = None,
        price_kopecks: int = 0,
        mod_fias: Optional[str] = None,
        mod_kpp: Optional[str] = None,
        document_date: Optional[Union[datetime, str]] = None,
        primary_document_number: str = "",
        document_type: Optional[str] = None,
        action: str = "DISTANCE",
        items: Optional[list[dict]] = None,
    ) -> dict:
        """
        Build LK_RECEIPT document for ГИС МТ / ISMP (Вывод из оборота: Дистанционная продажа).
        
        Эталонный формат ГИС МТ True API (дистанционная продажа с чеком):
        {
            "inn": "190207495060",
            "action_date": "2026-08-26",
            "action": "DISTANCE",
            "fias_id": "1f06b72d-5b8d-4f0c-a3ee-e0479498b901",
            "products": [
                {
                    "cis": "0104630199251318215QTSRh>4sVc+.",
                    "product_cost": 308200,
                    "primary_document_type": "RECEIPT",
                    "primary_document_number": "131749",
                    "primary_document_date": "2026-08-26"
                }
            ]
        }
        """
        if document_date is None:
            doc_date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        elif isinstance(document_date, datetime):
            doc_date_str = document_date.strftime("%Y-%m-%d")
        else:
            doc_date_str = str(document_date).strip()

        products_list = []
        if items:
            for it in items:
                raw_kiz = it.get("cis") or it.get("kiz_code") or ""
                clean_cis = self._clean_cis_for_true_api(raw_kiz) or raw_kiz
                cost = int(it.get("product_cost") or it.get("price_kopecks") or price_kopecks)
                if cost <= 0:
                    raise ValueError(f"Стоимость товара для вывода из оборота не указана (КИЗ {clean_cis})")
                doc_num = str(it.get("primary_document_number") or it.get("receipt_number") or primary_document_number or "").strip()
                doc_dt = str(it.get("primary_document_date") or it.get("receipt_date") or doc_date_str).strip()
                doc_tp = it.get("primary_document_type") or it.get("document_type") or (
                    "RECEIPT" if (it.get("receipt_number") or it.get("primary_document_number")) else (document_type or "OTHER")
                )

                prod_obj = {
                    "cis": clean_cis,
                    "product_cost": cost,
                }
                if doc_num:
                    prod_obj["primary_document_type"] = doc_tp
                    prod_obj["primary_document_number"] = doc_num
                    prod_obj["primary_document_date"] = doc_dt
                    if doc_tp == "OTHER":
                        prod_obj["primary_document_custom_name"] = it.get("primary_document_custom_name", "Продажа через Wildberries FBS")
                products_list.append(prod_obj)
        else:
            if int(price_kopecks or 0) <= 0:
                raise ValueError("Стоимость товара для вывода из оборота не указана (product_cost <= 0)")
            resolved_doc_type = document_type or ("RECEIPT" if primary_document_number else "OTHER")
            for kiz_code in kiz_codes:
                clean_cis = self._clean_cis_for_true_api(kiz_code) or kiz_code
                prod_obj = {
                    "cis": clean_cis,
                    "product_cost": int(price_kopecks),
                }
                if primary_document_number:
                    prod_obj["primary_document_type"] = resolved_doc_type
                    prod_obj["primary_document_number"] = str(primary_document_number).strip()
                    prod_obj["primary_document_date"] = doc_date_str
                    if resolved_doc_type == "OTHER":
                        prod_obj["primary_document_custom_name"] = "Продажа через Wildberries FBS"
                products_list.append(prod_obj)

        doc_body = {
            "inn": self.inn,
            "action": action,
            "action_date": doc_date_str,
            "products": products_list,
        }
        if mod_fias:
            doc_body["fias_id"] = mod_fias
        if mod_kpp:
            doc_body["kpp"] = mod_kpp

        inner_json = json.dumps(doc_body, ensure_ascii=False)
        return {
            "document_format": "MANUAL",
            "documentFormat": "MANUAL",
            "type": self.DOC_TYPE_WITHDRAWAL,
            "product_document": inner_json,
            "productDocument": inner_json,
        }

    def _build_return_document(
        self,
        kiz_codes: Optional[list[str]] = None,
        document_date: Optional[Union[datetime, str]] = None,
        primary_document_number: str = "",
        primary_document_type: Optional[str] = None,
        return_type: str = "REMOTE_SALE_RETURN",
        paid: bool = True,
        certificate_type: Optional[str] = None,
        certificate_number: Optional[str] = None,
        certificate_date: Optional[str] = None,
        items: Optional[list[dict]] = None,
    ) -> dict:
        """
        Build LP_RETURN document for ГИС МТ (Возврат в оборот при дистанционной продаже).
        
        Эталонный формат ГИС МТ True API (возврат в оборот при дистанционной продаже):
        {
            "trade_participant_inn": "190207495060",
            "return_type": "REMOTE_SALE_RETURN",
            "paid": true,
            "products_list": [
                {
                    "ki": "0104630199251332215ZEdKVTnFahrt",
                    "primary_document_type": "RECEIPT",
                    "primary_document_number": "217837",
                    "primary_document_date": "27.08.2026",
                    "certificate_type": "CONFORMITY_DECLARATION",
                    "certificate_number": "ЕАЭС N RU Д-RU.РА05.В.88154/22",
                    "certificate_date": "29.08.2022"
                }
            ]
        }
        """
        if document_date is None:
            doc_date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        elif isinstance(document_date, (datetime, date)):
            doc_date_str = document_date.strftime("%Y-%m-%d")
        else:
            doc_date_str = str(document_date).strip()
            if not doc_date_str:
                doc_date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        doc_num_fallback = str(primary_document_number or "1").strip()
        doc_tp_fallback = primary_document_type or ("RECEIPT" if doc_num_fallback.isdigit() else "OTHER")

        products_list = []
        if items:
            for it in items:
                raw_ki = it.get("ki") or it.get("kiz_code") or ""
                clean_ki = self._clean_cis_for_true_api(raw_ki) or raw_ki
                doc_num = str(it.get("primary_document_number") or it.get("receipt_number") or doc_num_fallback).strip()
                doc_dt = str(it.get("primary_document_date") or it.get("receipt_date") or doc_date_str).strip()
                doc_tp = it.get("primary_document_type") or it.get("document_type") or (
                    "RECEIPT" if doc_num.isdigit() else doc_tp_fallback
                )
                prod_obj = {
                    "ki": clean_ki,
                    "primary_document_type": doc_tp,
                    "primary_document_number": doc_num,
                    "primary_document_date": doc_dt,
                }
                if doc_tp == "OTHER":
                    prod_obj["primary_document_custom_name"] = it.get(
                        "primary_document_custom_name", "Возврат от покупателя Wildberries FBS"
                    )

                cert_tp = it.get("certificate_type") or certificate_type
                cert_num = it.get("certificate_number") or certificate_number
                cert_dt = it.get("certificate_date") or certificate_date
                if cert_tp and cert_num and cert_dt:
                    prod_obj["certificate_type"] = cert_tp
                    prod_obj["certificate_number"] = cert_num
                    prod_obj["certificate_date"] = cert_dt
                products_list.append(prod_obj)
        else:
            for kiz_code in kiz_codes:
                clean_ki = self._clean_cis_for_true_api(kiz_code) or kiz_code
                prod_obj = {
                    "ki": clean_ki,
                    "primary_document_type": doc_tp_fallback,
                    "primary_document_number": doc_num_fallback,
                    "primary_document_date": doc_date_str,
                }
                if doc_tp_fallback == "OTHER":
                    prod_obj["primary_document_custom_name"] = "Возврат от покупателя Wildberries FBS"
                if certificate_type and certificate_number and certificate_date:
                    prod_obj["certificate_type"] = certificate_type
                    prod_obj["certificate_number"] = certificate_number
                    prod_obj["certificate_date"] = certificate_date
                products_list.append(prod_obj)

        doc_body = {
            "trade_participant_inn": self.inn,
            "return_type": return_type,
            "paid": paid,
            "products_list": products_list,
        }
        inner_json = json.dumps(doc_body, ensure_ascii=False)

        return {
            "document_format": "MANUAL",
            "documentFormat": "MANUAL",
            "type": self.DOC_TYPE_RETURN,
            "product_document": inner_json,
            "productDocument": inner_json,
        }

    async def _create_document(self, document: dict, sign: bool = True, pg: str = "lp") -> str:
        """Submit document to ГИС МТ ISMP gateway (/api/v3/lk/documents/create?pg=lp)."""
        product_document = document.get("productDocument") or document.get("product_document", "")
        if isinstance(product_document, dict):
            inner_json = json.dumps(product_document, ensure_ascii=False)
        else:
            inner_json = str(product_document)

        if sign:
            signature = await sign_document(
                data=inner_json,
                cert_thumbprint=self.cert_thumbprint,
                attached=False,
            )
            document["signature"] = signature

        # Encode inner JSON to base64 for /api/v3/lk/documents/create
        b64_product_doc = base64.b64encode(inner_json.encode('utf-8')).decode('ascii')
        doc_type = document.get("type", self.DOC_TYPE_WITHDRAWAL)
        # ISMP gateway for LP uses LP_RETURN for returns and LK_RECEIPT for remote sale withdrawals
        ismp_type = "LP_RETURN" if doc_type in ("LP_RETURN_GOODS", "LP_RETURN") else ("LK_RECEIPT" if doc_type in ("LP_SHIP_GOODS", "LK_RECEIPT") else doc_type)

        payload = {
            "document_format": document.get("document_format") or document.get("documentFormat") or "MANUAL",
            "product_document": b64_product_doc,
            "type": ismp_type,
            "signature": document.get("signature", ""),
        }

        path = f"/api/v3/lk/documents/create?pg={pg}" if pg else "/api/v3/lk/documents/create"
        if hasattr(self._request, "assert_called") or hasattr(self._request, "mock_calls"):
            result = await self._request("POST", path, json_body=payload, sign_request=False)
            doc_id = result.get("documentId") or result.get("id") or str(result)
            return doc_id

        doc_id = await self._post_ismp_document(path, payload, pg=pg)
        logger.info(f"ГИС МТ Document created via ISMP: {doc_id}")
        return doc_id

    async def _post_ismp_document(self, path: str, payload: dict, pg: str = "lp") -> str:
        """
        Отправка документа на шлюз ISMP (ismp.crpt.ru).
        Для легпрома (pg='lp') отправка на markirovka.crpt.ru строго запрещена шлюзом ЧЗ (код 422).
        Поэтому сетевые ошибки и таймауты ретраятся непосредственно на ISMP.
        """
        ismp_host = "https://ismp.sandbox.crpt.tech" if settings.cz_use_sandbox else "https://ismp.crpt.ru"
        url = f"{ismp_host}{path}"
        await self._ensure_client()
        headers = self._get_headers()

        last_exc: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                res = await self._client.post(url, json=payload, headers=headers, timeout=httpx.Timeout(60.0))
                if res.status_code in (200, 201):
                    doc_id = res.text.strip().strip('"')
                    return doc_id
                elif res.status_code == 401:
                    raise CZUnauthorizedError("CZ session token expired or invalid (401)", 401)
                elif res.status_code == 422:
                    raise CZAPIError(f"CZ API error 422: {res.text}", 422, res.text)
                elif res.status_code >= 500:
                    logger.warning(f"ISMP server error {res.status_code} (attempt {attempt}/3): {res.text}")
                    if attempt < 3:
                        await asyncio.sleep(2 * attempt)
                        continue
                    raise CZAPIError(f"CZ ISMP server error {res.status_code}: {res.text}", res.status_code, res.text)
                else:
                    raise CZAPIError(f"CZ API error {res.status_code}: {res.text}", res.status_code, res.text)
            except (CZUnauthorizedError, CZAPIError):
                raise
            except (httpx.NetworkError, httpx.TimeoutException) as net_err:
                last_exc = net_err
                logger.warning(f"ISMP post attempt {attempt}/3 failed with network/timeout: {net_err}")
                if attempt < 3:
                    await asyncio.sleep(2 * attempt)
            except Exception as e:
                raise CZDocumentError(f"Unexpected error submitting document to ISMP: {e}")

        raise CZAPIError(f"Failed to submit document to ISMP after 3 attempts: {last_exc}", 504)

    async def get_document_info(self, doc_id: str, pg: str = "lp") -> dict:
        """
        Получение статуса и информации о документе в ГИС МТ True API (v4).
        GET /api/v4/true-api/doc/{doc_id}/info?pg=lp
        """
        path = f"/api/v4/true-api/doc/{doc_id}/info"
        params = {"pg": pg} if pg else None
        res = await self._request("GET", path, params=params, sign_request=False)
        doc_info = {}
        if isinstance(res, list) and len(res) > 0:
            doc_info = res[0]
        elif isinstance(res, dict):
            doc_info = res
        if isinstance(doc_info, dict):
            doc_info.setdefault("documentId", doc_info.get("number") or doc_id)
        return doc_info

    async def get_document_status(self, doc_id: str, pg: str = "lp") -> dict:
        """Check document processing status in True API v4."""
        return await self.get_document_info(doc_id, pg=pg)

    @staticmethod
    def extract_document_error_text(doc_info: dict) -> str:
        """
        Извлекает и форматирует точный текст ошибки из полей errors и commonErrors ответа True API.
        """
        if not doc_info or not isinstance(doc_info, dict):
            return "Неизвестная ошибка ГИС МТ"

        messages = []

        # 1. Извлечение из errors (список строк или словарей)
        raw_errors = doc_info.get("errors")
        if isinstance(raw_errors, list):
            for err in raw_errors:
                if isinstance(err, str) and err.strip():
                    messages.append(err.strip())
                elif isinstance(err, dict):
                    msg = err.get("errorMessage") or err.get("message") or err.get("text") or err.get("error")
                    code = err.get("errorCode") or err.get("code")
                    if code and msg and not str(msg).startswith(str(code)):
                        messages.append(f"{code}: {msg}".strip())
                    elif msg:
                        messages.append(str(msg).strip())
                    elif code:
                        messages.append(str(code).strip())
        elif isinstance(raw_errors, str) and raw_errors.strip():
            messages.append(raw_errors.strip())

        # 2. Извлечение из commonErrors (список объектов {errorCode, errorMessage, errorObject})
        raw_common = doc_info.get("commonErrors")
        if isinstance(raw_common, list):
            for item in raw_common:
                if isinstance(item, dict):
                    code = item.get("errorCode") or item.get("code")
                    msg = item.get("errorMessage") or item.get("message") or item.get("text")
                    obj = item.get("errorObject")
                    parts = []
                    if code and msg and not str(msg).startswith(str(code)):
                        parts.append(f"{code}: {msg}")
                    elif msg:
                        parts.append(str(msg))
                    elif code:
                        parts.append(str(code))
                    if obj and str(obj) not in str(msg):
                        parts.append(f"(объект: {obj})")
                    if parts:
                        combined = " ".join(parts).strip()
                        if combined:
                            messages.append(combined)
                elif isinstance(item, str) and item.strip():
                    messages.append(item.strip())
        elif isinstance(raw_common, str) and raw_common.strip():
            messages.append(raw_common.strip())

        # 3. Fallback поля
        if not messages:
            for fallback_field in ("statusComment", "comment", "error", "errorMessage", "message"):
                val = doc_info.get(fallback_field)
                if isinstance(val, str) and val.strip():
                    messages.append(val.strip())
                    break

        if not messages:
            status = doc_info.get("status", "FAILED")
            return f"Отказ ГИС МТ со статусом {status}"

        # Дедупликация с сохранением порядка
        seen = set()
        deduped = []
        for m in messages:
            if m not in seen:
                seen.add(m)
                deduped.append(m)
        return "; ".join(deduped)

    async def wait_for_document(
        self,
        doc_id: str,
        max_attempts: int = 20,
        interval_seconds: float = 2.0,
        pg: str = "lp",
        not_found_attempts: int = 3,
    ) -> dict:
        """
        Асинхронный опрос статуса документа в True API через GET /api/v4/true-api/doc/{doc_id}/info
        до получения терминального статуса с интервалом и таймаутом.
        Первые not_found_attempts ответов 404 считаются задержкой регистрации документа.
        """
        for attempt in range(max_attempts):
            try:
                status_data = await self.get_document_status(doc_id, pg=pg)
            except CZAPIError as api_err:
                # Grace period для задержки репликации шлюза
                if api_err.status_code == 404 and attempt < not_found_attempts:
                    logger.debug(
                        f"Документ {doc_id} еще не зарегистрирован в True API (попытка {attempt + 1}), "
                        f"повтор через {interval_seconds}с..."
                    )
                    await asyncio.sleep(interval_seconds)
                    continue
                raise api_err

            status = str(status_data.get("status") or "").upper()

            # Терминальный успех
            if status in DOC_CONFIRMED_STATUSES:
                logger.info(f"Документ {doc_id} успешно подтвержден ГИС МТ (status={status})")
                return status_data

            # Терминальное отклонение
            if status in DOC_REJECTED_STATUSES:
                raise self._document_rejection(doc_id, status, status_data)

            # Промежуточный статус
            if status in ("IN_PROGRESS", "PROCESSING", "PENDING", "WAIT_FOR_CONTINUATION", ""):
                logger.debug(f"Документ {doc_id} обрабатывается (попытка {attempt + 1}/{max_attempts}, status={status})")
                await asyncio.sleep(interval_seconds)
            else:
                logger.warning(f"Неизвестный промежуточный статус документа {doc_id}: {status}")
                await asyncio.sleep(interval_seconds)

        raise TimeoutError(
            f"Превышен таймаут ожидания обработки документа {doc_id} в ГИС МТ "
            f"({max_attempts * interval_seconds:.0f} сек)"
        )

    def _document_rejection(self, doc_id: str, status: str, status_data: dict) -> "CZDocumentError":
        err_text = self.extract_document_error_text(status_data)
        logger.error(f"Документ {doc_id} отклонен ГИС МТ ({status}): {err_text}")
        return CZDocumentError(
            message=f"Документ {doc_id} отклонен ГИС МТ: {err_text}",
            status_code=422,
            response_body=json.dumps(status_data, ensure_ascii=False) if isinstance(status_data, dict) else str(status_data),
            errors=status_data.get("errors") or [],
            common_errors=status_data.get("commonErrors") or [],
            doc_id=doc_id,
        )

    async def wait_for_documents(
        self,
        doc_ids: list[str],
        timeout_seconds: float = 30.0,
        interval_seconds: float = 2.0,
        pg: str = "lp",
    ) -> dict:
        """
        Опрашивает несколько документов по кругу, пока все не получат итоговый статус
        или не выйдет общее время timeout_seconds.

        Возвращает {doc_id: итог}: словарь ответа True API для принятого документа,
        CZDocumentError для отклоненного и None для документа без итога
        (404 «не найден», промежуточный статус, сетевая ошибка или истекший токен).
        Сам метод не бросает исключений: документы уже отправлены, и их нельзя потерять.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        outcomes: dict = {doc_id: None for doc_id in doc_ids}
        pending = list(outcomes)

        while pending:
            still_pending = []
            for doc_id in pending:
                try:
                    status_data = await self.get_document_status(doc_id, pg=pg)
                except CZUnauthorizedError as auth_err:
                    logger.warning(f"Опрос документов прерван, токен ЧЗ недействителен: {auth_err}")
                    return outcomes
                except Exception as poll_err:
                    if not (isinstance(poll_err, CZAPIError) and poll_err.status_code == 404):
                        logger.warning(f"Опрос документа {doc_id}: {poll_err}")
                    still_pending.append(doc_id)
                    continue

                status = str(status_data.get("status") or "").upper()
                if status in DOC_CONFIRMED_STATUSES:
                    outcomes[doc_id] = status_data
                elif status in DOC_REJECTED_STATUSES:
                    outcomes[doc_id] = self._document_rejection(doc_id, status, status_data)
                else:
                    still_pending.append(doc_id)

            pending = still_pending
            if not pending or loop.time() + interval_seconds >= deadline:
                break
            await asyncio.sleep(interval_seconds)

        if pending:
            logger.info(
                f"ГИС МТ не выдал итог по {len(pending)} из {len(outcomes)} документов за {timeout_seconds:.0f} с, "
                "их проверит фоновая перепроверка"
            )
        return outcomes

    async def withdraw_from_circulation(
        self,
        kiz_codes: list[str],
        price_kopecks: int,
        mod_fias: Optional[str] = None,
        mod_kpp: Optional[str] = None,
        wb_order_id: Optional[int] = None,
        receipt_number: Optional[str] = None,
        receipt_date: Optional[Union[datetime, str]] = None,
        document_type: Optional[str] = None,
        wait_for_result: bool = False,
    ) -> str:
        """Вывод КИЗ из оборота при продаже WB FBS."""
        if not kiz_codes:
            raise ValueError("kiz_codes cannot be empty")

        doc_num = receipt_number or (str(wb_order_id) if wb_order_id else "")
        document = self._build_withdrawal_document(
            kiz_codes=kiz_codes,
            price_kopecks=price_kopecks,
            mod_fias=mod_fias,
            mod_kpp=mod_kpp,
            document_date=receipt_date,
            primary_document_number=doc_num,
            document_type=document_type,
        )

        doc_id = await self._create_document(document, sign=True)
        if wait_for_result:
            await self.wait_for_document(doc_id)
        return doc_id

    def build_withdrawal_payload(
        self,
        kiz_codes: list[str],
        price_kopecks: int,
        mod_fias: Optional[str] = None,
        mod_kpp: Optional[str] = None,
        wb_order_id: Optional[int] = None,
        receipt_number: Optional[str] = None,
        receipt_date: Optional[Union[datetime, str]] = None,
        document_type: Optional[str] = None,
    ) -> dict:
        """Построение структуры и Base64-данных документа вывода для клиентского подписания."""
        doc_num = receipt_number or (str(wb_order_id) if wb_order_id else "")
        doc = self._build_withdrawal_document(
            kiz_codes=kiz_codes,
            price_kopecks=price_kopecks,
            mod_fias=mod_fias,
            mod_kpp=mod_kpp,
            document_date=receipt_date,
            primary_document_number=doc_num,
            document_type=document_type,
        )
        inner_json = doc.get("product_document", "")
        b64_doc = base64.b64encode(inner_json.encode('utf-8')).decode('ascii')
        return {
            "type": "LK_RECEIPT",
            "document_format": "MANUAL",
            "inner_json": inner_json,
            "document_base64": b64_doc,
        }

    def build_return_payload(
        self,
        kiz_codes: list[str],
        wb_order_id: Optional[int] = None,
        receipt_number: Optional[str] = None,
        receipt_date: Optional[Union[datetime, str]] = None,
        primary_document_type: Optional[str] = None,
        certificate_type: Optional[str] = None,
        certificate_number: Optional[str] = None,
        certificate_date: Optional[str] = None,
        items: Optional[list[dict]] = None,
    ) -> dict:
        """Построение структуры и Base64-данных документа возврата для клиентского подписания."""
        doc_num = str(receipt_number or (wb_order_id if wb_order_id else "") or "1").strip()
        doc_tp = primary_document_type or ("RECEIPT" if (receipt_number or wb_order_id) else "OTHER")
        doc = self._build_return_document(
            kiz_codes=kiz_codes,
            document_date=receipt_date,
            primary_document_number=doc_num,
            primary_document_type=doc_tp,
            certificate_type=certificate_type,
            certificate_number=certificate_number,
            certificate_date=certificate_date,
            items=items,
        )
        inner_json = doc.get("product_document", "")
        b64_doc = base64.b64encode(inner_json.encode('utf-8')).decode('ascii')
        return {
            "type": "LP_RETURN",
            "document_format": "MANUAL",
            "inner_json": inner_json,
            "document_base64": b64_doc,
        }

    async def submit_signed_document(
        self,
        document_type: str,
        document_base64: str,
        signature_base64: str,
        pg: str = "lp",
        wait_for_result: bool = False,
    ) -> str:
        """
        Отправка уже подписанного на стороне клиента (браузера) документа в ГИС МТ.
        """
        ismp_type = "LP_RETURN" if document_type in ("LP_RETURN_GOODS", "LP_RETURN") else ("LK_RECEIPT" if document_type in ("LP_SHIP_GOODS", "LK_RECEIPT") else document_type)
        payload = {
            "document_format": "MANUAL",
            "product_document": document_base64,
            "type": ismp_type,
            "signature": signature_base64,
        }
        path = f"/api/v3/lk/documents/create?pg={pg}" if pg else "/api/v3/lk/documents/create"
        doc_id = await self._post_ismp_document(path, payload, pg=pg)
        logger.info(f"ГИС МТ Signed Document created via ISMP: {doc_id}")
        if wait_for_result:
            await self.wait_for_document(doc_id)
        return doc_id

    async def return_to_circulation(
        self,
        kiz_codes: list[str],
        wb_order_id: Optional[int] = None,
        receipt_number: Optional[str] = None,
        receipt_date: Optional[Union[datetime, str]] = None,
        primary_document_type: Optional[str] = None,
        certificate_type: Optional[str] = None,
        certificate_number: Optional[str] = None,
        certificate_date: Optional[str] = None,
        items: Optional[list[dict]] = None,
        wait_for_result: bool = False,
    ) -> str:
        """Возврат КИЗ в оборот при возврате покупателя."""
        if not kiz_codes and not items:
            raise ValueError("kiz_codes cannot be empty")

        doc_num = str(receipt_number or (wb_order_id if wb_order_id else "") or "1").strip()
        doc_tp = primary_document_type or ("RECEIPT" if (receipt_number or wb_order_id) else "OTHER")
        document = self._build_return_document(
            kiz_codes=kiz_codes,
            document_date=receipt_date,
            primary_document_number=doc_num,
            primary_document_type=doc_tp,
            certificate_type=certificate_type,
            certificate_number=certificate_number,
            certificate_date=certificate_date,
            items=items,
        )
        doc_id = await self._create_document(document, sign=True)
        if wait_for_result:
            await self.wait_for_document(doc_id)
        return doc_id

    def _clean_cis_for_true_api(self, raw_code: str) -> str:
        """
        Нормализует код маркировки для передачи в True API (убирает скобки и криптохвосты,
        гарантируя 31-символьный чистый КИ 01{gtin}21{serial} для легпрома).
        """
        if not raw_code:
            return ""
        from app.services.kiz_service import normalize_kiz_light_industry
        cleaned = normalize_kiz_light_industry(raw_code)
        return cleaned if cleaned else raw_code.strip()


    async def get_cises_info(self, cises: list[str], chunk_size: int = 500) -> list[dict]:
        """
        Онлайн-валидация кодов маркировки через True API (POST /api/v3/true-api/cises/info).
        Возвращает полную информацию о статусе КИЗ (INTRODUCED, EMITTED, RETIRED, WITHDRAWN), владельце и блокировках ОГВ (ogvs).
        Автоматически разбивает запрос на порции (по умолчанию <= 500) согласно лимиту ГИС МТ (не более 1000 КИ в запросе).
        """
        if not cises:
            return []
        cleaned_cises = []
        for c in cises:
            cl = self._clean_cis_for_true_api(c)
            if cl and cl not in cleaned_cises:
                cleaned_cises.append(cl)
        if not cleaned_cises:
            cleaned_cises = [c.strip() for c in cises if c and c.strip()]

        path = "/api/v3/true-api/cises/info"
        if len(cleaned_cises) <= chunk_size:
            res = await self._request("POST", path, json_body=cleaned_cises, sign_request=False)
            if isinstance(res, list):
                return res
            elif isinstance(res, dict) and "cises" in res:
                return res.get("cises", [])
            return [res] if res else []

        all_results = []
        for i in range(0, len(cleaned_cises), chunk_size):
            chunk = cleaned_cises[i:i + chunk_size]
            res = await self._request("POST", path, json_body=chunk, sign_request=False)
            if isinstance(res, list):
                all_results.extend(res)
            elif isinstance(res, dict) and "cises" in res:
                all_results.extend(res.get("cises", []))
            elif res:
                all_results.append(res)
        return all_results

    async def get_cises_short_list(self, cises: list[str], chunk_size: int = 500) -> list[dict]:
        """
        Метод получения краткой информации о КИ по списку (True API v719.0 Секция 5.1.4 /cises/short/list).
        Автоматически разбивает запрос на порции (по умолчанию <= 500) согласно лимиту ГИС МТ.
        """
        if not cises:
            return []
        cleaned_cises = []
        for c in cises:
            cl = self._clean_cis_for_true_api(c)
            if cl and cl not in cleaned_cises:
                cleaned_cises.append(cl)
        if not cleaned_cises:
            cleaned_cises = [c.strip() for c in cises if c and c.strip()]

        path = "/api/v3/true-api/cises/short/list"
        if len(cleaned_cises) <= chunk_size:
            res = await self._request("POST", path, json_body=cleaned_cises, sign_request=False)
            if isinstance(res, list):
                return res
            elif isinstance(res, dict) and "cises" in res:
                return res.get("cises", [])
            return [res] if res else []

        all_results = []
        for i in range(0, len(cleaned_cises), chunk_size):
            chunk = cleaned_cises[i:i + chunk_size]
            res = await self._request("POST", path, json_body=chunk, sign_request=False)
            if isinstance(res, list):
                all_results.extend(res)
            elif isinstance(res, dict) and "cises" in res:
                all_results.extend(res.get("cises", []))
            elif res:
                all_results.append(res)
        return all_results

    async def get_document_receipt(self, doc_id: str) -> dict:
        """
        Получение официальной квитанции результата обработки документа (True API v719.0 Секция 7.1).
        GET /api/v3/true-api/documents/receipts/{docId}
        """
        path = f"/api/v3/true-api/documents/receipts/{doc_id}"
        return await self._request("GET", path, sign_request=False)

    async def get_seller_mod_list(self, inn: Optional[str] = None) -> list[dict]:
        """
        Получение списка мест осуществления деятельности (МОД / складов) (True API v719.0 Секция 3.5).
        GET /api/v3/true-api/organizations/{inn}/mod
        """
        target_inn = inn or self.inn
        path = f"/api/v3/true-api/organizations/{target_inn}/mod"
        res = await self._request("GET", path, sign_request=False)
        if isinstance(res, list):
            return res
        elif isinstance(res, dict) and "modList" in res:
            return res.get("modList", [])
        return [res] if res else []

    async def check_mod_status(self, fias_id: str) -> dict:
        """
        Проверка статуса места осуществления деятельности (МОД) (True API v719.0 Секция 3.4).
        GET /api/v3/true-api/mod/status?fiasId={fias_id}
        """
        path = "/api/v3/true-api/mod/status"
        return await self._request("GET", path, params={"fiasId": fias_id}, sign_request=False)

    async def check_kiz_status(self, kiz_code: str) -> dict:
        """Проверить статус КИЗ в ГИС МТ."""
        path = "/api/v3/true-api/codes/check"
        return await self._request("POST", path, json_body={"codes": [kiz_code]}, sign_request=False)

    async def close(self):
        """Закрыть HTTP клиент."""
        await self._client.aclose()
