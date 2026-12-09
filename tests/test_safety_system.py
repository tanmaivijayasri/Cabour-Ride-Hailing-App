import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

# Create an isolated temporary SQLite database BEFORE importing app/config
_TEST_TMP_DIR = tempfile.TemporaryDirectory(prefix="cabour_safety_test_")
_ISOLATED_DB_PATH = os.path.join(_TEST_TMP_DIR.name, "test_safety_isolated.db")
os.environ["DATABASE_URL"] = f"sqlite:///{_ISOLATED_DB_PATH}"
os.environ["OTP_SHOW_ON_SCREEN"] = "true"
os.environ["SECRET_KEY"] = "test-isolated-secret-key"

CABOUR_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if CABOUR_DIR not in sys.path:
    sys.path.insert(0, CABOUR_DIR)

from app import app, db, issue_email_otp  # noqa: E402
from models import (  # noqa: E402
    Account,
    AllowedLocation,
    Ride,
    OTP,
    DeviceToken,
    GuardianLink,
    UnexpectedStop,
    SOSAlert,
    EmergencyAuditLog,
)
from services.safety_service import (  # noqa: E402
    process_location_update,
    get_safety_summary,
    generate_guardian_link_code,
    haversine_distance_meters,
)
from utils import generate_secure_otp, hash_otp  # noqa: E402


class CabourSafetySystemTests(unittest.TestCase):
    """Isolated end-to-end tests covering all 15 SOS and safety scenarios + auth/security."""

    def setUp(self):
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{_ISOLATED_DB_PATH}"
        app.config["TESTING"] = True
        app.config["STOP_RADIUS_METERS"] = 50.0
        app.config["STOP_THRESHOLD_MINUTES"] = 15.0
        app.config["STALE_GPS_TIMEOUT_SECONDS"] = 180
        app.config["MAIL_SERVER"] = "smtp.test.local"
        app.config["MAIL_USERNAME"] = "noreply@test.local"
        app.config["MAIL_PASSWORD"] = "test-pass"
        app.config["RESEND_API_KEY"] = ""

        self.client = app.test_client()
        self.sent_emails = []
        self.sent_fcm = []

        def fake_send_email(config, to_email, subject, body_html):
            self.sent_emails.append({
                "to": to_email,
                "subject": subject,
                "html": body_html,
            })
            return True, None

        def fake_send_fcm_to_account(account_id, title, body, data=None, channel_id="channel_rides"):
            self.sent_fcm.append({
                "account_id": account_id,
                "title": title,
                "body": body,
                "data": data or {},
                "channel_id": channel_id,
            })
            return 1

        self._email_patcher = patch("services.safety_notifications.send_email", side_effect=fake_send_email)
        self._app_email_patcher = patch("app.send_email", side_effect=fake_send_email)
        self._fcm_patcher = patch("services.fcm_service.send_fcm_to_account", side_effect=fake_send_fcm_to_account)
        self._email_patcher.start()
        self._app_email_patcher.start()
        self._fcm_patcher.start()

        with app.app_context():
            db.drop_all()
            db.create_all()

            self.loc_station = AllowedLocation(
                name="Vijayawada Railway Station", latitude=16.5175, longitude=80.6220
            )
            self.loc_benz = AllowedLocation(
                name="Benz Circle", latitude=16.5062, longitude=80.6480
            )
            db.session.add_all([self.loc_station, self.loc_benz])

            self.admin = Account(
                role="admin", name="Cabour Admin", email="admin@cabour.test",
                phone="9999999999", status="approved", profile_completed=True,
                email_verified=True, phone_verified=True,
            )
            self.admin.set_password("AdminPass123")

            self.rider = Account(
                role="user", name="Ananya Rao", email="ananya@cabour.test",
                phone="9876543210", gender="female", status="approved",
                profile_completed=True, email_verified=True, phone_verified=True,
                guardian_link_code="VCG-ANANYA",
            )
            self.rider.set_password("RiderPass123")

            self.other_rider = Account(
                role="user", name="Karthik Verma", email="karthik@cabour.test",
                phone="9876543211", gender="male", status="approved",
                profile_completed=True, email_verified=True, phone_verified=True,
                guardian_link_code="VCG-KARTHK",
            )
            self.other_rider.set_password("RiderPass123")

            self.captain = Account(
                role="captain", name="Lakshmi Devi", email="lakshmi@cabour.test",
                phone="9876543212", gender="female", vehicle_type="car",
                vehicle_number="AP16AB1234", license_number="AP16-2026-0001",
                status="approved", profile_completed=True,
                email_verified=True, phone_verified=True,
            )
            self.captain.set_password("CapPass123")

            self.guardian = Account(
                role="guardian", name="Rao Senior", email="guardian@cabour.test",
                phone="9876543219", status="approved", profile_completed=True,
                email_verified=True, phone_verified=True,
            )
            self.guardian.set_password("GuardPass123")

            self.unverified_guardian = Account(
                role="guardian", name="Unverified Guard", email="unverified@cabour.test",
                phone="9876543288", status="approved", profile_completed=True,
                email_verified=False, phone_verified=True,
            )
            self.unverified_guardian.set_password("GuardPass123")

            self.unauthorized_guardian = Account(
                role="guardian", name="Stranger Guard", email="stranger@cabour.test",
                phone="9876543277", status="approved", profile_completed=True,
                email_verified=True, phone_verified=True,
            )
            self.unauthorized_guardian.set_password("GuardPass123")

            db.session.add_all([
                self.admin, self.rider, self.other_rider, self.captain,
                self.guardian, self.unverified_guardian, self.unauthorized_guardian,
            ])
            db.session.flush()

            # Authorize self.guardian -> self.rider
            link = GuardianLink(
                rider_id=self.rider.id,
                guardian_id=self.guardian.id,
                guardian_name=self.guardian.name,
                guardian_email=self.guardian.email,
                guardian_phone=self.guardian.phone,
                link_code=self.rider.guardian_link_code,
                status="active",
                initiated_by="rider",
                approved_at=datetime.utcnow(),
            )
            db.session.add(link)

            self.ride = Ride(
                ride_code="VJA-SAFE001",
                user_id=self.rider.id,
                captain_id=self.captain.id,
                pickup="Vijayawada Railway Station",
                drop="Benz Circle",
                vehicle_type="car",
                guardian_email=self.guardian.email,
                tracking_token="secure_tok_ananya_ride_001_xyz",
                fare=145.0,
                status="ongoing",
                live_lat=16.5100,
                live_lng=80.6300,
                live_updated_at=datetime.utcnow(),
                stop_ref_lat=16.5100,
                stop_ref_lng=80.6300,
                stop_started_at=datetime.utcnow(),
            )
            db.session.add(self.ride)
            db.session.commit()

            self.admin_id = self.admin.id
            self.rider_id = self.rider.id
            self.other_rider_id = self.other_rider.id
            self.captain_id = self.captain.id
            self.guardian_id = self.guardian.id
            self.ride_id = self.ride.id
            self.loc_station_id = self.loc_station.id
            self.loc_benz_id = self.loc_benz.id
            self.tracking_token = self.ride.tracking_token

    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
        try:
            _TEST_TMP_DIR.cleanup()
        except Exception:
            pass

    def tearDown(self):
        self._email_patcher.stop()
        self._app_email_patcher.stop()
        self._fcm_patcher.stop()
        with app.app_context():
            db.session.remove()
            db.drop_all()

    def _login(self, email, password):
        return self.client.post("/login", data={"email": email, "password": password}, follow_redirects=False)

    # ------------------------------------------------------------------
    # Scenario 1 & 4: Rider activates SOS + alerts sent + duplicate guard
    # ------------------------------------------------------------------
    def test_01_and_04_rider_activates_sos_and_alerts_sent(self):
        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/sos",
            json={"lat": 16.5123, "lng": 80.6345},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["already_active"])
        self.assertTrue(data["safety"]["sos_active"])
        self.assertEqual(data["safety"]["sos_triggered_by"], "rider")

        # Duplicate SOS call does not create a second active SOSAlert
        res_dup = self.client.post(
            f"/api/rides/{self.ride_id}/sos",
            json={"lat": 16.5123, "lng": 80.6345},
        )
        self.assertEqual(res_dup.status_code, 200)
        self.assertTrue(res_dup.get_json()["already_active"])

        with app.app_context():
            alerts = SOSAlert.query.filter_by(ride_id=self.ride_id, status="active").all()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].triggered_by, "rider")
            self.assertAlmostEqual(alerts[0].latitude, 16.5123, places=4)
            self.assertAlmostEqual(alerts[0].longitude, 80.6345, places=4)
            audit = EmergencyAuditLog.query.filter_by(ride_id=self.ride_id, action="SOS_TRIGGERED").first()
            self.assertIsNotNone(audit)

        # Guardian email sent with required details & 112/1091
        sos_emails = [e for e in self.sent_emails if "SOS" in e["subject"]]
        self.assertEqual(len(sos_emails), 1)
        html = sos_emails[0]["html"]
        self.assertEqual(sos_emails[0]["to"], "guardian@cabour.test")
        self.assertIn("Ananya Rao", html)
        self.assertIn("Lakshmi Devi", html)
        self.assertIn("Driver Phone Number", html)
        self.assertIn("9876543212", html)
        self.assertIn("Vehicle Number", html)
        self.assertIn("AP16AB1234", html)
        self.assertIn("VJA-SAFE001", html)
        self.assertIn("16.512300, 80.634500", html)
        self.assertIn("https://www.google.com/maps?q=16.5123,80.6345", html)
        self.assertIn(self.tracking_token, html)
        self.assertIn("112", html)
        self.assertIn("100", html)
        self.assertIn("1091", html)
        self.assertTrue(data["email_sent"])
        self.assertIsNone(data["email_warning"])
        self.assertEqual(data["safety"]["google_maps_url"], "https://www.google.com/maps?q=16.5123,80.6345")

        # Unverified and unauthorized guardians must NOT receive emails or FCM
        recipient_emails = {e["to"] for e in self.sent_emails}
        self.assertNotIn("unverified@cabour.test", recipient_emails)
        self.assertNotIn("stranger@cabour.test", recipient_emails)

        # FCM sent on channel_sos to admin, captain, and verified guardian
        fcm_targets = {m["account_id"]: m for m in self.sent_fcm}
        self.assertIn(self.admin_id, fcm_targets)
        self.assertIn(self.captain_id, fcm_targets)
        self.assertIn(self.guardian_id, fcm_targets)
        self.assertEqual(fcm_targets[self.guardian_id]["data"]["google_maps_url"], "https://www.google.com/maps?q=16.5123,80.6345")
        for m in self.sent_fcm:
            self.assertEqual(m["channel_id"], "channel_sos")
        self.assertIn("/admin/safety", fcm_targets[self.admin_id]["data"]["url"])
        self.assertEqual(fcm_targets[self.captain_id]["data"]["url"], "/captain/rides")
        self.assertIn(f"/guardian/rides/{self.ride_id}/track", fcm_targets[self.guardian_id]["data"]["url"])

    # ------------------------------------------------------------------
    # Scenario 2: Captain activates SOS
    # ------------------------------------------------------------------
    def test_02_captain_activates_sos(self):
        self._login("lakshmi@cabour.test", "CapPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/sos",
            json={"lat": 16.5150, "lng": 80.6360},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["safety"]["sos_triggered_by"], "captain")

        with app.app_context():
            alert = SOSAlert.query.filter_by(ride_id=self.ride_id, status="active").first()
            self.assertIsNotNone(alert)
            self.assertEqual(alert.triggered_by, "captain")
            self.assertEqual(alert.account_id, self.captain_id)

        # Other ride participant (rider) + admin + guardian notified via channel_sos
        fcm_ids = {m["account_id"] for m in self.sent_fcm if m["channel_id"] == "channel_sos"}
        self.assertIn(self.rider_id, fcm_ids)
        self.assertIn(self.admin_id, fcm_ids)
        self.assertIn(self.guardian_id, fcm_ids)

    # ------------------------------------------------------------------
    # Scenario 3: SOS countdown is cancelled
    # ------------------------------------------------------------------
    def test_03_sos_countdown_cancelled(self):
        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.post(f"/api/rides/{self.ride_id}/sos/cancel-countdown")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.get_json()["ok"])

        with app.app_context():
            self.assertEqual(SOSAlert.query.filter_by(ride_id=self.ride_id).count(), 0)
            ride = Ride.query.get(self.ride_id)
            self.assertFalse(ride.sos_active)
            audit = EmergencyAuditLog.query.filter_by(ride_id=self.ride_id, action="SOS_COUNTDOWN_CANCELLED").first()
            self.assertIsNotNone(audit)

        self.assertEqual(len(self.sent_emails), 0)
        self.assertEqual(len(self.sent_fcm), 0)

    # ------------------------------------------------------------------
    # Scenario 5 & 10: Unexpected stop detected after 15 minutes + no duplicates
    # ------------------------------------------------------------------
    def test_05_and_10_unexpected_stop_detected_after_15_minutes(self):
        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            t0 = datetime.utcnow() - timedelta(minutes=16)
            ride.stop_started_at = t0
            ride.stop_ref_lat = 16.5100
            ride.stop_ref_lng = 80.6300
            db.session.commit()

        self._login("lakshmi@cabour.test", "CapPass123")
        # Push GPS within 50m radius (~10m away)
        res = self.client.post(
            f"/captain/rides/{self.ride_id}/live",
            json={"lat": 16.51008, "lng": 80.63005},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["result"], "unexpected_stop_detected")
        self.assertEqual(data["safety"]["safety_code"], "UNEXPECTED_STOP")

        # Repeated stationary push must NOT create duplicate event or duplicate email
        res2 = self.client.post(
            f"/captain/rides/{self.ride_id}/live",
            json={"lat": 16.51009, "lng": 80.63004},
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.get_json()["result"], "stationary_alert_active")

        with app.app_context():
            stops = UnexpectedStop.query.filter_by(ride_id=self.ride_id).all()
            self.assertEqual(len(stops), 1)
            self.assertEqual(stops[0].status, "DETECTED")

        # Guardian received exactly 1 unexpected stop email
        stop_emails = [e for e in self.sent_emails if "Unexpected Stop" in e["subject"]]
        self.assertEqual(len(stop_emails), 1)
        self.assertIn("112", stop_emails[0]["html"])
        self.assertIn("1091", stop_emails[0]["html"])

    # ------------------------------------------------------------------
    # Scenario 6: Rider selects I'M SAFE
    # ------------------------------------------------------------------
    def test_06_rider_selects_im_safe(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()
            stop_id = stop.id

        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/unexpected-stop/{stop_id}/response",
            json={"response": "safe"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["safety"]["safety_code"], "PASSENGER_CONFIRMED_SAFE")

        with app.app_context():
            stop = UnexpectedStop.query.get(stop_id)
            self.assertEqual(stop.status, "ACKNOWLEDGED")
            self.assertEqual(stop.rider_response, "safe")
            self.assertIsNotNone(stop.rider_response_at)

    # ------------------------------------------------------------------
    # Scenario 7: Rider selects NEED HELP
    # ------------------------------------------------------------------
    def test_07_rider_selects_need_help(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()
            stop_id = stop.id

        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/unexpected-stop/{stop_id}/response",
            json={"response": "need_help"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["safety"]["safety_code"], "NEED_HELP")

        with app.app_context():
            stop = UnexpectedStop.query.get(stop_id)
            self.assertEqual(stop.status, "NEED_HELP")
            self.assertEqual(stop.rider_response, "need_help")

        help_emails = [e for e in self.sent_emails if "Requests Help" in e["subject"]]
        self.assertEqual(len(help_emails), 1)
        fcm_ids = {m["account_id"] for m in self.sent_fcm if m["channel_id"] == "channel_sos"}
        self.assertIn(self.guardian_id, fcm_ids)
        self.assertIn(self.admin_id, fcm_ids)

    # ------------------------------------------------------------------
    # Scenario 8: Rider selects SOS from unexpected stop
    # ------------------------------------------------------------------
    def test_08_rider_selects_sos_from_stop(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()
            stop_id = stop.id

        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/unexpected-stop/{stop_id}/response",
            json={"response": "sos"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["safety"]["sos_active"])
        self.assertEqual(data["safety"]["safety_code"], "SOS_ACTIVE")

        with app.app_context():
            stop = UnexpectedStop.query.get(stop_id)
            self.assertEqual(stop.status, "ESCALATED_TO_SOS")
            self.assertEqual(stop.rider_response, "sos")
            sos = SOSAlert.query.filter_by(ride_id=self.ride_id, status="active").first()
            self.assertIsNotNone(sos)
            self.assertEqual(sos.source, "stop_escalation")

        sos_emails = [e for e in self.sent_emails if "SOS" in e["subject"]]
        self.assertEqual(len(sos_emails), 1)

    # ------------------------------------------------------------------
    # Scenario 9: Captain submits a stop reason
    # ------------------------------------------------------------------
    def test_09_captain_submits_stop_reason(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()
            stop_id = stop.id

        self._login("lakshmi@cabour.test", "CapPass123")
        res = self.client.post(
            f"/api/rides/{self.ride_id}/unexpected-stop/{stop_id}/reason",
            json={"reason": "Traffic congestion", "details": "Signal blocked near Benz Circle"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["captain_reason"], "Traffic congestion")
        self.assertEqual(data["captain_reason_details"], "Signal blocked near Benz Circle")

        with app.app_context():
            stop = UnexpectedStop.query.get(stop_id)
            self.assertEqual(stop.captain_reason, "Traffic congestion")
            self.assertEqual(stop.captain_reason_details, "Signal blocked near Benz Circle")

        reason_emails = [e for e in self.sent_emails if "Stop Reason" in e["subject"]]
        self.assertEqual(len(reason_emails), 1)
        self.assertIn("Traffic congestion", reason_emails[0]["html"])
        fcm_ids = {m["account_id"] for m in self.sent_fcm}
        self.assertIn(self.rider_id, fcm_ids)
        self.assertIn(self.guardian_id, fcm_ids)

    # ------------------------------------------------------------------
    # Scenario 11 + Guardian Auth & OTP verification checks
    # ------------------------------------------------------------------
    def test_11_guardian_verification_and_live_tracking(self):
        # Unverified guardian CANNOT access Guardian Dashboard or live tracking
        self._login("unverified@cabour.test", "GuardPass123")
        res_unv = self.client.get("/guardian/dashboard", follow_redirects=False)
        self.assertEqual(res_unv.status_code, 302)
        self.assertIn("/verify-email", res_unv.headers["Location"])

        res_api_unv = self.client.get("/api/guardian/dashboard-data")
        self.assertEqual(res_api_unv.status_code, 403)

        # Unauthorized verified guardian CANNOT view another rider's ride
        self._login("stranger@cabour.test", "GuardPass123")
        res_stranger = self.client.get(f"/guardian/rides/{self.ride_id}/track")
        self.assertEqual(res_stranger.status_code, 403)
        res_stranger_token = self.client.get(f"/track/{self.tracking_token}")
        self.assertEqual(res_stranger_token.status_code, 403)

        # Authorized verified guardian views dashboard and live tracking
        self._login("guardian@cabour.test", "GuardPass123")
        res_dash = self.client.get("/guardian/dashboard")
        self.assertEqual(res_dash.status_code, 200)
        self.assertIn(b"Ananya Rao", res_dash.data)
        self.assertIn(b"VJA-SAFE001", res_dash.data)

        res_track = self.client.get(f"/guardian/rides/{self.ride_id}/track")
        self.assertEqual(res_track.status_code, 200)
        self.assertIn(b"Lakshmi Devi", res_track.data)

        res_live = self.client.get(f"/guardian/rides/{self.ride_id}/live")
        self.assertEqual(res_live.status_code, 200)
        live_json = res_live.get_json()
        self.assertTrue(live_json["visible"])
        self.assertEqual(live_json["gps_status"], "active")

        # Token tracking link also works for authorized guardian and never exposes guardian email
        res_tok = self.client.get(f"/track/{self.tracking_token}")
        self.assertEqual(res_tok.status_code, 200)
        self.assertNotIn(b"guardian@cabour.test", res_tok.data)

    # ------------------------------------------------------------------
    # Guardian registration + OTP verification flow
    # ------------------------------------------------------------------
    def test_guardian_registration_and_otp_verification(self):
        res = self.client.post("/register", data={
            "role": "guardian",
            "name": "Meena Devi",
            "email": "meena.guard@cabour.test",
            "phone": "9848012345",
            "password": "Password123",
        }, follow_redirects=False)
        self.assertEqual(res.status_code, 302)
        self.assertIn("/verify-email", res.headers["Location"])

        # Cannot access guardian dashboard before OTP verification
        res_blocked = self.client.get("/guardian/dashboard", follow_redirects=False)
        self.assertEqual(res_blocked.status_code, 302)
        self.assertIn("/verify-email", res_blocked.headers["Location"])

        # Trigger OTP issue on /verify-email and capture screen OTP
        with self.client.session_transaction() as sess:
            acc_id = sess["account_id"]

        with app.app_context():
            ok, otp_resp, _ = issue_email_otp(acc_id, purpose="email_verify")
            self.assertTrue(ok)
            code = otp_resp["screen_otp"]

        res_verify = self.client.post("/verify-email", data={"code": code}, follow_redirects=False)
        self.assertEqual(res_verify.status_code, 302)
        self.assertIn("/guardian/dashboard", res_verify.headers["Location"])

        res_dash = self.client.get("/guardian/dashboard")
        self.assertEqual(res_dash.status_code, 200)

        # Guardian links rider using rider's secure link code
        res_link = self.client.post("/guardian/link-rider", data={
            "rider_email": "karthik@cabour.test",
            "link_code": "VCG-KARTHK",
        }, follow_redirects=True)
        self.assertEqual(res_link.status_code, 200)
        self.assertIn(b"Karthik Verma", res_link.data)

    # ------------------------------------------------------------------
    # Scenario 12: Administrator views and resolves SOS with note
    # ------------------------------------------------------------------
    def test_12_admin_views_and_resolves_sos(self):
        self._login("ananya@cabour.test", "RiderPass123")
        self.client.post(f"/api/rides/{self.ride_id}/sos", json={"lat": 16.512, "lng": 80.634})

        self._login("admin@cabour.test", "AdminPass123")
        res_safety = self.client.get("/admin/safety")
        self.assertEqual(res_safety.status_code, 200)
        self.assertIn(b"VJA-SAFE001", res_safety.data)
        self.assertIn(b"Ananya Rao", res_safety.data)
        self.assertIn(b"Lakshmi Devi", res_safety.data)

        res_detail = self.client.get(f"/admin/safety/rides/{self.ride_id}")
        self.assertEqual(res_detail.status_code, 200)

        # Admin acknowledges SOS first -> status becomes 'acknowledged', still unresolved
        res_ack = self.client.post(
            f"/admin/safety/sos/{self.ride_id}/acknowledge",
            follow_redirects=False,
        )
        self.assertEqual(res_ack.status_code, 302)
        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            self.assertTrue(ride.sos_active)
            alert = SOSAlert.query.filter_by(ride_id=self.ride_id).first()
            self.assertEqual(alert.status, "acknowledged")
            summary_ack = get_safety_summary(ride, app.config)
            self.assertEqual(summary_ack["sos_status"], "acknowledged")
            self.assertEqual(summary_ack["safety_code"], "SOS_ACKNOWLEDGED")

        res_resolve = self.client.post(
            f"/admin/safety/sos/{self.ride_id}/resolve",
            data={"resolution_note": "Confirmed false alarm after speaking to rider"},
            follow_redirects=False,
        )
        self.assertEqual(res_resolve.status_code, 302)

        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            self.assertFalse(ride.sos_active)
            alert = SOSAlert.query.filter_by(ride_id=self.ride_id).first()
            self.assertEqual(alert.status, "resolved")
            self.assertEqual(alert.resolution_note, "Confirmed false alarm after speaking to rider")
            self.assertEqual(alert.resolved_by_id, self.admin_id)

        resolved_emails = [e for e in self.sent_emails if "SOS Alert Resolved" in e["subject"]]
        self.assertEqual(len(resolved_emails), 1)
        self.assertIn("Confirmed false alarm after speaking to rider", resolved_emails[0]["html"])

    # ------------------------------------------------------------------
    # Scenario 13: GPS becomes stale or unavailable
    # ------------------------------------------------------------------
    def test_13_gps_stale_and_unavailable(self):
        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            ride.live_updated_at = datetime.utcnow() - timedelta(seconds=240)
            db.session.commit()
            stale_summary = get_safety_summary(ride, app.config)
            self.assertEqual(stale_summary["gps_status"], "stale")

            ride.live_lat = None
            ride.live_lng = None
            ride.live_updated_at = None
            db.session.commit()
            unavail_summary = get_safety_summary(ride, app.config)
            self.assertEqual(unavail_summary["gps_status"], "unavailable")

        self._login("ananya@cabour.test", "RiderPass123")
        res = self.client.get(f"/api/rides/{self.ride_id}/safety-status")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["safety"]["gps_status"], "unavailable")
        self.assertEqual(res.get_json()["safety"]["location_display"], "Location unavailable")

        # Triggering SOS with unavailable GPS sends clear location-unavailable message
        res_sos_nogps = self.client.post(f"/api/rides/{self.ride_id}/sos", json={})
        self.assertEqual(res_sos_nogps.status_code, 200)
        self.assertEqual(res_sos_nogps.get_json()["safety"]["location_display"], "Location unavailable")
        self.assertIn("Location unavailable", self.sent_emails[-1]["html"])

    # ------------------------------------------------------------------
    # Scenario 14: Vehicle moves beyond 50m and stop event is resolved
    # ------------------------------------------------------------------
    def test_14_vehicle_moves_and_resolves_stop(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()
            stop_id = stop.id

        self._login("lakshmi@cabour.test", "CapPass123")
        # Move ~220m north (> 50m radius)
        res = self.client.post(
            f"/captain/rides/{self.ride_id}/live",
            json={"lat": 16.5120, "lng": 80.6300},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["result"], "moving")

        with app.app_context():
            stop = UnexpectedStop.query.get(stop_id)
            self.assertEqual(stop.status, "RESOLVED")
            self.assertEqual(stop.resolution_reason, "vehicle_moved")
            self.assertIsNotNone(stop.resolved_at)

    # ------------------------------------------------------------------
    # Scenario 15: Completed rides do not continue generating safety alerts
    # ------------------------------------------------------------------
    def test_15_completed_ride_stops_generating_alerts(self):
        with app.app_context():
            stop = UnexpectedStop(
                ride_id=self.ride_id, rider_id=self.rider_id, captain_id=self.captain_id,
                latitude=16.5100, longitude=80.6300,
                stop_started_at=datetime.utcnow() - timedelta(minutes=16),
                duration_seconds=960, status="DETECTED",
            )
            db.session.add(stop)
            db.session.commit()

        # Captain completes ride -> outstanding stop is resolved
        self._login("lakshmi@cabour.test", "CapPass123")
        res_complete = self.client.post(
            f"/captain/rides/{self.ride_id}/complete",
            data={"payment_method": "cash"},
            follow_redirects=False,
        )
        self.assertEqual(res_complete.status_code, 302)

        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            self.assertEqual(ride.status, "completed")
            stops = UnexpectedStop.query.filter_by(ride_id=self.ride_id).all()
            self.assertEqual(len(stops), 1)
            self.assertEqual(stops[0].status, "RESOLVED")
            self.assertEqual(stops[0].resolution_reason, "ride_completed")

            # Direct process_location_update on completed ride must do nothing
            result = process_location_update(
                ride, 16.5100, 80.6300, app.config, now=datetime.utcnow() + timedelta(minutes=30)
            )
            self.assertEqual(result["status"], "not_monitored")
            self.assertEqual(UnexpectedStop.query.filter_by(ride_id=self.ride_id).count(), 1)

        # Pushing GPS via API on completed ride fails cleanly without generating alerts
        res_gps = self.client.post(
            f"/captain/rides/{self.ride_id}/live",
            json={"lat": 16.5100, "lng": 80.6300},
        )
        self.assertEqual(res_gps.status_code, 400)

        # Triggering SOS on completed ride is rejected
        res_sos = self.client.post(f"/api/rides/{self.ride_id}/sos", json={"lat": 16.51, "lng": 80.63})
        self.assertEqual(res_sos.status_code, 400)

    def test_15b_unresolved_sos_not_auto_resolved_when_ride_completes(self):
        self._login("ananya@cabour.test", "RiderPass123")
        res_sos = self.client.post(f"/api/rides/{self.ride_id}/sos", json={"lat": 16.512, "lng": 80.634})
        self.assertEqual(res_sos.status_code, 200)

        # Captain completes ride while SOS is still unresolved
        self._login("lakshmi@cabour.test", "CapPass123")
        self.client.post(f"/captain/rides/{self.ride_id}/complete", data={"payment_method": "cash"}, follow_redirects=False)

        with app.app_context():
            ride = Ride.query.get(self.ride_id)
            self.assertEqual(ride.status, "completed")
            self.assertTrue(ride.sos_active)
            alert = SOSAlert.query.filter_by(ride_id=self.ride_id).first()
            self.assertEqual(alert.status, "active")
            summary = get_safety_summary(ride, app.config)
            self.assertTrue(summary["sos_active"])
            self.assertEqual(summary["sos_status"], "active")

        # Admin safety dashboard still lists the unresolved emergency ride
        self._login("admin@cabour.test", "AdminPass123")
        res_admin = self.client.get("/admin/safety")
        self.assertIn(b"VJA-SAFE001", res_admin.data)

    def test_16_existing_flows_and_ui_rendering_preserved(self):
        # Rider active ride page AND dashboard AND token tracking render SOS button, countdown modal, and 112/100 links
        self._login("ananya@cabour.test", "RiderPass123")
        res_rider_dash = self.client.get("/user/dashboard")
        self.assertEqual(res_rider_dash.status_code, 200)
        self.assertIn(b"EMERGENCY SOS", res_rider_dash.data)
        self.assertIn(b"sos-countdown-modal", res_rider_dash.data)

        res_rider_ui = self.client.get(f"/user/rides/{self.ride_id}")
        self.assertEqual(res_rider_ui.status_code, 200)
        self.assertIn(b"EMERGENCY SOS", res_rider_ui.data)
        self.assertIn(b"rider-sos-floating-btn", res_rider_ui.data)
        self.assertIn(b"tel:112", res_rider_ui.data)
        self.assertIn(b"tel:100", res_rider_ui.data)
        self.assertIn(b"I'M SAFE", res_rider_ui.data)
        self.assertIn(b"NEED HELP", res_rider_ui.data)

        res_rider_track = self.client.get(f"/track/{self.tracking_token}")
        self.assertEqual(res_rider_track.status_code, 200)
        self.assertIn(b"track-sos-btn", res_rider_track.data)

        # Rider guardian management page (add + revoke)
        res_g_page = self.client.get("/user/guardians")
        self.assertEqual(res_g_page.status_code, 200)
        res_g_add = self.client.post("/user/guardians", data={
            "guardian_name": "Aunt Priya",
            "guardian_email": "priya.guard@cabour.test",
            "guardian_phone": "9848098765",
        }, follow_redirects=True)
        self.assertEqual(res_g_add.status_code, 200)
        self.assertIn(b"priya.guard@cabour.test", res_g_add.data)

        # Price compare still works
        res_cmp = self.client.post("/user/price-compare", data={
            "pickup_id": self.loc_station_id,
            "drop_id": self.loc_benz_id,
            "vehicle_type": "car",
        })
        self.assertEqual(res_cmp.status_code, 200)

        # Captain dashboard AND active ride screen render SOS button, floating button, 112/100 links, and all 7 stop reasons
        self._login("lakshmi@cabour.test", "CapPass123")
        res_cap_dash = self.client.get("/captain/dashboard")
        self.assertEqual(res_cap_dash.status_code, 200)
        self.assertIn(b"CAPTAIN EMERGENCY SOS", res_cap_dash.data)
        self.assertIn(b"sos-countdown-modal", res_cap_dash.data)

        res_cap_ui = self.client.get("/captain/rides")
        self.assertEqual(res_cap_ui.status_code, 200)
        self.assertIn(b"CAPTAIN EMERGENCY SOS", res_cap_ui.data)
        self.assertIn(b"captain-sos-floating-btn", res_cap_ui.data)
        self.assertIn(b"tel:112", res_cap_ui.data)
        self.assertIn(b"tel:100", res_cap_ui.data)
        for reason in [
            b"Traffic congestion",
            b"Vehicle breakdown",
            b"Fuel requirement",
            b"Medical emergency",
            b"Police or road restriction",
            b"Passenger request",
            b"Other reason",
        ]:
            self.assertIn(reason, res_cap_ui.data)

        # FCM register & unregister APIs still work
        res_fcm = self.client.post("/api/v1/fcm/register", json={"token": "tok_test_123", "platform": "android"})
        self.assertEqual(res_fcm.status_code, 200)
        self.assertEqual(res_fcm.get_json()["status"], "registered")
        res_fcm_unreg = self.client.post("/api/v1/fcm/unregister", json={"token": "tok_test_123"})
        self.assertEqual(res_fcm_unreg.status_code, 200)

    def test_17_rider_registration_otp_and_booking_preserved(self):
        # Register a new rider, verify OTP, approve, issue booking OTP, and book a cab
        res_reg = self.client.post("/register", data={
            "role": "user",
            "name": "Sita Devi",
            "email": "sita.new@cabour.test",
            "phone": "9848055555",
            "gender": "female",
            "password": "Password123",
        }, follow_redirects=False)
        self.assertEqual(res_reg.status_code, 302)
        self.assertIn("/verify-email", res_reg.headers["Location"])

        with self.client.session_transaction() as sess:
            new_user_id = sess["account_id"]

        with app.app_context():
            ok, otp_resp, _ = issue_email_otp(new_user_id, purpose="email_verify")
            self.assertTrue(ok)
            verify_code = otp_resp["screen_otp"]

        res_ver = self.client.post("/verify-email", data={"code": verify_code}, follow_redirects=False)
        self.assertEqual(res_ver.status_code, 302)

        with app.app_context():
            u = Account.query.get(new_user_id)
            u.status = "approved"
            u.profile_completed = True
            db.session.commit()

        # Issue booking OTP
        res_send = self.client.post("/user/book", data={"stage": "send_otp"}, follow_redirects=False)
        self.assertEqual(res_send.status_code, 302)
        with self.client.session_transaction() as sess:
            booking_otp = sess.get("booking_screen_otp")
        self.assertTrue(booking_otp)

        res_book = self.client.post("/user/book", data={
            "stage": "book",
            "otp": booking_otp,
            "pickup_name": "Vijayawada Railway Station",
            "drop_name": "Benz Circle",
            "vehicle_type": "car",
            "guardian_email": "guardian@cabour.test",
            "video_path": "uploads/videos/rides/test_pre.webm",
        }, follow_redirects=False)
        self.assertEqual(res_book.status_code, 302)
        with app.app_context():
            booked = Ride.query.filter_by(user_id=new_user_id).first()
            self.assertIsNotNone(booked)
            self.assertEqual(booked.status, "requested")

    def test_18_resend_fallback_to_smtp_and_sos_email_warning(self):
        from utils import send_email
        with patch("utils._send_via_resend", return_value=(False, "Resend 403 restriction")) as m_resend, \
             patch("utils._send_via_smtp", return_value=(True, None)) as m_smtp:
            ok, err = send_email(
                {
                    "RESEND_API_KEY": "re_test_key",
                    "MAIL_SERVER": "smtp.gmail.com",
                    "MAIL_USERNAME": "sender@gmail.com",
                    "MAIL_PASSWORD": "abcdefghijklmnop",
                },
                "guardian@example.com",
                "SOS Subject",
                "<p>Body</p>",
            )
            self.assertTrue(ok)
            self.assertIsNone(err)
            m_resend.assert_called_once()
            m_smtp.assert_called_once()

        # If email delivery fails during SOS, API warns honestly while activating SOS
        self._email_patcher.stop()
        with patch("services.safety_notifications.send_email", return_value=(False, "Email delivery is not configured")):
            self._login("ananya@cabour.test", "RiderPass123")
            res = self.client.post(f"/api/rides/{self.ride_id}/sos", json={"lat": 16.51, "lng": 80.63})
            self.assertEqual(res.status_code, 200)
            payload = res.get_json()
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["email_sent"])
            self.assertIn("Email delivery is not configured", payload["email_warning"])
            self.assertIn("could not be sent", payload["message"])
        self._email_patcher.start()


if __name__ == "__main__":
    unittest.main(verbosity=2)
