from ccswap.session import AUTH_OVERRIDE_ENV_VARS
from ccswap.setup_token_usage import parse_usage_output


def test_parse_screen_reader_usage_output():
    output = b"""\
Settings  Status   Config   Usage   Stats\r\n
Current session\r\n
12% 12% used\r\n
Resets 5:40pm (Asia/Seoul)\r\n
Current week (all models)\r\n
5% 5% used\r\n
Resets Aug 17 at 6am (Asia/Seoul)\r\n
"""
    assert parse_usage_output(output) == {
        "five_hour": {
            "pct": 12.0,
            "clock": "5:40pm (Asia/Seoul)",
            "countdown": "?",
        },
        "seven_day": {
            "pct": 5.0,
            "clock": "Aug 17 at 6am (Asia/Seoul)",
            "countdown": "?",
        },
    }


def test_parse_requires_both_windows():
    assert parse_usage_output("Current session\n4% used\nResets 5:10pm") is None


def test_parse_week_only_account_once_the_view_is_drawn():
    output = (
        "Current week (all models)\n2% 2% used\nResets Nov 23 at 6am (Asia/Seoul)\n"
        "What's contributing to your usage?\n"
    )
    assert parse_usage_output(output) is None  # footer not drawn yet
    usage = parse_usage_output(output + "\u2190/\u2192 to switch \u00b7 Esc to close")
    assert usage == {
        "seven_day": {
            "pct": 2.0, "clock": "Nov 23 at 6am (Asia/Seoul)", "countdown": "?",
        },
    }


def test_parse_reads_windows_labelled_with_a_usage_promotion():
    # Claude Code 2.1.355, 2026-12-22: a 2x promotion tags both labels.
    usage = parse_usage_output(
        "Current session · 2x\n0% used\nResets 11pm (Asia/Seoul) · 6m of 5h\n"
        "Current week (all models) · Up to 2x\n53% used\n"
        "Resets Dec 24 at 11pm (Asia/Seoul) · day 5 of 7\n"
    )
    assert usage["five_hour"]["pct"] == 0.0
    assert usage["seven_day"]["pct"] == 53.0
    assert usage["seven_day"]["clock"].startswith("Dec 24 at 11pm")


def test_parse_strips_ansi_sequences():
    output = (
        b"\x1b[2KCurrent session\r\n4% used\r\nResets 5:10pm (Asia/Seoul)\r\n"
        b"Current week (all models)\r\n1% used\r\n"
        b"Resets Aug 13 at 11pm (Asia/Seoul)\x1b[7A"
    )
    usage = parse_usage_output(output)
    assert usage is not None
    assert usage["five_hour"]["pct"] == 4.0
    assert usage["seven_day"]["pct"] == 1.0


def test_canonical_auth_overrides_include_fd_credentials():
    assert "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR" in AUTH_OVERRIDE_ENV_VARS
    assert "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR" in AUTH_OVERRIDE_ENV_VARS
