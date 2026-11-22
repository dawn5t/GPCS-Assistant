import os

import pytest
from LegacyPlanning import planned_app


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch, tmp_path):
    for name in os.environ:
        if name.startswith("GPCS_ASSISTANT_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)

# Legacy retrieval tests receive frozen, explicit model proposals. Planner and
# provider tests deliberately keep their own transports and are never wrapped.
@pytest.fixture(autouse=True)
def legacy_query_plans(request, monkeypatch):
    modules = {'test_query', 'test_global_query', 'test_research_queries', 'test_discovery_pages',
               'test_visible_fields', 'test_history', 'test_dialogue', 'test_bilingual_queries', 'test_brief_answer'}
    module = request.module
    if request.node.name == 'test_sample_followup_keeps_selected_scope_when_model_names_same_experiment':
        return
    if module.__name__.split('.')[-1] == 'test_global_query' and request.node.name.startswith('test_model_'):
        return
    if module.__name__.split('.')[-1] not in modules or not hasattr(module, 'create_app'):
        return
    original = module.create_app
    monkeypatch.setattr(module, 'create_app', lambda config, **kwargs: planned_app(original, config, **kwargs))
