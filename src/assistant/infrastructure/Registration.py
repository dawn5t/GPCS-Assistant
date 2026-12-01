"""Shared response fields and pre-write failures of the GPCS register endpoints."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


# GPCS rejects invalid request fields and unauthorized registration before writing.
REGISTRATION_REJECTION_STATUSES = frozenset({400, 401, 403, 422})
RegistrationID = Annotated[int, Field(ge=0)]

# Core also uses message for raw exceptions, including paths on the target server.
USER_REJECTION_MESSAGES = frozenset({
    'missing dataset name', '缺少数据集名称',
    'missing experimental targets in the file', '文件中缺少测试目标',
    'missing context identities in the file', '文件中缺少遗传背景编号',
    'missing method name', '缺少方法名',
    'missing part name', '缺少元件名',
    'invalid part functionality', '元件功能错误',
    'missing context name', '缺少遗传背景名',
    'missing host name', '缺少宿主名称',
})


class RegistrationResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    message: str = ''

    def rejection_message(self, fallback: str) -> str:
        return self.message if self.message in USER_REJECTION_MESSAGES else fallback
