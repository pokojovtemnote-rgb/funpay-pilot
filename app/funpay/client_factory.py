from __future__ import annotations

from app.core.models import FpAccount
from app.core.security import decrypt_golden_key, decrypt_proxy
from app.funpay.client import FunPayClient


def build_client_for_account(account: FpAccount) -> FunPayClient:
    """Собрать FunPayClient для записи аккаунта, расшифровав секреты на лету."""
    golden_key = decrypt_golden_key(account.golden_key_enc)
    proxy_url: str | None = None
    if account.proxy_url:
        proxy_url = decrypt_proxy(account.proxy_url)
    client = FunPayClient(
        golden_key,
        account.user_agent,
        proxy_url=proxy_url,
        account_key=f"account-{account.id}",
    )
    if account.fp_user_id:
        client.user_id = str(account.fp_user_id)
    return client
