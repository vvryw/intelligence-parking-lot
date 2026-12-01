"""Passage-aware parking ledger for isolated MQTT tests."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .parking_store import ParkingStore, canonical_plate, space_kind, utc_now

SIMULATION = "simulation"
PHYSICAL_INFERRED_TEST = "physical_inferred_test"


def encode(value: dict) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class PassageParkingStore(ParkingStore):
    passage_mode = True

    def __init__(self, database, storage, gate_mode=SIMULATION, *, cloud_sync=False):
        if gate_mode not in {SIMULATION, PHYSICAL_INFERRED_TEST}:
            raise ValueError("Unknown passage gate mode")
        self.gate_mode = gate_mode
        if cloud_sync and self.simulation:
            raise ValueError("Passage cloud sync requires physical passage mode")
        self.cloud_sync = cloud_sync
        super().__init__(database, storage)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            initialized = db.execute("SELECT 1 FROM sqlite_master WHERE name='passage_arrivals'").fetchone()
            if not initialized and db.execute("SELECT 1 FROM observations LIMIT 1").fetchone():
                raise ValueError("Passage mode requires a separate test ledger")
            db.execute("""CREATE TABLE IF NOT EXISTS passage_mode_binding (
                id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL)""")
            bound = db.execute("SELECT mode FROM passage_mode_binding WHERE id=1").fetchone()
            if (bound and bound["mode"] != gate_mode) or (not bound and initialized and not self.simulation):
                raise ValueError("Passage ledger mode mismatch. Use a separate test ledger.")
            if not bound:
                db.execute("INSERT INTO passage_mode_binding VALUES (1,?)", (gate_mode,))
            if initialized:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(passage_arrivals)")}
                if "passage_basis" not in columns:
                    db.execute("ALTER TABLE passage_arrivals ADD COLUMN passage_basis TEXT")
                if "completion_feedback_id" not in columns:
                    db.execute("ALTER TABLE passage_arrivals ADD COLUMN completion_feedback_id TEXT")
                if "capture_photo_id" not in columns:
                    db.execute("ALTER TABLE passage_arrivals ADD COLUMN capture_photo_id TEXT REFERENCES media(id)")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS passage_arrivals (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, direction TEXT NOT NULL,
                    occurred_at TEXT NOT NULL, decision_id TEXT NOT NULL,
                    observation_id TEXT UNIQUE REFERENCES observations(id),
                    session_id TEXT, space_id TEXT REFERENCES spaces(id),
                    plate TEXT, vehicle_type TEXT, command TEXT,
                    ack_state TEXT, state TEXT NOT NULL, reason TEXT,
                    passage_basis TEXT, completion_feedback_id TEXT,
                    capture_photo_id TEXT REFERENCES media(id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS passage_arrival_event
                    ON passage_arrivals(json_extract(payload, '$.event_id'));
                CREATE UNIQUE INDEX IF NOT EXISTS passage_held_space
                    ON passage_arrivals(space_id)
                    WHERE direction='entrance' AND state IN ('reserved','review');
                CREATE UNIQUE INDEX IF NOT EXISTS passage_held_plate
                    ON passage_arrivals(plate)
                    WHERE direction='entrance' AND state IN ('reserved','review') AND space_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS passage_receipts (
                    event_id TEXT PRIMARY KEY, arrival_id TEXT NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL, receipt TEXT
                );
                CREATE INDEX IF NOT EXISTS passage_receipts_arrival
                    ON passage_receipts(arrival_id,kind);
                CREATE TABLE IF NOT EXISTS passage_cloud_outbox (
                    sequence INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE REFERENCES events(id),
                    synced_at TEXT
                );
                CREATE TABLE IF NOT EXISTS manual_parking_releases (
                    record_id TEXT PRIMARY KEY, record_kind TEXT NOT NULL,
                    space_id TEXT NOT NULL, released_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS passage_cloud_pending ON passage_cloud_outbox(sequence)
                    WHERE synced_at IS NULL;
            """)

    @property
    def simulation(self):
        return self.gate_mode == SIMULATION

    @property
    def authorization_window_seconds(self):
        return 20 if self.simulation else 30

    def require_mode(self, payload):
        if payload.get("simulation", True) is not self.simulation:
            raise ValueError("MQTT event mode does not match the passage ledger")

    def commit(self, observation_id, request_id):
        raise ValueError("Use the passage workflow. Direct parking commits are disabled in this test instance.")

    @staticmethod
    def _row(db, arrival_id):
        row = db.execute("SELECT * FROM passage_arrivals WHERE id=?", (arrival_id,)).fetchone()
        if row is None:
            raise KeyError("Arrival not found")
        return row

    @classmethod
    def _view(cls, db, arrival_id, *, replayed=False):
        row = cls._row(db, arrival_id)
        fields = ("direction", "decision_id", "observation_id", "session_id", "space_id",
                  "plate", "vehicle_type", "ack_state", "state", "reason", "passage_basis", "completion_feedback_id")
        return {"arrival_id": row["id"], **{field: row[field] for field in fields},
                "replayed": replayed, "command": None}

    def arrival(self, payload):
        self.require_mode(payload)
        aid, raw = payload["arrival_id"], encode(payload)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT payload FROM passage_arrivals WHERE id=?", (aid,)).fetchone()
            if old:
                if old["payload"] != raw:
                    raise ValueError("Conflicting arrival ID")
                return self._view(db, aid, replayed=True)

            occurred_at = datetime.fromisoformat(payload["occurred_at"])
            age = (datetime.now(timezone.utc) - occurred_at).total_seconds()
            if not -1 <= age < self.authorization_window_seconds - 2:
                raise ValueError("Arrival is outside the capture window")
            db.execute("""INSERT INTO passage_arrivals
                (id,payload,direction,occurred_at,decision_id,state) VALUES (?,?,?,?,?,'capturing')""",
                (aid, raw, payload["direction"], payload["occurred_at"], str(uuid4())))
            db.commit()
            return self._view(db, aid)

    def get_arrival(self, arrival_id):
        with self.connection() as db:
            return self._view(db, arrival_id)

    def save_arrival_capture(self, arrival_id, camera, photo):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            arrival = self._row(db, arrival_id)
            if arrival["state"] != "capturing" or arrival["direction"] != camera:
                raise ValueError("Capture must belong to the active arrival and its camera")
            if arrival["capture_photo_id"]:
                previous = db.execute("SELECT recognition FROM observations WHERE photo_id=?",
                                      (arrival["capture_photo_id"],)).fetchone()
                if camera != "entrance" or not previous or json.loads(previous["recognition"]).get("vehicle_type") != "unknown":
                    raise ValueError("This arrival already has a captured photo")
            photo_id, path = self._write_media(photo)
            try:
                db.execute("INSERT INTO media VALUES (?,?,?,?)", (photo_id, path.name, len(photo), utc_now()))
                db.execute("UPDATE passage_arrivals SET capture_photo_id=? WHERE id=?", (photo_id, arrival_id))
                db.commit()
            except Exception:
                path.unlink(missing_ok=True)
                raise
        return photo_id

    def latest_passage(self, direction=None):
        where = " WHERE a.direction=?" if direction else ""
        params = (direction,) if direction else ()
        latest = " ORDER BY a.occurred_at DESC, a.rowid DESC LIMIT 1"
        with self.connection() as db:
            db.execute("BEGIN")
            select = """SELECT a.id, a.direction, a.occurred_at, a.state, a.reason,
                a.ack_state, a.plate, a.vehicle_type, o.recognition,
                COALESCE(a.capture_photo_id,o.photo_id) AS photo_id, m.created_at AS captured_at,
                json_extract(a.payload,'$.trigger') AS trigger,
                (SELECT json_extract(payload,'$.reason') FROM passage_receipts
                    WHERE arrival_id=a.id AND kind='ack'
                    ORDER BY rowid DESC LIMIT 1) AS ack_reason,
                (SELECT json_extract(payload,'$.reason') FROM passage_receipts
                    WHERE arrival_id=a.id AND kind='feedback' AND json_extract(payload,'$.state') IN ('hold','failed')
                    ORDER BY rowid DESC LIMIT 1) AS fault
                FROM passage_arrivals a LEFT JOIN observations o ON o.id=a.observation_id
                LEFT JOIN media m ON m.id=COALESCE(a.capture_photo_id,o.photo_id)"""
            row = db.execute(select + where + latest, params).fetchone()
            if row is None:
                return {"arrival": None, "capture": None}
            capture = row if row["photo_id"] else db.execute(
                select + (where + " AND" if where else " WHERE") + " m.id IS NOT NULL" + latest, params
            ).fetchone()
        result = dict(row)
        recognition = json.loads(result.pop("recognition") or "{}")
        result["plate"] = recognition.get("license_plate") or result["plate"]
        result["vehicle_type"] = result["vehicle_type"] or recognition.get("vehicle_type")
        result["errors"] = recognition.get("errors") or []
        return {"arrival": result, "capture": {
            "arrival_id": capture["id"], "direction": capture["direction"],
            "captured_at": capture["captured_at"], "photo_url": f"/parking/media/{capture['photo_id']}",
        } if capture else None}

    def prepare(self, arrival_id, observation_id, lcd_plate, issued_at):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, arrival_id)
            if row["observation_id"] is not None:
                if row["observation_id"] != observation_id:
                    raise ValueError("Arrival already has a different observation")
                return self._view(db, arrival_id, replayed=True)
            if row["state"] != "capturing":
                raise ValueError("Arrival requires review before more work")
            obs = db.execute("SELECT * FROM observations WHERE id=?", (observation_id,)).fetchone()
            if obs is None:
                raise KeyError("Observation not found")
            if obs["camera"] != row["direction"] or obs["created_at"] < row["occurred_at"]:
                raise ValueError("Observation must be a fresh capture for the arrival direction")
            if row["capture_photo_id"] and row["capture_photo_id"] != obs["photo_id"]:
                raise ValueError("Observation does not belong to the captured photo")

            recognition = json.loads(obs["recognition"])
            plate = canonical_plate(recognition.get("license_plate"))
            vehicle_type = recognition.get("vehicle_type")
            session = space = command = None
            state, reason = "review", "recognition_needs_review"
            gated_exit = self._gated_exit(row)

            if recognition.get("eligible") is True and plate:
                active = db.execute("SELECT * FROM sessions WHERE plate=? AND status='still_in'", (plate,)).fetchone()
                if row["direction"] == "exit":
                    if active and active["entered_at"] <= row["occurred_at"]:
                        session, space, vehicle_type = active["id"], active["space_id"], active["vehicle_type"]
                        state, reason = "matched", None
                        if gated_exit:
                            reason = (self._authorization_failure(row, lcd_plate, issued_at) if space_kind(vehicle_type)
                                      else "unsupported_vehicle_type")
                            if reason:
                                state = "review"
                    else:
                        reason = "no_active_session_at_arrival"
                else:
                    state, reason, space = self._reserve(db, row, plate, vehicle_type, active, lcd_plate, issued_at)
                    if space:
                        session = str(uuid4())

            if state == "reserved" or (gated_exit and state == "matched"):
                command = {
                    "schema_version": 1, "event_id": uuid4().hex, "producer_id": "parking-passage-test",
                    "occurred_at": issued_at.isoformat(), "arrival_id": arrival_id, "command_id": uuid4().hex,
                    "session_id": session, "decision_id": row["decision_id"], "direction": row["direction"],
                    "action": "OPEN", "issued_at": issued_at.isoformat(),
                    "expires_at": (issued_at + timedelta(seconds=5)).isoformat(),
                    "license_plate": plate, "lcd_plate": "EXIT" if gated_exit else lcd_plate,
                    "vehicle_type": vehicle_type,
                }
                if not self.simulation:
                    command["simulation"] = False

            db.execute("""UPDATE passage_arrivals SET observation_id=?, session_id=?, space_id=?,
                plate=?, vehicle_type=?, command=?, state=?, reason=? WHERE id=?""",
                (observation_id, session, space, plate, vehicle_type, encode(command) if command else None,
                 state, reason, arrival_id))
            self._apply_feedback(db, arrival_id)
            result = self._view(db, arrival_id)
            if result["state"] in {"reserved", "matched"}:
                result["command"] = command
            db.commit()
            return result

    @staticmethod
    def _gated_exit(row):
        return row["direction"] == "exit" and json.loads(row["payload"]).get("authorization_required") is True

    def _authorization_failure(self, row, lcd_plate, issued_at):
        if row["direction"] == "entrance" and not lcd_plate:
            return "lcd_mapping_required"
        now = datetime.now(timezone.utc)
        arrival = datetime.fromisoformat(row["occurred_at"])
        if (not issued_at or abs((now - issued_at).total_seconds()) > 1
                or not 0 <= (issued_at - arrival).total_seconds() < self.authorization_window_seconds - (5 if self.simulation else 2)):
            return f"{row['direction']}_authorization_window_elapsed_or_unverified"
        return None

    def _reserve(self, db, row, plate, vehicle_type, active, lcd_plate, issued_at):
        kind = space_kind(vehicle_type)
        if not kind:
            return "review", "unsupported_vehicle_type", None
        failure = self._authorization_failure(row, lcd_plate, issued_at)
        if failure:
            return "review", failure, None
        held = db.execute("""SELECT 1 FROM passage_arrivals WHERE direction='entrance'
            AND state IN ('reserved','review') AND plate=? AND space_id IS NOT NULL""", (plate,)).fetchone()
        if active or held:
            return "denied", "plate_already_inside_or_reserved", None
        bay = db.execute("""SELECT b.id FROM spaces b WHERE kind=?
            AND NOT EXISTS (SELECT 1 FROM sessions WHERE space_id=b.id AND status='still_in')
            AND NOT EXISTS (SELECT 1 FROM passage_arrivals WHERE space_id=b.id
                            AND direction='entrance' AND state IN ('reserved','review'))
            ORDER BY id LIMIT 1""", (kind,)).fetchone()
        if bay is None:
            return "denied", f"{kind}_full", None
        return "reserved", None, bay["id"]

    def receive(self, kind, payload):
        self.require_mode(payload)
        aid, event_id, raw = payload["arrival_id"], payload["event_id"], encode(payload)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM passage_receipts WHERE event_id=?", (event_id,)).fetchone()
            if previous:
                if previous["kind"] != kind or previous["payload"] != raw:
                    raise ValueError("Conflicting gate event ID")
                return {"receipt": json.loads(previous["receipt"]) if previous["receipt"] else None}

            arrival = db.execute("SELECT * FROM passage_arrivals WHERE id=?", (aid,)).fetchone()
            if kind == "ack" and (arrival is None or not self._correlates(arrival, payload, kind)):
                raise ValueError("Acknowledgement does not match a gate command")
            if arrival and kind == "feedback":
                if payload["direction"] != arrival["direction"]:
                    raise ValueError("Feedback direction does not match the arrival")
                check_command = self._gated_exit(arrival) or (payload["command_id"] is not None
                    and (arrival["direction"] == "exit" or arrival["command"] is not None))
                if check_command and not self._correlates(arrival, payload, kind):
                    raise ValueError("Feedback does not match the arrival and command")

            receipt = None
            if kind == "feedback":
                receipt = {"schema_version": 1, "event_id": uuid4().hex, "producer_id": "parking-passage-test",
                           "occurred_at": utc_now(), "arrival_id": aid, "feedback_id": event_id, "state": "recorded"}
            db.execute("INSERT INTO passage_receipts VALUES (?,?,?,?,?)",
                       (event_id, aid, kind, raw, encode(receipt) if receipt else None))
            if arrival:
                self._apply_feedback(db, aid)
            db.commit()
            return {"receipt": receipt}

    @staticmethod
    def _correlates(row, message, kind):
        if message["occurred_at"] < row["occurred_at"]:
            return False
        if row["direction"] == "exit" and not PassageParkingStore._gated_exit(row):
            return kind == "feedback" and message["direction"] == "exit" and message["command_id"] is None
        if kind == "feedback" and message["command_id"] is None:
            return message["direction"] == row["direction"] and message["state"] in {"hold", "failed"}
        command = json.loads(row["command"]) if row["command"] else None
        return bool(command and message.get("direction", row["direction"]) == row["direction"]
                    and message["command_id"] == command["command_id"]
                    and message["occurred_at"] >= command["issued_at"])

    def _apply_feedback(self, db, arrival_id):
        row = self._row(db, arrival_id)
        physical_entrance = not self.simulation and row["direction"] == "entrance"
        awaiting_cloud_proof = (physical_entrance and row["state"] == "completed"
                                and row["reason"] == "entry_registered" and row["passage_basis"] is None)
        if row["session_id"] is None or (row["state"] == "completed" and not awaiting_cloud_proof):
            return
        messages = [(record["kind"], json.loads(record["payload"])) for record in db.execute(
            "SELECT kind,payload FROM passage_receipts WHERE arrival_id=?", (arrival_id,))]
        valid = [(kind, message) for kind, message in messages if self._correlates(row, message, kind)]
        basis = "supervised_simulation" if self.simulation else "inferred_clearance"
        proof = next((m for kind, m in valid if kind == "feedback" and m["state"] == "completed"
                      and (m["passage_confirmed"] if self.simulation else
                           m.get("passage_basis") == basis and not m["passage_confirmed"])), None)
        opening = next((m for kind, m in valid if kind == "feedback" and m["state"] == "opening"), None)
        if physical_entrance and opening and row["state"] in {"reserved", "review"}:
            self._complete(db, row, opening, None)
            row = self._row(db, arrival_id)
            awaiting_cloud_proof = True
        if awaiting_cloud_proof:
            # The local bay is occupied immediately. Cloud export retains the safe-close proof.
            if row["ack_state"] != "accepted" and any(kind == "ack" and m["state"] == "accepted" for kind, m in valid):
                db.execute("UPDATE passage_arrivals SET ack_state='accepted' WHERE id=?", (arrival_id,))
            if proof:
                db.execute("""UPDATE passage_arrivals SET passage_basis=?,completion_feedback_id=? WHERE id=?""",
                           (basis, proof["event_id"], arrival_id))
                if self.cloud_sync:
                    db.execute("INSERT INTO passage_cloud_outbox(event_id) VALUES (?)", (row["decision_id"],))
                    db.execute("""INSERT OR IGNORE INTO passage_cloud_outbox(event_id)
                        SELECT decision_id FROM passage_arrivals
                        WHERE session_id=? AND direction='exit' AND state='completed' AND passage_basis=?""",
                               (row["session_id"], basis))
            return
        # A correlated physical exit trace can resolve a conflicting UART ACK.
        recoverable_exit = (self._gated_exit(row) and (row["state"] == "matched" or row["reason"] in {
            "rejected_before_movement", "gate_outcome_uncertain", "command_ack_timeout"}))
        reconciled_passage = (not self.simulation and recoverable_exit and proof is not None
                           and any(kind == "feedback" and m["state"] == "opening"
                                   and m["occurred_at"] <= proof["occurred_at"] for kind, m in valid)
                           and not any(kind == "feedback" and m["state"] in {"hold", "failed"}
                                       and m.get("reason") not in {
                                           "passage_unverified_safe_close", "controller_reason_17"}
                                       for kind, m in valid))
        if reconciled_passage:
            self._complete(db, row, proof, basis)
            return
        if row["state"] == "cancelled":
            if proof:
                db.execute("UPDATE passage_arrivals SET reason='late_confirmation_after_cancellation' WHERE id=?",
                           (arrival_id,))
            return
        if not self.simulation:
            uncertain = any(
                (kind == "ack" and m["state"] in {"unknown", "failed"}) or
                (kind == "feedback" and (m["state"] in {"hold", "failed"} or
                 (m["state"] == "completed" and m.get("passage_basis") != basis))) or
                (proof is not None and kind == "ack" and m["state"] == "rejected")
                for kind, m in valid
            )
            if uncertain or row["state"] == "review":
                if uncertain and row["state"] != "review":
                    db.execute("UPDATE passage_arrivals SET state='review',reason='gate_outcome_uncertain' WHERE id=?",
                               (arrival_id,))
                return
        if proof:
            self._complete(db, row, proof, basis)
        elif row["command"]:
            acknowledgements = {m["state"] for kind, m in valid if kind == "ack"}
            movement = any(kind == "feedback" and m["state"] in {"opening", "completed"} for kind, m in valid)
            feedback_uncertain = any(kind == "feedback" and m["state"] in {"hold", "failed", "completed"}
                                     for kind, m in valid)
            if not physical_entrance and acknowledgements == {"rejected"} and not movement and not feedback_uncertain:
                db.execute("UPDATE passage_arrivals SET state='cancelled',reason='rejected_before_movement',ack_state='rejected' WHERE id=?",
                           (arrival_id,))
            elif acknowledgements & {"rejected", "unknown", "failed"} or feedback_uncertain:
                db.execute("UPDATE passage_arrivals SET state='review',reason='gate_outcome_uncertain' WHERE id=?", (arrival_id,))
            if "accepted" in acknowledgements:
                db.execute("UPDATE passage_arrivals SET ack_state='accepted' WHERE id=?", (arrival_id,))

    def _complete(self, db, row, proof, passage_basis):
        passed_at = proof["occurred_at"]
        session_id = row["session_id"]
        if row["direction"] == "entrance":
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)", (
                session_id, row["plate"], row["vehicle_type"], row["space_id"], "still_in", passed_at,
                None, row["observation_id"], None))
            reason = "entry_registered"
        else:
            changed = db.execute("""UPDATE sessions SET status='left',exited_at=?,exit_observation_id=?
                WHERE id=? AND status='still_in' AND space_id=? AND entered_at<=?""",
                (passed_at, row["observation_id"], session_id, row["space_id"], row["occurred_at"])).rowcount
            if not changed:
                db.execute("UPDATE passage_arrivals SET state='review',reason='matched_session_no_longer_active' WHERE id=?",
                           (row["id"],))
                return
            reason = "exit_registered"
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            row["decision_id"], row["observation_id"], f"passage:{row['id']}", row["direction"], row["plate"],
            row["vehicle_type"], row["space_id"], session_id, 1, reason, passed_at))
        db.execute("""UPDATE passage_arrivals SET state='completed',reason=?,passage_basis=?,
            completion_feedback_id=? WHERE id=?""", (reason, passage_basis, proof["event_id"], row["id"]))
        # An enrolled visit always queues its exit, even if exports were paused in the meantime.
        enrolled = self.cloud_sync if row["direction"] == "entrance" else db.execute("""
            SELECT 1 FROM passage_cloud_outbox q JOIN events e ON e.id=q.event_id
            WHERE e.session_id=? AND e.camera='entrance'""", (session_id,)).fetchone()
        if enrolled and passage_basis is not None:
            db.execute("INSERT INTO passage_cloud_outbox(event_id) VALUES (?)", (row["decision_id"],))

    def next_cloud_passage(self):
        with self.connection() as db:
            row = db.execute("""SELECT e.*,a.passage_basis,a.completion_feedback_id AS feedback_id
                FROM passage_cloud_outbox q JOIN events e ON e.id=q.event_id
                JOIN passage_arrivals a ON a.decision_id=e.id
                WHERE q.synced_at IS NULL ORDER BY q.sequence LIMIT 1""").fetchone()
        if row is None:
            return None
        return {**dict(row), "approved": bool(row["approved"])}

    def mark_cloud_passage_synced(self, event_id):
        with self.connection() as db:
            db.execute("""UPDATE passage_cloud_outbox SET synced_at=?
                WHERE event_id=? AND synced_at IS NULL""", (utc_now(), event_id))
            db.commit()

    def review(self, arrival_id, reason):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._row(db, arrival_id)
            db.execute("""UPDATE passage_arrivals SET state='review',reason=?
                WHERE id=? AND ack_state IS NULL AND (state IN ('reserved','capturing')
                    OR (state='matched' AND command IS NOT NULL))""", (reason, arrival_id))
            db.commit()
            return self._view(db, arrival_id)

    def recover_worker(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE passage_arrivals SET state='review', reason='worker_restarted'
                WHERE state='capturing' OR (state='reserved' AND ack_state IS NULL)
                   OR (? = 0 AND state IN ('reserved','matched'))""", (self.simulation,)).rowcount
            db.commit()
            return {"review_count": changed}

    def cancel(self, arrival_id):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, arrival_id)
            if row["state"] == "cancelled":
                return self._view(db, arrival_id, replayed=True)
            if row["direction"] != "entrance" or row["state"] not in {"review", "reserved"} or not row["command"]:
                raise ValueError("No unresolved entrance reservation")
            expiry = datetime.fromisoformat(json.loads(row["command"])["expires_at"])
            if datetime.now(timezone.utc) < expiry + timedelta(seconds=1):
                raise ValueError("The command can still execute. Wait for expiry before rejecting it by review.")
            db.execute("UPDATE passage_arrivals SET state='cancelled',reason='operator_confirmed_no_passage' WHERE id=?",
                       (arrival_id,))
            db.commit()
            return self._view(db, arrival_id)

    def release_selected(self, record_ids):
        released_at = utc_now()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for record_id in record_ids:
                session = db.execute("SELECT space_id FROM sessions WHERE id=? AND status='still_in'",
                                     (record_id,)).fetchone()
                reservation = db.execute("""SELECT space_id,session_id FROM passage_arrivals
                    WHERE id=? AND direction='entrance' AND state IN ('reserved','review')
                    AND space_id IS NOT NULL""", (record_id,)).fetchone()
                bay = session or reservation
                if not bay:
                    raise ValueError("A selected parking record changed. Refresh and select it again.")
                session_id = record_id if session else reservation["session_id"]
                commands = db.execute("SELECT command FROM passage_arrivals WHERE session_id=? AND command IS NOT NULL",
                                      (session_id,)).fetchall()
                if any(datetime.fromisoformat(json.loads(row["command"])["expires_at"]) + timedelta(seconds=1)
                       >= datetime.now(timezone.utc) for row in commands):
                    raise ValueError("An opening command is still active. Wait for the gate cycle to finish.")
                if session:
                    db.execute("UPDATE sessions SET status='left',exited_at=? WHERE id=?", (released_at, record_id))
                else:
                    db.execute("UPDATE passage_arrivals SET state='cancelled',reason='manual_parking_release' WHERE id=?",
                               (record_id,))
                db.execute("INSERT INTO manual_parking_releases VALUES (?,?,?,?)",
                           (record_id, "session" if session else "reservation", bay["space_id"], released_at))
            db.commit()
        return {"released": len(record_ids)}

    def status(self):
        # Single read transaction keeps held bays and active sessions from
        # being counted as free during a concurrent passage update.
        with self.connection() as db:
            db.execute("BEGIN")
            status = self._status(db)
            held = {row["space_id"]: row for row in db.execute("""SELECT id,space_id,plate,vehicle_type,state
                FROM passage_arrivals WHERE direction='entrance' AND state IN ('reserved','review')
                AND space_id IS NOT NULL""")}
        for bay in status["spaces"]:
            bay["release_id"] = bay["session_id"]
            reservation = held.get(bay["id"])
            if reservation and bay["status"] == "free":
                bay.update(status=reservation["state"], plate=reservation["plate"], vehicle_type=reservation["vehicle_type"])
                bay["release_id"] = reservation["id"]
                counts = status["capacity"][bay["kind"]]
                counts["available"] -= 1
                counts["reserved"] = counts.get("reserved", 0) + 1
        source = "confirmed_passages" if self.simulation else "inferred_clearance"
        status.update(workflow="passage", gate_mode=self.gate_mode,
                      occupancy_source=f"{source}_and_entrance_reservations")
        return status

    def history(self, limit=30):
        history = super().history(limit)
        session_ids = [session["id"] for session in history["sessions"]]
        event_ids = [event["id"] for event in history["events"]]
        if not session_ids and not event_ids:
            return history
        with self.connection() as db:
            manual = {row["record_id"] for row in db.execute(
                "SELECT record_id FROM manual_parking_releases WHERE record_kind='session'")}
            rows = db.execute(f"""SELECT decision_id,session_id,direction,passage_basis,completion_feedback_id
                FROM passage_arrivals WHERE state='completed'
                AND (session_id IN ({','.join('?' for _ in session_ids) or 'NULL'})
                OR decision_id IN ({','.join('?' for _ in event_ids) or 'NULL'}))""", (*session_ids, *event_ids))
            by_event = {row["decision_id"]: dict(row) for row in rows}
        by_visit = {(item["session_id"], item["direction"]): item for item in by_event.values()}
        for session in history["sessions"]:
            if session["id"] in manual:
                session["exit_passage_basis"] = "manual_release"
            for direction, label in (("entrance", "entry"), ("exit", "exit")):
                completed = by_visit.get((session["id"], direction))
                if completed:
                    session[f"{label}_passage_basis"] = completed["passage_basis"]
                    session[f"{label}_feedback_id"] = completed["completion_feedback_id"]
        for event in history["events"]:
            completed = by_event.get(event["id"])
            if completed:
                event.update(passage_basis=completed["passage_basis"], feedback_id=completed["completion_feedback_id"])
        return history
