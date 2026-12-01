"""Identity checks for the simulated customer and demo tokens."""

from typing import Annotated

from fastapi import Depends, Header, HTTPException

Authorization = Annotated[str | None, Header()]


def _token(authorization: str | None) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="需要登入")
    return token


def customer_identity(authorization: Authorization = None) -> str:
    token = _token(authorization)
    customer_id = token.removeprefix("cust-")
    if not token.startswith("cust-") or not customer_id:
        raise HTTPException(status_code=403, detail="這項操作需要客戶本人確認")
    return customer_id


def demo_identity(authorization: Authorization = None) -> None:
    if _token(authorization) != "demo":
        raise HTTPException(status_code=403, detail="只有模擬控制台可以查看驗證碼")


Customer = Annotated[str, Depends(customer_identity)]
