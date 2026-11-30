"""Compose the HTTP application and its explicit dependencies."""
import hashlib
from contextlib import asynccontextmanager
from time import perf_counter

import httpx
from fastapi import FastAPI

from assistant.Settings import Settings
from assistant.application.agent.Assistant import Assistant
from assistant.application.conversation.Conversation import Conversations
from assistant.application.upload.ExperimentDrafts import ExperimentDrafts
from assistant.application.upload.ExperimentUpload import ExperimentUpload
from assistant.contracts.Upload import UploadProfile
from assistant.infrastructure.DraftStore import DraftStore
from assistant.infrastructure.ExperimentClient import ExperimentClient
from assistant.infrastructure.History import History
from assistant.infrastructure.ModelClient import Model
from assistant.infrastructure.UploadReceipt import UploadReceipts
from assistant.service.Routes import register_routes
from assistant.service.UploadRoutes import register_upload_routes


def create_app(settings=None, *, gpcs_transport=None, model_transport=None, upload_transport=None, clock=perf_counter):
    config = settings if settings is not None else Settings()
    upload = None
    drafts = None
    upload_http = None
    if config.upload_profile:
        profile = UploadProfile.model_validate_json(config.upload_profile.read_bytes())
        authorization = config.upload_authorization.get_secret_value() if config.upload_authorization else ''
        target = str(config.upload_url).rstrip('/') + '/'
        scope = hashlib.sha256(f'{target}\0{config.upload_target_key}'.encode()).hexdigest()
        upload_http = httpx.AsyncClient(base_url=target, transport=upload_transport, trust_env=False,
                                        timeout=config.gpcs_timeout,
                                        headers={'Authorization': authorization} if authorization else {})
        upload = ExperimentUpload(
            ExperimentClient(upload_http, config.response_bytes, config.upload_catalog_pages),
            UploadReceipts(config.upload_directory), profile, scope, config.upload_operator_key,
            max_rows=config.upload_rows,
            max_unpacked_bytes=config.upload_unpacked_bytes, max_objects=config.upload_objects,
            deadline=config.upload_deadline,
        )
        drafts = ExperimentDrafts(
            upload, DraftStore(config.upload_directory, scope, config.upload_operator_key),
            lambda request_id: Model(config, model_transport, request_id=request_id),
        )

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            if upload_http is not None:
                await upload_http.aclose()

    app = FastAPI(title='GPCS Assistant', lifespan=lifespan)
    history = History(config)
    conversations = Conversations(config, clock, history)
    assistant = Assistant(config, gpcs_transport, model_transport)
    register_routes(app, config, assistant, conversations, history, gpcs_transport=gpcs_transport)
    register_upload_routes(app, config, upload, drafts)
    return app
