"""Tests for display_mcp.cli (display-mcp-cli check|stamp|render)."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

import pytest
from PIL import Image

from conftest import SAMPLE_HASH  # the one SAMPLE_HASH (C5)
from display_mcp import cli
from display_mcp.render import render_hash

SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "display.json"


def _run(argv, capsys):
    args = cli.build_parser().parse_args(argv)
    exit_code = args.func(args)
    out = capsys.readouterr()
    return exit_code, out.out, out.err


def test_check_sample_exits_0_and_prints_hash(font_dir, capsys):
    code, out, err = _run(["check", str(SAMPLE), "--font-dir", str(font_dir)], capsys)
    assert code == 0
    assert SAMPLE_HASH in out
    assert "ops," in out
    assert "bytes minified" in out


def test_check_reports_problems_and_exits_1(font_dir, tmp_path, capsys):
    doc = {"bg": "white", "ops": [{"op": "sparkle", "x": 0, "y": 0}]}
    f = tmp_path / "bad.json"
    f.write_text(json.dumps(doc))
    code, out, err = _run(["check", str(f), "--font-dir", str(font_dir)], capsys)
    assert code == 1
    assert "  ! " in out
    assert "unknown op" in out


@pytest.mark.parametrize("command", ["check", "render", "swatches"])
def test_missing_fonts_exits_2(tmp_path, capsys, sample_doc, command):
    """Every subcommand that renders goes through the one `_require_fonts`
    gate: exit 2 with a clear message on stderr, not a traceback out of
    Pillow. `swatches` takes no file argument, so it is driven without one."""
    f = tmp_path / "doc.json"
    f.write_text(json.dumps(sample_doc))
    empty_font_dir = tmp_path / "no-fonts-here"
    empty_font_dir.mkdir()
    argv = [command] if command == "swatches" else [command, str(f)]
    code, out, err = _run([*argv, "--font-dir", str(empty_font_dir)], capsys)
    assert code == 2
    assert err  # a clear message on stderr


def test_stamp_writes_hash_back(sample_doc, tmp_path, capsys):
    doc = copy.deepcopy(sample_doc)
    del doc["meta"]["hash"]
    f = tmp_path / "unstamped.json"
    f.write_text(json.dumps(doc, indent=2) + "\n")

    code, out, err = _run(["stamp", str(f)], capsys)
    assert code == 0
    assert SAMPLE_HASH in out

    written = json.loads(f.read_text())
    assert written["meta"]["hash"] == SAMPLE_HASH
    assert f.read_text().endswith("\n")


def test_stamp_never_adds_generated(tmp_path, capsys):
    """`stamp` writes meta.hash only. Unlike Store.publish(), it never stamps
    meta.generated -- see docs/SPEC.md and docs/PLAN.md's "one code path"
    rule. A file with no `generated` stays without one after stamping, and
    one already on disk (the author's, not a publish timestamp) is left
    untouched.
    """
    doc = {"bg": "white", "ops": [{"op": "rect", "x": 0, "y": 0, "w": 10, "h": 10, "c": "red"}]}
    f = tmp_path / "doc.json"
    f.write_text(json.dumps(doc))
    _run(["stamp", str(f)], capsys)
    written = json.loads(f.read_text())
    assert "generated" not in written["meta"]

    with_generated = {
        "bg": "white",
        "meta": {"generated": "hand-authored, not a publish timestamp"},
        "ops": [{"op": "rect", "x": 0, "y": 0, "w": 10, "h": 10, "c": "red"}],
    }
    f2 = tmp_path / "doc2.json"
    f2.write_text(json.dumps(with_generated))
    _run(["stamp", str(f2)], capsys)
    written2 = json.loads(f2.read_text())
    assert written2["meta"]["generated"] == "hand-authored, not a publish timestamp"


def test_stamp_and_publish_agree_on_hash_despite_generated_asymmetry(
    tmp_path, capsys, monkeypatch
):
    """The two stamping paths disagree about meta.generated on purpose (see
    docs/SPEC.md), but they must never disagree about meta.hash -- that's
    the one identity the panel's change detection relies on.
    """
    from display_mcp import store as store_mod
    from display_mcp.store import Store

    doc = {"bg": "white", "ops": [{"op": "rect", "x": 0, "y": 0, "w": 10, "h": 10, "c": "red"}]}

    f = tmp_path / "doc.json"
    f.write_text(json.dumps(doc))
    _run(["stamp", str(f)], capsys)
    stamped = json.loads(f.read_text())

    monkeypatch.setattr(store_mod.render, "check", lambda doc, font_dir: [])
    store = Store(tmp_path / "state", tmp_path / "fonts")
    result = store.publish(dict(doc), "default")

    assert stamped["meta"]["hash"] == result.hash


def test_render_writes_png(font_dir, tmp_path, capsys, sample_doc):
    f = tmp_path / "doc.json"
    f.write_text(json.dumps(sample_doc))
    out_png = tmp_path / "out.png"
    code, out, err = _run(
        ["render", str(f), "-o", str(out_png), "--font-dir", str(font_dir)], capsys
    )
    assert code == 0
    assert out_png.exists()
    assert "wrote" in out
    img = Image.open(out_png)
    assert img.size == (1200, 1600)


def test_cli_render_is_dithered(font_dir, tmp_path, capsys, sample_doc):
    """The CLI keeps the panel's own output — it is the surface for checking
    against firmware, and the flat mode exists only for the MCP preview,
    whose reader cannot zoom. A stray `dithered_colors=False` in cmd_render
    would break the parity story with nothing else to catch it.
    """
    doc = copy.deepcopy(sample_doc)
    doc["ops"] = [{"op": "rect", "x": 0, "y": 0, "w": 200, "h": 200, "c": "grey-mid"}]
    f = tmp_path / "doc.json"
    f.write_text(json.dumps(doc))
    out_png = tmp_path / "out.png"
    _run(["render", str(f), "-o", str(out_png), "--font-dir", str(font_dir)], capsys)
    px = Image.open(out_png).convert("RGB")
    assert set(px.crop((20, 20, 180, 180)).get_flattened_data()) == {(32, 32, 32), (222, 222, 216)}


@pytest.mark.parametrize(
    "argv",
    [
        # `--ideal` (pure framebuffer RGB) is gone; INK is the only colour
        # table. It was CLI-only, so no MCP caller could ever reach it, and
        # the six-ink invariant it nominally guarded is covered in INK mode
        # by test_render_emits_only_the_six_inks. docs/PLAN.md records the
        # reversal.
        pytest.param(["render", "doc.json", "--ideal"], id="render---ideal"),
        # The `firmware-fonts` alias is dropped (C7, final review) -- it only
        # ever named the font half of what `firmware-vocabulary` now also
        # does for icons.
        pytest.param(["firmware-fonts"], id="firmware-fonts"),
    ],
)
def test_removed_cli_surfaces_are_gone(argv):
    """Pinned so neither is revived without revisiting the decision that
    dropped it: an argparse error, not a working synonym."""
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_render_reports_stale_hash(font_dir, tmp_path, capsys, sample_doc):
    doc = copy.deepcopy(sample_doc)
    doc["meta"]["hash"] = "0000000000000000"
    f = tmp_path / "stale.json"
    f.write_text(json.dumps(doc))
    out_png = tmp_path / "out.png"
    code, out, err = _run(
        ["render", str(f), "-o", str(out_png), "--font-dir", str(font_dir)], capsys
    )
    assert code == 1
    assert "meta.hash is stale" in out


def test_publish_through_in_process_server(monkeypatch, capsys, sample_doc, tmp_path):
    import json

    from mcp import Client

    from display_mcp import cli, mcp_server, render
    from display_mcp.config import Settings
    from fakes import FakeStore, fake_check, fake_render

    monkeypatch.setattr(render, "check", fake_check)
    monkeypatch.setattr(render, "render", fake_render)
    store = FakeStore()
    mcp = mcp_server.build_mcp(store, Settings(state_dir=tmp_path, font_dir=tmp_path))
    monkeypatch.setattr(cli, "_client", lambda url: Client(mcp))

    f = tmp_path / "doc.json"
    f.write_text(json.dumps(sample_doc))
    monkeypatch.setattr("sys.argv", ["display-mcp-cli", "publish", str(f)])
    rc = cli.main()
    out = capsys.readouterr().out
    assert rc == 0
    assert "published default: hash" in out
    assert store.get("default").hash in out

    # A bad name is a tool error, reported and exit 1.
    monkeypatch.setattr("sys.argv", ["display-mcp-cli", "publish", str(f), "--name", "Bad Name"])
    assert cli.main() == 1


def test_swatches_json_matches_swatch_document(font_dir, tmp_path, capsys):
    from display_mcp.render import swatch_document

    out_png = tmp_path / "swatches.png"
    out_json = tmp_path / "swatches.json"
    code, out, err = _run(
        [
            "swatches",
            "-o",
            str(out_png),
            "--json",
            str(out_json),
            "--font-dir",
            str(font_dir),
        ],
        capsys,
    )
    assert code == 0
    assert out_json.exists()
    written = json.loads(out_json.read_text())
    assert render_hash(written) == render_hash(swatch_document())


def test_swatches_defaults_to_flat_not_dithered(font_dir, tmp_path, capsys):
    """Unlike `render`, `swatches` is flat by default: this is the one
    document whose whole purpose is judging colour, and a scaled dithered
    PNG aliases every 50% mix to a single ink (docs/plans/preview-flat-colour.md)."""
    from display_mcp.render import render, swatch_document

    out_png = tmp_path / "swatches.png"
    code, _out, _err = _run(
        ["swatches", "-o", str(out_png), "--font-dir", str(font_dir)], capsys
    )
    assert code == 0
    got = Image.open(out_png).convert("RGB")
    flat, _ = render(swatch_document(), font_dir, dithered_colors=False)
    assert got.tobytes() == flat.convert("RGB").tobytes()


def test_swatches_dithered_flag_renders_the_panel_faithful_checkerboard(
    font_dir, tmp_path, capsys
):
    from display_mcp.render import render, swatch_document

    out_png = tmp_path / "swatches.png"
    code, _out, _err = _run(
        ["swatches", "-o", str(out_png), "--dithered", "--font-dir", str(font_dir)], capsys
    )
    assert code == 0
    got = Image.open(out_png).convert("RGB")
    dithered, _ = render(swatch_document(), font_dir, dithered_colors=True)
    assert got.tobytes() == dithered.convert("RGB").tobytes()
    flat, _ = render(swatch_document(), font_dir, dithered_colors=False)
    assert got.tobytes() != flat.convert("RGB").tobytes()


def test_font_metrics_subcommand_calls_write_metrics(font_dir, monkeypatch, capsys):
    """`display-mcp-cli font-metrics <font_dir>` (docs/plans/
    fonts-and-icons.md B1 review, item 9) replaces `python -m
    display_mcp.render.fonts --write-metrics`, which warned "found in
    sys.modules ... prior to execution" because `render/__init__.py`
    already imports `fonts.py` under its real name before `-m` re-executes
    it as `__main__` -- a CLI subcommand has no such double import.
    `_write_metrics` itself is monkeypatched so this doesn't touch the
    committed font_metrics.json; `_write_metrics`'s own round trip is
    tests/renderer/test_text.py's job."""
    from display_mcp.render import fonts as fonts_module

    calls = []
    monkeypatch.setattr(fonts_module, "_write_metrics", lambda fd: calls.append(fd) or {})
    code, out, err = _run(["font-metrics", str(font_dir)], capsys)
    assert code == 0
    assert calls == [font_dir]
    assert "font_metrics.json" in out


def _scratch_yaml_text() -> str:
    """A minimal scratch YAML with all four generated fences empty --
    what `generate_firmware_yaml()` needs to find before it can rewrite
    anything, independent of the real epaper-schedule.yaml."""
    from display_mcp.render.firmware_yaml import (
        FONT_LAMBDA_END,
        FONT_LAMBDA_START,
        FONT_YAML_END,
        FONT_YAML_START,
        ICON_LAMBDA_END,
        ICON_LAMBDA_START,
        ICON_YAML_END,
        ICON_YAML_START,
    )

    return (
        f"font:\n{FONT_YAML_START}\n{FONT_YAML_END}\n"
        f"\n"
        f"image:\n{ICON_YAML_START}\n{ICON_YAML_END}\n"
        f"\n"
        f"lambda: |-\n{FONT_LAMBDA_START}\n{FONT_LAMBDA_END}\n"
        f"{ICON_LAMBDA_START}\n{ICON_LAMBDA_END}\n"
    )


def test_firmware_vocabulary_subcommand_rewrites_a_scratch_yaml(tmp_path, capsys):
    """`display-mcp-cli firmware-vocabulary <yaml_path>` (docs/plans/
    fonts-and-icons.md Decision 3/4, B2/B4b) rewrites the file's four
    font/icon fences in place -- exercised on a scratch copy here, never
    the repo's own YAML, so a botched run can't leave the committed file
    stale. The old `firmware-fonts` alias is gone (C7, final review): it
    only ever named the font half of what this subcommand now also does
    for icons. `generate_firmware_yaml()`'s own correctness (which
    entries, which ids) is `tests/parity/test_limits_and_dispatch.py`'s
    job; this is only "does the subcommand read the given file, rewrite it
    and say so"."""
    yaml_path = tmp_path / "epaper-schedule.yaml"
    yaml_path.write_text(_scratch_yaml_text())
    code, out, err = _run(["firmware-vocabulary", str(yaml_path)], capsys)
    assert code == 0
    assert str(yaml_path) in out
    text = yaml_path.read_text()
    assert "id: font_instrument_xs" in text
    assert 'a.fonts["instrument/xs"] = id(font_instrument_xs);' in text
    assert "id: ic_check_sm" in text
    assert 'a.icons["check/sm"] = id(ic_check_sm);' in text


def test_firmware_vocabulary_default_yaml_path_is_the_repo_firmware_yaml():
    """No path given -> the repo's own `firmware/epaper-schedule.yaml`,
    resolved relative to this package, not the current working
    directory."""
    path = cli._default_yaml_path()
    assert path.name == "epaper-schedule.yaml"
    assert path.parent.name == "firmware"
    assert path.exists()


# --- photo -------------------------------------------------------------


def _photo_file(tmp_path: Path, name: str = "photo.png") -> Path:
    """A small, deterministic stand-in for a photograph. Deliberately not
    3:4, so the crop is exercised on the way through."""
    im = Image.new("RGB", (240, 240))
    px = im.load()
    for y in range(240):
        for x in range(240):
            px[x, y] = (30 + x, 40 + y, 80 + ((x + y) % 100))
    path = tmp_path / name
    im.save(path)
    return path


def _photo(tmp_path, capsys, *extra, cell="24"):
    """Run `photo` at a cheap cell and hand back (code, stdout, document)."""
    out = tmp_path / "photo.json"
    code, stdout, err = _run(
        ["photo", str(_photo_file(tmp_path)), "-o", str(out), "--cell", cell, *extra], capsys
    )
    doc = json.loads(out.read_text()) if out.exists() else None
    return code, stdout, err, doc


def test_photo_writes_a_stamped_one_op_document(tmp_path, capsys):
    code, stdout, _err, doc = _photo(tmp_path, capsys)
    assert code == 0
    assert [op["op"] for op in doc["ops"]] == ["sprite"]
    # Stamped, so the panel 304s instead of redrawing on every wake.
    assert doc["meta"]["hash"] == render_hash(doc)
    assert "generated" not in doc["meta"]
    assert "50x67 cells at 24 px" in stdout
    assert "under the ceiling" in stdout


def test_photo_validates_without_being_asked_to_preview(tmp_path, capsys):
    """The bug this pins: validation used to be gated on `--preview`, so
    the default path wrote documents `check()` would have rejected and
    said nothing. A cell past PHOTO_MAX_CELL is now refused outright, and
    anything else check() finds is printed."""
    src, out = _photo_file(tmp_path), tmp_path / "photo.json"
    code, _stdout, err = _run(
        ["photo", str(src), "-o", str(out), "--cell", "200"], capsys
    )
    assert code == 2
    assert "overhangs the canvas" in err
    assert not out.exists()


def test_photo_says_so_when_it_could_not_validate(tmp_path, capsys):
    """Without fonts `check()` cannot run at all (it measures text ops).
    That is the one reason to skip it, and it has to be said out loud
    rather than looking like a clean bill of health."""
    code, stdout, _err, doc = _photo(
        tmp_path, capsys, "--font-dir", str(tmp_path / "no-fonts")
    )
    assert code == 0 and doc is not None
    assert "not validated" in stdout


def test_photo_preview_and_graded_write_their_pngs(font_dir, tmp_path, capsys):
    src, out = _photo_file(tmp_path), tmp_path / "photo.json"
    preview, graded = tmp_path / "preview.png", tmp_path / "graded.png"
    code, stdout, _err = _run(
        ["photo", str(src), "-o", str(out), "--cell", "24",
         "--preview", str(preview), "--graded", str(graded),
         "--font-dir", str(font_dir)],
        capsys,
    )
    assert code == 0
    assert Image.open(preview).size == (1200, 1600)
    assert Image.open(graded).size == (1200, 1600)
    assert str(preview) in stdout and str(graded) in stdout


def test_photo_without_preview_needs_no_fonts(tmp_path, capsys):
    """The only flag in this subcommand that touches a font is --preview."""
    code, _stdout, _err, doc = _photo(tmp_path, capsys, "--font-dir", str(tmp_path / "none"))
    assert code == 0 and doc is not None


def test_photo_background_without_subjects_exits_2(tmp_path, capsys):
    code, _stdout, err, doc = _photo(tmp_path, capsys, "--background", "0.8")
    assert code == 2
    assert "--subject" in err
    assert doc is None


def test_photo_subjects_imply_a_background_amount(tmp_path, capsys):
    """Subjects have no purpose but saying what the background is behind,
    so placing them and passing no amount must not be a silent no-op."""
    _code, plain, _err, plain_doc = _photo(tmp_path, capsys)
    code, stdout, _err, doc = _photo(tmp_path, capsys, "--subject", "0.4,0.5,0.2,0.2")
    assert code == 0
    assert "background 82% auto" in stdout
    assert "background 0% auto" in plain
    assert doc["ops"] != plain_doc["ops"]


def test_photo_background_ink_is_named_in_the_report_and_used(tmp_path, capsys):
    _code, _out, _err, auto = _photo(tmp_path, capsys, "--subject", "0.4,0.5,0.2,0.2")
    code, stdout, _err, white = _photo(
        tmp_path, capsys, "--subject", "0.4,0.5,0.2,0.2",
        "--background", "1", "--background-ink", "white",
    )
    assert code == 0
    assert "background 100% white" in stdout
    assert white["ops"] != auto["ops"]
    op = white["ops"][0]
    corner = {op["palette"][ch] for row in op["rows"][:6] for ch in row[-8:]}
    assert corner == {"white"}


def test_photo_unknown_background_ink_exits_2_and_lists_the_legal_ones(tmp_path, capsys):
    code, _stdout, err, doc = _photo(
        tmp_path, capsys, "--subject", "0.4,0.5,0.2,0.2", "--background-ink", "taupe"
    )
    assert code == 2
    assert "taupe" in err and "chartreuse" in err
    assert doc is None


@pytest.mark.parametrize(
    "flag, value",
    [
        ("--brightness", "1.6"),
        ("--contrast", "1.9"),
        ("--saturation", "0.1"),
        ("--dither", "0.0"),
        ("--black-point", "90"),
        ("--white-point", "120"),
        ("--crop", "0.0,0.5"),
    ],
)
def test_photo_every_knob_reaches_the_conversion(flag, value, tmp_path, capsys):
    """Each flag has to change the output. Without this the parser could
    wire `--brightness` to `contrast` and every other test would pass."""
    _code, _out, _err, base = _photo(tmp_path, capsys)
    code, _stdout, _err, tweaked = _photo(tmp_path, capsys, flag, value)
    assert code == 0
    assert tweaked["ops"] != base["ops"], flag


@pytest.mark.parametrize(
    "value, message",
    [
        ("0.5,0.5,0.2", "4 numbers"),
        ("a,b,c,d", "not 4 numbers"),
        ("1.5,0.5,0.2,0.2", "outside 0..1"),
        ("0.5,0.5,0,0.2", "must be positive"),
        # NaN parses as a float and loses every comparison, so a bare
        # `rx <= 0` test waves it through into an ellipse that draws
        # nothing and silently washes the whole picture.
        ("0.5,0.5,nan,0.2", "outside 0..1"),
    ],
)
def test_photo_rejects_a_malformed_subject(value, message):
    with pytest.raises(argparse.ArgumentTypeError) as exc:
        cli._subject(value)
    assert message in str(exc.value)


def test_photo_unreadable_image_exits_2(tmp_path, capsys):
    bad = tmp_path / "not-an-image.png"
    bad.write_text("nope")
    code, _out, err = _run(["photo", str(bad), "-o", str(tmp_path / "o.json")], capsys)
    assert code == 2
    assert "cannot read" in err


def test_photo_truncated_image_exits_2(tmp_path, capsys):
    """Pillow decodes lazily, so a half-written file only fails when the
    pixels are wanted -- which without an explicit load() is an uncaught
    OSError from inside photo_document()."""
    src = _photo_file(tmp_path, "whole.png")
    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(src.read_bytes()[:400])
    code, _out, err = _run(
        ["photo", str(truncated), "-o", str(tmp_path / "o.json"), "--cell", "24"], capsys
    )
    assert code == 2
    assert "cannot read" in err


def test_photo_help_quotes_the_defaults_the_renderer_owns():
    """The parser cannot import the renderer (see `_render`'s docstring),
    so the numbers in its help are typed out. This is what keeps the two
    copies honest."""
    from display_mcp.render import PHOTO_BACKGROUND_AMOUNT, PHOTO_CELL, PHOTO_DITHER, Grade

    parser = cli.build_parser()
    args = parser.parse_args(["photo", "x.png"])
    assert (args.cell, args.dither, args.background, args.brightness) == (None, None, None, None)

    photo_help = parser._subparsers._group_actions[0].choices["photo"].format_help()
    for value in (PHOTO_CELL, PHOTO_DITHER, PHOTO_BACKGROUND_AMOUNT,
                  Grade().brightness, Grade().contrast, Grade().saturation):
        assert str(value) in photo_help, value
