"""Check the disposable browser boundary without requiring a Docker daemon."""

import json
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1] / "scripts" / "persistence"


def test_realm_has_only_the_code_client_and_synthetic_users():
    realm = json.loads((ROOT / "realm.json").read_text(encoding="utf-8"))
    client, = realm["clients"]
    assert realm["realm"] == "synthetic" and not realm["registrationAllowed"]
    assert client["clientId"] == "graphrag-login" and client["standardFlowEnabled"]
    assert not any(client[k] for k in ("publicClient", "implicitFlowEnabled",
                                       "directAccessGrantsEnabled", "serviceAccountsEnabled"))
    assert client["redirectUris"] == ["http://127.0.0.1:8765/callback"]
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["secret"] == "${CLIENT_PASSWORD}"
    mapper, = client["protocolMappers"]
    assert mapper["protocolMapper"] == "oidc-audience-mapper"
    assert mapper["config"]["included.client.audience"] == client["clientId"]
    assert mapper["config"]["access.token.claim"] == "true"
    assert {u["username"] for u in realm["users"]} == {"alice", "bob"}
    for user in realm["users"]:
        credential, = user["credentials"]
        assert credential["value"] == "${" + user["username"].upper() + "_PASSWORD}"


def test_browser_service_has_no_admin_or_graph_capability():
    config = yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))
    services = config["services"]
    login = services["login-test"]
    assert set(login["environment"]) == {
        "HOME", "CLIENT_PASSWORD", "AUDIT_WRITER_PASSWORD", "ALICE_PASSWORD", "BOB_PASSWORD",
    }
    assert set(login["networks"]) == {"login", "login-audit"}
    assert set(services["keycloak"]["networks"]) == {"identity", "login"}
    assert services["identity-db"]["networks"] == ["identity"]
    assert set(services["postgres"]["networks"]) == {"default", "login-audit"}
    assert all(n["internal"] for n in config["networks"].values())
    assert all("ports" not in s for s in services.values())
    assert "volumes" not in login and "privileged" not in login
