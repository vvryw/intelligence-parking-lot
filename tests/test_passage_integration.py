"""Focused API/worker checks with simulated transport and a test JPEG."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import cv2
import httpx
import numpy as np
import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from app.main import decode_upload
from app.parking_api import parking_router
from app.parking_recognition import ParkingRecognition
from app.passage_api import passage_router
from app.passage_store import PHYSICAL_INFERRED_TEST, SIMULATION, PassageParkingStore
from app.pipeline import ParkingAIPipeline
from app.schemas import OCRResult, VehicleResult
from app.supabase_parking import SupabaseParkingStore
from scripts.run_passage_worker import ACK, ARRIVAL, COMMAND, FEEDBACK, FEEDBACK_ACK, PassageWorker
from scripts.sync_passage_supabase import sync_next_passage


def now():
    return datetime.now(timezone.utc)


def event(aid, **payload):
    return {"schema_version": 1, "event_id": uuid4().hex, "producer_id": "sensor-gateway",
            "occurred_at": now().isoformat(), "arrival_id": aid, **payload}


def arrival(aid, camera):
    return event(aid, direction=camera, trigger="ultrasonic")


def feedback(aid, direction, command_id=None, *, success=True):
    return event(aid, direction=direction, command_id=command_id, state="completed" if success else "hold",
                 passage_confirmed=success, simulation=True, reason=None)


class TestClock:
    __test__ = False

    def verified(self):
        return True

    def __call__(self):
        return now()


class RecognitionFixture:
    engine = "test-ocr"
    min_confidence = 0.6

    def detect(self, image):
        return VehicleResult(vehicle_type="car", confidence=0.9, needs_review=False, plate_bbox=(4, 4, 40, 20))

    def read(self, image, bbox):
        return OCRResult(text="ME204", confidence=.9, bbox=bbox, status="success")


def make_joint(tmp_path, monkeypatch, gate_mode):
    monkeypatch.setenv("PARKING_PASSAGE_KEY", "only-test-key")
    monkeypatch.setenv("GEMINI_EXIT_PLATE_BOX", "false")
    recognition = RecognitionFixture()
    pipeline = ParkingAIPipeline(vehicle_detector=recognition, ocr_reader=recognition)
    store = PassageParkingStore(tmp_path / "parking.sqlite3", tmp_path / "photos", gate_mode)
    app = FastAPI()
    app.include_router(passage_router(store))
    app.include_router(parking_router(ParkingRecognition(pipeline, store), decode_upload))
    frames, published = [], []
    frame = np.zeros((60, 90, 3), np.uint8)
    cv2.rectangle(frame, (4, 4), (40, 20), (255, 255, 255), -1)
    jpeg = cv2.imencode(".jpg", frame)[1].tobytes()

    @app.get("/camera/snapshot")
    def snapshot(camera: str):
        frames.append(camera)
        return Response(jpeg, media_type="image/jpeg")

    with TestClient(app, headers={"X-Passage-Key": "only-test-key"}) as http:
        worker = PassageWorker(http, lambda topic, body: published.append((topic, json.loads(body))), TestClock(), {}, gate_mode)
        worker.preflight()
        yield http, worker, frames, published, store


@pytest.fixture
def joint(tmp_path, monkeypatch):
    yield from make_joint(tmp_path, monkeypatch, SIMULATION)


@pytest.fixture
def physical(tmp_path, monkeypatch):
    yield from make_joint(tmp_path / "physical", monkeypatch, PHYSICAL_INFERRED_TEST)


def wire(worker, topic, message):
    worker.receive(topic, json.dumps(message).encode(), False)


def reserve(worker, published, aid="entrance-1"):
    message = arrival(aid, "entrance")
    wire(worker, ARRIVAL, message)
    worker.tick()
    topic, command = published[-1]
    assert topic == COMMAND
    return message, command


def lane_status(http, aid):
    result = http.get(f"/parking/passage/arrivals/{aid}")
    result.raise_for_status()
    return result.json()


def bay(http):
    data = http.get("/parking/status").json()
    return next(item for item in data["spaces"] if item["id"] == "NORMAL-1")


def test_dashboard_capture_is_available_before_recognition_and_keeps_its_arrival(joint, monkeypatch):
    http, worker, _, published, store = joint
    detect = RecognitionFixture.detect

    def check_preview(recognition, image):
        live = store.latest_passage()
        assert live["arrival"]["state"] == "capturing"
        assert live["arrival"]["trigger"] == "ultrasonic"
        assert live["capture"]["arrival_id"] == "entry-preview"
        assert store.media_path(live["arrival"]["photo_id"]).read_bytes().startswith(b"\xff\xd8")
        return detect(recognition, image)

    monkeypatch.setattr(RecognitionFixture, "detect", check_preview)
    reserve(worker, published, "entry-preview")
    live = http.get("/parking/status?include_passage=true").json()["latest_passage"]
    assert live["arrival"]["plate"] == "ME204"
    assert live["arrival"]["state"] == "reserved"
    photo_url = live["capture"]["photo_url"]
    assert http.get(photo_url).headers["content-type"] == "image/jpeg"
    observation = store.observation(lane_status(http, "entry-preview")["observation_id"])
    assert observation["photo_url"] == photo_url

    http.post("/parking/passage/arrivals", json=arrival("exit-preview", "exit")).raise_for_status()
    denied = http.post("/parking/analyze", data={"camera": "exit", "passage_arrival_id": "exit-preview"},
                       files={"image": ("capture.jpg", http.get(photo_url).content, "image/jpeg")},
                       headers={"X-Passage-Key": "invalid"})
    assert denied.status_code == 401
    status = http.get("/parking/status?include_passage=true").json()
    live = status["latest_passage"]
    assert live["arrival"]["id"] == "exit-preview"
    assert live["arrival"]["photo_id"] is None
    assert live["capture"]["arrival_id"] == "entry-preview"
    lanes = status["passage_lanes"]
    assert lanes["entrance"]["capture"]["photo_url"] == photo_url
    assert lanes["exit"]["arrival"]["id"] == "exit-preview"
    assert lanes["exit"]["capture"] is None


def test_entrance_reserves_before_open_and_finalizes_after_confirmed_feedback(joint):
    http, worker, _, published, store = joint
    _, command = reserve(worker, published)
    assert bay(http)["status"] == "reserved"
    assert http.get("/parking/history").json()["sessions"] == []
    assert "simulation" not in command
    assert datetime.fromisoformat(command["expires_at"]) - datetime.fromisoformat(command["issued_at"]) == timedelta(seconds=5)
    ack = event(command["arrival_id"], ack_id="receipt-1", command_id=command["command_id"], state="accepted",
                status="accepted", reason="simulated_open_lcd", physical_movement=False)
    wire(worker, ACK, ack)
    assert lane_status(http, "entrance-1")["ack_state"] == "accepted"
    assert bay(http)["status"] == "reserved"
    wire(worker, FEEDBACK, feedback("entrance-1", "entrance", command["command_id"], success=False))
    assert bay(http)["status"] == "review"
    proof = feedback("entrance-1", "entrance", command["command_id"])
    wire(worker, FEEDBACK, proof)
    assert bay(http)["status"] == "occupied"
    sessions = http.get("/parking/history").json()["sessions"]
    assert len(sessions) == 1 and sessions[0]["id"] == command["session_id"]
    receipt = published[-1]
    assert receipt[0] == FEEDBACK_ACK and receipt[1]["feedback_id"] == proof["event_id"]
    # Reopening the ledger returns the same durable receipt after a restart.
    reopened = PassageParkingStore(store.database, store.storage)
    restarted = FastAPI()
    restarted.include_router(passage_router(reopened))
    with TestClient(restarted, headers={"X-Passage-Key": "only-test-key"}) as client:
        retry = client.post("/parking/passage/gate/feedback", json=proof)
        assert retry.json()["receipt"] == receipt[1]


def test_uncertain_entrance_classification_recaptures(joint):
    _, worker, frames, _, _ = joint
    good = RecognitionFixture().detect(None)
    with patch.object(RecognitionFixture, "detect", side_effect=[VehicleResult(), good]):
        worker.arrival(arrival("retry-entrance", "entrance"))
    assert frames == ["entrance", "entrance"]
    assert "retry-entrance" in worker.pending


def test_duplicate_entrance_has_one_snapshot_and_command_and_rejection_releases_hold(joint):
    http, worker, frames, published, _ = joint
    message, command = reserve(worker, published)
    wire(worker, ARRIVAL, message)
    worker.tick()
    assert frames == ["entrance"]
    assert [body for topic, body in published if topic == COMMAND] == [command]
    row = lane_status(http, "entrance-1")
    prepare = http.post("/parking/passage/arrivals/entrance-1/prepare",
                        json={"observation_id": row["observation_id"]}).json()
    assert prepare["replayed"] and prepare["command"] is None
    assert http.post("/parking/commit", json={"observation_id": row["observation_id"]}).status_code == 409
    assert http.post("/parking/passage/arrivals/entrance-1/cancel", json={"confirmed_no_passage": True}).status_code == 409
    unknown = event("entrance-1", ack_id="unknown-1", command_id=command["command_id"], state="unknown", reason=None)
    wire(worker, ACK, unknown)
    assert bay(http)["status"] == "review"

    # Resolve the first reservation after the original command's deadline.
    with patch("app.passage_store.datetime", wraps=datetime) as clock:
        clock.now.return_value = now() + timedelta(seconds=7)
        result = http.post("/parking/passage/arrivals/entrance-1/cancel", json={"confirmed_no_passage": True})
    assert result.json()["state"] == "cancelled"
    _, second = reserve(worker, published, "entrance-2")
    rejected = event("entrance-2", ack_id="reject-1", command_id=second["command_id"], state="rejected",
                     reason="uno_rejected")
    wire(worker, ACK, rejected)
    assert lane_status(http, "entrance-2")["state"] == "cancelled"
    assert bay(http)["status"] == "free"


def test_exit_waits_for_matching_passage_and_never_releases_a_later_visit(joint):
    http, worker, _, published, _ = joint
    _, command = reserve(worker, published)
    wire(worker, FEEDBACK, feedback("entrance-1", "entrance", command["command_id"]))

    wire(worker, ARRIVAL, arrival("exit-1", "exit"))
    assert lane_status(http, "exit-1")["session_id"] == command["session_id"]
    assert bay(http)["status"] == "occupied"
    wire(worker, FEEDBACK, feedback("unrelated", "exit"))
    wire(worker, FEEDBACK, feedback("exit-1", "exit", success=False))
    assert bay(http)["status"] == "occupied"
    proof = feedback("exit-1", "exit")
    wire(worker, FEEDBACK, proof)
    assert bay(http)["status"] == "free"
    assert lane_status(http, "exit-1")["state"] == "completed"
    wire(worker, FEEDBACK, proof)
    assert len([item for item in http.get("/parking/history").json()["events"] if item["camera"] == "exit"]) == 1

    _, newer = reserve(worker, published, "entrance-2")
    wire(worker, FEEDBACK, feedback("entrance-2", "entrance", newer["command_id"]))
    assert bay(http)["session_id"] == newer["session_id"]
    wire(worker, FEEDBACK, feedback("exit-1", "exit"))
    assert bay(http)["session_id"] == newer["session_id"]

    early_arrival = arrival("exit-2", "exit")
    wire(worker, FEEDBACK, feedback("exit-2", "exit"))
    assert bay(http)["status"] == "occupied"
    wire(worker, ARRIVAL, early_arrival)
    assert lane_status(http, "exit-2")["state"] == "completed"
    assert bay(http)["status"] == "free"
    assert all(body["direction"] == "entrance" for topic, body in published if topic == COMMAND)


def physical_feedback(aid, direction, command_id=None, *, outcome="inferred"):
    proof = event(aid, direction=direction, command_id=command_id,
                  state="hold" if outcome == "fault" else "completed",
                  passage_confirmed=False, simulation=False, reason="controller_reason_12" if outcome == "fault" else None)
    if outcome == "inferred":
        proof["passage_basis"] = "inferred_clearance"
    return proof


def physical_open(worker, published):
    message = {**arrival("entry-p3", "entrance"), "simulation": False}
    wire(worker, ARRIVAL, message)
    worker.tick()
    topic, command = published[-1]
    assert topic == COMMAND and command["simulation"] is False
    return command


def test_physical_inference_marks_both_passages_and_reuses_exact_receipt(physical):
    http, worker, _, published, store = physical
    command = physical_open(worker, published)
    wire(worker, ACK, event("entry-p3", ack_id="p3-ack", command_id=command["command_id"], state="accepted",
                            status="accepted", simulation=False, reason="open_commanded_lcd"))
    assert bay(http)["status"] == "reserved"
    entry = physical_feedback("entry-p3", "entrance", command["command_id"])
    wire(worker, FEEDBACK, entry)
    assert bay(http)["session_id"] == command["session_id"]

    exit_arrival = {**arrival("exit-p3", "exit"), "simulation": False}
    exit_proof = physical_feedback("exit-p3", "exit")
    wire(worker, FEEDBACK, exit_proof)  # Can arrive before the plate match.
    receipt = published[-1]
    assert receipt[0] == FEEDBACK_ACK and receipt[1]["feedback_id"] == exit_proof["event_id"]
    assert bay(http)["status"] == "occupied"
    wire(worker, ARRIVAL, exit_arrival)
    assert bay(http)["status"] == "free"
    assert lane_status(http, "exit-p3")["session_id"] == command["session_id"]
    assert lane_status(http, "exit-p3")["completion_feedback_id"] == exit_proof["event_id"]
    wire(worker, FEEDBACK, exit_proof)
    assert published[-1] == receipt
    history = http.get("/parking/history").json()
    assert len(history["events"]) == 2
    session = history["sessions"][0]
    assert session["entry_passage_basis"] == session["exit_passage_basis"] == "inferred_clearance"
    assert session["entry_feedback_id"] == entry["event_id"] and session["exit_feedback_id"] == exit_proof["event_id"]
    assert store.status()["capacity"]["normal"]["available"] == 3


def test_gated_exit_captures_once_and_authorizes_the_matched_visit(physical):
    http, worker, frames, published, _ = physical
    entry = physical_open(worker, published)
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", entry["command_id"]))
    request = {**arrival("gated-exit", "exit"), "simulation": False, "authorization_required": True}
    wire(worker, ARRIVAL, request)
    wire(worker, ARRIVAL, request)
    worker.tick()
    exit_commands = [body for topic, body in published if topic == COMMAND and body["direction"] == "exit"]
    assert len(exit_commands) == 1 and frames == ["entrance", "exit"]
    command = exit_commands[0]
    assert command["session_id"] == entry["session_id"]
    assert command["vehicle_type"] == entry["vehicle_type"] and command["lcd_plate"] == "EXIT"
    for command_id in (None, "other-command"):
        proof = physical_feedback("gated-exit", "exit", command_id)
        assert http.post("/parking/passage/gate/feedback", json=proof).status_code == 409
    accepted = event("gated-exit", ack_id="exit-ack", command_id=command["command_id"],
                     state="accepted", simulation=False, reason=None)
    wire(worker, ACK, accepted)
    assert lane_status(http, "gated-exit")["ack_state"] == "accepted"
    assert bay(http)["status"] == "occupied"
    wire(worker, FEEDBACK, physical_feedback("gated-exit", "exit", command["command_id"]))
    assert bay(http)["status"] == "free"


def test_gated_exit_recovers_rejected_ack_after_safe_close(physical):
    http, worker, _, published, _ = physical
    entry = physical_open(worker, published)
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", entry["command_id"]))
    aid = "gated-exit-rejected-ack"
    wire(worker, ARRIVAL, {**arrival(aid, "exit"), "simulation": False, "authorization_required": True})
    worker.tick()
    command_id = published[-1][1]["command_id"]
    wire(worker, ACK, event(aid, ack_id="exit-rejected", command_id=command_id,
                            state="rejected", simulation=False, reason="uno_rejected"))
    assert bay(http)["status"] == "occupied"
    opening = {**physical_feedback(aid, "exit", command_id, outcome="unverified"), "state": "opening"}
    wire(worker, FEEDBACK, opening)
    assert bay(http)["status"] == "occupied"
    legacy_close = {**physical_feedback(aid, "exit", command_id, outcome="fault"),
                    "reason": "passage_unverified_safe_close"}
    wire(worker, FEEDBACK, legacy_close)
    assert bay(http)["status"] == "occupied"
    wire(worker, FEEDBACK, physical_feedback(aid, "exit", command_id))
    assert bay(http)["status"] == "free"


def test_authorized_entry_occupies_bay_on_opening_even_if_close_needs_review(physical):
    http, worker, _, published, store = physical
    store.cloud_sync = True
    command_id = physical_open(worker, published)["command_id"]
    wire(worker, ACK, event("entry-p3", ack_id="entry-accepted", command_id=command_id,
                            state="accepted", status="accepted", simulation=False, reason=None))
    wire(worker, FEEDBACK, {**physical_feedback("entry-p3", "entrance", command_id, outcome="unverified"),
                            "state": "opening"})
    assert bay(http)["status"] == "occupied"
    assert store.next_cloud_passage() is None
    wire(worker, FEEDBACK, {**physical_feedback("entry-p3", "entrance", command_id, outcome="fault"),
                            "reason": "controller_reason_17"})
    assert bay(http)["status"] == "occupied"
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", command_id))
    assert bay(http)["status"] == "occupied"
    assert store.next_cloud_passage()["passage_basis"] == "inferred_clearance"
    assert len(http.get("/parking/history").json()["events"]) == 1


def test_gated_exit_without_an_active_visit_does_not_open(physical):
    http, worker, frames, published, _ = physical
    request = {**arrival("unmatched-exit", "exit"), "simulation": False, "authorization_required": True}
    wire(worker, ARRIVAL, request)
    worker.tick()
    assert frames == ["exit"]
    assert not any(topic == COMMAND for topic, _ in published)
    assert lane_status(http, "unmatched-exit")["reason"] == "no_active_session_at_arrival"


def test_cloud_sync_retries_photos_and_exports_the_same_visit_in_order(physical, monkeypatch, tmp_path):
    http, worker, _, published, store = physical
    store.cloud_sync = True
    entry = physical_open(worker, published)
    entry_proof = physical_feedback("entry-p3", "entrance", entry["command_id"])
    wire(worker, FEEDBACK, entry_proof)
    wire(worker, FEEDBACK, entry_proof)

    # Pausing enrollment does not leave a cloud-enrolled visit permanently still_in.
    store.cloud_sync = False
    wire(worker, ARRIVAL, {**arrival("cloud-exit", "exit"), "simulation": False})
    exit_proof = physical_feedback("cloud-exit", "exit")
    wire(worker, FEEDBACK, exit_proof)
    store = PassageParkingStore(store.database, store.storage, PHYSICAL_INFERRED_TEST)
    assert bay(http)["status"] == "free"

    monkeypatch.setenv("SUPABASE_URL", "https://testproject.supabase.co")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_test")
    monkeypatch.setattr("app.supabase_parking.ROOT", tmp_path)
    cloud = SupabaseParkingStore()
    objects = {}
    imported = []
    attempted = []

    def request(req):
        path = req.url.path
        if path == "/rest/v1/rpc/parking_import_physical_passage":
            body = json.loads(req.content)
            attempted.append(body["p_event"])
            if len(attempted) == 1:
                return httpx.Response(503)
            imported.append(body)
            return httpx.Response(200, json={"event_id": body["p_event"]["id"]})
        if req.method == "GET":
            return httpx.Response(200, content=objects[path.replace("/authenticated/", "/")])
        assert req.headers["x-upsert"] == "false"
        if path in objects:
            return httpx.Response(400)
        objects[path] = req.content
        return httpx.Response(200)

    cloud.client.close()
    with httpx.Client(base_url=cloud.url, transport=httpx.MockTransport(request)) as client:
        cloud.client = client
        with pytest.raises(OSError, match="HTTP 503"):
            sync_next_passage(store, cloud)
        assert store.next_cloud_passage()["camera"] == "entrance"
        assert sync_next_passage(store, cloud)
        assert sync_next_passage(store, cloud)
        assert not sync_next_passage(store, cloud)

    assert attempted[0] == attempted[1]
    events = [body["p_event"] for body in imported]
    assert [event["session_id"] for event in events] == [entry["session_id"]] * 2
    assert [event["feedback_id"] for event in events] == [entry_proof["event_id"], exit_proof["event_id"]]
    assert [event["created_at"] for event in events] == [entry_proof["occurred_at"], exit_proof["occurred_at"]]
    assert len(objects) == 4


def test_physical_cloud_enrollment_is_opt_in(physical):
    _, worker, _, published, store = physical
    entry = physical_open(worker, published)
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", entry["command_id"]))
    assert store.next_cloud_passage() is None


def test_physical_fault_or_unqualified_completion_latches_review(physical):
    http, worker, _, published, _ = physical
    command = physical_open(worker, published)
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", command["command_id"]))
    for aid, outcome in (("exit-fault", "fault"), ("exit-unqualified", "unqualified")):
        wire(worker, ARRIVAL, {**arrival(aid, "exit"), "simulation": False})
        wire(worker, FEEDBACK, physical_feedback(aid, "exit", outcome=outcome))
        assert lane_status(http, aid)["state"] == "review"
        wire(worker, FEEDBACK, physical_feedback(aid, "exit"))
        assert bay(http)["session_id"] == command["session_id"]
        assert lane_status(http, aid)["completion_feedback_id"] is None
    assert len(http.get("/parking/history").json()["events"]) == 1


def test_physical_mode_rejects_mixing_and_worker_recovery_never_reopens(physical, joint):
    http, worker, _, published, store = physical
    sim_http, _, _, _, sim_store = joint
    assert http.post("/parking/passage/arrivals", json=arrival("sim", "entrance")).status_code == 409
    assert sim_http.post("/parking/passage/gate/feedback", json=physical_feedback("p3", "exit")).status_code == 409
    assert http.post("/parking/passage/gate/feedback", json={
        **physical_feedback("p3", "exit"), "passage_confirmed": True,
    }).status_code == 422
    with pytest.raises(ValueError, match="mode mismatch"):
        PassageParkingStore(store.database, store.storage)
    with pytest.raises(ValueError, match="mode mismatch"):
        PassageParkingStore(sim_store.database, sim_store.storage, PHYSICAL_INFERRED_TEST)
    with pytest.raises(RuntimeError, match="same gate mode"):
        PassageWorker(http, None, None, {}).preflight()
    command = physical_open(worker, published)
    wire(worker, ACK, event("entry-p3", ack_id="p3-ack", command_id=command["command_id"], state="accepted",
                            simulation=False, reason=None))
    assert http.post("/parking/passage/worker/recover").json()["review_count"] == 1
    wire(worker, FEEDBACK, physical_feedback("entry-p3", "entrance", command["command_id"]))
    assert bay(http)["status"] == "review"
    assert http.get("/parking/history").json()["sessions"] == []
