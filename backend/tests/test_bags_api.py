"""API tests for bag breakage, repair sign-off, pickup and claimable export.

The tests run against a throwaway SQLite database and drive the real FastAPI
app.  The worker is executed inline because no Redis/worker is running here.
"""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from src.main import app
    with TestClient(app) as test_client:
        yield test_client


def login(client, email):
    response = client.post('/api/auth/login', json={'email': email, 'password': 'Demo-2611!'})
    assert response.status_code == 200
    return {'Authorization': 'Bearer ' + response.json()['access_token']}


def approved_run(client, admin, analyst, settings=None):
    from src.services.execution import claim, execute
    datasets = client.get('/api/datasets', headers=admin).json()
    run_id = client.post('/api/runs', json={'label': 'demo shift', 'dataset_id': datasets[0]['id'],
                                            'settings': settings or {}}, headers=analyst).json()['id']
    execute(claim())
    assert client.post(f'/api/runs/{run_id}/review', json={'decision': 'approved', 'note': '核对完成'},
                       headers=admin).status_code == 201
    return run_id


def inventory(client, run_id, headers):
    return client.get(f'/api/runs/{run_id}/bags', headers=headers).json()


def test_bag_endpoints_require_approval(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    datasets = client.get('/api/datasets', headers=admin).json()
    run_id = client.post('/api/runs', json={'label': 'pending run', 'dataset_id': datasets[0]['id'],
                                            'settings': {}}, headers=analyst).json()['id']
    assert client.get(f'/api/runs/{run_id}/bags', headers=admin).status_code == 404


def test_inventory_lists_ready_bags_and_held_spares(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    run_id = approved_run(client, admin, analyst)
    data = inventory(client, run_id, admin)
    statuses = {row['bag_id']: row['status'] for row in data['bags']}
    assert statuses == {'K05-G01': 'packed', 'K05-G02': 'packed', 'K05-G03': 'packed'}
    assert data['spares_available'] == ['NOV25-MIX-01', 'NOV25-MIX-02']


def test_breakage_rejects_foreign_and_repeated_pieces(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    run_id = approved_run(client, admin, analyst)
    bag = inventory(client, run_id, admin)['bags'][0]
    other = inventory(client, run_id, admin)['bags'][1]['pieces'][0]
    assert client.post(f'/api/runs/{run_id}/bags/{bag["bag_id"]}/breakage',
                       json={'piece_ids': [other]}, headers=analyst).status_code == 422
    piece = bag['pieces'][0]
    assert client.post(f'/api/runs/{run_id}/bags/{bag["bag_id"]}/breakage',
                       json={'piece_ids': [piece]}, headers=analyst).status_code == 201
    assert client.post(f'/api/runs/{run_id}/bags/{bag["bag_id"]}/breakage',
                       json={'piece_ids': [piece]}, headers=analyst).status_code == 422


def test_stale_sign_off_is_rejected_with_fresh_plan(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    run_id = approved_run(client, admin, analyst)
    bag = inventory(client, run_id, admin)['bags'][0]
    client.post(f'/api/runs/{run_id}/bags/{bag["bag_id"]}/breakage',
                json={'piece_ids': [bag['pieces'][0]]}, headers=analyst)
    plan = client.get(f'/api/runs/{run_id}/repair-plan', headers=admin).json()
    response = client.post(f'/api/runs/{run_id}/repair-plan',
                           json={'request_id': 'stale-request', 'expected_hash': '0' * 64}, headers=admin)
    assert response.status_code == 409
    assert response.json()['detail']['plan']['plan_hash'] == plan['plan_hash']


def test_replenishment_retry_is_idempotent(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    run_id = approved_run(client, admin, analyst)
    bag = inventory(client, run_id, admin)['bags'][0]
    client.post(f'/api/runs/{run_id}/bags/{bag["bag_id"]}/breakage',
                json={'piece_ids': [bag['pieces'][0]]}, headers=analyst)
    plan = client.get(f'/api/runs/{run_id}/repair-plan', headers=admin).json()
    payload = {'request_id': 'replenish-1', 'expected_hash': plan['plan_hash']}
    first = client.post(f'/api/runs/{run_id}/repair-plan', json=payload, headers=admin)
    after_first = inventory(client, run_id, admin)
    second = client.post(f'/api/runs/{run_id}/repair-plan', json={'request_id': 'replenish-1'}, headers=admin)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()['applied'] == second.json()['applied']
    assert inventory(client, run_id, admin) == after_first


def test_pickup_and_download_rules(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    viewer = login(client, 'viewer@demo.local')
    run_id = approved_run(client, admin, analyst)
    data = inventory(client, run_id, admin)
    first, second = data['bags'][0]['bag_id'], data['bags'][1]['bag_id']
    # break one piece in the second bag -> it must stop being downloadable
    client.post(f'/api/runs/{run_id}/bags/{second}/breakage',
                json={'piece_ids': [data['bags'][1]['pieces'][0]]}, headers=analyst)
    export = client.get(f'/api/runs/{run_id}/export/kit_bags', headers=viewer)
    assert export.status_code == 200
    downloadable = {line.split(',')[0] for line in export.text.splitlines()[1:]}
    assert downloadable == {row['bag_id'] for row in data['bags'] if row['bag_id'] != second}
    # viewer may not pick up; analyst may claim an intact bag once
    assert client.post(f'/api/runs/{run_id}/bags/{first}/claim', headers=viewer).status_code == 403
    assert client.post(f'/api/runs/{run_id}/bags/{first}/claim', headers=analyst).status_code == 200
    assert client.post(f'/api/runs/{run_id}/bags/{first}/claim', headers=analyst).status_code == 200
    assert client.post(f'/api/runs/{run_id}/bags/{first}/claim', headers=admin).status_code == 409
    export = client.get(f'/api/runs/{run_id}/export/kit_bags', headers=viewer)
    assert export.text.splitlines()[0].startswith('﻿bag_id,group_id')
    assert client.post(f'/api/runs/{run_id}/bags/{second}/claim', headers=analyst).status_code == 409


def test_repaired_bag_becomes_downloadable_again(client):
    admin = login(client, 'admin@demo.local')
    analyst = login(client, 'analyst@demo.local')
    viewer = login(client, 'viewer@demo.local')
    # Pin the 5-cut and loosen the distance so the held MIX-01 piece restores a bag.
    run_id = approved_run(client, admin, analyst,
                          {'min_clusters': 5, 'max_clusters': 5, 'max_ward_distance': 2.0})
    data = inventory(client, run_id, admin)
    target = data['bags'][0]
    client.post(f'/api/runs/{run_id}/bags/{target["bag_id"]}/breakage',
                json={'piece_ids': [target['pieces'][0]]}, headers=analyst)
    offline = client.get(f'/api/runs/{run_id}/export/kit_bags', headers=viewer).text
    assert target['bag_id'] not in {line.split(',')[0] for line in offline.splitlines()[1:]}
    plan = client.get(f'/api/runs/{run_id}/repair-plan', headers=admin).json()
    assert plan['bags'][0]['action'] == 'repair'
    applied = client.post(f'/api/runs/{run_id}/repair-plan',
                          json={'request_id': 'repair-run-1', 'expected_hash': plan['plan_hash']},
                          headers=admin)
    assert applied.status_code == 201
    assert plan['bags'][0]['ward_distance_after'] <= 2.0
    restored = client.get(f'/api/runs/{run_id}/export/kit_bags', headers=viewer).text
    assert target['bag_id'] in {line.split(',')[0] for line in restored.splitlines()[1:]}
    assert client.post(f'/api/runs/{run_id}/bags/{target["bag_id"]}/claim',
                       headers=analyst).status_code == 200
