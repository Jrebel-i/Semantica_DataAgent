import json

import pytest
from test_api import client  # noqa: F401

from semantica_dataagent.db import ProjectSetting, sessions

URL = '/api/v1/settings/ontology-schema'
TEMPLATE = {'version': '1', 'activated_at': 'now', 'activated_by': 'user', 'schema': {'Concept': {'properties': {'name': {'description': '名称'}}}}}


@pytest.mark.parametrize('values, expected', [
    ({'ontology_template': json.dumps(TEMPLATE), 'semantic_template': json.dumps(TEMPLATE)}, (TEMPLATE, TEMPLATE)),
    ({'ontology_template': json.dumps(TEMPLATE)}, (TEMPLATE, None)),
    ({}, (None, None)),
    ({'ontology_template': '{bad', 'semantic_template': json.dumps(TEMPLATE)}, (None, TEMPLATE)),
])
def test_templates(client, values, expected):
    http, token = client
    with sessions()() as db:
        for key, value in values.items():
            db.add(ProjectSetting(project_id='default', key=key, value=value))
        db.commit()
    response = http.get(URL, headers={'Authorization': f'Bearer {token}'})
    assert response.status_code == 200
    assert response.json() == dict(zip(('ontology_template', 'semantic_template'), expected))


def test_authentication(client):
    http, _ = client
    assert http.get(URL).status_code == 401
