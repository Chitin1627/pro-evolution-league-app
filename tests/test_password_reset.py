from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Ensure project root is importable
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import Base
from app.models import PasswordResetToken, User
from app.schemas import ResetPasswordIn, UserCreate
from app.seed import hash_password, verify_password
from app.services.password_reset import (
    check_rate_limit,
    clear_rate_limits,
    consume_reset_token_and_update_password,
    create_password_reset_token,
    get_valid_reset_token,
    hash_reset_token,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            data = json.loads(raw)
        except Exception:
            data = raw
        return err.code, data


def _http_text(url: str):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8")


class AdminPasswordResetUnitTests(unittest.TestCase):
    def setUp(self):
        clear_rate_limits()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "unit_test.db"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=self.engine)
        Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = Session()

        self.user = User(
            name="Test Striker",
            efootball_username="test_striker",
            hashed_password=hash_password("OldPass123"),
            is_admin=False,
        )
        self.db.add(self.user)
        self.db.commit()
        self.db.refresh(self.user)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp_dir.cleanup()

    def test_token_is_hashed_and_single_use(self):
        raw_token, record = create_password_reset_token(self.db, self.user)
        self.assertNotEqual(raw_token, record.token_hash)
        self.assertEqual(record.token_hash, hash_reset_token(raw_token))
        self.assertIsNone(record.used_at)

        self.assertIsNotNone(get_valid_reset_token(self.db, raw_token))
        self.assertIsNone(get_valid_reset_token(self.db, "invalid_token_value_123456"))

        updated = consume_reset_token_and_update_password(
            self.db, raw_token, "NewStrongPass9"
        )
        self.assertTrue(updated)
        self.db.refresh(self.user)
        self.db.refresh(record)

        self.assertIsNotNone(record.used_at)
        self.assertTrue(verify_password("NewStrongPass9", self.user.hashed_password))
        self.assertFalse(verify_password("OldPass123", self.user.hashed_password))

        # Reuse must fail
        self.assertIsNone(get_valid_reset_token(self.db, raw_token))
        self.assertFalse(
            consume_reset_token_and_update_password(
                self.db, raw_token, "AnotherPass99"
            )
        )

    def test_expired_token_is_rejected(self):
        raw_token, record = create_password_reset_token(self.db, self.user)
        record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.db.commit()

        self.assertIsNone(get_valid_reset_token(self.db, raw_token))
        self.assertFalse(
            consume_reset_token_and_update_password(
                self.db, raw_token, "NewStrongPass9"
            )
        )

    def test_schema_validation_and_rate_limit(self):
        # User registration schema works without email
        uc = UserCreate(
            name="Alex Rivera",
            efootball_username="alex_r",
            password="Pass1234",
        )
        self.assertEqual(uc.efootball_username, "alex_r")

        with self.assertRaises(ValueError):
            ResetPasswordIn(
                token="x" * 32, new_password="short", confirm_password="short"
            )
        with self.assertRaises(ValueError):
            ResetPasswordIn(
                token="x" * 32,
                new_password="onlyletters",
                confirm_password="onlyletters",
            )

        self.assertTrue(check_rate_limit("test:bucket", 2, 60))
        self.assertTrue(check_rate_limit("test:bucket", 2, 60))
        self.assertFalse(check_rate_limit("test:bucket", 2, 60))


class AuthAndAdminIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls.tmp_dir.name) / "integration_test.db"

        # Pre-create a users table WITH legacy email/email_verified columns
        # (simulating an existing Neon PostgreSQL database) and insert an existing player
        legacy_engine = create_engine(f"sqlite:///{cls.db_path}")
        legacy_hash = hash_password("LegacyPass1")
        with legacy_engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY,
                        name VARCHAR(100) NOT NULL,
                        efootball_username VARCHAR(100) NOT NULL UNIQUE,
                        email VARCHAR(255) UNIQUE,
                        email_verified BOOLEAN NOT NULL DEFAULT FALSE,
                        email_verified_at DATETIME,
                        hashed_password VARCHAR(255) NOT NULL,
                        is_admin BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO users (name, efootball_username, email, email_verified, hashed_password, is_admin, created_at)
                    VALUES ('Existing Player', 'existing_player', 'existing@example.com', 0, :pw, 0, :dt)
                    """
                ),
                {"pw": legacy_hash, "dt": datetime.now(timezone.utc).isoformat()},
            )
        legacy_engine.dispose()

        cls.port = _find_free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

        env = os.environ.copy()
        env["DATABASE_URL"] = f"sqlite:///{cls.db_path}"
        env["APP_BASE_URL"] = cls.base_url

        cls.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(cls.port),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        deadline = time.time() + 15
        healthy = False
        while time.time() < deadline:
            try:
                status_code, data = _http_json(f"{cls.base_url}/api/health")
                if status_code == 200 and data.get("status") == "ok":
                    healthy = True
                    break
            except Exception:
                time.sleep(0.25)
        if not healthy:
            cls.proc.terminate()
            out = cls.proc.stdout.read() if cls.proc.stdout else ""
            raise RuntimeError(f"Server failed to start for integration tests:\n{out}")

    @classmethod
    def tearDownClass(cls):
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(cls.proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait(timeout=5)
        if cls.proc.stdout:
            cls.proc.stdout.close()
        cls.tmp_dir.cleanup()

    def test_end_to_end_auth_and_admin_workflow(self):
        # 1. Existing unverified player can still log in seamlessly without verification
        status_code, existing_login = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={"efootball_username": "existing_player", "password": "LegacyPass1"},
        )
        self.assertEqual(status_code, 200)
        self.assertIn("access_token", existing_login)
        existing_user_id = existing_login["user"]["id"]
        self.assertNotIn("email_verified", existing_login["user"])

        # 2. SPA routes show contact-admin info box, no email form or email verification view
        expected_msg = (
            "Forgot your password? Please contact the ADMIN (League Commissioner) "
            "for assistance with resetting your account password."
        )
        for route in ["/", "/forgot-password", "/reset-password?token=dummy"]:
            status_code, html_body = _http_text(f"{self.base_url}{route}")
            self.assertEqual(status_code, 200)
            self.assertIn(expected_msg, html_body)
            self.assertNotIn("form-forgot-password", html_body)
            self.assertNotIn("reg-email", html_body)
            self.assertNotIn("view-verify-email", html_body)

        # 3. Register a new user without email or verification and log in immediately
        status_code, reg_data = _http_json(
            f"{self.base_url}/api/auth/register",
            method="POST",
            payload={
                "name": "Alex Rivera",
                "efootball_username": "alex_e2e",
                "password": "OldPassword1",
            },
        )
        self.assertEqual(status_code, 201)
        self.assertIn("access_token", reg_data)
        self.assertEqual(reg_data["user"]["efootball_username"], "alex_e2e")
        alex_token = reg_data["access_token"]
        alex_id = reg_data["user"]["id"]

        status_code, login_data = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={
                "efootball_username": "alex_e2e",
                "password": "OldPassword1",
            },
        )
        self.assertEqual(status_code, 200)
        self.assertIn("access_token", login_data)

        # Profile update still works for name / username
        status_code, me_resp = _http_json(
            f"{self.base_url}/api/auth/me",
            method="PUT",
            payload={"name": "Alex R."},
            headers={"Authorization": f"Bearer {alex_token}"},
        )
        self.assertEqual(status_code, 200)
        self.assertEqual(me_resp["name"], "Alex R.")

        # 4. Removed email-based workflows & Gmail endpoints return 404/405
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/forgot-password",
            method="POST",
            payload={"email": "alex@example.com"},
        )
        self.assertIn(status_code, (404, 405))

        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/verify-email?token=dummy"
        )
        self.assertIn(status_code, (404, 405))

        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/verify-email/resend",
            method="POST",
            headers={"Authorization": f"Bearer {alex_token}"},
        )
        self.assertIn(status_code, (404, 405))

        status_code, _ = _http_json(
            f"{self.base_url}/api/admin/gmail/status"
        )
        self.assertEqual(status_code, 404)

        # Regular users cannot access admin recovery-link endpoint
        status_code, _ = _http_json(
            f"{self.base_url}/api/admin/users/{existing_user_id}/recovery-link",
            method="POST",
            headers={"Authorization": f"Bearer {alex_token}"},
        )
        self.assertEqual(status_code, 403)

        # 5. Admin logs in, lists users, generates recovery link, and user resets password
        status_code, admin_login = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={
                "efootball_username": "admin_efootball",
                "password": "AdminPassword123!",
            },
        )
        self.assertEqual(status_code, 200)
        admin_token = admin_login["access_token"]

        status_code, users_list = _http_json(
            f"{self.base_url}/api/admin/users",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(status_code, 200)
        self.assertGreaterEqual(len(users_list), 3)

        status_code, rec_resp = _http_json(
            f"{self.base_url}/api/admin/users/{existing_user_id}/recovery-link",
            method="POST",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(status_code, 200)
        self.assertIn("/reset-password?token=", rec_resp["recovery_url"])
        recovery_token = rec_resp["recovery_url"].split("token=")[1]

        # Validate token
        status_code, val_resp = _http_json(
            f"{self.base_url}/api/auth/reset-password/validate?token={urllib.parse.quote(recovery_token)}"
        )
        self.assertEqual(status_code, 200)
        self.assertTrue(val_resp["valid"])

        # Mismatched passwords rejected
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/reset-password",
            method="POST",
            payload={
                "token": recovery_token,
                "new_password": "LegacyNewPass9",
                "confirm_password": "DifferentPass9",
            },
        )
        self.assertEqual(status_code, 400)

        # Successful password reset via admin recovery token
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/reset-password",
            method="POST",
            payload={
                "token": recovery_token,
                "new_password": "LegacyNewPass9",
                "confirm_password": "LegacyNewPass9",
            },
        )
        self.assertEqual(status_code, 200)

        # Single-use token cannot be reused
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/reset-password/validate?token={urllib.parse.quote(recovery_token)}"
        )
        self.assertEqual(status_code, 400)

        # Old password rejected, new password succeeds
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={
                "efootball_username": "existing_player",
                "password": "LegacyPass1",
            },
        )
        self.assertEqual(status_code, 401)

        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={
                "efootball_username": "existing_player",
                "password": "LegacyNewPass9",
            },
        )
        self.assertEqual(status_code, 200)

        # Admin can also reset newly registered user's password
        status_code, alex_rec = _http_json(
            f"{self.base_url}/api/admin/users/{alex_id}/recovery-link",
            method="POST",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        self.assertEqual(status_code, 200)
        alex_reset_token = alex_rec["recovery_url"].split("token=")[1]
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/reset-password",
            method="POST",
            payload={
                "token": alex_reset_token,
                "new_password": "AlexUpdated9",
                "confirm_password": "AlexUpdated9",
            },
        )
        self.assertEqual(status_code, 200)
        status_code, _ = _http_json(
            f"{self.base_url}/api/auth/login",
            method="POST",
            payload={
                "efootball_username": "alex_e2e",
                "password": "AlexUpdated9",
            },
        )
        self.assertEqual(status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
