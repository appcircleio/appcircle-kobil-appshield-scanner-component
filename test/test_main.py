"""Unit tests for main.py.

No test touches the network, the real pip toolchain or the filesystem outside
pytest's tmp_path: `requests` is replaced by a fake module, `subprocess.run`
and `time.sleep` are stubbed, and AC_ENV_FILE_PATH always points into tmp_path.
"""
import os
import subprocess
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import main  # noqa: E402


# --------------------------------------------------------------------------- #
# Fakes / fixtures
# --------------------------------------------------------------------------- #

class FakeRequestException(Exception):
    pass


class FakeTimeout(FakeRequestException):
    pass


class FakeHTTPError(FakeRequestException):
    def __init__(self, *args, response=None):
        super().__init__(*args)
        self.response = response


class FakeResponse:
    def __init__(self, json_data=None, status_code=200, json_exc=None):
        self._json = json_data
        self.status_code = status_code
        self._json_exc = json_exc

    def json(self):
        if self._json_exc:
            raise self._json_exc
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise FakeHTTPError(f"HTTP {self.status_code}", response=self)


def make_fake_requests(post=None, get=None):
    """Build a stand-in for the `requests` module recording every call."""
    fake = types.ModuleType("requests")
    fake.__version__ = "0.0-fake"
    fake.exceptions = types.SimpleNamespace(
        RequestException=FakeRequestException,
        Timeout=FakeTimeout,
        HTTPError=FakeHTTPError,
    )
    fake.calls = []

    def _dispatch(kind, handler):
        def call(url, **kwargs):
            fake.calls.append((kind, url, kwargs))
            result = handler(url, **kwargs) if callable(handler) else handler
            if isinstance(result, BaseException):
                raise result
            return result
        return call

    fake.post = _dispatch("post", post)
    fake.get = _dispatch("get", get)
    return fake


def sequence(*items):
    """Handler returning the given responses/exceptions one per call."""
    it = iter(items)
    return lambda url, **kwargs: next(it)


@pytest.fixture(autouse=True)
def isolate_env(monkeypatch):
    # Never let a test write to a real Appcircle env file.
    monkeypatch.delenv("AC_ENV_FILE_PATH", raising=False)


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / "ac_env"
    path.write_text("")
    monkeypatch.setenv("AC_ENV_FILE_PATH", str(path))
    return path


@pytest.fixture
def app_file(tmp_path):
    path = tmp_path / "app.apk"
    path.write_bytes(b"fake-binary")
    return path


@pytest.fixture
def use_requests(monkeypatch):
    def _install(fake):
        monkeypatch.setattr(main, "import_requests", lambda: fake)
        return fake
    return _install


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(main.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


# --------------------------------------------------------------------------- #
# is_valid_int
# --------------------------------------------------------------------------- #

class TestIsValidInt:
    @pytest.mark.parametrize("value, expected", [("300", 300), (42, 42), ("-5", -5)])
    def test_happy_path(self, value, expected):
        assert main.is_valid_int(value) == expected

    @pytest.mark.parametrize("value", [None, ""])
    def test_empty_or_none(self, value):
        assert main.is_valid_int(value) is False

    @pytest.mark.parametrize("value", ["abc", "3.5", [1]])
    def test_invalid_input(self, value):
        assert main.is_valid_int(value) is False

    def test_zero_is_falsy_so_main_falls_back_to_default(self):
        # main uses `is_valid_int(...) or 300`, so "0" yields the default.
        assert (main.is_valid_int("0") or 300) == 300


# --------------------------------------------------------------------------- #
# print_colored
# --------------------------------------------------------------------------- #

class TestPrintColored:
    @pytest.mark.parametrize("level, code", [
        ("success", "\033[32m"),
        ("warn", "\033[33m"),
        ("info", "\033[34m"),
        ("error", "\033[31m"),
        ("ERROR", "\033[31m"),
    ])
    def test_happy_path(self, capsys, level, code):
        main.print_colored("hello", level=level)
        assert capsys.readouterr().out == f"{code}hello\033[0m\n"

    def test_default_level_is_info(self, capsys):
        main.print_colored("hello")
        assert capsys.readouterr().out == "\033[34mhello\033[0m\n"

    def test_unknown_level_uses_reset_color(self, capsys):
        main.print_colored("hello", level="debug")
        assert capsys.readouterr().out == "\033[0mhello\033[0m\n"

    def test_empty_message(self, capsys):
        main.print_colored("")
        assert capsys.readouterr().out == "\033[34m\033[0m\n"

    def test_none_level_raises(self):
        with pytest.raises(AttributeError):
            main.print_colored("hello", level=None)


# --------------------------------------------------------------------------- #
# install_dependencies
# --------------------------------------------------------------------------- #

class TestInstallDependencies:
    @pytest.fixture(autouse=True)
    def sandbox(self, monkeypatch):
        monkeypatch.setattr(sys, "path", list(sys.path))
        monkeypatch.setattr(main.site, "getusersitepackages", lambda: "/fake/user/site")
        monkeypatch.setitem(sys.modules, "requests", make_fake_requests())

    def _stub_run(self, monkeypatch, fail_on=()):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if any(all(tok in cmd for tok in rule) for rule in fail_on):
                raise subprocess.CalledProcessError(1, cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(main.subprocess, "run", fake_run)
        return calls

    def test_happy_path_non_linux(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "darwin")
        calls = self._stub_run(monkeypatch)

        assert main.install_dependencies() is True
        assert calls == [(
            [sys.executable, "-m", "pip", "install", "requests", "--break-system-packages", "--user"],
            {"check": True},
        )]
        assert "/fake/user/site" in sys.path

    def test_linux_upgrades_pip_first(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "linux")
        calls = self._stub_run(monkeypatch)

        assert main.install_dependencies() is True
        assert calls[0] == (
            [sys.executable, "-m", "pip", "install", "--upgrade", "pip", "--user"],
            {"check": True, "capture_output": True},
        )
        assert calls[1][0][-3:] == ["requests", "--break-system-packages", "--user"]

    def test_linux_pip_upgrade_failure_is_ignored(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "linux")
        self._stub_run(monkeypatch, fail_on=[("--upgrade", "pip")])
        assert main.install_dependencies() is True

    def test_falls_back_without_break_system_packages(self, monkeypatch):
        monkeypatch.setattr(main.sys, "platform", "darwin")
        calls = self._stub_run(monkeypatch, fail_on=[("--break-system-packages",)])

        assert main.install_dependencies() is True
        assert calls[-1][0] == [sys.executable, "-m", "pip", "install", "requests", "--user"]

    def test_error_when_install_fails(self, monkeypatch, capsys):
        monkeypatch.setattr(main.sys, "platform", "darwin")
        self._stub_run(monkeypatch, fail_on=[("requests",)])

        assert main.install_dependencies() is None
        assert "[INSTALL_DEPENDENCIES]" in capsys.readouterr().out

    def test_error_when_requests_not_importable(self, monkeypatch, capsys):
        monkeypatch.setattr(main.sys, "platform", "darwin")
        self._stub_run(monkeypatch)
        monkeypatch.setitem(sys.modules, "requests", None)

        assert main.install_dependencies() is None
        assert "[INSTALL_DEPENDENCIES]" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# set_env_var_in_file
# --------------------------------------------------------------------------- #

class TestSetEnvVarInFile:
    def test_happy_path_appends_line(self, env_file):
        env_file.write_text("EXISTING=1\n")
        assert main.set_env_var_in_file("AC_APPSHIELD_IS_APP_SECURE", "true") is True
        assert env_file.read_text() == "EXISTING=1\nAC_APPSHIELD_IS_APP_SECURE=true\n"

    def test_empty_value(self, env_file):
        assert main.set_env_var_in_file("KEY", "") is True
        assert env_file.read_text() == "KEY=\n"

    def test_none_value_returns_none(self, env_file, capsys):
        assert main.set_env_var_in_file("KEY", None) is None
        assert env_file.read_text() == ""
        assert "[SET_ENV_VAR_IN_FILE]" in capsys.readouterr().out

    def test_env_path_not_set(self, capsys):
        assert main.set_env_var_in_file("KEY", "v") is None
        assert "AC_ENV_FILE_PATH is not set" in capsys.readouterr().out

    def test_env_path_missing_file(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("AC_ENV_FILE_PATH", str(tmp_path / "missing"))
        assert main.set_env_var_in_file("KEY", "v") is None
        assert not (tmp_path / "missing").exists()
        assert "file not found" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# import_requests
# --------------------------------------------------------------------------- #

class TestImportRequests:
    def test_happy_path(self, monkeypatch):
        fake = make_fake_requests()
        monkeypatch.setitem(sys.modules, "requests", fake)
        assert main.import_requests() is fake

    def test_missing_module_returns_none(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "requests", None)
        assert main.import_requests() is None
        assert "requests module not found" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# upload_and_start_test
# --------------------------------------------------------------------------- #

UPLOAD_URL = "https://api.appshield.kobil.com/upload_and_test_app_parallel"


class TestUploadAndStartTest:
    def _call(self, app_file, timeout=300, email="dev@example.com"):
        return main.upload_and_start_test(
            file_path=str(app_file), user_email=email, api_key="KEY", upload_timeout=timeout
        )

    def test_happy_path_composes_request(self, use_requests, app_file):
        fake = use_requests(make_fake_requests(post=FakeResponse(
            {"session_id": "s1", "max_wait_seconds": "120", "message": "Started"}
        )))

        assert self._call(app_file, timeout=42) == {"session_id": "s1", "max_wait_seconds": 120}

        (kind, url, kwargs), = fake.calls
        assert kind == "post"
        assert url == UPLOAD_URL
        assert kwargs["headers"] == {"secret-key": "KEY"}
        assert kwargs["data"] == {"user_email": "dev@example.com"}
        assert kwargs["timeout"] == 42
        assert kwargs["files"]["file"][0] == "app.apk"

    def test_queued_message(self, use_requests, app_file, capsys):
        use_requests(make_fake_requests(post=FakeResponse(
            {"session_id": "s1", "max_wait_seconds": 60, "message": "Queued", "estimated_wait_seconds": 30}
        )))
        assert self._call(app_file)["session_id"] == "s1"
        assert "Estimated wait time: 30 seconds" in capsys.readouterr().out

    def test_empty_email_is_sent_as_is(self, use_requests, app_file):
        fake = use_requests(make_fake_requests(post=FakeResponse(
            {"session_id": "s1", "max_wait_seconds": 60}
        )))
        self._call(app_file, email="")
        assert fake.calls[0][2]["data"] == {"user_email": ""}

    def test_requests_unavailable_raises(self, monkeypatch, app_file):
        monkeypatch.setattr(main, "import_requests", lambda: None)
        with pytest.raises(Exception, match="Failed to import requests module"):
            self._call(app_file)

    def test_missing_file_returns_none(self, use_requests, tmp_path):
        fake = use_requests(make_fake_requests(post=AssertionError("must not upload")))
        assert self._call(tmp_path / "missing.apk") is None
        assert fake.calls == []

    def test_none_file_path_returns_none(self, use_requests):
        use_requests(make_fake_requests())
        assert main.upload_and_start_test(None, "e", "KEY", 300) is None

    @pytest.mark.parametrize("payload", [
        {"max_wait_seconds": 60},
        {"session_id": "s1"},
        {"session_id": "s1", "max_wait_seconds": 0},
    ])
    def test_incomplete_response_returns_none(self, use_requests, app_file, payload):
        use_requests(make_fake_requests(post=FakeResponse(payload)))
        assert self._call(app_file) is None

    def test_timeout_raises(self, use_requests, app_file):
        use_requests(make_fake_requests(post=FakeTimeout("slow")))
        with pytest.raises(Exception, match="UPLOAD TIMEOUT"):
            self._call(app_file)

    def test_http_error_already_protected_returns_true(self, use_requests, app_file):
        use_requests(make_fake_requests(post=FakeResponse(
            {"message": "App Already Protected"}, status_code=400
        )))
        assert self._call(app_file) is True

    def test_http_error_returns_none(self, use_requests, app_file, capsys):
        use_requests(make_fake_requests(post=FakeResponse({"message": "Invalid key"}, status_code=401)))
        assert self._call(app_file) is None
        assert "HTTP 401 error, error message: invalid key" in capsys.readouterr().out

    def test_http_error_with_non_json_body_returns_none(self, use_requests, app_file, capsys):
        use_requests(make_fake_requests(post=FakeResponse(status_code=500, json_exc=ValueError("not json"))))
        assert self._call(app_file) is None
        assert "HTTP 500 error" in capsys.readouterr().out

    def test_http_error_without_response_returns_none(self, use_requests, app_file, capsys):
        use_requests(make_fake_requests(post=FakeHTTPError("boom", response=None)))
        assert self._call(app_file) is None
        assert "HTTP unknown error" in capsys.readouterr().out

    def test_connection_error_returns_none(self, use_requests, app_file):
        use_requests(make_fake_requests(post=FakeRequestException("conn refused")))
        assert self._call(app_file) is None


# --------------------------------------------------------------------------- #
# poll_session_status
# --------------------------------------------------------------------------- #

STATUS_URL = "https://api.appshield.kobil.com/get-session-status?session_id=s1"


class TestPollSessionStatus:
    def test_happy_path_completed_immediately(self, use_requests, no_sleep):
        fake = use_requests(make_fake_requests(get=FakeResponse({"status": "completed"})))

        assert main.poll_session_status("s1", 60, api_key="KEY") is True
        assert fake.calls == [("get", STATUS_URL, {"headers": {"secret-key": "KEY"}, "timeout": 60})]
        assert no_sleep == []

    def test_polls_until_completed(self, use_requests, no_sleep):
        fake = use_requests(make_fake_requests(get=sequence(
            FakeResponse({"status": "queued"}),
            FakeResponse({"status": "active"}),
            FakeResponse({"status": "completed"}),
        )))
        assert main.poll_session_status("s1", 60, api_key="KEY") is True
        assert len(fake.calls) == 3
        assert no_sleep == [10, 10]

    def test_request_error_is_retried(self, use_requests, no_sleep):
        use_requests(make_fake_requests(get=sequence(
            FakeRequestException("blip"),
            FakeResponse({"status": "completed"}),
        )))
        assert main.poll_session_status("s1", 60, api_key="KEY") is True
        assert no_sleep == [10]

    def test_zero_wait_times_out_without_request(self, use_requests, no_sleep, capsys):
        fake = use_requests(make_fake_requests(get=AssertionError("must not poll")))
        assert main.poll_session_status("s1", 0, api_key="KEY") is None
        assert fake.calls == []
        assert "timed out" in capsys.readouterr().out

    def test_times_out(self, use_requests, no_sleep):
        fake = use_requests(make_fake_requests(get=FakeResponse({"status": "active"})))
        assert main.poll_session_status("s1", 30, api_key="KEY") is None
        assert len(fake.calls) == 3

    @pytest.mark.parametrize("payload", [{"status": "not exist"}, {"status": "weird"}, {}])
    def test_bad_status_returns_none(self, use_requests, no_sleep, payload):
        use_requests(make_fake_requests(get=FakeResponse(payload)))
        assert main.poll_session_status("s1", 60, api_key="KEY") is None

    def test_requests_unavailable_raises(self, monkeypatch):
        monkeypatch.setattr(main, "import_requests", lambda: None)
        with pytest.raises(Exception, match="Failed to import requests module"):
            main.poll_session_status("s1", 60, api_key="KEY")


# --------------------------------------------------------------------------- #
# get_session_results
# --------------------------------------------------------------------------- #

RESULTS_URL = "https://api.appshield.kobil.com/get-session-results?session_id=s1"


class TestGetSessionResults:
    @pytest.mark.parametrize("secure", [True, False])
    def test_happy_path(self, use_requests, secure):
        fake = use_requests(make_fake_requests(get=FakeResponse(
            {"status": "completed", "is_app_secure": secure}
        )))
        assert main.get_session_results("s1", api_key="KEY") is secure
        assert fake.calls == [("get", RESULTS_URL, {"headers": {"secret-key": "KEY"}, "timeout": 60})]

    @pytest.mark.parametrize("payload", [
        {"status": "active", "is_app_secure": True},
        {"status": "completed"},
        {},
    ])
    def test_incomplete_response_returns_none(self, use_requests, payload):
        use_requests(make_fake_requests(get=FakeResponse(payload)))
        assert main.get_session_results("s1", api_key="KEY") is None

    def test_http_error_returns_none(self, use_requests, capsys):
        use_requests(make_fake_requests(get=FakeResponse({}, status_code=500)))
        assert main.get_session_results("s1", api_key="KEY") is None
        assert "[GET_SESSION_RESULTS]" in capsys.readouterr().out

    def test_requests_unavailable_raises(self, monkeypatch):
        monkeypatch.setattr(main, "import_requests", lambda: None)
        with pytest.raises(Exception, match="Failed to import requests module"):
            main.get_session_results("s1", api_key="KEY")


# --------------------------------------------------------------------------- #
# run_scanner
# --------------------------------------------------------------------------- #

class TestRunScanner:
    @pytest.fixture
    def stubs(self, monkeypatch):
        """Stub every collaborator; individual tests override what they need."""
        calls = {}

        def record(name, result):
            def fn(*args, **kwargs):
                calls.setdefault(name, []).append((args, kwargs))
                if isinstance(result, BaseException):
                    raise result
                return result
            monkeypatch.setattr(main, name, fn)

        record("install_dependencies", True)
        record("upload_and_start_test", {"session_id": "s1", "max_wait_seconds": 60})
        record("poll_session_status", True)
        record("get_session_results", True)
        calls["_set"] = record
        return calls

    def _run(self, app_file, email="dev@example.com"):
        return main.run_scanner(upload_timeout=99, file_path=str(app_file), user_email=email, api_key="KEY")

    @pytest.mark.parametrize("secure, written", [(True, "true"), (False, "false")])
    def test_happy_path(self, stubs, app_file, env_file, secure, written):
        stubs["_set"]("get_session_results", secure)

        assert self._run(app_file) is secure
        assert env_file.read_text() == f"AC_APPSHIELD_IS_APP_SECURE={written}\n"
        assert stubs["upload_and_start_test"] == [((), {
            "file_path": str(app_file), "user_email": "dev@example.com",
            "api_key": "KEY", "upload_timeout": 99,
        })]
        assert stubs["poll_session_status"] == [(("s1", 60), {"api_key": "KEY"})]
        assert stubs["get_session_results"] == [(("s1",), {"api_key": "KEY"})]

    @pytest.mark.parametrize("ext", ["aab", "IPA"])
    def test_accepts_supported_extensions(self, stubs, tmp_path, env_file, ext):
        app = tmp_path / f"app.{ext}"
        app.write_bytes(b"x")
        assert self._run(app) is True

    def test_already_protected(self, stubs, app_file, env_file):
        stubs["_set"]("upload_and_start_test", True)
        assert self._run(app_file) is True
        assert "poll_session_status" not in stubs
        assert env_file.read_text() == "AC_APPSHIELD_IS_APP_SECURE=true\n"

    def test_empty_email_warns_but_continues(self, stubs, app_file, env_file, capsys):
        assert self._run(app_file, email="") is True
        assert "User e-mail not provided" in capsys.readouterr().out

    def test_none_file_path_returns_null(self, stubs, env_file):
        assert main.run_scanner(upload_timeout=99) is None
        assert env_file.read_text() == "AC_APPSHIELD_IS_APP_SECURE=null\n"
        assert "install_dependencies" not in stubs

    def test_missing_file_returns_null(self, stubs, tmp_path, env_file, capsys):
        assert self._run(tmp_path / "nope.apk") is None
        assert "File not found" in capsys.readouterr().out
        assert env_file.read_text() == "AC_APPSHIELD_IS_APP_SECURE=null\n"

    def test_invalid_extension_returns_null(self, stubs, tmp_path, env_file, capsys):
        app = tmp_path / "app.zip"
        app.write_bytes(b"x")
        assert self._run(app) is None
        assert "Invalid file extension: zip" in capsys.readouterr().out
        assert "install_dependencies" not in stubs

    @pytest.mark.parametrize("name, result, message", [
        ("install_dependencies", None, "INSTALL DEPENDENCIES FAILED"),
        ("upload_and_start_test", None, "UPLOAD AND START TEST FAILED"),
        ("upload_and_start_test", Exception("UPLOAD TIMEOUT"), "UPLOAD TIMEOUT"),
        ("upload_and_start_test", {"session_id": "s1"}, "no session_id or max_wait_seconds"),
        ("poll_session_status", None, "GET SESSION STATUS FAILED"),
        ("get_session_results", None, "GET SESSION RESULTS FAILED"),
    ])
    def test_error_branches_return_null(self, stubs, app_file, env_file, capsys, name, result, message):
        stubs["_set"](name, result)
        assert self._run(app_file) is None
        assert message in capsys.readouterr().out
        assert env_file.read_text() == "AC_APPSHIELD_IS_APP_SECURE=null\n"

    def test_without_env_file_still_returns_result(self, stubs, app_file):
        # AC_ENV_FILE_PATH unset: writing the output fails but the result is kept.
        assert self._run(app_file) is True
