"""Unit tests for the control-mode parser (no tmux needed)."""
from panescope.tmux.control import Block, ControlParser, Notification, Output, unescape


def feed_all(lines):
    p = ControlParser()
    return [ev for ln in lines if (ev := p.feed(ln)) is not None]


def test_unescape_octal_and_backslash():
    assert unescape(rb"a\015\012b") == b"a\r\nb"
    assert unescape(rb"\134") == b"\\"
    assert unescape(rb"\033[0m") == b"\x1b[0m"
    assert unescape(b"plain") == b"plain"
    # bytes >= 0x80 are passed through raw by tmux
    assert unescape("é€".encode()) == "é€".encode()


def test_output_line():
    (ev,) = feed_all([rb"%output %12 hello\015\012" + b"\n"])
    assert ev == Output("%12", b"hello\r\n")


def test_output_empty_and_spaces():
    (a, b) = feed_all([b"%output %1 ", b"%output %1   two  spaces "])
    assert a.data == b"" and b.data == b"  two  spaces "


def test_utf8_split_across_lines_concatenates():
    raw = "日本€".encode()
    l1 = b"%output %3 " + raw[:4]
    l2 = b"%output %3 " + raw[4:]
    evs = feed_all([l1, l2])
    assert b"".join(e.data for e in evs).decode() == "日本€"


def test_extended_output():
    (ev,) = feed_all([rb"%extended-output %16 0 : echo hi\015\012"])
    assert ev == Output("%16", b"echo hi\r\n")
    (ev,) = feed_all([b"%extended-output %16 12 : a : b"])
    assert ev.data == b"a : b"


def test_blocks_collect_lines_and_status():
    evs = feed_all([
        b"%begin 1794088969 319846 0",
        b"%end 1794088969 319846 0",
        b"%begin 1 2 1",
        b"line one",
        b"%end 9 999 1",      # different number: part of the output
        b"%end 1 2 1",
        b"%begin 1 3 1",
        b"bad thing",
        b"%error 1 3 1",
    ])
    assert evs[0] == Block(1794088969, 319846, 0, True, [])
    assert evs[1].lines == [b"line one", b"%end 9 999 1"] and evs[1].ok
    assert evs[2].ok is False and evs[2].lines == [b"bad thing"]


def test_output_inside_block_is_block_content():
    evs = feed_all([b"%begin 1 5 1", b"%output %1 x", b"%end 1 5 1"])
    assert len(evs) == 1 and evs[0].lines == [b"%output %1 x"]


def test_notifications():
    evs = feed_all([
        b"%window-add @17",
        b"%window-close @3",
        b"%window-renamed @17 my window",
        b"%unlinked-window-add @9",
        b"%layout-change @11 6570,100x29,0,0,11 6570,100x29,0,0,11 *",
        b"%session-changed $14 pstest-ev-a",
        b"%session-renamed $15 new name",
        b"%sessions-changed",
        b"%pane-mode-changed %4",
        b"%pause %4",
        b"%exit",
        b"%exit server exited",
    ])
    assert evs[0] == Notification("window-add", ["@17"])
    assert evs[2] == Notification("window-renamed", ["@17", "my window"])
    assert evs[4].name == "layout-change" and evs[4].args[0] == "@11"
    assert evs[5] == Notification("session-changed", ["$14", "pstest-ev-a"])
    assert evs[6] == Notification("session-renamed", ["$15", "new name"])
    assert evs[7] == Notification("sessions-changed", [])
    assert evs[8] == Notification("pane-mode-changed", ["%4"])
    assert evs[9] == Notification("pause", ["%4"])
    assert evs[10].name == "exit" and evs[11].name == "exit"


def test_garbage_is_ignored():
    assert feed_all([b"", b"no percent", b"%output", b"%output notapane x", b"%begin x y"]) == []


# Lines captured from a tmux 3.8 control client (private socket).
CAPTURED_38 = [
    b"%begin 1794092206 351 0",            # reply to the attach-session itself (flags 0)
    b"%end 1794092206 351 0",
    b"%session-changed $1 cap1",
    b"%begin 1794092207 353 1",
    b"1: tmux* (1 panes) [80x24] [layout b25e,80x24,0,0,1] @1 (active)",
    b"%end 1794092207 353 1",
    rb"%output %1 a\011b\134c\033[1mBOLD\033[0m " + "é€".encode() + rb"\015\012",
    b"%window-renamed @1 bash",
    b"%session-window-changed $1 @2",
    b"%window-add @2",
    b"%window-renamed @2 renamed win",
    b"%window-pane-changed @2 %3",
    b"%layout-change @2 c19e,80x24,0,0[80x12,0,0,2,80x11,0,13,3] c19e,80x24,0,0[80x12,0,0,2,80x11,0,13,3] *",
    b"%layout-change @2 c19e,80x24,0,0[80x12,0,0,2,80x11,0,13,3] b25f,80x24,0,0,2 *Z",
    b"%pane-mode-changed %1",
    b"%unlinked-window-add @3",
    b"%sessions-changed",
    b"%unlinked-window-renamed @4 other name",
    b"%session-renamed $2 cap2 x",
    b"%paste-buffer-changed capbuf",
    b"%paste-buffer-deleted capbuf",
    b"%window-close @2",
    b"%unlinked-window-close @3",
    b"%subscription-changed sub1 $1 @1 1 %1 : bash",
    b"%exit",
]


def test_captured_tmux_38_stream():
    evs = feed_all(CAPTURED_38)
    assert evs[0] == Block(1794092206, 351, 0, True, [])
    assert evs[1] == Notification("session-changed", ["$1", "cap1"])
    assert evs[2].flags == 1 and evs[2].lines[0].startswith(b"1: tmux*")
    assert evs[3] == Output("%1", b"a\tb\\c\x1b[1mBOLD\x1b[0m " + "é€".encode() + b"\r\n")
    by_name = {}
    for e in evs[4:]:
        by_name.setdefault(e.name, []).append(e.args)
    assert by_name["window-renamed"] == [["@1", "bash"], ["@2", "renamed win"]]
    assert by_name["window-pane-changed"] == [["@2", "%3"]]
    assert by_name["session-window-changed"] == [["$1", "@2"]]
    assert [a[0] for a in by_name["layout-change"]] == ["@2", "@2"] and by_name["layout-change"][1][-1] == "*Z"
    assert by_name["unlinked-window-renamed"] == [["@4", "other name"]]
    assert by_name["session-renamed"] == [["$2", "cap2 x"]]
    assert by_name["paste-buffer-changed"] == [["capbuf"]]
    assert by_name["subscription-changed"] == [["sub1", "$1", "@1", "1", "%1", "bash"]]
    assert by_name["exit"] == [[]]
    assert evs[-1] == Notification("exit", [])


def test_captured_tmux_38_pause_after_and_new_layouts():
    """With ``pause-after`` (we set it) and ``new-layouts`` (we don't, but must survive it)."""
    evs = feed_all([
        b"%extended-output %6 0 : printf 'x'\\015\\012",
        b"%extended-output %7 1 : \\033[?2004h(base) $ ",
        b"%extended-output %11 5 : 1\\015\\0122",
        b"%pause %11",
        b"%begin 1794092256 473 1",
        b"%end 1794092256 473 1",
        b"%continue %11",
        b'%layout-change @6 {"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":1,"I":"%7"}} '
        b'{"V":2,"L":{"t":"p","w":80,"h":24,"x":0,"y":0,"a":true,"i":1,"I":"%7"}} -',
    ])
    assert evs[0] == Output("%6", b"printf 'x'\r\n")
    assert evs[1] == Output("%7", b"\x1b[?2004h(base) $ ")
    assert evs[2] == Output("%11", b"1\r\n2")
    assert evs[3] == Notification("pause", ["%11"])
    assert isinstance(evs[4], Block) and evs[4].ok
    assert evs[5] == Notification("continue", ["%11"])
    assert evs[6].name == "layout-change" and evs[6].args[0] == "@6" and evs[6].args[-1] == "-"


def test_free_text_notifications():
    evs = feed_all([
        b"%session-renamed only name",          # form documented by the 3.8 man page
        b"%exit server exited",
        b"%message hello there",
        b"%config-error /x/.tmux.conf:3: unknown command: foo",
        b"%client-detached client-1234",
        b"%client-session-changed /dev/pts/3 $4 my session",
        b"%subscription-changed s $1 @1 1 %1 extra future : a : b",
        b"%subscription-changed s $1 @1 1 %1 :",
    ])
    assert evs[0] == Notification("session-renamed", ["only name"])
    assert evs[1] == Notification("exit", ["server exited"])
    assert evs[2] == Notification("message", ["hello there"])
    assert evs[3].args == ["/x/.tmux.conf:3: unknown command: foo"]
    assert evs[4] == Notification("client-detached", ["client-1234"])
    assert evs[5] == Notification("client-session-changed", ["/dev/pts/3", "$4", "my session"])
    assert evs[6].args == ["s", "$1", "@1", "1", "%1", "a : b"]
    assert evs[7].args == ["s", "$1", "@1", "1", "%1", ""]


def test_manager_state_not_ok_before_clients_attach():
    """Start-up: a session whose client has not attached yet keeps "polling"; the
    start-up grace only keeps an existing "ok" from flapping when a session appears."""
    import time
    from panescope.tmux.control import ControlManager
    states = []
    mgr = ControlManager(lambda p, d: None, lambda: None, lambda p: None, states.append)
    mgr._tmux_ok = True
    mgr._tasks["$1"] = object()
    mgr._since["$1"] = time.monotonic()
    mgr._update_state()
    assert mgr.state == "polling" and states == []
    mgr.state = "ok"                       # later: a new session appears while ok
    mgr._tasks["$2"] = object()
    mgr._since["$2"] = time.monotonic()
    mgr._update_state()
    assert mgr.state == "ok"
