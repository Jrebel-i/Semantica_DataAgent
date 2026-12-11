import json

from test_api import client  # noqa: F401 - reuse the authenticated app fixture

from semantica_dataagent.db import Setting, sessions
from semantica_dataagent.template_contract import (
    ONTOLOGY_TEMPLATE_KEY,
    SEMANTIC_TEMPLATE_KEY,
    load_default_template,
)

URL = "/api/v1/settings/ontology-schema"


def test_defaults_returned_when_not_configured(client):  # noqa: F811
    http, token = client
    response = http.get(URL, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    body = response.json()
    for key in (ONTOLOGY_TEMPLATE_KEY, SEMANTIC_TEMPLATE_KEY):
        template = body[key]
        assert template["template_version"] == 1
        assert template["fields"]
        assert template["schema"]["$defs"]
    concept = body[ONTOLOGY_TEMPLATE_KEY]["schema"]["$defs"]["Concept"]["properties"]
    assert "display_name" in concept
    metric = body[SEMANTIC_TEMPLATE_KEY]["schema"]["$defs"]["MetricDefinition"][
        "properties"
    ]
    assert "unsupported_dimensions" in metric


def test_stored_template_returned(client):  # noqa: F811
    http, token = client
    template = load_default_template(ONTOLOGY_TEMPLATE_KEY)
    with sessions().begin() as db:
        db.add(Setting(key=ONTOLOGY_TEMPLATE_KEY, value=json.dumps(template)))
    response = http.get(URL, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()[ONTOLOGY_TEMPLATE_KEY]["template_version"] == 1


def test_corrupt_stored_template_reads_as_none(client):  # noqa: F811
    http, token = client
    with sessions().begin() as db:
        db.add(Setting(key=ONTOLOGY_TEMPLATE_KEY, value="{bad"))
    response = http.get(URL, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()[ONTOLOGY_TEMPLATE_KEY] is None


def test_authentication(client):  # noqa: F811
    http, _ = client
    assert http.get(URL).status_code == 401
    assert http.put(URL, json={"ontology_template": {"fields": []}}).status_code == 401
