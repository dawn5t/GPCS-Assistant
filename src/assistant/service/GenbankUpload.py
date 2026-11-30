"""Read a bounded GenBank filename and original beside typed multipart metadata."""

from asyncio import timeout
from pathlib import PurePosixPath
from typing import TypeVar

from fastapi import HTTPException, Request
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile


METADATA_BYTES = 32 * 1024
MULTIPART_OVERHEAD_BYTES = 16 * 1024
FILE_REQUEST = {'requestBody': {'required': True, 'content': {'multipart/form-data': {'schema': {
    'type': 'object', 'required': ['file', 'data'], 'additionalProperties': False,
    'properties': {'file': {'type': 'string', 'format': 'binary'}, 'data': {'type': 'string'}},
}}}}}
Fields = TypeVar('Fields', bound=BaseModel)


async def read_genbank_upload(request: Request, schema: type[Fields], *,
                              max_file_bytes: int, deadline: float,
                              suffixes: frozenset[str], timeout_detail: str) -> tuple[Fields, str, bytes]:
    if request.headers.get('Content-Type', '').split(';')[0].lower() != 'multipart/form-data':
        raise HTTPException(status_code=415, detail='Expected a multipart file and JSON data field')
    length = request.headers.get('Content-Length', '')
    maximum_body = max_file_bytes + METADATA_BYTES + MULTIPART_OVERHEAD_BYTES
    if not length.isascii() or not length.isdecimal() or len(length) > 12:
        raise HTTPException(status_code=411, detail='A bounded Content-Length is required')
    if int(length) > maximum_body:
        raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        received += len(message.get('body', b''))
        if received > maximum_body:
            raise HTTPException(status_code=413, detail='Request exceeds the configured size limit')
        return message

    limited = Request(request.scope, receive=receive)
    try:
        async with timeout(deadline), limited.form(max_files=1, max_fields=1) as form:
            file = form.get('file')
            metadata = form.get('data')
            if len(form) != 2 or not isinstance(file, UploadFile) or not isinstance(metadata, str):
                raise HTTPException(status_code=400, detail='Expected exactly one file and one JSON data field')
            filename = file.filename
            if (not filename or len(filename) > 200 or any(char in filename for char in '/\\')
                    or any(ord(char) < 32 or ord(char) == 127 for char in filename)):
                raise HTTPException(status_code=400, detail='Invalid original file name')
            if PurePosixPath(filename).suffix.lower() not in suffixes:
                raise HTTPException(status_code=415, detail='Expected a .gb or .gbk GenBank file')
            if len(metadata.encode('utf-8')) > METADATA_BYTES:
                raise HTTPException(status_code=413, detail='The metadata exceeds its size limit')
            content = await file.read(max_file_bytes + 1)
            if len(content) > max_file_bytes:
                raise HTTPException(status_code=413, detail='The original exceeds the configured file size limit')
    except TimeoutError as exc:
        raise HTTPException(status_code=408, detail=timeout_detail) from exc
    try:
        return schema.model_validate_json(metadata), filename, content
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=[
            {'loc': ['body', 'data', *item['loc']], 'msg': item['msg'], 'type': item['type']}
            for item in exc.errors(include_input=False, include_context=False, include_url=False)
        ]) from exc
