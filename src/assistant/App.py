"""Compose the HTTP application and its explicit dependencies."""
import hashlib
from contextlib import asynccontextmanager
from time import perf_counter

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from assistant.Settings import Settings
from assistant.application.agent.Assistant import Assistant
from assistant.application.conversation.Conversation import Conversations
from assistant.application.upload.BatchObjects import BatchObjects, ObjectDrafts as BatchObjectDrafts
from assistant.application.upload.BatchPlanning import BatchPlanning
from assistant.application.upload.BatchRegistration import BatchRegistration
from assistant.application.upload.ContextDrafts import ContextDrafts
from assistant.application.upload.ExperimentDrafts import ExperimentDrafts
from assistant.application.upload.ExperimentReferences import ExperimentReferences, ObjectDrafts
from assistant.application.upload.ExperimentUpload import ExperimentUpload
from assistant.application.upload.MethodDrafts import MethodDrafts
from assistant.application.upload.PartDrafts import PartDrafts
from assistant.contracts.Part import PartNameApproval
from assistant.contracts.Batch import BatchLimits
from assistant.contracts.DraftReferences import ReferenceKind
from assistant.contracts.Upload import UploadProfile
from assistant.infrastructure.BatchStore import BatchStore
from assistant.infrastructure.ContextClient import ContextClient
from assistant.infrastructure.ContextDraftStore import ContextDraftStore
from assistant.infrastructure.DraftStore import DraftStore
from assistant.infrastructure.ExperimentClient import ExperimentClient
from assistant.infrastructure.History import History
from assistant.infrastructure.MethodClient import MethodClient
from assistant.infrastructure.MethodDraftStore import MethodDraftStore
from assistant.infrastructure.ModelClient import Model
from assistant.infrastructure.PartClient import PartClient
from assistant.infrastructure.PartDraftStore import PartDraftStore
from assistant.infrastructure.UploadReceipt import UploadReceipts
from assistant.service.BatchRoutes import register_batch_routes
from assistant.service.ContextRoutes import register_context_routes
from assistant.service.MethodRoutes import register_method_routes
from assistant.service.PartRoutes import register_part_routes
from assistant.service.Routes import register_routes
from assistant.service.UploadRoutes import register_upload_routes


def create_app(settings=None, *, gpcs_transport=None, model_transport=None, upload_transport=None, clock=perf_counter):
    config = settings if settings is not None else Settings()
    upload = None
    drafts = None
    methods = None
    parts = None
    contexts = None
    batches = None
    batch_limits = None
    upload_http = None
    profile = UploadProfile.model_validate_json(config.upload_profile.read_bytes()) if config.upload_profile else None
    if profile or config.upload_entry_types:
        authorization = config.upload_authorization.get_secret_value() if config.upload_authorization else ''
        target = str(config.upload_url).rstrip('/') + '/'
        scope = hashlib.sha256(f'{target}\0{config.upload_target_key}'.encode()).hexdigest()
        upload_http = httpx.AsyncClient(base_url=target, transport=upload_transport, trust_env=False,
                                        timeout=config.gpcs_timeout,
                                        headers={'Authorization': authorization} if authorization else {})
        if profile:
            upload = ExperimentUpload(
                ExperimentClient(upload_http, config.response_bytes, config.upload_catalog_pages),
                UploadReceipts(config.upload_directory), profile, scope, config.upload_operator_key,
                max_rows=config.upload_rows,
                max_unpacked_bytes=config.upload_unpacked_bytes, max_objects=config.upload_objects,
                deadline=config.upload_deadline,
            )
        label = config.upload_target_label or (profile.targetLabel if profile else config.upload_target_key)
        if 'method' in config.upload_entry_types:
            methods = MethodDrafts(
                MethodClient(upload_http, config.response_bytes, config.upload_catalog_pages, config.upload_objects),
                MethodDraftStore(config.upload_directory, scope, config.upload_operator_key),
                label, deadline=config.upload_deadline,
            )
        if 'part' in config.upload_entry_types:
            approval_path = config.upload_part_name_approvals
            approvals = (TypeAdapter(list[PartNameApproval]).validate_json(approval_path.read_bytes())
                         if approval_path is not None else [])
            parts = PartDrafts(
                PartClient(upload_http, config.response_bytes, config.upload_max_bytes,
                           config.upload_catalog_pages, config.upload_objects),
                PartDraftStore(config.upload_directory, scope, config.upload_operator_key),
                label, deadline=config.upload_deadline, name_approvals=approvals,
            )
        if 'context' in config.upload_entry_types:
            contexts = ContextDrafts(
                ContextClient(upload_http, config.response_bytes, config.upload_catalog_pages),
                ContextDraftStore(config.upload_directory, scope, config.upload_operator_key),
                label, deadline=config.upload_deadline,
            )
        if upload:
            object_drafts: dict[ReferenceKind, ObjectDrafts] = {}
            if methods is not None:
                object_drafts['method'] = methods
            if parts is not None:
                object_drafts['part'] = parts
            if contexts is not None:
                object_drafts['context'] = contexts
            drafts = ExperimentDrafts(
                upload, DraftStore(config.upload_directory, scope, config.upload_operator_key),
                lambda request_id: Model(config, model_transport, request_id=request_id),
                ExperimentReferences(upload.client, object_drafts, config.upload_deadline, config.upload_objects),
            )
            if config.upload_batch_enabled:
                batch_limits = BatchLimits(maxFiles=config.upload_batch_files, maxFileBytes=config.upload_max_bytes,
                                           maxTotalBytes=config.upload_batch_bytes)
                batch_store = BatchStore(config.upload_directory, scope, config.upload_operator_key,
                                         upload.profile.targetLabel, batch_limits)
                objects = BatchObjects(upload.client, BatchObjectDrafts(methods, parts, contexts), config.upload_deadline)
                model_factory = None
                if config.upload_batch_model:
                    def model_factory(request_id):
                        return Model(config, model_transport, request_id=request_id)
                planner = BatchPlanning(upload, objects, config.upload_batch_parallelism, model_factory)
                batches = BatchRegistration(batch_store, planner, upload, objects, config.upload_batch_parallelism)

    @asynccontextmanager
    async def lifespan(app):
        try:
            if batches is not None:
                batches.start_pending()
            yield
        finally:
            if batches is not None:
                await batches.close()
            if upload_http is not None:
                await upload_http.aclose()

    app = FastAPI(title='GPCS Assistant', lifespan=lifespan)
    history = History(config)
    conversations = Conversations(config, clock, history)
    assistant = Assistant(config, gpcs_transport, model_transport)
    register_routes(app, config, assistant, conversations, history, gpcs_transport=gpcs_transport)
    register_upload_routes(app, config, upload, drafts, batch_limits=batch_limits)
    register_method_routes(app, config, methods)
    register_part_routes(app, config, parts)
    register_context_routes(app, config, contexts)
    if batches is not None:
        register_batch_routes(app, config, batch_store, batches)
    return app
