"""Offline quickstart and startup error tests."""
import contextlib
import io
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

SIP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIP))
from sip_bot import Config, RegistrationError, SipBot, main


class SetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sip = self.root / "linphone"
        self.sip.mkdir()
        shutil.copy(SIP.parent / "setup.sh", self.root)
        for name in ("config.example.env", "config.py", "luffy-linphone.service"):
            shutil.copy(SIP / name, self.sip)
        self.env = {**os.environ, "PYTHON": sys.executable}
        for name in ("LUFFY_SIP_USER", "LUFFY_SIP_PASSWORD", "PRATEEK_SIP_USER"):
            self.env.pop(name, None)

    def setup(self, *args):
        return subprocess.run([str(self.root / "setup.sh"), *args], cwd="/",
                              env=self.env, capture_output=True, text=True, timeout=10)

    def test_init_is_private_and_preserves_edits(self):
        for name in ("linphone.env", "llm-keys.env"):
            self.assertEqual(self.setup("--init").returncode, 0)
            path = self.sip / name
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_text("# user edit\n")
            self.assertEqual(self.setup("--init").returncode, 0)
            self.assertEqual(path.read_text(), "# user edit\n")

    def test_setup_reports_version_file_and_field_errors_before_install(self):
        self.env["PYTHON"] = "/bin/false"
        self.assertIn("Python 3.12", self.setup().stderr)
        self.env["PYTHON"] = sys.executable
        self.assertIn("Missing linphone/linphone.env", self.setup().stderr)
        self.setup("--init")
        self.assertIn("LUFFY_SIP_USER, LUFFY_SIP_PASSWORD, PRATEEK_SIP_USER",
                      self.setup().stderr)
        (self.sip / "linphone.env").write_text(
            "LUFFY_SIP_USER=bot\nPRATEEK_SIP_USER=phone\n"
            "LUFFY_SIP_PASSWORD=\nSIP_TRANSPORT=tls\n")
        self.assertIn("LUFFY_SIP_PASSWORD", self.setup().stderr)
        # Supply the required value locally for this offline validation.
        self.env["LUFFY_SIP_PASSWORD"] = secrets.token_hex(8)
        self.assertIn("OPENAI_API_KEY, OPENAI_BASE_URL, OPENAI_MODEL",
                      self.setup("--demo").stderr)
        self.assertFalse((self.sip / "venv").exists())

    def test_setup_creates_venv_and_installs_repo_requirements(self):
        (self.sip / "linphone.env").write_text(
            "LUFFY_SIP_USER=bot\nPRATEEK_SIP_USER=phone\n")
        self.env["LUFFY_SIP_PASSWORD"] = secrets.token_hex(8)
        wrapper = self.root / "python"
        wrapper.write_text(
            '#!/usr/bin/env bash\n'
            'if [[ "$*" == "-m venv venv" ]]; then\n'
            '  mkdir -p venv/bin && cp -- "$0" venv/bin/python\n'
            'elif [[ "$*" == "-m pip install -r requirements.txt" ]]; then\n'
            '  touch pip-called\n'
            'else\n'
            '  exec "$REAL_PYTHON" "$@"\n'
            'fi\n')
        wrapper.chmod(0o700)
        self.env.update(PYTHON=str(wrapper), REAL_PYTHON=sys.executable)
        result = self.setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.sip / "pip-called").exists())

    def test_demo_uses_existing_service_template_and_cleans_up(self):
        self.setup("--init")
        (self.sip / "linphone.env").write_text(
            "LUFFY_SIP_USER=bot\nPRATEEK_SIP_USER=phone\n")
        self.env["LUFFY_SIP_PASSWORD"] = secrets.token_hex(8)
        (self.sip / "llm-keys.env").write_text(
            f"OPENAI_API_KEY={secrets.token_hex(8)}\n"
            "OPENAI_BASE_URL=http://127.0.0.1/v1\nOPENAI_MODEL=example\n")
        commands = self.root / "bin"
        commands.mkdir()
        log = self.root / "commands.log"
        self.env.update(PATH=f"{commands}:{os.environ['PATH']}", TEST_LOG=str(log))
        stubs = {
            "id": "echo demo-user",
            "ffmpeg": "exit 0",
            "systemctl": "echo not-found",
            "sudo": (
                'echo "$*" >> "$TEST_LOG"\n'
                'if [[ "$1" == install ]]; then cat "$5" >> "$TEST_LOG"; fi'
            ),
            "sleep": "exit 1",  # Stop after the first watcher check.
        }
        venv_bin = self.sip / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        stubs[venv_bin / "python"] = (
            'if [[ "$1" == callback_watcher.py ]]; then\n'
            '  echo "watcher enabled=$CALLBACK_WATCHER_ENABLED $*" >> "$TEST_LOG"\n'
            'fi'
        )
        for name, body in stubs.items():
            script = commands / name
            script.write_text("#!/usr/bin/env bash\n" + body + "\n")
            script.chmod(0o700)
        self.setup("--demo")
        actions = log.read_text()
        self.assertIn(f"WorkingDirectory={self.sip}", actions)
        self.assertIn("User=demo-user", actions)
        self.assertIn("systemctl start luffy-linphone.service", actions)
        self.assertIn("watcher enabled=1 callback_watcher.py --once", actions)
        self.assertIn("systemctl stop luffy-linphone.service", actions)
        self.assertIn("rm -f -- /run/systemd/system/luffy-linphone.service", actions)


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_speech_model_reports_one_actionable_line(self):
        bot = SipBot(Config(), None)
        stt = Mock(preload=AsyncMock(side_effect=FileNotFoundError()))
        with patch("sip_bot.LocalWhisperSTT", return_value=stt), patch("sip_bot.logger") as log:
            self.assertEqual(await bot.run(), 2)
        log.error.assert_called_once()
        self.assertIn("check WHISPER_MODEL", log.error.call_args.args[0])

    async def test_failed_registration_reports_login_help(self):
        bot = SipBot(Config(), None)
        bot._warmup = AsyncMock(return_value=True)
        bot._build_connection = Mock()
        bot._build_pipeline = Mock()
        with patch("sip_bot.WorkerRunner") as runner, patch("sip_bot.logger") as log:
            runner.return_value.add_workers = AsyncMock()
            runner.return_value.run = AsyncMock(side_effect=RegistrationError("rejected"))
            self.assertEqual(await bot.run(), 2)
        log.error.assert_called_once()
        self.assertIn("Linphone login failed", log.error.call_args.args[0])

    async def test_model_outage_points_to_key_and_preserves_warmup(self):
        bot = SipBot(Config(), None)
        stt = Mock(preload=AsyncMock(return_value=0))
        tts = Mock(warmup=AsyncMock(return_value=2048))
        with patch("sip_bot.LocalWhisperSTT", return_value=stt), \
             patch("sip_bot.make_tts", return_value=tts), \
             patch("sip_bot.llm_chain.build_chain", return_value=[]), \
             patch("sip_bot.llm_chain.probe_routes", new_callable=AsyncMock, return_value=[]), \
             patch("sip_bot.logger") as log:
            self.assertTrue(await bot._warmup())
        log.warning.assert_called_once()
        self.assertIn("key, endpoint and model", log.warning.call_args.args[0])

    def test_bad_config_is_rejected_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "invalid.env"
            path.write_bytes(b"\xff")
            stderr = io.StringIO()
            with patch.object(sys, "argv", ["sip_bot.py", "--env", str(path)]), \
                 contextlib.redirect_stderr(stderr):
                self.assertEqual(main(), 2)
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        self.assertIn("UTF-8 env file", stderr.getvalue())
