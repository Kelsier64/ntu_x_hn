"""Store customer image attachments for the screenshot analysis flow."""

from email import policy
from email.parser import BytesParser
from uuid import uuid4

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.core import bank

from . import storage

_MAX_REQUEST = 5 * 1024 * 1024
_SIGNATURES = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}


def get_upload(conn, customer_id, attachment_id):
    if not storage.initialized(conn):
        return None
    return conn.execute(
        "SELECT media_type, content FROM customer_uploads WHERE customer_id = ? AND id = ?",
        (customer_id, attachment_id),
    ).fetchone()


def _save(customer_id, media_type, content):
    with storage.write() as conn:
        if bank.get_customer(conn, customer_id) is None:
            raise HTTPException(403, "找不到此客戶")
        attachment_id = uuid4().hex
        conn.execute("INSERT INTO customer_uploads VALUES (?, ?, ?, ?)",
                     (attachment_id, customer_id, media_type, content))
    return {"attachment_id": attachment_id}


async def upload(request: Request, customer_id: str):
    content_type = request.headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().lower() != "multipart/form-data" or "\n" in content_type or "\r" in content_type:
        raise HTTPException(415, "請上傳一張圖片")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_REQUEST:
            raise HTTPException(413, "圖片上傳超過 5 MB")
        body.extend(chunk)
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body,
    )
    files = [part for part in message.iter_parts() if part.get_filename()]
    if message.defects or len(files) != 1:
        raise HTTPException(422, "請上傳一張圖片")
    file = files[0]
    media_type, content = file.get_content_type(), file.get_payload(decode=True)
    if (file.defects or not content or not content.startswith(_SIGNATURES.get(media_type, ()))
            or (media_type == "image/webp" and content[8:12] != b"WEBP")):
        raise HTTPException(415, "請使用 PNG、JPEG、GIF 或 WebP 圖片")
    return await run_in_threadpool(_save, customer_id, media_type, content)
