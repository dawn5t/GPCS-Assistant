"""Bound multipart transfers containing a single original file."""

from asyncio import timeout
from pathlib import PurePosixPath

from fastapi import HTTPException, Request
from starlette.datastructures import UploadFile


FILE_REQUEST = {
    'requestBody': {
        'required': True,
        'content': {'multipart/form-data': {'schema': {
            'type': 'object', 'required': ['file'], 'additionalProperties': False,
            'properties': {'file': {'type': 'string', 'format': 'binary'}},
        }}},
    },
}
MULTIPART_OVERHEAD_BYTES = 16 * 1024


async def read_upload_file(request: Request, *, max_bytes: int, deadline: float,
                           suffixes: tuple[str, ...], type_detail: str) -> tuple[str, bytes]:
    if request.headers.get('Content-Type', '').split(';')[0].lower() != 'multipart/form-data':
        raise HTTPException(status_code=415, detail='Expected one multipart file')
    max_body = max_bytes + MULTIPART_OVERHEAD_BYTES
    length = request.headers.get('Content-Length', '')
    if not length.isascii() or not length.isdecimal() or len(length) > 12:
        raise HTTPException(status_code=411, detail='A bounded Content-Length is required')
    if int(length) > max_body:
        raise HTTPException(status_code=413, detail='Upload exceeds the configured size limit')
    consumed = 0

    async def bounded_receive():
        nonlocal consumed
        message = await request.receive()
        consumed += len(message.get('body', b''))
        if consumed > max_body:
            raise HTTPException(status_code=413, detail='Upload exceeds the configured size limit')
        return message

    limited = Request(request.scope, receive=bounded_receive)
    try:
        async with timeout(deadline), limited.form(max_files=1, max_fields=0) as form:
            file = form.get('file')
            if len(form) != 1 or not isinstance(file, UploadFile) or not file.filename:
                raise HTTPException(status_code=400, detail='Expected one file field')
            name = PurePosixPath(file.filename.replace('\\', '/')).name
            if not name or len(name) > 200 or any(ord(char) < 32 for char in name):
                raise HTTPException(status_code=400, detail='Invalid filename')
            if not name.lower().endswith(suffixes):
                raise HTTPException(status_code=415, detail=type_detail)
            source = await file.read(max_bytes + 1)
            if len(source) > max_bytes:
                raise HTTPException(status_code=413, detail='File exceeds the configured size limit')
    except TimeoutError as exc:
        raise HTTPException(status_code=408, detail='File transfer timed out') from exc
    return name, source
